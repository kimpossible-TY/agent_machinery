"""Preserve the issued reader protocol only while *all* its members match."""
from .. import __version__
from .._storage import require
from .files import digest

# The frozen protocol identifies the issuing study, independently of this CLI.
ISSUED = "9257669bf1b6299f71833f3c2f8f1593ba085fdc1b5a5a0225e5e94d38cbc757"
# Keep issued evidence fingerprints when storage, parser reuse, or transport
# changes preserve the underlying study inputs and scoring. Rebuilt historical
# pages are checked against their original bytes before serving updated transport.
CONSOLIDATED = "6a0b79627cd87fac27c45a83f31dc2eb56ef0f82d2791af1572d7152ec3182fa"
# Issued reader before conservative reload classification. The older 0.17
# study also had its own scoring rules. Both require an exact manifest.
PREVIOUS_ACTIVE = "c59fe3c9def4fcae556c58ed24d42f11d5476487b9fda19da494d6135869b60c"
_PREVIOUS_ACTIVE_FILES = {
    "paths/reader.html": "d332cf93da3b02527f3009374d92159f0d885bbd513faa8c166306a5adb254c8",
    "paths/__init__.py": "f6cdc281beb60ec107d0e05c606519bacebb94d3ec62f088975021ecae607c36",
    "active/plans.py": "b78ebe2d48ef8c398bcc7bc1153fa93bd253fce77827f1a0281b3b044c7e0265",
}
_LEGACY_ACTIVE_FILES = {
    **_PREVIOUS_ACTIVE_FILES,
    "active/plans.py": "fc637c232fad8e95fb04f248dbd6e2673b0a230cac1d7896746de6e330a7f265",
    "active/trials.py": "e395fd1757629fa73c0a886d652da4fbc8f876f5648eb7e3d9128d72fe43ad4f",
}
# Exact current active study manifest reviewed for this version boundary.
CURRENT_ACTIVE = "6e5ceeeea1bb14bbecf84a0792c0c70b85034d6e7b2a4dee49b0616f6f2bad10"
_PRESERVED_CODE: dict[str, str] = {
    "f9bcf401757085c5ef5ba72ade805b872f1f3f8dd8d8a044415296de89fe7c5f": "d6f1cc4f16b8f43a3ea2d09529e7f70bb4be3560ec45055640b5361f80f0228d",
    "664eb5d1c952d41745026c28b8c8d53b8e3211f93105c01565b6370168250f84": "d8b7bc7c7b7a3f16eabe4d76fe3e77fc45a19c259ace06fcce3f9b48556433f3",
    "6a2f381fc615f64ef24fca927091a5b046d6b743c06ed90cf0494dc34dbc8f64": "451a53c8b9e386f549af17538017b202c9d38a72b289305056c52ee9a3b94da4",
    "ad8f91b1523d5f37cbf9dbb2cc3361e8a58876dfd70d144aa1137a0479a8ae63": "2cf097e5cfef49c6807817cb124547b75bec9b5463155c2a782957af14ff3c0e",
    "bcbf6c33664447aba10072d54a3e6b39abffc5de2b3aa7f2b9d10ba78c76f0d1": "6f69cef929baa38e7e325df4f3e123dd3cc4132cd21b96e4111a642ea6b54a2a",
    "7718a84f0a6ae148b4b64c40b4317d18ca6422c475446cd7ec390014036811a3": "45f2a1b5c0ae2a8cc35aec9fb0b115fb82d2696ba93101b403535ea57d002f4c",
    "e28c5f03a17d0faf410e27f1405180be4657f6aabc52de9b733aa436d81318ad": "8cd2cc2d15ae610971b57c6224226dcff485e416e634a4d9ca77d07f5bbaadf9",
}


def preserved_code(code):
    return _PRESERVED_CODE.get(code, code)


def active_protocol(members, *, legacy=False, previous=False):
    fingerprint = digest(members)
    if legacy or previous:
        require(fingerprint == CURRENT_ACTIVE,
                "Unrecognized active study manifest for historical replay")
        if previous:
            historical = [(name, _PREVIOUS_ACTIVE_FILES.get(name, sha)) for name, sha in members]
            require(not legacy and digest(historical) == PREVIOUS_ACTIVE,
                    "Previous active study manifest changed")
            return {"runner": "1.0.0", "code": PREVIOUS_ACTIVE}
        historical = [(name, _LEGACY_ACTIVE_FILES.get(name, sha)) for name, sha in members]
        require(digest(historical) == CONSOLIDATED,
                "Historical active study manifest changed")
        return {"runner": "0.17.0", "code": ISSUED}
    if fingerprint == CONSOLIDATED:
        return {"runner": "0.17.0", "code": ISSUED}
    return {"runner": __version__, "code": fingerprint}
