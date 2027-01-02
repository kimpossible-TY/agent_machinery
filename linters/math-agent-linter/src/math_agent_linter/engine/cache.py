"""Salsa/Bazel-style Content-Addressed Incremental Evaluation Cache for gemini-decision-2."""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import os
import re
import sqlite3
import threading
from datetime import datetime, timezone
from functools import cached_property
from pathlib import Path
from typing import Any, Mapping, Sequence

from math_agent_linter.engine.renderer import map_blocks_to_excerpt_pages
from math_agent_linter.models import (
    BlockSpan,
    DecisionAnswer,
    ParsedDocument,
    QuestionSpec,
    ResolvedReference,
)

CACHE_SCHEMA_VERSION = "salsa-v1"
ENV_CACHE_DIR = "MATH_AGENT_LINTER_CACHE_DIR"
ENV_NO_CACHE = "MATH_AGENT_LINTER_NO_CACHE"

DEFAULT_DECISION_MODEL = "gemini-decision-2"
DEFAULT_CACHE_FILENAME = "decision_cache.sqlite3"
DEFAULT_CACHE_DIR = Path(__file__).resolve().parents[3] / ".cache"
DEFAULT_CACHE_PATH = DEFAULT_CACHE_DIR / DEFAULT_CACHE_FILENAME

_SQLITE_CHUNK_SIZE = 450
_SQLITE_SUFFIXES = frozenset({".sqlite", ".sqlite3", ".db"})
_DISABLED_ENV_VALUES = frozenset({"1", "true", "yes", "on"})


def is_cache_disabled_by_env() -> bool:
    """Return True when `MATH_AGENT_LINTER_NO_CACHE` disables caching."""
    raw = os.environ.get(ENV_NO_CACHE, "").strip().lower()
    return raw in _DISABLED_ENV_VALUES


def resolve_cache_path(
    cache_path: str | Path | None = None,
    *,
    cache_dir: str | Path | None = None,
) -> Path:
    """Resolve the SQLite cache file path from explicit args, env, or package default."""
    if cache_path is not None:
        cand = Path(cache_path)
        if cand.is_dir() or (not cand.exists() and cand.suffix.lower() not in _SQLITE_SUFFIXES):
            return cand / DEFAULT_CACHE_FILENAME
        return cand

    if cache_dir is not None:
        cand_dir = Path(cache_dir)
        if cand_dir.suffix.lower() in _SQLITE_SUFFIXES and not cand_dir.is_dir():
            return cand_dir
        return cand_dir / DEFAULT_CACHE_FILENAME

    env_val = os.environ.get(ENV_CACHE_DIR, "").strip()
    if env_val:
        env_path = Path(env_val)
        if env_path.suffix.lower() in _SQLITE_SUFFIXES and not env_path.is_dir():
            return env_path
        return env_path / DEFAULT_CACHE_FILENAME

    return DEFAULT_CACHE_PATH


def resolve_decision_cache(
    *,
    cache: DecisionCache | None = None,
    cache_path: str | Path | None = None,
    cache_dir: str | Path | None = None,
    no_cache: bool = False,
    dry_run: bool = False,
) -> DecisionCache | None:
    """Return an active `DecisionCache` or `None` when caching is bypassed."""
    if no_cache or dry_run or is_cache_disabled_by_env():
        return None
    if cache is not None:
        return cache
    return DecisionCache(resolve_cache_path(cache_path, cache_dir=cache_dir))


def _normalize_text(text: str | None) -> str:
    """Normalize line endings and strip trailing horizontal whitespace per line."""
    if not text:
        return ""
    s = text.replace("\r\n", "\n").replace("\r", "\n")
    return "\n".join(line.rstrip(" \t") for line in s.split("\n")).strip()


