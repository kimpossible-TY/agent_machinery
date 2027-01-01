"""Signed MCP Events delivery to one operator-allowlisted HTTPS hostname."""
import base64
import hashlib
import hmac
import http.client
import ipaddress
import json
import re
import socket
import time
import ssl
from urllib.parse import urlsplit


def signing_key(secret):
    if not isinstance(secret, str) or not secret.startswith("whsec_"):
        raise ValueError
    key = base64.b64decode(secret[6:], validate=True)
    if not 24 <= len(key) <= 64:
        raise ValueError
    return key


def target(url, host):
    if not isinstance(url, str) or not url.isascii() or len(url) > 4096:
        raise ValueError
    if not re.fullmatch(r"[a-z0-9.-]+", host) or not url.startswith(f"https://{host}/"):
        raise ValueError
    if any(ord(c) <= 32 or ord(c) == 127 or c in "#\\" for c in url):
        raise ValueError
    parsed = urlsplit(url)
    if parsed.netloc != host:
        raise ValueError
    return url[len("https://") + len(host):]


def signed_request(subscription, body, message_id, now):
    raw = json.dumps(body, separators=(",", ":"), sort_keys=True).encode()
    stamp = str(int(now))
    signed = f"{message_id}.{stamp}.".encode() + raw
    keys = [subscription["secret"]]
    if subscription.get("previous") and subscription["rotate_until"] > now:
        keys.append(subscription["previous"])
    signatures = [base64.b64encode(hmac.digest(signing_key(k), signed, hashlib.sha256)).decode()
                  for k in keys]
    return raw, {"Content-Type": "application/json", "webhook-id": message_id,
                 "webhook-timestamp": stamp, "X-MCP-Subscription-Id": subscription["id"],
                 "webhook-signature": " ".join("v1," + sig for sig in signatures)}


class PublicHTTPS(http.client.HTTPSConnection):
    def connect(self):
        answers = socket.getaddrinfo(self.host, 443, type=socket.SOCK_STREAM)
        if not answers:
            raise OSError
        for _, _, _, _, address in answers:
            ip = ipaddress.ip_address(address[0])
            if not ip.is_global or ip.is_multicast or ip.is_reserved:
                raise OSError
            if ip.version == 6 and (ip.ipv4_mapped or ip.sixtofour or ip.teredo):
                raise OSError
        # Fail over only before TLS, within the original connection budget.
        deadline = time.monotonic() + self.timeout if isinstance(self.timeout, (float, int)) else None
        for index, (family, kind, proto, _, address) in enumerate(answers):
            if deadline is not None and time.monotonic() >= deadline:
                raise TimeoutError
            sock = None
            try:
                sock = socket.socket(family, kind, proto)
                if deadline is not None:
                    sock.settimeout(max(0, deadline - time.monotonic()))
                elif self.timeout is None:
                    sock.settimeout(None)
                sock.connect(address)
                break
            except BaseException as exc:
                if sock is not None:
                    sock.close()
                if not isinstance(exc, OSError) or index == len(answers) - 1:
                    raise
        try:
            self.sock = self._context.wrap_socket(sock, server_hostname=self.host)
        except BaseException:
            sock.close()
            raise


def post(host, url, raw, headers):
    path = target(url, host)
    conn = PublicHTTPS(host, timeout=4, context=ssl.create_default_context())
    try:
        conn.request("POST", path, raw, headers)
        response = conn.getresponse()
        return response.status, response.read(4097) if headers["webhook-id"].startswith("verify_") else b""
    except (OSError, http.client.HTTPException) as exc:
        raise OSError("callback unavailable") from exc
    finally:
        conn.close()
