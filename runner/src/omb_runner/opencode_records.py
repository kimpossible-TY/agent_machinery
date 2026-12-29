"""Byte framing and ownership validation for OpenCode JSON records."""
from __future__ import annotations

import codecs
import json
import re
import sys

from .envelope import (
    SESSION_ID_KEYS,
    SESSION_NESTED_KEYS,
    extract_session_id_from_obj,
    normalize_session_id,
)


_WS_SCAN_RE = re.compile(rb"[^ \t\r\n]")
_STR_SCAN_RE = re.compile(rb'[\x00-\x1f"\\]')
_SCALAR_END_RE = re.compile(rb"[ \t\r\n,}\]]")
_ESCAPE_SIMPLE = frozenset(b'"\\/bfnrt')
_HEX_DIGITS = frozenset(b"0123456789abcdefABCDEF")
_TOP_SESSION_KEYS = frozenset(SESSION_ID_KEYS)
_NESTED_SESSION_KEYS = frozenset(SESSION_NESTED_KEYS)
_MAX_KEY_BYTES = 128
_MAX_SID_VALUE_BYTES = 4096
_MAX_NESTED_BYTES = 16384
_UNCAPTURED = object()
# Total container frames (root object included) accepted by the streaming
# validator. Kept well below CPython's default JSON decoder recursion budget
# (~995 nested containers at recursionlimit 1000) so every record the linear
# scanner accepts can still be decoded by ``json.loads`` on every path.
_MAX_SKIP_DEPTH = 512


def _int_max_str_digits() -> int:
    """Read the runtime integer-string digit limit (0 when unlimited/absent)."""
    getter = getattr(sys, "get_int_max_str_digits", None)
    if getter is None:
        return 0
    try:
        return getter()
    except ValueError:  # pragma: no cover - defensive for non-CPython hosts
        return 0


class _JsonScalarValidator:
    """Validate one JSON scalar token incrementally with O(1) memory.

    Accepts the same literals and number grammar as the standard decoder,
    including its configurable integer-string digit limit, without buffering
    arbitrarily long numeric tokens.
    """

    __slots__ = ("state", "expected", "matched", "int_digits")

    def __init__(self):
        self.state = "START"
        self.expected = b""
        self.matched = 0
        self.int_digits = 0

    def _fail(self) -> bool:
        self.state = "INVALID"
        return False

    def _literal(self, rest: bytes) -> bool:
        self.state = "LITERAL"
        self.expected = rest
        self.matched = 0
        return True

    def feed(self, data: bytes) -> bool:
        if self.state == "INVALID":
            return False
        for byte in data:
            state = self.state
            if state == "START":
                if byte == 45:  # '-'
                    self.state = "MINUS"
                elif byte == 48:  # '0'
                    self.state = "ZERO"
                    self.int_digits = 1
                elif 49 <= byte <= 57:  # '1'..'9'
                    self.state = "INT"
                    self.int_digits = 1
                elif byte == 116:  # t
                    self._literal(b"rue")
                elif byte == 102:  # f
                    self._literal(b"alse")
                elif byte == 110:  # n
                    self._literal(b"ull")
                elif byte == 78:  # N
                    self._literal(b"aN")
                elif byte == 73:  # I
                    self._literal(b"nfinity")
                else:
                    return self._fail()
            elif state == "MINUS":
                if byte == 73:  # I -> -Infinity
                    self._literal(b"nfinity")
                elif byte == 48:
                    self.state = "ZERO"
                    self.int_digits = 1
                elif 49 <= byte <= 57:
                    self.state = "INT"
                    self.int_digits = 1
                else:
                    return self._fail()
            elif state == "ZERO":
                if byte == 46:  # '.'
                    self.state = "FRAC_START"
                elif byte in (101, 69):  # e/E
                    self.state = "EXP_START"
                else:
                    return self._fail()
            elif state == "INT":
                if 48 <= byte <= 57:
                    self.int_digits += 1
                elif byte == 46:
                    self.state = "FRAC_START"
                elif byte in (101, 69):
                    self.state = "EXP_START"
                else:
                    return self._fail()
            elif state == "FRAC_START":
                if 48 <= byte <= 57:
                    self.state = "FRAC"
                else:
                    return self._fail()
            elif state == "FRAC":
                if 48 <= byte <= 57:
                    continue
                if byte in (101, 69):
                    self.state = "EXP_START"
                else:
                    return self._fail()
            elif state == "EXP_START":
                if byte in (43, 45):  # +/- (43='+', '-')
                    self.state = "EXP_SIGN"
                elif 48 <= byte <= 57:
                    self.state = "EXP"
                else:
                    return self._fail()
            elif state == "EXP_SIGN":
                if 48 <= byte <= 57:
                    self.state = "EXP"
                else:
                    return self._fail()
            elif state == "EXP":
                if not (48 <= byte <= 57):
                    return self._fail()
            elif state == "LITERAL":
                if self.matched >= len(self.expected) or byte != self.expected[self.matched]:
                    return self._fail()
                self.matched += 1
                if self.matched == len(self.expected):
                    self.state = "DONE_LITERAL"
            else:  # DONE_LITERAL / INVALID
                return self._fail()
        return True

    def finish(self) -> bool:
        if self.state in ("ZERO", "INT"):
            int_limit = _int_max_str_digits()
            if int_limit and self.int_digits > int_limit:
                return self._fail()
            return True
        if self.state in ("FRAC", "EXP", "DONE_LITERAL"):
            return True
        return self._fail()