def _canonicalize_block_refs(value: Any, block_id: str) -> Any:
    """Replace concrete `[{block_id}]` / `[Target_{block_id}]` tags with canonical placeholders."""
    if not block_id:
        return value
    self_tag = f"[{block_id}]"
    target_tag = f"[Target_{block_id}]"
    if isinstance(value, str):
        return value.replace(self_tag, "[<BLOCK>]").replace(
            target_tag, "[Target_<BLOCK>]"
        )
    if isinstance(value, list):
        return [_canonicalize_block_refs(item, block_id) for item in value]
    if isinstance(value, Mapping):
        return {
            str(k): _canonicalize_block_refs(v, block_id)
            for k, v in sorted(value.items(), key=lambda kv: str(kv[0]))
        }
    return value


def _extract_b_statement_header(b_block: BlockSpan) -> str:
    """Extract only the theorem/lemma/definition statement header of a `[B]` block (excluding `#proof[...]`)."""
    meta = b_block.metadata or {}
    if meta.get("block_type") == "proof":
        return _normalize_text(b_block.text)

    if "statement_line_start" in meta and "statement_line_end" in meta:
        stmt_ls = int(meta["statement_line_start"])
        stmt_le = int(meta["statement_line_end"])
        n_lines = max(1, stmt_le - stmt_ls + 1)
        b_lines = b_block.text.splitlines()
        return _normalize_text("\n".join(b_lines[:n_lines]))

    proof_match = re.search(r"(?m)^\s*#proof\b|\s+#proof\s*\[", b_block.text)
    if proof_match and proof_match.start() > 0:
        return _normalize_text(b_block.text[: proof_match.start()])
    return _normalize_text(b_block.text)


def _extract_b_header_from_tagged_text(tagged_text: str, b_id: str) -> str:
    """Fallback `[B]` statement extractor for `reader-check` where `[B]` is only in `tagged_text`."""
    marker = f"[{b_id}]"
    pos = tagged_text.find(marker)
    if pos == -1:
        return ""
    tail = tagged_text[pos + len(marker) :]
    proof_match = re.search(r"(?m)^(?:\[[A-Z0-9_]+\]\s*)*#proof\b", tail)
    if proof_match:
        snippet = tail[: proof_match.start()]
    else:
        snippet = tail[:1500]
    cleaned = re.sub(r"\[(?:S|B|E|P|R|V)\d+\]\s*", "", snippet)
    return _normalize_text(cleaned)


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_b64_or_path(b64_str: str | None, file_path: Path | None = None) -> str | None:
    """Compute SHA-256 hex digest of raw bytes from base64 data or fallback file path."""
    if b64_str:
        try:
            raw = base64.b64decode(b64_str, validate=False)
            return _sha256_bytes(raw)
        except (binascii.Error, ValueError):
            return _sha256_bytes(b64_str.encode("utf-8"))
    if file_path is not None and file_path.is_file():
        return _sha256_bytes(file_path.read_bytes())
    return None


