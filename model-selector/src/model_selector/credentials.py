"""Read a key locally without putting its value in logs or CLI arguments."""
import os
from pathlib import Path
import stat


def read_api_key(key_file=None):
    key = os.environ.get("GEMINI_API_KEY")
    if key is None:
        path = Path(key_file) if key_file is not None else Path.home() / ".config/model-selector/gemini-api-key"
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except OSError:
            raise ValueError("gemini_key_file_unavailable") from None
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
                raise ValueError("gemini_key_file_permissions")
            raw = stream.read(8193)
        if len(raw) > 8192:
            raise ValueError("gemini_key_invalid")
        try:
            key = raw.decode("ascii").strip()
        except UnicodeDecodeError:
            raise ValueError("gemini_key_invalid") from None
    if not key or len(key) > 8192 or any(not 33 <= ord(c) <= 126 for c in key):
        raise ValueError("gemini_key_invalid")
    return key
