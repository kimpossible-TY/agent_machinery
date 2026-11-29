"""Detect workstation-only tooling presented as a universal contributor requirement."""
from pathlib import Path
import re
import sys

path = Path('AGENTS.md')
if path.is_file():
    text = path.read_text()
    # Markdown bullets are independent instructions; continuation lines belong to the bullet.
    items = re.split(r'(?m)^(?=\s*(?:[-*]|\d+\.)\s)', text)
    for item in items:
        if not re.search(r'~/.local/bin|lagrangian-builder|omb-runner', item, re.I):
            continue
        scoped = (re.search(r'workstation|local machine|local mac|워크스테이션', item, re.I)
                  and re.search(r'optional|only|선택|전용', item, re.I)
                  and re.search(r'cloud', item, re.I))
        mandatory = re.search(r'\b(?:must|required|requirement|enforced|mandatory|default|automatically|use|follow)\b|필수|강제|기본', item, re.I)
        if mandatory and not scoped:
            sys.exit('AGENTS.md: workstation tooling must be scoped as optional with a Cloud default')