class DocumentDependencyIndex:
    """Precomputed structural & multimodal dependency graph for one `ParsedDocument`."""

    def __init__(
        self,
        doc: ParsedDocument,
        *,
        glossary_text: str | None = None,
        rendered: Any | None = None,
        media_blocks: Sequence[Mapping[str, Any]] | None = None,
    ) -> None:
        self.doc = doc
        self.effective_glossary = _normalize_text(
            glossary_text if glossary_text is not None else doc.glossary_summary
        )
        self.effective_lexicon = _normalize_text(
            getattr(doc, "lexicon_summary", "")
        )
        self.blocks_by_id: dict[str, BlockSpan] = {b.block_id: b for b in doc.blocks}
        self.refs_by_id: dict[str, ResolvedReference] = {
            r.block_id: r for r in doc.references
        }

        self._enclosing_b: dict[str, BlockSpan] = {}
        self._block_scope: dict[str, tuple[str, str]] = {}
        self._enclosing_pv_for_e: dict[str, BlockSpan] = {}
        self._scope_peers: dict[tuple[str, str], list[BlockSpan]] = {}
        self._peer_index: dict[str, tuple[tuple[str, str], int]] = {}

        self._build_structural_graph()

        self._page_map: dict[str, tuple[int, int]] = {}
        self._dark_page_map: dict[str, tuple[int, int]] = {}
        self._light_page_digests: list[str] = []
        self._dark_page_digests: list[str] = []
        self._fallback_media_digests: list[str] = []
        self._image_formats: dict[str, list[tuple[str, str]]] = {}
        self._other_media: list[str] = []
        self._rendered_theme: str = ""
        self._build_multimodal_digests(rendered=rendered, media_blocks=media_blocks)

    def _build_structural_graph(self) -> None:
        by_sub: dict[str, list[BlockSpan]] = {}
        for blk in self.doc.blocks:
            if blk.kind != "S":
                by_sub.setdefault(blk.subsection_id, []).append(blk)

        for sid, sub_blocks in by_sub.items():
            b_blocks = sorted(
                (b for b in sub_blocks if b.kind == "B"),
                key=lambda b: (b.line_start, b.line_end - b.line_start, b.block_id),
            )
            for blk in sub_blocks:
                if blk.kind == "B":
                    self._block_scope[blk.block_id] = ("top", sid)
                    continue

                parent_b: BlockSpan | None = None
                pid = blk.metadata.get("parent_block_id")
                if isinstance(pid, str) and pid in self.blocks_by_id:
                    cand = self.blocks_by_id[pid]
                    if cand.kind == "B":
                        parent_b = cand

                if parent_b is None:
                    enclosing = [
                        b
                        for b in b_blocks
                        if b.line_start <= blk.line_start and blk.line_end <= b.line_end
                    ]
                    if enclosing:
                        # Pick innermost enclosing [B]
                        parent_b = min(
                            enclosing,
                            key=lambda b: (b.line_end - b.line_start, b.line_start),
                        )

                if parent_b is not None:
                    self._enclosing_b[blk.block_id] = parent_b
                    in_proof = bool(blk.metadata.get("in_proof", False))
                    in_stmt = bool(blk.metadata.get("in_statement", False))
                    if not in_proof and not in_stmt:
                        prf_ls = parent_b.metadata.get("proof_line_start")
                        if prf_ls is not None and blk.line_start >= int(prf_ls):
                            in_proof = True
                        else:
                            in_stmt = True
                    scope_kind = "proof" if in_proof else "statement"
                    self._block_scope[blk.block_id] = (scope_kind, parent_b.block_id)
                elif isinstance(pid, str) and pid:
                    # e.g. `reader-check` where parent [B] is only in tagged_text
                    scope_kind = (
                        "proof"
                        if blk.metadata.get("in_proof", True)
                        else "statement"
                    )
                    self._block_scope[blk.block_id] = (scope_kind, pid)
                else:
                    self._block_scope[blk.block_id] = ("top", sid)

        scope_members: dict[tuple[str, str], list[BlockSpan]] = {}
        for blk in self.doc.blocks:
            if blk.kind == "S":
                continue
            sc = self._block_scope.get(blk.block_id, ("top", blk.subsection_id))
            scope_members.setdefault(sc, []).append(blk)

        kind_rank = {"B": 0, "V": 1, "P": 2, "E": 3, "R": 4}
        for sc, members in scope_members.items():
            pv_containers = [m for m in members if m.kind in ("P", "V")]
            peers: list[BlockSpan] = []
            for m in members:
                if m.kind == "E":
                    enclosing_pv = [
                        c
                        for c in pv_containers
                        if c.line_start <= m.line_start and m.line_end <= c.line_end
                    ]
                    if enclosing_pv:
                        # Prefer innermost container (`V` inside `P` or tightest span)
                        chosen = min(
                            enclosing_pv,
                            key=lambda c: (
                                c.line_end - c.line_start,
                                0 if c.kind == "V" else 1,
                            ),
                        )
                        self._enclosing_pv_for_e[m.block_id] = chosen
                        continue
                peers.append(m)

            peers.sort(
                key=lambda b: (
                    b.line_start,
                    kind_rank.get(b.kind, 9),
                    b.line_end,
                    b.block_id,
                )
            )
            self._scope_peers[sc] = peers
            for idx, p_blk in enumerate(peers):
                self._peer_index[p_blk.block_id] = (sc, idx)

    def _build_multimodal_digests(
        self,
        *,
        rendered: Any | None,
        media_blocks: Sequence[Mapping[str, Any]] | None,
    ) -> None:
        if rendered is not None:
            self._rendered_theme = str(getattr(rendered, "theme", "") or "")
            light_b64 = list(getattr(rendered, "page_images_base64", None) or [])
            light_paths = list(getattr(rendered, "page_image_paths", None) or [])
            dark_b64 = list(getattr(rendered, "dark_page_images_base64", None) or [])
            dark_paths = list(getattr(rendered, "dark_page_image_paths", None) or [])

            n_light = max(len(light_b64), len(light_paths))
            for idx in range(n_light):
                digest = _sha256_b64_or_path(
                    light_b64[idx] if idx < len(light_b64) else None,
                    light_paths[idx] if idx < len(light_paths) else None,
                )
                if digest is not None:
                    self._light_page_digests.append(digest)

            n_dark = max(len(dark_b64), len(dark_paths))
            for idx in range(n_dark):
                digest = _sha256_b64_or_path(
                    dark_b64[idx] if idx < len(dark_b64) else None,
                    dark_paths[idx] if idx < len(dark_paths) else None,
                )
                if digest is not None:
                    self._dark_page_digests.append(digest)

            pdf_digest = _sha256_b64_or_path(
                getattr(rendered, "pdf_base64", None),
                getattr(rendered, "pdf_path", None),
            )
            if pdf_digest is not None and not (
                self._light_page_digests or self._dark_page_digests
            ):
                self._fallback_media_digests.append(f"pdf:{pdf_digest}")

            page_texts = list(getattr(rendered, "page_texts", None) or [])
            if (page_texts and self.doc.blocks and any(t.strip() for t in page_texts)
                    and len(page_texts) == n_light == len(self._light_page_digests)):
                self._page_map = map_blocks_to_excerpt_pages(
                    self.doc.blocks, page_texts
                )
            dark_texts = list(getattr(rendered, "dark_page_texts", None) or [])
            if (dark_texts and self.doc.blocks and any(t.strip() for t in dark_texts)
                    and len(dark_texts) == n_dark == len(self._dark_page_digests)):
                self._dark_page_map = map_blocks_to_excerpt_pages(self.doc.blocks, dark_texts)

        if media_blocks:
            rendered_images = set(self._light_page_digests + self._dark_page_digests)
            for part in media_blocks:
                if not isinstance(part, Mapping):
                    continue
                ptype = str(part.get("type") or "")
                if ptype in ("image", "document"):
                    data_str = part.get("data")
                    digest = _sha256_b64_or_path(
                        str(data_str) if data_str is not None else None
                    )
                    if digest is not None:
                        mime = str(part.get("mime_type") or "")
                        res = str(part.get("resolution") or "")
                        fingerprint = f"{ptype}:{mime}:{res}:{digest}"
                        self._fallback_media_digests.append(fingerprint)
                        if ptype == "image" and digest in rendered_images:
                            self._image_formats.setdefault(digest, []).append((mime, res))
                        else:
                            # PDFs and unrecognized images cannot be scoped to a single page.
                            self._other_media.append(fingerprint)

    def _peer_neighbor_text(self, peer: BlockSpan) -> str:
        if peer.kind == "B":
            return _extract_b_statement_header(peer)
        return _normalize_text(peer.text)

    def _enclosing_b_header_for(self, blk: BlockSpan) -> str:
        parent_b = self._enclosing_b.get(blk.block_id)
        if parent_b is not None:
            return _extract_b_statement_header(parent_b)
        pid = blk.metadata.get("parent_block_id")
        if isinstance(pid, str) and pid:
            return _extract_b_header_from_tagged_text(self.doc.tagged_text, pid)
        return ""

    def multimodal_context_for_block(self, block_id: str) -> dict[str, Any]:
        """Return Light + Dark PNG SHA-256 digests for `block_id`'s mapped excerpt page(s)."""
        has_page_pngs = bool(self._light_page_digests or self._dark_page_digests)
        def theme_pages(digests: list[str], span: tuple[int, int] | None) -> list[dict[str, Any]]:
            # Missing or partial extraction must not borrow the other theme's pagination.
            if span is not None and 1 <= span[0] <= span[1] <= len(digests):
                digests = digests[span[0] - 1:span[1]]
            return [
                {"sha256": digest, "formats": self._image_formats.get(digest, [])}
                for digest in digests
            ]

        if has_page_pngs and (block_id in self._page_map or block_id in self._dark_page_map):
            return {
                "mode": "mapped_pages",
                "theme": self._rendered_theme,
                "light": theme_pages(self._light_page_digests, self._page_map.get(block_id)),
                "dark": theme_pages(self._dark_page_digests, self._dark_page_map.get(block_id)),
                "other_media": self._other_media,
            }

        if has_page_pngs:
            return {
                "mode": "all_rendered_pages",
                "theme": self._rendered_theme,
                "light_sha256": list(self._light_page_digests),
                "dark_sha256": list(self._dark_page_digests),
                "request_media": list(self._fallback_media_digests),
            }

        return {
            "mode": "media_blocks",
            "digests": list(self._fallback_media_digests),
        }

    def scoped_context_for_block(self, block_id: str) -> dict[str, Any]:
        """Build the deterministic scoped dependency payload for `block_id`."""
        if block_id in self.refs_by_id:
            ref = self.refs_by_id[block_id]
            return {
                "kind": "R",
                "ref_syntax": _normalize_text(ref.ref_syntax),
                "context_text": _normalize_text(ref.context_text),
                "target_key": _normalize_text(ref.target_key),
                "target_excerpt": (
                    None
                    if ref.target_excerpt is None
                    else _normalize_text(ref.target_excerpt)
                ),
            }

        blk = self.blocks_by_id.get(block_id)
        if blk is None:
            return {
                "kind": "UNKNOWN",
                "block_id": block_id,
                "tagged_text": _normalize_text(self.doc.tagged_text),
                "glossary": self.effective_glossary,
            }

        if blk.kind == "S":
            return {
                "kind": "S",
                "text": _normalize_text(blk.text),
                "glossary": self.effective_glossary,
            }

        if blk.kind == "B":
            prev_motivation_p = ""
            loc = self._peer_index.get(blk.block_id)
            if loc is not None:
                sc, idx = loc
                peers = self._scope_peers[sc]
                if idx > 0 and peers[idx - 1].kind == "P":
                    prev_motivation_p = _normalize_text(peers[idx - 1].text)
            return {
                "kind": "B",
                "text": _normalize_text(blk.text),
                "prev_motivation_p": prev_motivation_p,
                "glossary": self.effective_glossary,
            }

        if blk.kind == "P":
            prev_text = ""
            loc = self._peer_index.get(blk.block_id)
            if loc is not None:
                sc, idx = loc
                peers = self._scope_peers[sc]
                if idx > 0:
                    prev_text = self._peer_neighbor_text(peers[idx - 1])
            enclosing_b_hdr = (
                self._enclosing_b_header_for(blk)
                if (
                    blk.metadata.get("in_proof")
                    or blk.metadata.get("in_statement")
                    or blk.block_id in self._enclosing_b
                    or blk.metadata.get("parent_block_id")
                )
                else ""
            )
            return {
                "kind": "P",
                "text": _normalize_text(blk.text),
                "prev_block": prev_text,
                "enclosing_b_header": enclosing_b_hdr,
                "glossary": self.effective_glossary,
            }

        if blk.kind == "E":
            container = self._enclosing_pv_for_e.get(blk.block_id)
            enclosing_container_text = ""
            prev_adj = ""
            next_adj = ""
            if container is not None:
                enclosing_container_text = _normalize_text(container.text)
                loc = self._peer_index.get(container.block_id)
                if loc is not None:
                    sc, idx = loc
                    peers = self._scope_peers[sc]
                    if idx > 0 and (
                        container.kind == "V" or blk.line_start <= container.line_start
                    ):
                        prev_adj = self._peer_neighbor_text(peers[idx - 1])
                    if idx + 1 < len(peers) and (
                        container.kind == "V" or blk.line_end >= container.line_end
                    ):
                        next_adj = self._peer_neighbor_text(peers[idx + 1])
            else:
                loc = self._peer_index.get(blk.block_id)
                if loc is not None:
                    sc, idx = loc
                    peers = self._scope_peers[sc]
                    if idx > 0:
                        prev_adj = self._peer_neighbor_text(peers[idx - 1])
                    if idx + 1 < len(peers):
                        next_adj = self._peer_neighbor_text(peers[idx + 1])

            parent_pid = blk.metadata.get("parent_paragraph_id")
            governing_p_text = ""
            if (
                isinstance(parent_pid, str)
                and parent_pid in self.blocks_by_id
                and (container is None or container.block_id != parent_pid)
            ):
                governing_p_text = _normalize_text(self.blocks_by_id[parent_pid].text)

            return {
                "kind": "E",
                "text": _normalize_text(blk.text),
                "enclosing_container": enclosing_container_text,
                "governing_paragraph": governing_p_text,
                "enclosing_b_header": self._enclosing_b_header_for(blk),
                "prev_block": prev_adj,
                "next_block": next_adj,
                "prev_sentence": _normalize_text(
                    str(blk.metadata.get("prev_sentence") or "")
                ),
                "next_sentence": _normalize_text(
                    str(blk.metadata.get("next_sentence") or "")
                ),
                "glossary": self.effective_glossary,
            }

        if blk.kind == "V":
            prev_adj = ""
            next_adj = ""
            loc = self._peer_index.get(blk.block_id)
            if loc is not None:
                sc, idx = loc
                peers = self._scope_peers[sc]
                if idx > 0:
                    prev_adj = self._peer_neighbor_text(peers[idx - 1])
                if idx + 1 < len(peers):
                    next_adj = self._peer_neighbor_text(peers[idx + 1])
            return {
                "kind": "V",
                "text": _normalize_text(blk.text),
                "enclosing_b_header": self._enclosing_b_header_for(blk),
                "prev_block": prev_adj,
                "next_block": next_adj,
                "glossary": self.effective_glossary,
            }

        return {
            "kind": blk.kind,
            "text": _normalize_text(blk.text),
            "metadata": blk.metadata,
        }

    def _next_motivation_p_for_b(self, block_id: str) -> str:
        loc = self._peer_index.get(block_id)
        if loc is None:
            return ""
        sc, idx = loc
        peers = self._scope_peers[sc]
        if idx + 1 < len(peers) and peers[idx + 1].kind == "P":
            return _normalize_text(peers[idx + 1].text)
        return ""

    @cached_property
    def section_digest(self) -> str:
        return hashlib.sha256(self.doc.tagged_text.encode()).hexdigest()

    def compute_key(self, spec: QuestionSpec, *, model: str) -> str:
        """Compute the SHA-256 content-addressed cache key for one `QuestionSpec`."""
        ctx = dict(self.scoped_context_for_block(spec.block_id))
        if spec.template_id.startswith("P_wiki_") or (
            self.doc.mode == "reader-check" and spec.template_id == "P_repeated_tool_no_contrast"
        ):
            # These judgments depend on evidence beyond the selected paragraph.
            ctx["section"] = self.section_digest
        if self.doc.mode == "math-review" or spec.template_id == "P_tool_introduction":
            ctx["advisory_input"] = self.section_digest
        if spec.template_id == "P_register_shorthand":
            ctx["lexicon"] = self.effective_lexicon
        elif spec.template_id == "B_definition_rationale":
            ctx["next_motivation_p"] = self._next_motivation_p_for_b(spec.block_id)
        payload: dict[str, Any] = {
            "schema_version": CACHE_SCHEMA_VERSION,
            "model": model,
            "mode": self.doc.mode,
            "template_id": spec.template_id,
            "group": spec.group,
            "qtype": spec.qtype,
            "instructions": _canonicalize_block_refs(spec.instructions, spec.block_id),
            "criteria": _canonicalize_block_refs(spec.criteria, spec.block_id),
            "context": ctx,
        }
        if spec.multimodal_only:
            payload["multimodal"] = self.multimodal_context_for_block(spec.block_id)

        canonical = json.dumps(
            payload,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        )
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def compute_question_cache_key(
    doc: ParsedDocument,
    spec: QuestionSpec,
    *,
    model: str = DEFAULT_DECISION_MODEL,
    glossary_text: str | None = None,
    rendered: Any | None = None,
    media_blocks: Sequence[Mapping[str, Any]] | None = None,
) -> str:
    """Compute a deterministic per-question dependency digest `sha256(...)`."""
    index = DocumentDependencyIndex(
        doc,
        glossary_text=glossary_text,
        rendered=rendered,
        media_blocks=media_blocks,
    )
    return index.compute_key(spec, model=model)


