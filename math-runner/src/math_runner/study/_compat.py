"""Preserve the issued reader protocol only while *all* its members match."""
from .. import __version__
from .files import digest

# The adapter call in active/plans.py replaces its direct CLI version lookup.
# The frozen protocol identifies the issuing study, independently of this CLI.
ADAPTED = "4718750f66202e9f27e1c31d5350bc83e3418576ec26907f21bd836fdffdc9ea"
DEADLINE_ADAPTED = "b0437c81fdac11bb0e82a250332794add1eb59bb1c7517ddc9531f55189092fb"
PUBLICATION_ADAPTED = "47f94f408510f84685c72c011a72b38ac09a32587d349fe6c2654a050ce71c50"
ISSUED = "9257669bf1b6299f71833f3c2f8f1593ba085fdc1b5a5a0225e5e94d38cbc757"
# Keep issued evidence fingerprints when storage, parser reuse, or transport
# changes preserve the underlying study inputs and scoring. Rebuilt historical
# pages are checked against their original bytes before serving updated transport.
CONSOLIDATED = "ede2a3b25d940117a94e96faeaf7c471dd33a9e5b34795cac842a0732acd7bc9"
_PRESERVED_CODE: dict[str, str] = {
    "34b41be21820781b3d508d5d101f2e31d59aaae40dac5a5d32be30d5d4abd0d3": "d6f1cc4f16b8f43a3ea2d09529e7f70bb4be3560ec45055640b5361f80f0228d",
    "61882238be8c27f6c5242e255e9bb2a197bc167b60e845d3c04f3f0d49270472": "d8b7bc7c7b7a3f16eabe4d76fe3e77fc45a19c259ace06fcce3f9b48556433f3",
    "098ff2ed760841d487677ffb5e2703fb4fe791638f2b848c302304714a4f7646": "451a53c8b9e386f549af17538017b202c9d38a72b289305056c52ee9a3b94da4",
    "39f2a89ab8cf0ec52dc052a0c5730f49ee42b6539f334c1b8bdbb48499ed3eca": "2cf097e5cfef49c6807817cb124547b75bec9b5463155c2a782957af14ff3c0e",
    "94fa264ce9e7109fd7cee06d7f56c03149c8b7a2745f9c6d7805fcc16766d14f": "d6f1cc4f16b8f43a3ea2d09529e7f70bb4be3560ec45055640b5361f80f0228d",
    "593f3dade0fbba04f63cf5ed5ae875abff30b1f9f38cee61a96c1856031ce984": "d8b7bc7c7b7a3f16eabe4d76fe3e77fc45a19c259ace06fcce3f9b48556433f3",
    "0df5751302f4682895d3f91823905fa20b1ac553eb6b09dc0a299e72561671cc": "451a53c8b9e386f549af17538017b202c9d38a72b289305056c52ee9a3b94da4",
    "9fbf9bb0de0bc512afce1b2d518adbb2031e82ff103a23c6aa43a49124670246": "2cf097e5cfef49c6807817cb124547b75bec9b5463155c2a782957af14ff3c0e",
    "bcbf6c33664447aba10072d54a3e6b39abffc5de2b3aa7f2b9d10ba78c76f0d1": "6f69cef929baa38e7e325df4f3e123dd3cc4132cd21b96e4111a642ea6b54a2a",
    "fb5fc397efcee005857d6282f02153ce6c1ff9232dd25806a0567a9306018035": "45f2a1b5c0ae2a8cc35aec9fb0b115fb82d2696ba93101b403535ea57d002f4c",
    "7af1dc7c88d8c3282fb89d4f1f59c343016acaeda32aeb80ba892f38b0904dc6": "8cd2cc2d15ae610971b57c6224226dcff485e416e634a4d9ca77d07f5bbaadf9",
}


def preserved_code(code):
    return _PRESERVED_CODE.get(code, code)


def active_protocol(members):
    fingerprint = digest(members)
    if fingerprint in (ADAPTED, DEADLINE_ADAPTED, PUBLICATION_ADAPTED, CONSOLIDATED):
        return {"runner": "0.17.0", "code": ISSUED}
    return {"runner": __version__, "code": fingerprint}
