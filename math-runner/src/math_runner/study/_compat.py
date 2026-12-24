"""Preserve the issued reader protocol only while *all* its members match."""
from .. import __version__
from .files import digest

# The adapter call in active/plans.py replaces its direct CLI version lookup.
# The frozen protocol identifies the issuing study, independently of this CLI.
ADAPTED = "4718750f66202e9f27e1c31d5350bc83e3418576ec26907f21bd836fdffdc9ea"
DEADLINE_ADAPTED = "b0437c81fdac11bb0e82a250332794add1eb59bb1c7517ddc9531f55189092fb"
PUBLICATION_ADAPTED = "47f94f408510f84685c72c011a72b38ac09a32587d349fe6c2654a050ce71c50"
ISSUED = "9257669bf1b6299f71833f3c2f8f1593ba085fdc1b5a5a0225e5e94d38cbc757"
# Publication now uses an exclusive rename. Keep issued protocol fingerprints
# stable while every input affecting the study output stays unchanged.
_PRESERVED_CODE: dict[str, str] = {
    "34b41be21820781b3d508d5d101f2e31d59aaae40dac5a5d32be30d5d4abd0d3": "d6f1cc4f16b8f43a3ea2d09529e7f70bb4be3560ec45055640b5361f80f0228d",
    "61882238be8c27f6c5242e255e9bb2a197bc167b60e845d3c04f3f0d49270472": "d8b7bc7c7b7a3f16eabe4d76fe3e77fc45a19c259ace06fcce3f9b48556433f3",
    "098ff2ed760841d487677ffb5e2703fb4fe791638f2b848c302304714a4f7646": "451a53c8b9e386f549af17538017b202c9d38a72b289305056c52ee9a3b94da4",
    "39f2a89ab8cf0ec52dc052a0c5730f49ee42b6539f334c1b8bdbb48499ed3eca": "2cf097e5cfef49c6807817cb124547b75bec9b5463155c2a782957af14ff3c0e",
}


def preserved_code(code):
    return _PRESERVED_CODE.get(code, code)


def active_protocol(members):
    fingerprint = digest(members)
    if fingerprint in (ADAPTED, DEADLINE_ADAPTED, PUBLICATION_ADAPTED):
        return {"runner": "0.17.0", "code": ISSUED}
    return {"runner": __version__, "code": fingerprint}
