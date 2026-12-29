"""One-shot guest program. Shipped over SSH with process_groups.py, no Runner DB."""
import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import zipfile


def execute(wait_group, terminate_group):
    header = json.loads(sys.stdin.buffer.readline(65536))
    data = sys.stdin.buffer.read()
    if hashlib.sha256(data).hexdigest() != header["snapshot"]:
        raise ValueError("incomplete checkout")
    with tempfile.TemporaryDirectory(prefix="omb-check-") as scratch, tempfile.TemporaryFile() as log:
        root = Path(scratch).resolve()
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            for entry in archive.infolist():
                path = root / entry.filename
                if not path.resolve().is_relative_to(root):
                    raise ValueError("invalid path")
                path.parent.mkdir(parents=True, exist_ok=True)
                with path.open("xb") as dst:
                    dst.write(archive.read(entry))
                path.chmod((entry.external_attr >> 16) & 0o755)

        proc = subprocess.Popen(
            ["/bin/bash", "--noprofile", "--norc", "-c", header["command"]],
            cwd=root, start_new_session=True, stdin=subprocess.DEVNULL,
            stdout=log, stderr=subprocess.STDOUT,
            env={"PATH": "/usr/local/bin:/usr/bin:/bin", "LANG": "C.UTF-8",
                 "HOME": str(Path.home()), "PYTHONDONTWRITEBYTECODE": "1",
                 "NO_COLOR": "1", **header["env"]},
        )
        timed_out = False
        try:
            code = wait_group(proc, header["timeout"])
        except subprocess.TimeoutExpired:
            terminate_group(proc)
            code, timed_out = -1, True
        except BaseException:
            terminate_group(proc)
            raise
        log.seek(0)
        output = log.read(16 * 1024 * 1024 + 1)
        if len(output) > 16 * 1024 * 1024:
            raise ValueError("oversized check log")
    result = {"id": header["id"], "snapshot": header["snapshot"], "code": code,
              "timeout": timed_out, "log_sha256": hashlib.sha256(output).hexdigest()}
    sys.stdout.buffer.write(json.dumps(result).encode() + b"\n" + output)
