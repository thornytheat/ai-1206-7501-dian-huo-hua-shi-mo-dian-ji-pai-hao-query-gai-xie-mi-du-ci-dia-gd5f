"""Query cleaning, NFKC folding, and exact character + UTF-8 byte offset alignment."""

from __future__ import annotations

import re
import unicodedata

from .contracts import (
    AlignedToken,
    LexedQuery,
    LexerError,
    QuerySpan,
    ZERO_WIDTH_CHARS,
)


_UNIT_RE = re.compile(r"^\d+(?:\.\d+)?(?:um|μm|mm|g/cm3|g/cc|kg/m3|uω·m|μω·m|mω·cm|hsd)$", re.I)
_GRADE_RE = re.compile(r"^[a-z]{1,6}-?\d{1,4}(?:-[a-z0-9]+)?$", re.I)


def _is_emoji_or_symbol(ch: str) -> bool:
    code = ord(ch)
    if code >= 0x1F000:
        return True
    cat = unicodedata.category(ch)
    return cat in {"So"} and ch not in {"μ", "Ω", "·", "°"}


def _is_combining_mark(ch: str) -> bool:
    return unicodedata.category(ch) in {"Mn", "Mc", "Me"}


def _normalize_char(ch: str) -> str:
    if ch in ZERO_WIDTH_CHARS or _is_emoji_or_symbol(ch):
        return ""
    if ch in {"\u3000", "\t", "\r", "\n"}:
        return " "
    if ch in {"|", "｜", "、", ",", "，"}:
        return " "
    nfkc = unicodedata.normalize("NFKC", ch)
    if nfkc == "μ":
        return "u"
    if nfkc == "Ω":
        return "Ω"
    if nfkc == "³":
        return "3"
    return nfkc


def _classify_token(token: str) -> str:
    lowered = token.lower()
    if _UNIT_RE.match(lowered):
        return "PHYSICAL_SPEC"
    if _GRADE_RE.match(token):
        return "GRADE_CODE"
    if re.search(r"[\u4e00-\u9fff]", token):
        return "WORKSHOP_TERM"
    if re.fullmatch(r"\d+(?:\.\d+)?", token):
        return "NUMERIC"
    return "TERM"


