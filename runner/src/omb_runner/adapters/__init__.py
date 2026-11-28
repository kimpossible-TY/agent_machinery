"""CLI adapter registry."""
from .agy import AgyAdapter
from .base import AdapterCommand, BaseAdapter, CliRequest, CliResult
from .codex import CodexAdapter
from .cursor import CursorAdapter
from .opencode import OpencodeAdapter

ADAPTERS: dict[str, BaseAdapter] = {
    "codex": CodexAdapter(),
    "agy": AgyAdapter(),
    "opencode": OpencodeAdapter(),
    "cursor": CursorAdapter(),
}


def get_adapter(executor: str) -> BaseAdapter:
    if executor not in ADAPTERS:
        raise ValueError(f"unsupported executor: {executor}")
    return ADAPTERS[executor]


__all__ = ["ADAPTERS", "AdapterCommand", "BaseAdapter", "CliRequest", "CliResult", "get_adapter"]
