"""Local-only o200k_base measurement. No registry, downloads, or cache writes."""
import base64
import os
import stat
import tempfile
from hashlib import sha256
from pathlib import Path

VERSION = "0.14.0"
CACHE_KEY = "fb374d419588a4632f3f557e76b4b70aebbca790"
RANKS_SHA256 = "446a9538cb6c348e3516120d7c08b09f57c36495e2acfffe59a5bf8b0cfb1a2d"


def cache_path():
    directory = os.getenv("TIKTOKEN_CACHE_DIR", os.getenv("DATA_GYM_CACHE_DIR"))
    if directory is None:
        return Path(tempfile.gettempdir()) / "data-gym-cache" / CACHE_KEY
    return Path(directory) / CACHE_KEY if directory else None


def encoding(path):
    import tiktoken

    if tiktoken.__version__ != VERSION:
        raise ValueError("unsupported_tiktoken")
    if not path or not Path(path).is_absolute():
        raise ValueError("missing_tokenizer_cache")
    # Read once, even if a concurrent process swaps or removes the cache.
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    with os.fdopen(fd, "rb") as f:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError("invalid_tokenizer_cache")
        data = f.read(5_000_000)
    if sha256(data).hexdigest() != RANKS_SHA256:
        raise ValueError("invalid_tokenizer_hash")
    ranks = {base64.b64decode(token): int(rank) for token, rank in
             (row.split() for row in data.splitlines() if row)}
    # o200k_base word boundaries from tiktoken 0.14.0, used only for
    # encode_ordinary. Special strings in Git patches are ordinary text.
    prefix = r"[^\r\n\p{L}\p{N}]?"
    upper = r"[\p{Lu}\p{Lt}\p{Lm}\p{Lo}\p{M}]"
    lower = r"[\p{Ll}\p{Lm}\p{Lo}\p{M}]"
    suffix = r"(?i:'s|'t|'re|'ve|'m|'ll|'d)?"
    pattern = "|".join((
        f"{prefix}{upper}*{lower}+{suffix}", f"{prefix}{upper}+{lower}*{suffix}",
        r"\p{N}{1,3}", r" ?[^\s\p{L}\p{N}]+[\r\n/]*", r"\s*[\r\n]+", r"\s+(?!\S)", r"\s+",
    ))
    return tiktoken.Encoding("o200k_base", pat_str=pattern, mergeable_ranks=ranks,
                             special_tokens={"<|endoftext|>": 199999, "<|endofprompt|>": 200018})