def clean_and_align(raw_text: str) -> LexedQuery:
    """Clean BOM/zero-width/fullwidth noise while tracking exact raw char and UTF-8 byte spans."""
    if not isinstance(raw_text, str):
        raise LexerError("ERR_INVALID_QUERY_TYPE", "Query input must be a string")

    raw_bytes = raw_text.encode("utf-8")
    stripped_bom = raw_text.startswith("\ufeff")
    zero_width_count = 0
    emoji_count = 0

    # Precompute cumulative UTF-8 byte offsets for every character index [0..len(raw_text)]
    char_to_byte: list[int] = [0] * (len(raw_text) + 1)
    running_byte = 0
    for idx, ch in enumerate(raw_text):
        char_to_byte[idx] = running_byte
        running_byte += len(ch.encode("utf-8"))
    char_to_byte[len(raw_text)] = running_byte

    # Build cleaned character stream where each kept cleaned char maps to [orig_start, orig_end)
    cleaned_chars: list[str] = []
    orig_ranges: list[tuple[int, int]] = []

    idx = 0
    n = len(raw_text)
    if stripped_bom:
        idx = 1
    while idx < n:
        ch = raw_text[idx]
        if ch in ZERO_WIDTH_CHARS:
            zero_width_count += 1
            idx += 1
            continue
        if _is_emoji_or_symbol(ch):
            emoji_count += 1
            idx += 1
            continue

        # Attach trailing combining marks or zero-width chars inside a base character cluster
        cluster_end = idx + 1
        while cluster_end < n and _is_combining_mark(raw_text[cluster_end]):
            cluster_end += 1

        norm = _normalize_char(ch)
        if not norm:
            idx = cluster_end
            continue

        for sub_ch in norm:
            cleaned_chars.append(sub_ch)
            orig_ranges.append((idx, cluster_end))
        idx = cluster_end

    cleaned_raw = "".join(cleaned_chars)

    # Collapse spaces and extract token spans cleanly, preserving exact original span boundaries
    tokens: list[AlignedToken] = []
    normalized_parts: list[str] = []
    pos = 0
    m = len(cleaned_raw)
    while pos < m:
        if cleaned_raw[pos].isspace():
            pos += 1
            continue
        end = pos
        while end < m and not cleaned_raw[end].isspace():
            end += 1

        # Split CJK/ASCII boundaries unless connected by digits/units like 4微米
        sub_spans = _split_mixed_segment(cleaned_raw, pos, end)
        for s_start, s_end in sub_spans:
            tok_text = cleaned_raw[s_start:s_end]
            orig_c_start = orig_ranges[s_start][0]
            orig_c_end = orig_ranges[s_end - 1][1]
            span = QuerySpan(
                char_start=orig_c_start,
                char_end=orig_c_end,
                byte_start=char_to_byte[orig_c_start],
                byte_end=char_to_byte[orig_c_end],
            )
            raw_frag = raw_text[orig_c_start:orig_c_end]
            canon_tok = _canonicalize_token(tok_text)
            normalized_parts.append(canon_tok)
            tokens.append(
                AlignedToken(
                    token=canon_tok,
                    raw_fragment=raw_frag,
                    token_kind=_classify_token(canon_tok),
                    span=span,
                )
            )
        pos = end

    warnings: list[str] = []
    if stripped_bom:
        warnings.append("WARN_BOM_STRIPPED")
    if zero_width_count > 0:
        warnings.append("WARN_ZERO_WIDTH_STRIPPED")
    if emoji_count > 0:
        warnings.append("WARN_EMOJI_STRIPPED")
    if not tokens:
        warnings.append("WARN_EMPTY_TOKENS")

    return LexedQuery(
        raw_text=raw_text,
        raw_byte_length=len(raw_bytes),
        normalized_text=" ".join(normalized_parts),
        stripped_bom=stripped_bom,
        stripped_zero_width_count=zero_width_count,
        emoji_or_non_bmp_count=emoji_count,
        tokens=tuple(tokens),
        warnings=tuple(warnings),
    )


def _split_mixed_segment(text: str, start: int, end: int) -> list[tuple[int, int]]:
    """Keep grade codes (ISO-63) and numeric specs (3.5um, 1.81g/cm3) intact while splitting slash delimiters."""
    segment = text[start:end]
    if _UNIT_RE.match(segment) or _GRADE_RE.match(segment):
        return [(start, end)]
    if "/" in segment and not re.search(r"(?:g/cm3|g/cc|kg/m3)$", segment, re.I):
        parts: list[tuple[int, int]] = []
        cur = start
        while cur < end:
            slash_idx = text.find("/", cur, end)
            if slash_idx == -1:
                if cur < end:
                    parts.append((cur, end))
                break
            if slash_idx > cur:
                parts.append((cur, slash_idx))
            cur = slash_idx + 1
        return parts
    return [(start, end)]


def _canonicalize_token(token: str) -> str:
    if re.fullmatch(r"[A-Za-z0-9._-]+", token):
        return token.upper() if re.search(r"[A-Za-z]", token) and not _UNIT_RE.match(token) else token
    return token


class EdmQueryLexerService:
    """Stateless lexical service turning noisy EDM queries into byte-aligned tokens."""

    def lex(self, raw_query: str) -> LexedQuery:
        return clean_and_align(raw_query)

    def extract_grade_candidates(self, lexed: LexedQuery) -> list[str]:
        candidates: list[str] = []
        seen: set[str] = set()
        for tok in lexed.tokens:
            if tok.token_kind in {"GRADE_CODE", "WORKSHOP_TERM", "TERM"}:
                key = tok.token
                if key not in seen:
                    seen.add(key)
                    candidates.append(key)
        return candidates
