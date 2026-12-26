"""Preserve the issued reader protocol only while *all* its members match."""
from .. import __version__
from .files import digest

# The frozen protocol identifies the issuing study, independently of this CLI.
ISSUED = "9257669bf1b6299f71833f3c2f8f1593ba085fdc1b5a5a0225e5e94d38cbc757"
# Keep issued evidence fingerprints when storage, parser reuse, or transport
# changes preserve the underlying study inputs and scoring. Rebuilt historical
# pages are checked against their original bytes before serving updated transport.
CONSOLIDATED = "100f5d2e992c2a1d1c8884e9af5b1b31158d14f890a9fd47d2e349139b5867ba"
_PRESERVED_CODE: dict[str, str] = {
    "4f7bad78e8bfd57ed98c86890a5318fe9b8c66df625e1639478d2e557242a86b": "d6f1cc4f16b8f43a3ea2d09529e7f70bb4be3560ec45055640b5361f80f0228d",
    "664eb5d1c952d41745026c28b8c8d53b8e3211f93105c01565b6370168250f84": "d8b7bc7c7b7a3f16eabe4d76fe3e77fc45a19c259ace06fcce3f9b48556433f3",
    "263d8270d000cdbe138b7d4e2181a8c51b8f3ca451a843190d714ca44e9249df": "451a53c8b9e386f549af17538017b202c9d38a72b289305056c52ee9a3b94da4",
    "17f175cfbd1f3429c5d3a14397a6b4a67124deb96006c6bb0c21142bea9e08eb": "2cf097e5cfef49c6807817cb124547b75bec9b5463155c2a782957af14ff3c0e",
    "bcbf6c33664447aba10072d54a3e6b39abffc5de2b3aa7f2b9d10ba78c76f0d1": "6f69cef929baa38e7e325df4f3e123dd3cc4132cd21b96e4111a642ea6b54a2a",
    "9661f23a554f9036cd32f07fdb1bc4b00b7684a806d8258cddb21f7da250b26a": "45f2a1b5c0ae2a8cc35aec9fb0b115fb82d2696ba93101b403535ea57d002f4c",
    "8a0bad07028e755f1ea9205efc71e6c67ef74e2147cadbad40f0e2e106dc5076": "8cd2cc2d15ae610971b57c6224226dcff485e416e634a4d9ca77d07f5bbaadf9",
}


def preserved_code(code):
    return _PRESERVED_CODE.get(code, code)


def active_protocol(members):
    fingerprint = digest(members)
    if fingerprint == CONSOLIDATED:
        return {"runner": "0.17.0", "code": ISSUED}
    return {"runner": __version__, "code": fingerprint}
