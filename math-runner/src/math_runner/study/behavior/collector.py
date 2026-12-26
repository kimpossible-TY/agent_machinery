"""One receipt on loopback or an explicitly requested Tailnet interface. No persistent service."""
from __future__ import annotations

from http.server import BaseHTTPRequestHandler, HTTPServer
from io import BufferedReader, RawIOBase
from ipaddress import ip_address
import subprocess
import sys
from time import monotonic

from ..._storage import read_regular, require
from ..files import decode, digest
from ..._publish import PostPublishSyncError, json_bytes, publish_bytes, sync_directory
from ..receipt_transport import TAILNET_NETWORK, new_route
from .observations import decode_session


def iphone_pair(status):
    """Resolve exactly one same-owner iPhone, never an arbitrary iOS tablet or shared peer."""
    try:
        me=status["Self"]
        require(status["BackendState"]=="Running" and me["Online"] is True
                and type(me["UserID"]) is int and me["UserID"]>0, "Tailnet is not connected")
        phones=[p for p in status["Peer"].values() if p.get("Online") is True and
                p.get("UserID")==me["UserID"] and p.get("OS")=="iOS" and
                "iphone" in p.get("HostName","").lower()]
        require(len(phones)==1,"Need one online same-owner iPhone on the Tailnet")
        def endpoint(node):
            values=[s for s in node["TailscaleIPs"] if isinstance(s,str) and ip_address(s) in TAILNET_NETWORK]
            require(len(values)==1,"Need a unique Tailnet IPv4 address")
            return values[0]
        host,peer=endpoint(me),endpoint(phones[0])
        require(host!=peer, "Missing peer address")
        return host,peer
    except (KeyError,TypeError,AttributeError) as exc:
        raise ValueError("Incomplete Tailnet status") from exc


def tailnet():
    try:
        data=subprocess.run(["tailscale","status","--json"],check=True,capture_output=True,
                            timeout=10,stdin=subprocess.DEVNULL)
    except (OSError,subprocess.SubprocessError) as exc:
        raise ValueError("Cannot check local Tailscale status") from exc
    return iphone_pair(decode(data.stdout))


class Collector(HTTPServer):
    allow_reuse_address=False
    request_queue_size=4

    def __init__(self,plan,reader,target,rehearsal,iphone=False,*,check_session=None):
        self.check_session=check_session
        self.plan=plan
        self.reader=reader
        self.target=target
        self.origin="rehearsal" if rehearsal else "reader"
        self.saved=None
        self._pending_sync_sha=None
        self.deadline=None
        self.route=new_route()
        host,peer=tailnet() if iphone else ("127.0.0.1","127.0.0.1")
        self.allowed_peer=host if rehearsal else peer
        super().__init__((host,0),_Receipt)
        self.host=host+":"+str(self.server_port)
        self.url="http://"+self.host+self.route

    def verify_request(self,request,client_address):
        return client_address[0]==self.allowed_peer

    def get_request(self):
        sock,addr=super().get_request()
        sock.settimeout(3)
        return sock,addr

    def remaining(self):
        return 3.0 if self.deadline is None else self.deadline - monotonic()

    def handle_error(self,request,client_address):
        # Never log the private URL, input, address or user agent.
        pass


class _DeadlineInput(RawIOBase):
    def __init__(self, raw, connection, server):
        self.raw = raw
        self.connection = connection
        self.server = server

    def readable(self):
        return True

    def readinto(self, buffer):
        remaining = self.server.remaining()
        if remaining <= 0:
            raise TimeoutError("Collection expired")
        # BufferedReader may make several raw reads for one readline() or read().
        self.connection.settimeout(min(3.0, remaining))
        return self.raw.readinto(buffer)

    def close(self):
        try:
            self.raw.close()
        finally:
            super().close()


