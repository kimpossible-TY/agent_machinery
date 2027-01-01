"""Shared path/command remapping between the host worktree and an isolated VM checkout."""
from __future__ import annotations

import copy
import os
from pathlib import Path
import re
import shlex

_SHELL_DELIMITERS = frozenset(" \t\r\n;|&()<>")


def expand_local_path(value: str) -> Path:
    return Path(os.path.expandvars(str(value).strip())).expanduser()


def repo_path_aliases(repo_path: Path | str) -> list[str]:
    """Return canonical and common symlink-alias spellings of a repo root."""
    raw = expand_local_path(str(repo_path))
    resolved = raw.resolve()
    aliases: list[str] = []

    def add(p: str) -> None:
        if p and p not in aliases:
            aliases.append(p)

    add(str(resolved))
    if raw.is_absolute() and ".." not in raw.parts:
        add(str(raw))
    resolved_str = str(resolved)
    for real_prefix, alias_prefix in (("/private/tmp", "/tmp"), ("/private/var", "/var")):
        if resolved_str.startswith(real_prefix + "/"):
            try:
                if Path(alias_prefix).resolve() == Path(real_prefix):
                    add(alias_prefix + resolved_str[len(real_prefix):])
            except OSError:
                pass
    return aliases


def _map_literal_prefix(value: str, path_map: dict[str, str]) -> str | None:
    for prefix in sorted(path_map, key=len, reverse=True):
        if not prefix:
            continue
        mapped = path_map[prefix]
        if value == prefix:
            return mapped
        if value.startswith(prefix + "/"):
            return mapped + value[len(prefix):]
    return None


_MAC_PATH_ALIASES = (("/private/tmp", "/tmp"), ("/private/var", "/var"))


def _path_components(value: str) -> tuple[str, ...] | None:
    if not isinstance(value, str) or not value.startswith("/"):
        return None
    parts: list[str] = []
    for part in value.split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            return None
        parts.append(part)
    return tuple(parts)


def _absolute_path(components: tuple[str, ...]) -> str:
    return "/" + "/".join(components)


def _home_relative_tail(value: str) -> str | None:
    text = str(value).strip()
    for prefix in ("${HOME}", "$HOME", "~"):
        if text == prefix:
            return ""
        if text.startswith(prefix + "/"):
            return text[len(prefix):]
    return None


def _normalized_tail(tail: str) -> str | None:
    parts: list[str] = []
    for part in tail.split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            return None
        parts.append(part)
    return "" if not parts else "/" + "/".join(parts)


def _map_home_path(value: str, path_map: dict[str, str]) -> str | None:
    """Resolve ~/$HOME against the fixed path_map authority, not the process HOME."""
    tail = _home_relative_tail(value)
    if tail is None:
        return None
    normalized_tail = _normalized_tail(tail)
    if normalized_tail is None:
        return None
    tail_parts = tuple(normalized_tail.strip("/").split("/")) if normalized_tail else ()

    # The workspace handoff always includes the host home's Developer root;
    # recover that fixed home from path_map itself so host and VM agree.
    home_roots: dict[tuple[str, ...], int] = {}
    for key in path_map:
        parts = _path_components(key)
        if parts and len(parts) >= 2 and parts[-1] == "Developer":
            home = parts[:-1]
            prefix = home
            count = sum(
                1 for other in path_map
                if (other_parts := _path_components(other)) is not None
                and len(other_parts) >= len(prefix)
                and other_parts[:len(prefix)] == prefix
            )
            home_roots[home] = max(home_roots.get(home, 0), count)

    candidates: list[tuple[int, str]] = []
    if home_roots:
        best_count = max(home_roots.values())
        selected = [home for home, count in home_roots.items() if count == best_count]
        for home in selected:
            expanded = _absolute_path(home + tail_parts)
            mapped = _map_literal_prefix(expanded, path_map)
            if mapped is not None:
                candidates.append((len(tail_parts), mapped))

    if not home_roots and not candidates and tail_parts:
        for key in path_map:
            key_parts = _path_components(key)
            if not key_parts or len(key_parts) <= 1:
                continue
            max_len = min(len(key_parts) - 1, len(tail_parts))
            for matched in range(max_len, 0, -1):
                if key_parts[-matched:] != tail_parts[:matched]:
                    continue
                home = key_parts[:-matched]
                expanded = _absolute_path(home + tail_parts)
                mapped = _map_literal_prefix(expanded, path_map)
                if mapped is not None:
                    candidates.append((matched, mapped))
                break

    if not candidates:
        return None
    best_score = max(score for score, _mapped in candidates)
    mapped_values = {
        mapped for score, mapped in candidates if score == best_score
    }
    if len(mapped_values) == 1:
        return mapped_values.pop()
    return None


