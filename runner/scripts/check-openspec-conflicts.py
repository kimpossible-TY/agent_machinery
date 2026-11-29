"""Check explicit replacement of active change requirements has a delta."""
from pathlib import Path
import re
import sys

root = Path('openspec/changes')
changes = {p.name: p for p in root.iterdir() if p.is_dir() and p.name != 'archive'} if root.is_dir() else {}

def deltas(change):
    result = {'ADDED': set(), 'MODIFIED': set(), 'REMOVED': set()}
    for spec in (change / 'specs').glob('*/spec.md'):
        section = None
        for line in spec.read_text().splitlines():
            heading = re.match(r'^##\s+(ADDED|MODIFIED|REMOVED)\s+Requirements\s*$', line, re.I)
            if heading:
                section = heading.group(1).upper()
            elif re.match(r'^##\s', line):
                section = None
            else:
                title = re.match(r'^###\s+Requirement:\s*(.+?)\s*$', line, re.I)
                if title and section:
                    result[section].add(title.group(1).strip())
    return result

errors = []
for name, change in changes.items():
    delta = deltas(change)
    for doc in (change / 'proposal.md', change / 'design.md'):
        if not doc.is_file():
            continue
        for line in (part for raw in doc.read_text().splitlines() if not raw.lstrip().startswith('#') for part in re.split(r'(?<=[.;])\s+', raw)):
            if line.lstrip().startswith('#'):
                continue
            if not re.search(r'\bsupersed\w*|\breplac\w*|대체', line, re.I):
                continue
            # Narrow scenario exceptions do not remove the referenced requirement.
            if re.search(r'\bonly\b|\bexceptions?\b|\bscenarios?\b|시나리오|측면', line, re.I):
                continue
            for other, target in changes.items():
                if other == name or not re.search(r'(?<![\w-])' + re.escape(other) + r'(?![\w-])', line):
                    continue
                titles = set().union(*deltas(target).values())
                mentioned = {t for t in titles if t.casefold() in line.casefold()}
                covered = delta['REMOVED'] | delta['MODIFIED']
                if (mentioned and not mentioned <= covered) or (not mentioned and not delta['REMOVED']):
                    errors.append(f'{doc}: replacement of {other} lacks corresponding REMOVED or MODIFIED requirement')
if errors:
    sys.exit('\n'.join(errors))
