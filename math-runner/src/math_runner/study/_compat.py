"""Preserve the issued reader protocol only while *all* its members match."""
from .. import __version__
from .files import digest

# The adapter call in active/plans.py replaces its direct CLI version lookup.
# The frozen protocol identifies the issuing study, independently of this CLI.
ADAPTED = "4718750f66202e9f27e1c31d5350bc83e3418576ec26907f21bd836fdffdc9ea"
DEADLINE_ADAPTED = "b0437c81fdac11bb0e82a250332794add1eb59bb1c7517ddc9531f55189092fb"
ISSUED = "9257669bf1b6299f71833f3c2f8f1593ba085fdc1b5a5a0225e5e94d38cbc757"


def active_protocol(members):
    fingerprint = digest(members)
    if fingerprint in (ADAPTED, DEADLINE_ADAPTED):
        return {"runner": "0.17.0", "code": ISSUED}
    return {"runner": __version__, "code": fingerprint}