_OBJ_KEY_OR_END = 0
_OBJ_KEY = 1
_OBJ_COLON = 2
_OBJ_VALUE = 3
_OBJ_COMMA_OR_END = 4
_ARR_VALUE_OR_END = 0
_ARR_VALUE = 1
_ARR_COMMA_OR_END = 2


class _TopLevelSessionScanner:
    """Linear-time, O(1)-memory top-level JSON object session scanner.

    Reads an entire JSON object line (possibly chunked across megabytes)
    without buffering large payload fields, collecting all top-level
    ``SESSION_ID_KEYS`` and bounded ``SESSION_NESTED_KEYS`` objects with
    ``json.loads`` duplicate-key semantics. The complete JSON grammar
    (strings, escapes, containers, literals, numbers, trailing data, and
    UTF-8) is validated while skipping values. Only a complete, cleanly
    closed JSON object can prove foreign-session attribution; truncated,
    corrupt, or ambiguous records always fail closed (return False).
    """

    __slots__ = (
        "state", "fields", "current_key",
        "buf", "buf_limit", "frames", "scalar", "nested_depth",
        "string_purpose", "str_escape", "unicode_left",
        "_decoder", "_utf8_final",
    )

    def __init__(self):
        self.state = "START"
        self.fields: dict[str, object] = {}
        self.current_key: str | None = None
        self.buf: bytearray | None = None
        self.buf_limit = 0
        self.frames: list[list[int]] = []
        self.scalar: _JsonScalarValidator | None = None
        self.nested_depth: int | None = None
        self.string_purpose: str | None = None
        self.str_escape = 0
        self.unicode_left = 0
        self._decoder = codecs.getincrementaldecoder("utf-8")("strict")
        self._utf8_final = False

    def _fail(self):
        self.state = "INVALID"

    def _skip_ws_append(self, chunk: bytes, pos: int) -> int:
        match = _WS_SCAN_RE.search(chunk, pos)
        end = match.start() if match else len(chunk)
        self._append_nested(chunk, pos, end)
        return end

    def _append_nested(self, chunk: bytes, start: int, end: int):
        if end <= start or self.nested_depth is None:
            return
        if len(self.frames) < self.nested_depth or self.buf is None:
            return
        if len(self.buf) + (end - start) > self.buf_limit:
            self.buf = None
            return
        self.buf.extend(chunk[start:end])

    def _append_token(self, chunk: bytes, start: int, end: int, capture: bool):
        if not capture or end <= start or self.buf is None:
            return
        if len(self.buf) + (end - start) > self.buf_limit:
            self.buf = None
            return
        self.buf.extend(chunk[start:end])

    def _scan_string(self, chunk: bytes, pos: int, capture: bool) -> tuple[int, bool]:
        """Validate and advance through a JSON string body after opening quote."""
        n = len(chunk)
        while pos < n:
            if self.str_escape:
                if self.str_escape == 2:
                    byte = chunk[pos]
                    if byte not in _HEX_DIGITS:
                        self._fail()
                        return pos, False
                    self._append_token(chunk, pos, pos + 1, capture)
                    pos += 1
                    self.unicode_left -= 1
                    if self.unicode_left == 0:
                        self.str_escape = 0
                    continue
                byte = chunk[pos]
                if byte in _ESCAPE_SIMPLE:
                    self._append_token(chunk, pos, pos + 1, capture)
                    self.str_escape = 0
                    pos += 1
                    continue
                if byte == 117:  # 'u'
                    self._append_token(chunk, pos, pos + 1, capture)
                    self.str_escape = 2
                    self.unicode_left = 4
                    pos += 1
                    continue
                self._fail()
                return pos, False
            match = _STR_SCAN_RE.search(chunk, pos)
            if match is None:
                self._append_token(chunk, pos, n, capture)
                return n, False
            idx = match.start()
            byte = chunk[idx]
            if byte == 34:  # closing '"'
                self._append_token(chunk, pos, idx + 1, capture)
                return idx + 1, True
            if byte == 92:  # '\'
                self._append_token(chunk, pos, idx + 1, capture)
                pos = idx + 1
                self.str_escape = 1
                continue
            # Unescaped control character inside a string is invalid JSON.
            self._fail()
            return idx, False
        return n, False

    def _pop_frame(self):
        self.frames.pop()
        if self.nested_depth is not None and len(self.frames) < self.nested_depth:
            buf = self.buf
            self.buf = None
            self.buf_limit = 0
            self.nested_depth = None
            if buf is not None:
                try:
                    nested = json.loads(buf.decode("utf-8"))
                except (UnicodeDecodeError, ValueError, RecursionError):
                    self._fail()
                    return
                self.fields[self.current_key] = nested
            else:
                self.fields[self.current_key] = _UNCAPTURED
        if not self.frames:
            self.state = "DONE"

    def _start_generic_value(self, chunk: bytes, pos: int) -> int:
        byte = chunk[pos]
        if byte == 34:  # '"'
            self._append_nested(chunk, pos, pos + 1)
            self.string_purpose = "skip"
            self.str_escape = 0
            self.state = "STRING"
            return pos + 1
        if byte == 123:  # '{'
            self._append_nested(chunk, pos, pos + 1)
            if len(self.frames) >= _MAX_SKIP_DEPTH:
                self._fail()
                return pos + 1
            self.frames.append([0, _OBJ_KEY_OR_END])
            self.state = "CONTAINER"
            return pos + 1
        if byte == 91:  # '['
            self._append_nested(chunk, pos, pos + 1)
            if len(self.frames) >= _MAX_SKIP_DEPTH:
                self._fail()
                return pos + 1
            self.frames.append([1, _ARR_VALUE_OR_END])
            self.state = "CONTAINER"
            return pos + 1
        if byte in (44, 125, 93, 58):  # ',', '}', ']', ':'
            self._fail()
            return pos
        self.scalar = _JsonScalarValidator()
        self.state = "SCALAR"
        return pos

    def _start_container_value(self, chunk: bytes, pos: int):
        """Dispatch a value inside an object/array or at the root object."""
        frame = self.frames[-1]
        is_root = len(self.frames) == 1
        key = self.current_key if is_root else None
        byte = chunk[pos]
        if is_root and key in _TOP_SESSION_KEYS and byte == 34:  # '"'
            frame[1] = _OBJ_COMMA_OR_END
            self._append_nested(chunk, pos, pos + 1)
            self.buf = bytearray(b'"')
            self.buf_limit = _MAX_SID_VALUE_BYTES
            self.string_purpose = "sid"
            self.str_escape = 0
            self.state = "STRING"
            return pos + 1
        if is_root and key in _NESTED_SESSION_KEYS and byte == 123:  # '{'
            frame[1] = _OBJ_COMMA_OR_END
            if len(self.frames) >= _MAX_SKIP_DEPTH:
                self._fail()
                return pos
            self.frames.append([0, _OBJ_KEY_OR_END])
            self.nested_depth = len(self.frames)
            self.buf = bytearray()
            self.buf_limit = _MAX_NESTED_BYTES
            self._append_nested(chunk, pos, pos + 1)
            return pos + 1
        if is_root and key in _TOP_SESSION_KEYS:
            self.fields[key] = None
        elif is_root and key in _NESTED_SESSION_KEYS:
            self.fields[key] = None
        frame[1] = _OBJ_COMMA_OR_END
        return self._start_generic_value(chunk, pos)

    def feed(self, chunk: bytes) -> bool:
        """Feed bytes; returns False once the scanner enters INVALID state."""
        if self.state == "INVALID":
            return False
        if not chunk:
            return True
        try:
            self._decoder.decode(chunk, final=False)
        except UnicodeDecodeError:
            self._fail()
            return False
        pos = 0
        n = len(chunk)
        while pos < n and self.state != "INVALID":
            st = self.state
            if st == "START":
                pos = self._skip_ws_append(chunk, pos)
                if pos >= n:
                    break
                if chunk[pos] == 123:  # '{'
                    pos += 1
                    self.frames.append([0, _OBJ_KEY_OR_END])
                    self.state = "CONTAINER"
                else:
                    self._fail()
            elif st == "CONTAINER":
                frame = self.frames[-1]
                if frame[0] == 0:  # object
                    phase = frame[1]
                    if phase in (_OBJ_KEY_OR_END, _OBJ_KEY):
                        pos = self._skip_ws_append(chunk, pos)
                        if pos >= n:
                            break
                        byte = chunk[pos]
                        if phase == _OBJ_KEY_OR_END and byte == 125:  # '}'
                            self._append_nested(chunk, pos, pos + 1)
                            pos += 1
                            self._pop_frame()
                        elif byte == 34:  # '"'
                            self._append_nested(chunk, pos, pos + 1)
                            pos += 1
                            self.str_escape = 0
                            if len(self.frames) == 1:
                                self.buf = bytearray(b'"')
                                self.buf_limit = _MAX_KEY_BYTES
                                self.string_purpose = "key"
                            else:
                                self.string_purpose = "obj_key"
                            self.state = "STRING"
                        else:
                            self._fail()
                    elif phase == _OBJ_COLON:
                        pos = self._skip_ws_append(chunk, pos)
                        if pos >= n:
                            break
                        if chunk[pos] == 58:  # ':'
                            self._append_nested(chunk, pos, pos + 1)
                            pos += 1
                            frame[1] = _OBJ_VALUE
                        else:
                            self._fail()
                    elif phase == _OBJ_VALUE:
                        pos = self._skip_ws_append(chunk, pos)
                        if pos >= n:
                            break
                        pos = self._start_container_value(chunk, pos)
                    else:  # _OBJ_COMMA_OR_END
                        pos = self._skip_ws_append(chunk, pos)
                        if pos >= n:
                            break
                        byte = chunk[pos]
                        if byte == 44:  # ','
                            self._append_nested(chunk, pos, pos + 1)
                            pos += 1
                            frame[1] = _OBJ_KEY
                        elif byte == 125:  # '}'
                            self._append_nested(chunk, pos, pos + 1)
                            pos += 1
                            self._pop_frame()
                        else:
                            self._fail()
                else:  # array
                    phase = frame[1]
                    if phase in (_ARR_VALUE_OR_END, _ARR_VALUE):
                        pos = self._skip_ws_append(chunk, pos)
                        if pos >= n:
                            break
                        byte = chunk[pos]
                        if phase == _ARR_VALUE_OR_END and byte == 93:  # ']'
                            self._append_nested(chunk, pos, pos + 1)
                            pos += 1
                            self._pop_frame()
                        elif byte == 93:
                            self._fail()
                        else:
                            frame[1] = _ARR_COMMA_OR_END
                            pos = self._start_generic_value(chunk, pos)
                    else:  # _ARR_COMMA_OR_END
                        pos = self._skip_ws_append(chunk, pos)
                        if pos >= n:
                            break
                        byte = chunk[pos]
                        if byte == 44:  # ','
                            self._append_nested(chunk, pos, pos + 1)
                            pos += 1
                            frame[1] = _ARR_VALUE
                        elif byte == 93:  # ']'
                            self._append_nested(chunk, pos, pos + 1)
                            pos += 1
                            self._pop_frame()
                        else:
                            self._fail()
            elif st == "STRING":
                start = pos
                capture = self.string_purpose in ("key", "sid")
                pos, closed = self._scan_string(chunk, pos, capture)
                self._append_nested(chunk, start, pos)
                if self.state == "INVALID":
                    break
                if not closed:
                    break
                purpose = self.string_purpose
                self.string_purpose = None
                if purpose == "key":
                    if self.buf is not None:
                        try:
                            key = json.loads(self.buf.decode("utf-8"))
                        except (UnicodeDecodeError, ValueError):
                            self._fail()
                            break
                        self.current_key = key if isinstance(key, str) else None
                    else:
                        self.current_key = None
                    self.buf = None
                    self.frames[-1][1] = _OBJ_COLON
                elif purpose == "obj_key":
                    self.frames[-1][1] = _OBJ_COLON
                elif purpose == "sid":
                    # The capture cap limits attribution, not JSON syntax.
                    self.fields[self.current_key] = (
                        _UNCAPTURED if self.buf is None else json.loads(self.buf.decode("utf-8"))
                    )
                    self.buf = None
                self.state = "CONTAINER"
            elif st == "SCALAR":
                match = _SCALAR_END_RE.search(chunk, pos)
                end = match.start() if match else n
                if end > pos:
                    self._append_nested(chunk, pos, end)
                    if self.scalar is not None and not self.scalar.feed(chunk[pos:end]):
                        self._fail()
                        break
                pos = end
                if match is not None:
                    if self.scalar is None or not self.scalar.finish():
                        self._fail()
                        break
                    self.scalar = None
                    self.state = "CONTAINER"
            elif st == "DONE":
                pos = self._skip_ws_append(chunk, pos)
                if pos < n:
                    self._fail()
        return self.state != "INVALID"

    def _finish_utf8(self):
        if not self._utf8_final:
            self._utf8_final = True
            try:
                self._decoder.decode(b"", final=True)
            except UnicodeDecodeError:
                self._fail()

    def is_foreign_session(self, parent) -> bool:
        self._finish_utf8()
        parent_norm = normalize_session_id(parent)
        if not parent_norm or self.state != "DONE":
            return False
        # Replay the normal extractor's precedence. An uncaptured field
        # blocks only ownership proofs that would depend on its value.
        for key in (*SESSION_ID_KEYS, *SESSION_NESTED_KEYS):
            value = self.fields.get(key)
            if value is _UNCAPTURED:
                return False
            sid = (normalize_session_id(value) if key in _TOP_SESSION_KEYS
                   else extract_session_id_from_obj(value))
            if sid is not None:
                return sid != parent_norm
        return False


