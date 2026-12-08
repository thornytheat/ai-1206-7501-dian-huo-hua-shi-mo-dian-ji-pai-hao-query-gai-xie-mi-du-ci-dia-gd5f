"""Data contracts and offset definitions for EDM query lexical analysis."""

from __future__ import annotations

from dataclasses import dataclass, field


ZERO_WIDTH_CHARS: frozenset[str] = frozenset(
    {
        "\ufeff",  # UTF-8 BOM
        "\u200b",  # Zero-width space
        "\u200c",  # Zero-width non-joiner
        "\u200d",  # Zero-width joiner
        "\u2060",  # Word joiner
        "\u00ad",  # Soft hyphen
    }
)


class LexerError(ValueError):
    """Raised when query lexical parsing encounters invalid structural inputs."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True)
class QuerySpan:
    """Exact character and UTF-8 byte offsets in the unmodified raw input string."""

    char_start: int
    char_end: int
    byte_start: int
    byte_end: int

    def slice_chars(self, raw_text: str) -> str:
        """Return exact original character slice."""
        return raw_text[self.char_start : self.char_end]

    def slice_bytes(self, raw_bytes: bytes) -> str:
        """Return exact original UTF-8 byte slice decoded back to str."""
        return raw_bytes[self.byte_start : self.byte_end].decode("utf-8")

    def to_dict(self) -> dict[str, int]:
        return {
            "char_start": self.char_start,
            "char_end": self.char_end,
            "byte_start": self.byte_start,
            "byte_end": self.byte_end,
        }


@dataclass(frozen=True)
class AlignedToken:
    """Normalized query token bound to its original character and byte offsets."""

    token: str
    raw_fragment: str
    token_kind: str
    span: QuerySpan

    def to_dict(self) -> dict[str, object]:
        return {
            "token": self.token,
            "raw_fragment": self.raw_fragment,
            "token_kind": self.token_kind,
            "span": self.span.to_dict(),
        }


@dataclass(frozen=True)
class LexedQuery:
    """Complete lexing result preserving raw input, cleaned string, and aligned tokens."""

    raw_text: str
    raw_byte_length: int
    normalized_text: str
    stripped_bom: bool
    stripped_zero_width_count: int
    emoji_or_non_bmp_count: int
    tokens: tuple[AlignedToken, ...] = field(default_factory=tuple)
    warnings: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, object]:
        return {
            "raw_text": self.raw_text,
            "raw_byte_length": self.raw_byte_length,
            "normalized_text": self.normalized_text,
            "stripped_bom": self.stripped_bom,
            "stripped_zero_width_count": self.stripped_zero_width_count,
            "emoji_or_non_bmp_count": self.emoji_or_non_bmp_count,
            "tokens": [t.to_dict() for t in self.tokens],
            "warnings": list(self.warnings),
        }
