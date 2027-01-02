"""Exercise one signed delivery to the in-memory fixture peer. No HTTP client or worker."""

from dots_webhook import signed_request
from experiment_events import HOST, timestamp


def replay_once(app, *, jitter=0):
    with app.lock:
        if not app.permitted() or not app.subscription:
            return "inactive"
        generation = app.generation
        packet = app.queue.claim(generation, timestamp(app.clock()))
        if packet is None:
            return "idle"
        body, _ = packet
        sub = app.subscription
        raw, headers = signed_request(sub, body, body["eventId"], app.clock())
        if (
            not app.permitted()
            or app.generation != generation
            or not app.queue.current(generation, timestamp(app.clock()), packet)
        ):
            return "suppressed"
        retry_after = 0
        try:
            status, reply = app.peer(HOST, sub["url"], raw, headers)
            if isinstance(reply, dict):
                delay = reply.get("retry_after_seconds")
                if type(delay) is int and delay >= 0:
                    retry_after = delay
        except OSError:
            status = 0  # A response can be lost after receipt.
        finished = app.queue.finish(
            generation, timestamp(app.clock()), packet, status, retry_after=retry_after, jitter=jitter
        )
        # A 410 concerns the subscription even if its last incident just closed.
        # A replacement paired while the peer was responding has its own lifetime.
        if status == 410 and app.generation == generation:
            app.close()
        if not finished:
            return "superseded"
        return "accepted" if 200 <= status < 300 else "not_accepted"