def review_packet_digest(payload: Mapping[str, Any]) -> str:
    """Preserve API question and choice order in the identity of a review packet."""
    data = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(data.encode()).hexdigest()


def review_packet_keys(payload: Mapping[str, Any]) -> dict[str, str]:
    digest = review_packet_digest(payload)
    return {
        key: hashlib.sha256(f"{CACHE_SCHEMA_VERSION}:math-review:{digest}:{key}".encode()).hexdigest()
        for key in payload["questions"]
    }


def compute_document_cache_keys(
    doc: ParsedDocument,
    questions: Sequence[QuestionSpec],
    *,
    model: str = DEFAULT_DECISION_MODEL,
    glossary_text: str | None = None,
    rendered: Any | None = None,
    media_blocks: Sequence[Mapping[str, Any]] | None = None,
) -> dict[str, str]:
    """Compute `{question.key: cache_key}` for all questions in `questions`."""
    if not questions:
        return {}
    index = DocumentDependencyIndex(
        doc,
        glossary_text=glossary_text,
        rendered=rendered,
        media_blocks=media_blocks,
    )
    return {spec.key: index.compute_key(spec, model=model) for spec in questions}


class DecisionCache:
    """Zero-daemon SQLite WAL content-addressed cache for `DecisionAnswer` entries."""

    def __init__(self, cache_path: str | Path | None = None) -> None:
        self.cache_path: Path = resolve_cache_path(cache_path)
        self._lock = threading.RLock()
        self._conn: sqlite3.Connection | None = None
        self._ensure_initialized()

    def _get_conn(self) -> sqlite3.Connection:
        if self._conn is None:
            self.cache_path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(
                str(self.cache_path),
                timeout=30.0,
                check_same_thread=False,
            )
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA synchronous=NORMAL;")
            conn.execute("PRAGMA busy_timeout=30000;")
            self._conn = conn
        return self._conn

    def _ensure_initialized(self) -> None:
        with self._lock:
            conn = self._get_conn()
            with conn:
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS decision_cache (
                        cache_key TEXT PRIMARY KEY,
                        schema_version TEXT NOT NULL,
                        template_id TEXT NOT NULL,
                        model TEXT NOT NULL,
                        answer_json TEXT NOT NULL,
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL,
                        hit_count INTEGER NOT NULL DEFAULT 0
                    )
                    """
                )
                conn.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_decision_cache_template_model
                        ON decision_cache(template_id, model)
                    """
                )

    def get_many(self, keys: dict[str, str]) -> dict[str, DecisionAnswer]:
        """Atomically fetch cached answers for `{question_key: cache_key}` and increment `hit_count`."""
        if not keys:
            return {}

        unique_ckeys = list(dict.fromkeys(keys.values()))
        raw_by_ckey: dict[str, str] = {}

        with self._lock:
            conn = self._get_conn()
            with conn:
                for start in range(0, len(unique_ckeys), _SQLITE_CHUNK_SIZE):
                    chunk = unique_ckeys[start : start + _SQLITE_CHUNK_SIZE]
                    placeholders = ",".join("?" for _ in chunk)
                    rows = conn.execute(
                        f"SELECT cache_key, answer_json FROM decision_cache WHERE cache_key IN ({placeholders})",
                        chunk,
                    ).fetchall()
                    for ckey, ans_json in rows:
                        raw_by_ckey[str(ckey)] = str(ans_json)

                if not raw_by_ckey:
                    return {}

                hit_counts: dict[str, int] = {}
                results: dict[str, DecisionAnswer] = {}
                for q_key, c_key in keys.items():
                    ans_json = raw_by_ckey.get(c_key)
                    if ans_json is None:
                        continue
                    ans = DecisionAnswer.model_validate_json(ans_json)
                    if ans.key != q_key:
                        ans = ans.model_copy(update={"key": q_key})
                    results[q_key] = ans
                    hit_counts[c_key] = hit_counts.get(c_key, 0) + 1

                if hit_counts:
                    conn.executemany(
                        "UPDATE decision_cache SET hit_count = hit_count + ? WHERE cache_key = ?",
                        [(inc, ck) for ck, inc in hit_counts.items()],
                    )
                return results

    def put_many(
        self,
        entries: Sequence[tuple[str, str, str, DecisionAnswer]],
    ) -> None:
        """Atomically upsert `(cache_key, template_id, model, DecisionAnswer)` tuples."""
        if not entries:
            return

        now_iso = datetime.now(timezone.utc).isoformat()
        rows = [
            (
                str(cache_key),
                CACHE_SCHEMA_VERSION,
                str(template_id),
                str(model),
                answer.model_dump_json(),
                now_iso,
                now_iso,
            )
            for cache_key, template_id, model, answer in entries
        ]

        with self._lock:
            conn = self._get_conn()
            with conn:
                conn.executemany(
                    """
                    INSERT INTO decision_cache (
                        cache_key,
                        schema_version,
                        template_id,
                        model,
                        answer_json,
                        created_at,
                        updated_at,
                        hit_count
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, 0)
                    ON CONFLICT(cache_key) DO UPDATE SET
                        schema_version = excluded.schema_version,
                        template_id = excluded.template_id,
                        model = excluded.model,
                        answer_json = excluded.answer_json,
                        updated_at = excluded.updated_at
                    """,
                    rows,
                )

    def count(self) -> int:
        """Return total cached rows stored in SQLite."""
        with self._lock:
            conn = self._get_conn()
            row = conn.execute("SELECT COUNT(*) FROM decision_cache").fetchone()
            return int(row[0]) if row else 0

    def journal_mode(self) -> str:
        """Return active SQLite journal_mode (for WAL verification)."""
        with self._lock:
            conn = self._get_conn()
            row = conn.execute("PRAGMA journal_mode;").fetchone()
            return str(row[0]).lower() if row else ""

    def clear(self) -> None:
        """Delete all cached entries inside SQLite."""
        with self._lock:
            conn = self._get_conn()
            with conn:
                conn.execute("DELETE FROM decision_cache")

    def close(self) -> None:
        """Close underlying SQLite connection cleanly."""
        with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None

    def __enter__(self) -> DecisionCache:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()


__all__ = [
    "CACHE_SCHEMA_VERSION",
    "DEFAULT_CACHE_DIR",
    "DEFAULT_CACHE_FILENAME",
    "DEFAULT_CACHE_PATH",
    "DecisionCache",
    "DocumentDependencyIndex",
    "ENV_CACHE_DIR",
    "ENV_NO_CACHE",
    "compute_document_cache_keys",
    "compute_question_cache_key",
    "is_cache_disabled_by_env",
    "resolve_cache_path",
    "resolve_decision_cache",
]
