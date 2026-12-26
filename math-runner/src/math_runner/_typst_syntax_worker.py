"""Isolate the existing syntax-only adapter. This process never evaluates a Typst document."""
import hashlib
import json
import re
from pathlib import Path
import sys

if __name__=="__main__":
    sys.path.insert(0,sys.argv[1])
    from syntax_client import adapter_identity, parse
    nodes=parse(sys.stdin.buffer.read()).nodes
    # The client validates its adapter response. Record its pinned package versions
    # and actual executable hash without including the installation path or timestamps.
    package=Path(sys.argv[1],"syntax-adapter","Cargo.toml")
    pins=package.read_text() if package.is_file() else ""
    def version(key):
        m=re.search(r'(?m)^'+key+r'\s*=\s*"=?([0-9.]+)"',pins)
        return m[1] if m else None
    stamp={"schema":2,"adapter_version":version("version"),"syntax_version":version("typst-syntax")}
    stamp["adapter_sha256"]=adapter_identity()[2]
    stamp["client_sha256"]=hashlib.sha256(Path(sys.argv[1],"syntax_client.py").read_bytes()).hexdigest()
    print(json.dumps([stamp,[[n.kind,n.start,n.end,n.children,n.display,n.errors] for n in nodes]],
                     separators=(",",":")))
