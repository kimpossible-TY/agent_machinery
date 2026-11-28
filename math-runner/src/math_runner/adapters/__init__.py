"""CLI adapters package (`codex`, `agy`, `opencode`)."""
from .agy import AgyAdapter
from .base import AdapterCommand, BaseAdapter, CliRequest, CliResult
from .codex import CodexAdapter
from .opencode import OpencodeAdapter

_ADAPTERS: dict[str, BaseAdapter] = {
    "codex": CodexAdapter(),
    "agy": AgyAdapter(),
    "opencode": OpencodeAdapter(),
}


def get_adapter(executor: str) -> BaseAdapter:
    if executor not in _ADAPTERS:
        raise ValueError(f"unsupported_cli_executor:{executor}")
    return _ADAPTERS[executor]


__all__ = [
    "AdapterCommand",
    "AgyAdapter",
    "BaseAdapter",
    "CliRequest",
    "CliResult",
    "CodexAdapter",
    "OpencodeAdapter",
    "get_adapter",
]