def _mac_alias_variants(value: str) -> tuple[str, ...]:
    variants = []
    for real_prefix, alias_prefix in _MAC_PATH_ALIASES:
        try:
            aliased = Path(alias_prefix).resolve() == Path(real_prefix)
        except OSError:
            aliased = False
        if not aliased:
            continue
        for source, target in ((real_prefix, alias_prefix), (alias_prefix, real_prefix)):
            if value == source or value.startswith(source + "/"):
                variants.append(target + value[len(source):])
    return tuple(variants)


def remap_path(value: str, path_map: dict[str, str]) -> str:
    if not path_map or not isinstance(value, str):
        return value
    mapped = _map_literal_prefix(value, path_map)
    if mapped is not None:
        return mapped
    home_mapped = _map_home_path(value, path_map)
    if home_mapped is not None:
        return home_mapped
    if value.startswith("/"):
        components = _path_components(value)
        if components is not None:
            normalized = _absolute_path(components)
            if normalized != value:
                mapped = _map_literal_prefix(normalized, path_map)
                if mapped is not None:
                    return mapped
            for variant in _mac_alias_variants(normalized):
                mapped = _map_literal_prefix(variant, path_map)
                if mapped is not None:
                    return mapped
    return value


def _shell_word_literal(raw: str) -> tuple[str, list[tuple[int, int, str]], int] | None:
    """Decode a word and record source start/end offsets and quote context per char."""
    out: list[str] = []
    spans: list[tuple[int, int, str]] = []
    i = 0
    quote = ""
    literal_prefix = len(raw)
    while i < len(raw):
        ch = raw[i]
        if ch == quote:
            quote = ""
            i += 1
            continue
        if not quote and ch in "'\"":
            quote = ch
            i += 1
            continue
        if not quote and ch in "*?[":
            literal_prefix = min(literal_prefix, len(out))
        char_start = i
        if ch == "\\" and quote != "'":
            if i + 1 >= len(raw):
                return None
            if not quote or raw[i + 1] in '"\\$`\n':
                i += 1
                ch = raw[i]
                if ch == "\n":
                    i += 1
                    continue
        elif ch in "$`" and quote != "'":
            return None
        i += 1
        out.append(ch)
        spans.append((char_start, i, quote))
    if quote:
        return None
    return "".join(out), spans, literal_prefix