def _validate_event_record(raw: bytes) -> bool:
    """Validate a JSON event record with the same streaming rules as
    ``_TopLevelSessionScanner`` (shared by normal and oversized paths)."""
    scanner = _TopLevelSessionScanner()
    if not scanner.feed(raw):
        return False
    scanner._finish_utf8()
    return scanner.state == "DONE"


def decode_event_line(raw: bytes) -> dict | None:
    """Return an event, skip plain CLI notices, or reject a malformed event."""
    if not raw.lstrip().startswith(b"{"):
        return None
    if not _validate_event_record(raw):
        raise ValueError("invalid OpenCode JSONL event")
    obj = json.loads(raw)
    if not isinstance(obj, dict):
        raise ValueError("OpenCode JSONL event must be a JSON object")
    return obj


def is_child_line(raw: bytes, parent) -> bool:
    """Return True only when ``raw`` is a complete JSON object for another session.

    Respects ``extract_session_id_from_obj`` key precedence across the entire
    top-level object (and nested session containers) with duplicate-key
    last-wins semantics. Truncated, malformed, or parent-attributed records
    always return False (fail closed).
    """
    if not normalize_session_id(parent) or not raw:
        return False
    scanner = _TopLevelSessionScanner()
    scanner.feed(raw)
    return scanner.is_foreign_session(parent)
