"""Loopback-only Dots service behind Tailscale Serve. No proxy header middleware."""
import asyncio
from contextlib import suppress
import hmac
import io
import logging
import os
from pathlib import Path

from dots_gateway import create_app
from server import MAX_REQUEST_BYTES


def authorized(scope, hostname, sources, key):
    if not scope.get("client") or scope["client"][0] != "127.0.0.1":
        return False
    if scope["path"] not in ("/", "/runner-mcp", "/runner-mcp/") or scope.get("query_string"):
        return False
    headers = {}
    for name, value in scope["headers"]:
        if name in headers:
            return False
        headers[name] = value
    return (headers.get(b"host") == hostname.encode()
            and headers.get(b"x-forwarded-proto") == b"https"
            and headers.get(b"x-forwarded-for") in sources
            and headers.get(b"origin") in (None, ("https://" + hostname).encode())
            and len(key) >= 43
            and hmac.compare_digest(headers.get(b"authorization", b""), b"Bearer " + key))


class Local:
    def __init__(self):
        self.host = os.environ["OMB_DOTS_HOST"]
        self.sources = {ip.encode() for ip in os.environ["OMB_DOTS_SOURCES"].split()}
        self.key_path = Path(os.environ["OMB_DOTS_KEY"])
        self.endpoint = create_app()
        self.worker = create_app()
        self.serial = asyncio.Lock()

    async def run_worker(self):
        while True:
            try:
                await asyncio.to_thread(self.worker.tick)
            except Exception as exc:
                logging.error("Dots scan unavailable (%s)", type(exc).__name__)
            await asyncio.sleep(15)

    async def lifespan(self, receive, send):
        await receive()
        task = asyncio.create_task(self.run_worker())
        await send({"type": "lifespan.startup.complete"})
        await receive()
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task
        await send({"type": "lifespan.shutdown.complete"})

    async def __call__(self, scope, receive, send):
        if scope["type"] == "lifespan":
            return await self.lifespan(receive, send)

        async def respond(status, body=b"", headers=()):
            await send({"type": "http.response.start", "status": status, "headers": list(headers)})
            await send({"type": "http.response.body", "body": body})

        try:
            key = self.key_path.read_bytes().strip()
        except OSError:
            return await respond(503)
        if not authorized(scope, self.host, self.sources, key):
            return await respond(401, headers=[(b"www-authenticate", b"Bearer")])
        if scope["method"] != "POST":
            return await respond(405, headers=[(b"allow", b"POST")])
        if not self.endpoint.active():
            return await respond(403)
        headers = dict(scope["headers"])
        content_type = headers.get(b"content-type", b"").decode("latin1")
        if content_type.split(";")[0] != "application/json":
            return await respond(400)
        length = headers.get(b"content-length")
        if length is not None:
            if not length.isdigit() or b"transfer-encoding" in headers:
                return await respond(400)
            if len(length) > 20 or int(length) > MAX_REQUEST_BYTES:
                return await respond(413)
            if not int(length):
                return await respond(400)
        deadline = asyncio.get_running_loop().time() + 8
        body = bytearray()
        while True:
            try:
                remaining = deadline - asyncio.get_running_loop().time()
                event = await asyncio.wait_for(receive(), timeout=remaining)
            except asyncio.TimeoutError:
                return await respond(408)
            if event["type"] == "http.disconnect":
                return
            if len(body) + len(event["body"]) > MAX_REQUEST_BYTES:
                return await respond(413)
            body.extend(event["body"])
            if not event.get("more_body"):
                break
        if length is not None and len(body) != int(length):
            return await respond(400)
        env = {"REMOTE_USER": self.endpoint.owner, "wsgi.url_scheme": "https",
               "REQUEST_METHOD": "POST", "CONTENT_LENGTH": str(len(body)),
               "CONTENT_TYPE": content_type,
               "wsgi.input": io.BytesIO(body)}
        response = {}

        def start(status, headers):
            response["status"] = int(status.split()[0])
            response["headers"] = [(name.lower().encode(), value.encode()) for name, value in headers]

        async with self.serial:
            try:
                current_key = self.key_path.read_bytes().strip()
            except OSError:
                return await respond(503)
            if not authorized(scope, self.host, self.sources, current_key):
                return await respond(401)
            # Dots checks the subject again under the serial lock.
            parts = await asyncio.to_thread(self.endpoint, env, start)
        await respond(response["status"], b"".join(parts), response["headers"])


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(Local(), host="127.0.0.1", port=18791, proxy_headers=False, ws="none",
                access_log=False, lifespan="on", interface="asgi3")