def _escape_double_quoted(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"').replace("$", "\\$").replace("`", "\\`")


def _split_equals_prefix(raw: str) -> tuple[str, str]:
    """Split an assignment/option prefix (`--flag=` or `NAME=`) from its value."""
    for i, ch in enumerate(raw):
        if ch in "'\"\\" or ch in _SHELL_DELIMITERS:
            break
        if ch == "=":
            left = raw[:i]
            if left and re.fullmatch(r"-{0,2}[A-Za-z0-9_][A-Za-z0-9_.-]*", left):
                return raw[:i + 1], raw[i + 1:]
            break
    return "", raw


def _decoded_equals_prefix_len(literal: str) -> int:
    """Length of an assignment/option prefix in a decoded word, or 0."""
    for i, ch in enumerate(literal):
        if ch in _SHELL_DELIMITERS:
            break
        if ch == "=":
            left = literal[:i]
            if left and re.fullmatch(r"-{0,2}[A-Za-z0-9_][A-Za-z0-9_.-]*", left):
                return i + 1
            break
    return 0


def _render_mapped(mapped: str, start_quote: str, end_quote: str) -> str:
    """Encode ``mapped`` to begin in ``start_quote`` and end in ``end_quote`` context."""
    if start_quote == end_quote:
        if start_quote == "'":
            return mapped.replace("'", "'\\''")
        if start_quote == '"':
            return _escape_double_quoted(mapped)
        return shlex.quote(mapped)
    if not start_quote:
        if end_quote == "'":
            return "'" + mapped.replace("'", "'\\''")
        return '"' + _escape_double_quoted(mapped)
    if start_quote == "'":
        rendered = mapped.replace("'", "'\\''") + "'"
    else:
        rendered = _escape_double_quoted(mapped) + '"'
    if end_quote:
        rendered += end_quote
    return rendered


def _remap_shell_body(body: str, path_map: dict[str, str]) -> str:
    decoded = _shell_word_literal(body)
    if decoded is None:
        return body
    literal, spans, literal_prefix = decoded
    start = _decoded_equals_prefix_len(literal)
    value = literal[start:]
    for prefix in sorted(path_map, key=len, reverse=True):
        if not prefix or start + len(prefix) > literal_prefix:
            continue
        if value != prefix and not value.startswith(prefix + "/"):
            continue
        span_start, _span_end, start_quote = spans[start]
        _end_start, span_end, end_quote = spans[start + len(prefix) - 1]
        replacement = _render_mapped(path_map[prefix], start_quote, end_quote)
        return body[:span_start] + replacement + body[span_end:]
    return body


def _remap_shell_word(raw: str, path_map: dict[str, str]) -> str:
    prefix, body = _split_equals_prefix(raw)
    if prefix:
        remapped = _remap_shell_word(body, path_map)
        return prefix + remapped if remapped != body else raw
    remapped = _remap_shell_body(raw, path_map)
    return remapped if remapped != raw else raw


def _read_shell_word(value: str, start: int) -> tuple[str, int]:
    """Read one shell word from ``start`` without splitting quoted/escaped chars."""
    i = start
    n = len(value)
    while i < n:
        ch = value[i]
        if ch in _SHELL_DELIMITERS:
            break
        if ch == "'":
            end = value.find("'", i + 1)
            i = n if end == -1 else end + 1
        elif ch == '"':
            i += 1
            while i < n:
                if value[i] == "\\" and i + 1 < n:
                    i += 2
                elif value[i] == '"':
                    i += 1
                    break
                else:
                    i += 1
        elif ch == "\\":
            i += 2 if i + 1 < n else 1
        else:
            i += 1
    return value[start:i], i


def _decode_heredoc_delimiter(raw: str) -> str:
    """Decode a POSIX heredoc delimiter token (quotes and backslashes)."""
    out: list[str] = []
    i = 0
    n = len(raw)
    quote = ""
    while i < n:
        ch = raw[i]
        if ch == quote:
            quote = ""
            i += 1
            continue
        if not quote and ch in "'\"":
            quote = ch
            i += 1
            continue
        if ch == "\\" and quote != "'" and i + 1 < n:
            if not quote or raw[i + 1] in '"\\$`\n':
                i += 1
                if raw[i] == "\n":
                    i += 1
                    continue
                out.append(raw[i])
                i += 1
                continue
        out.append(ch)
        i += 1
    return "".join(out)


def remap_command(value: str, path_map: dict[str, str]) -> str:
    """Remap literal path arguments in a shell command, preserving word/quote/heredoc boundaries."""
    if not path_map or not isinstance(value, str):
        return value
    chunks: list[tuple[bool, str]] = []
    pending_heredocs: list[tuple[str, bool]] = []
    i = 0
    n = len(value)
    at_word_boundary = True
    while i < n:
        ch = value[i]
        if ch == "\n":
            chunks.append((False, ch))
            i += 1
            at_word_boundary = True
            if pending_heredocs:
                for delim, strip_tabs in pending_heredocs:
                    while i < n:
                        nl = value.find("\n", i)
                        line_end = n if nl == -1 else nl + 1
                        line = value[i:line_end]
                        body = line.rstrip("\n")
                        if strip_tabs:
                            body = body.lstrip("\t")
                        chunks.append((False, line))
                        i = line_end
                        if body == delim:
                            break
                pending_heredocs.clear()
            continue
        if ch in _SHELL_DELIMITERS:
            if ch == "<" and i + 1 < n and value[i + 1] == "<":
                if i + 2 < n and value[i + 2] == "<":
                    chunks.append((False, "<<<"))
                    i += 3
                    at_word_boundary = True
                    continue
                j = i + 2
                strip_tabs = False
                if j < n and value[j] == "-":
                    strip_tabs = True
                    j += 1
                while j < n and value[j] in " \t":
                    j += 1
                delim_raw, j = _read_shell_word(value, j)
                chunks.append((False, value[i:j]))
                if delim_raw:
                    pending_heredocs.append((_decode_heredoc_delimiter(delim_raw), strip_tabs))
                i = j
                at_word_boundary = True
                continue
            chunks.append((False, ch))
            i += 1
            at_word_boundary = True
            continue
        if at_word_boundary and ch == "#":
            nl = value.find("\n", i)
            end = n if nl == -1 else nl
            chunks.append((False, value[i:end]))
            i = end
            at_word_boundary = False
            continue
        word, end = _read_shell_word(value, i)
        chunks.append((True, word))
        i = end
        at_word_boundary = False
    return "".join(
        _remap_shell_word(text, path_map) if is_word else text
        for is_word, text in chunks
    )


def remap_verifier_spec(
    spec: object,
    path_map: dict[str, str],
    base_sha_map: dict[str, str] | None = None,
) -> None:
    """Remap VM-relocatable fields in a verifier spec (shared by --verify-spec and profile specs)."""
    if not isinstance(spec, dict):
        return
    for key in ("artifact_path", "acceptance_plan_path"):
        if isinstance(spec.get(key), str):
            spec[key] = remap_path(spec[key], path_map)
    for key in ("build_cmd", "launch_cmd"):
        if isinstance(spec.get(key), str):
            spec[key] = remap_command(spec[key], path_map)
    # copy_ignored_paths are repository-relative by contract
    # (verifiers/specs.py forbids absolute paths) and are screened out
    # before VM dispatch; never prefix-rewrite them into absolute VM paths.
    for key in ("test_commands", "target_files", "test_paths", "design_skills"):
        value = spec.get(key)
        if isinstance(value, list):
            convert = remap_command if key == "test_commands" else remap_path
            spec[key] = [convert(item, path_map) if isinstance(item, str) else item
                         for item in value]
    if base_sha_map:
        review_base = spec.get("review_base")
        if isinstance(review_base, str) and review_base.strip() in base_sha_map:
            spec["review_base"] = base_sha_map[review_base.strip()]


def _remap_policy_actions(actions: object, path_map: dict[str, str]) -> None:
    if not isinstance(actions, dict):
        return
    for key in ("test_commands", "documentation_test_commands"):
        value = actions.get(key)
        if isinstance(value, list):
            actions[key] = [remap_command(item, path_map) if isinstance(item, str) else item
                            for item in value]
    verifiers = actions.get("verifiers")
    if isinstance(verifiers, list):
        for spec in verifiers:
            remap_verifier_spec(spec, path_map)
    rules = actions.get("rules")
    if isinstance(rules, list):
        for rule in rules:
            _remap_policy_actions(rule, path_map)


def remap_profile_paths(profile: object, path_map: dict[str, str]) -> object:
    """Remap VM-relocatable paths/commands in a validated repo profile."""
    if not isinstance(profile, dict) or not profile:
        return profile
    if not path_map:
        return profile
    out = copy.deepcopy(profile)
    gui_test = out.get("gui_test")
    if isinstance(gui_test, dict):
        for key in ("artifact_path", "acceptance_plan_path"):
            if isinstance(gui_test.get(key), str):
                gui_test[key] = remap_path(gui_test[key], path_map)
        for key in ("build_cmd", "launch_cmd"):
            if isinstance(gui_test.get(key), str):
                gui_test[key] = remap_command(gui_test[key], path_map)
        if isinstance(gui_test.get("design_skills"), list):
            gui_test["design_skills"] = [
                remap_path(item, path_map) if isinstance(item, str) else item
                for item in gui_test["design_skills"]
            ]
        if isinstance(gui_test.get("isolated_env"), dict):
            gui_test["isolated_env"] = {
                key: remap_path(value, path_map) if isinstance(value, str) else value
                for key, value in gui_test["isolated_env"].items()
            }
    policy = out.get("verification_policy")
    if isinstance(policy, dict) and isinstance(policy.get("stages"), dict):
        for actions in policy["stages"].values():
            _remap_policy_actions(actions, path_map)
    invariants = out.get("invariant_rules")
    if isinstance(invariants, list):
        for rule in invariants:
            if isinstance(rule, dict) and isinstance(rule.get("commands"), list):
                rule["commands"] = [
                    remap_command(cmd, path_map) if isinstance(cmd, str) else cmd
                    for cmd in rule["commands"]
                ]
    return out