class _Receipt(BaseHTTPRequestHandler):
    rbufsize = 0

    def setup(self):
        super().setup()
        self.rfile = BufferedReader(_DeadlineInput(self.rfile, self.connection, self.server))

    def log_message(self,*args):
        pass

    def _valid(self):
        return (self.path==self.server.route and self.headers.get_all("Host")==[self.server.host]
                and self.server.saved is None)

    def reply(self,status,body=b"",mime="application/json"):
        self.send_response(status)
        self.send_header("Content-Type",mime+"; charset=utf-8")
        self.send_header("Cache-Control","no-store")
        self.send_header("X-Content-Type-Options","nosniff")
        self.send_header("Referrer-Policy","no-referrer")
        self.send_header("Content-Security-Policy","frame-ancestors 'none'")
        self.send_header("Content-Length",str(len(body)))
        self.end_headers()
        if body:
            self.connection.settimeout(min(3.0, max(.001, self.server.remaining())))
            self.wfile.write(body)

    def end_headers(self):
        # Give an expired request one short best-effort write for its status.
        self.connection.settimeout(min(3.0, max(.001, self.server.remaining())))
        super().end_headers()

    def do_GET(self):
        if not self._valid():
            return self.reply(404)
        if self._expired():
            return self.reply(408)
        self.reply(200,self.server.reader,"text/html")

    def _expired(self):
        return self.server.remaining() <= 0

    def do_POST(self):
        if (not self._valid() or self.headers.get_all("Origin")!=["http://"+self.server.host]
                or self.headers.get_content_type()!="application/json" or "Transfer-Encoding" in self.headers
                or len(self.headers.get_all("Content-length",[]))!=1):
            return self.reply(403)
        try:
            size=int(self.headers["Content-length"])
            require(0<size<=(262144 if self.server.check_session else 65536),"Bad length")
            if self._expired():
                raise TimeoutError
            raw=self.rfile.read(size)
            require(len(raw)==size,"Incomplete body")
            if self._expired():
                raise TimeoutError
            session=decode(raw)
            require(session["origin"]==self.server.origin,"Mixing browser rehearsals and reader observations")
            if self.server.check_session is None:
                seen,_=decode_session(self.server.plan,session)
                count=len(seen)
            else:
                count=self.server.check_session(self.server.plan,session)
            if self._expired():
                raise TimeoutError
        except TimeoutError:
            return self.reply(408)
        except (ValueError,TypeError,KeyError,AttributeError,RecursionError,OverflowError):
            return self.reply(422)

        def check_deadline():
            if self._expired():
                raise TimeoutError

        payload_bytes = json_bytes(session)
        payload_sha = digest(payload_bytes)
        try:
            publish_bytes(self.server.target, payload_bytes, before_publish=check_deadline)
        except TimeoutError:
            return self.reply(408)
        except FileExistsError:
            if getattr(self.server, "_pending_sync_sha", None) != payload_sha:
                return self.reply(409)
            try:
                if read_regular(self.server.target, len(payload_bytes))[0] != payload_bytes:
                    return self.reply(409)
                check_deadline()
                sync_directory(self.server.target.parent)
                check_deadline()
            except TimeoutError:
                return self.reply(408)
            except (OSError, ValueError):
                return self.reply(500)
            self.server._pending_sync_sha = None
        except PostPublishSyncError:
            self.server._pending_sync_sha = payload_sha
            return self.reply(500)
        except OSError:
            return self.reply(500)
        self.server.saved={"status":"saved","exposed":count,"id":digest(session)[:12]}
        self.reply(200,json_bytes(self.server.saved))


def collect(plan,reader,dest,seconds,rehearsal=False,iphone=False,*,check_session=None):
    require(1<=seconds<=3600,"Use a session length between 1 and 3600 seconds")
    dest.parent.mkdir(mode=0o700,parents=True,exist_ok=True)
    with Collector(plan,reader,dest,rehearsal,iphone,check_session=check_session) as server:
        suffix="#rehearsal" if rehearsal else ""
        print(("Open on iPhone " if iphone and not rehearsal else "Open locally ")+server.url+suffix,
              file=sys.stderr,flush=True)
        deadline=monotonic()+seconds
        server.deadline=deadline
        while server.saved is None:
            remaining=deadline-monotonic()
            require(remaining>0,"Session expired without a saved response")
            server.timeout=min(1.,remaining)
            server.handle_request()
        return {**server.saved,"origin":server.origin,"plan_sha256":plan["fingerprint"],
                "transport":"tailnet_iphone" if iphone else "loopback"}
