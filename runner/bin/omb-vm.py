"""Python entrypoint for omb-vm, exec'd by the POSIX sh wrapper in bin/omb-vm.

The wrapper validates the interpreter and execs this file with -I -B, so
CWD/PYTHONPATH can never hijack stdlib or omb_runner imports here. This
module only scrubs a CWD-poisoned PYTHONPATH for child processes before
importing omb_runner.
"""
import os
from pathlib import Path
import sys

sys.dont_write_bytecode = True

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

_cwd = Path.cwd().resolve()


def _is_cwd_entry(entry: str) -> bool:
    if not entry:
        return True
    try:
        candidate = Path(entry)
        if not candidate.is_absolute():
            candidate = _cwd / candidate
        return candidate.resolve() == _cwd
    except (OSError, RuntimeError):
        return entry in (".", str(_cwd))


_parts = [p for p in os.environ.get("PYTHONPATH", "").split(os.pathsep)
          if not _is_cwd_entry(p)]
if _parts:
    os.environ["PYTHONPATH"] = os.pathsep.join(_parts)
else:
    os.environ.pop("PYTHONPATH", None)

from omb_runner.remote_vm import main

if __name__ == "__main__":
    sys.exit(main())
