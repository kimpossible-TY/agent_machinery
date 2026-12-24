"""Run the existing bounded Typst syntax client outside the runner import path."""
import json
import sys


def main():
    sys.path.insert(0, sys.argv[1])
    from syntax_client import parse

    source = sys.stdin.buffer.read()
    nodes = parse(source).nodes
    if nodes[0].errors:
        raise ValueError("Invalid Typst")
    events = []

    def walk(i):
        node = nodes[i]
        kind = node.kind
        if kind in ("Equation", "Text", "Heading", "Parbreak", "Ref", "Label"):
            events.append([kind, node.start, node.end, node.display])
        elif kind == "Ident" and source[node.start:node.end] == b"paragraph_tab" and (
                node.start and source[node.start-1:node.start] == b"#"):
            events.append(["Marker", node.start-1, node.end, None])
        elif kind not in ("LineComment", "BlockComment", "Raw", "Str"):
            for child in node.children:
                walk(child)
    walk(0)
    print(json.dumps(events))


if __name__ == "__main__":
    main()
