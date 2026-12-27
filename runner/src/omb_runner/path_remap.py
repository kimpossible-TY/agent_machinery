"""Shared path/command remapping between the host worktree and an isolated VM checkout."""
from __future__ import annotations

import base64
import copy
import json
import os
from pathlib import Path
import re
import shlex

ENV_PATH_MAP = "OMB_VM_PATH_MAP"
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
    if raw.is_absolute():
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


def remap_path(value: str, path_map: dict[str, str]) -> str:
    if not path_map or not isinstance(value, str):
        return value
    mapped = _map_literal_prefix(value, path_map)
    if mapped is not None:
        return mapped
    expanded = expand_local_path(value)
    expanded_str = str(expanded)
    mapped = _map_literal_prefix(expanded_str, path_map)
    if mapped is not None:
        return mapped
    if expanded.is_absolute():
        resolved_str = str(expanded.resolve())
        mapped = _map_literal_prefix(resolved_str, path_map)
        if mapped is not None:
            return mapped
    return value


def _shell_word_literal(raw: str) -> tuple[str | None, bool]:
    """Decode one shell word without expansions; returns (literal, safe)."""
    out: list[str] = []
    i = 0
    n = len(raw)
    while i < n:
        ch = raw[i]
        if ch == "'":
            end = raw.find("'", i + 1)
            if end == -1:
                return None, False
            out.append(raw[i + 1:end])
            i = end + 1
        elif ch == '"':
            i += 1
            closed = False
            while i < n:
                c = raw[i]
                if c == "\\" and i + 1 < n and raw[i + 1] in '"\\$`\n':
                    if raw[i + 1] != "\n":
                        out.append(raw[i + 1])
                    i += 2
                elif c == '"':
                    i += 1
                    closed = True
                    break
                elif c in "$`":
                    return None, False
                else:
                    out.append(c)
                    i += 1
            if not closed:
                return None, False
        elif ch == "\\":
            if i + 1 >= n:
                return None, False
            if raw[i + 1] != "\n":
                out.append(raw[i + 1])
            i += 2
        elif ch in "$`":
            return None, False
        else:
            out.append(ch)
            i += 1
    return "".join(out), True


def _fully_single_quoted(raw: str) -> bool:
    return len(raw) >= 2 and raw[0] == "'" and raw[-1] == "'" and "'" not in raw[1:-1]


def _fully_double_quoted(raw: str) -> bool:
    if len(raw) < 2 or raw[0] != '"' or raw[-1] != '"':
        return False
    i = 1
    n = len(raw) - 1
    while i < n:
        c = raw[i]
        if c == "\\":
            i += 2
            continue
        if c == '"':
            return False
        i += 1
    return i == n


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


def _remap_shell_body(body: str, path_map: dict[str, str]) -> str:
    if not body:
        return body
    literal, safe = _shell_word_literal(body)
    if not safe or literal is None:
        return body
    mapped = _map_literal_prefix(literal, path_map)
    if mapped is None:
        return body
    if _fully_single_quoted(body):
        return "'" + mapped.replace("'", "'\\''") + "'"
    if _fully_double_quoted(body):
        return '"' + _escape_double_quoted(mapped) + '"'
    return shlex.quote(mapped)


def _remap_shell_word(raw: str, path_map: dict[str, str]) -> str:
    prefix, body = _split_equals_prefix(raw)
    if prefix:
        remapped = _remap_shell_word(body, path_map)
        return prefix + remapped if remapped != body else raw
    remapped = _remap_shell_body(raw, path_map)
    return remapped if remapped != raw else raw


def remap_command(value: str, path_map: dict[str, str]) -> str:
    """Remap literal path arguments in a shell command, preserving word/quote boundaries."""
    if not path_map or not isinstance(value, str):
        return value
    chunks: list[tuple[bool, str]] = []
    i = 0
    n = len(value)
    while i < n:
        ch = value[i]
        if ch in _SHELL_DELIMITERS:
            chunks.append((False, ch))
            i += 1
            continue
        start = i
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
        chunks.append((True, value[start:i]))
    return "".join(
        _remap_shell_word(text, path_map) if is_word else text
        for is_word, text in chunks
    )


def encode_path_map_env(path_map: dict[str, str]) -> str:
    payload = json.dumps(path_map, sort_keys=True, ensure_ascii=False).encode("utf-8")
    return "b64:" + base64.urlsafe_b64encode(payload).decode("ascii")


def path_map_from_env(environ: dict[str, str] | None = None) -> dict[str, str]:
    raw = (environ if environ is not None else os.environ).get(ENV_PATH_MAP)
    if not raw:
        return {}
    try:
        if raw.startswith("b64:"):
            raw = base64.urlsafe_b64decode(raw[4:].encode("ascii")).decode("utf-8")
        data = json.loads(raw)
    except (ValueError, UnicodeError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {
        key: value for key, value in data.items()
        if isinstance(key, str) and key and isinstance(value, str) and value
    }


def _remap_verifier_spec(spec: object, path_map: dict[str, str]) -> None:
    if not isinstance(spec, dict):
        return
    for key in ("artifact_path", "acceptance_plan_path"):
        if isinstance(spec.get(key), str):
            spec[key] = remap_path(spec[key], path_map)
    for key in ("build_cmd", "launch_cmd"):
        if isinstance(spec.get(key), str):
            spec[key] = remap_command(spec[key], path_map)
    for key in ("test_commands", "target_files", "test_paths", "design_skills"):
        value = spec.get(key)
        if isinstance(value, list):
            convert = remap_command if key == "test_commands" else remap_path
            spec[key] = [convert(item, path_map) if isinstance(item, str) else item
                         for item in value]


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
            _remap_verifier_spec(spec, path_map)
    rules = actions.get("rules")
    if isinstance(rules, list):
        for rule in rules:
            _remap_policy_actions(rule, path_map)


def remap_profile_paths(profile: object, path_map: dict[str, str] | None = None) -> object:
    """Remap VM-relocatable paths/commands in a validated repo profile."""
    if not isinstance(profile, dict) or not profile:
        return profile
    mapping = path_map_from_env() if path_map is None else path_map
    if not mapping:
        return profile
    out = copy.deepcopy(profile)
    gui_test = out.get("gui_test")
    if isinstance(gui_test, dict):
        for key in ("artifact_path", "acceptance_plan_path"):
            if isinstance(gui_test.get(key), str):
                gui_test[key] = remap_path(gui_test[key], mapping)
        for key in ("build_cmd", "launch_cmd"):
            if isinstance(gui_test.get(key), str):
                gui_test[key] = remap_command(gui_test[key], mapping)
        if isinstance(gui_test.get("design_skills"), list):
            gui_test["design_skills"] = [
                remap_path(item, mapping) if isinstance(item, str) else item
                for item in gui_test["design_skills"]
            ]
        if isinstance(gui_test.get("isolated_env"), dict):
            gui_test["isolated_env"] = {
                key: remap_path(value, mapping) if isinstance(value, str) else value
                for key, value in gui_test["isolated_env"].items()
            }
    policy = out.get("verification_policy")
    if isinstance(policy, dict) and isinstance(policy.get("stages"), dict):
        for actions in policy["stages"].values():
            _remap_policy_actions(actions, mapping)
    invariants = out.get("invariant_rules")
    if isinstance(invariants, list):
        for rule in invariants:
            if isinstance(rule, dict) and isinstance(rule.get("commands"), list):
                rule["commands"] = [
                    remap_command(cmd, mapping) if isinstance(cmd, str) else cmd
                    for cmd in rule["commands"]
                ]
    return out
