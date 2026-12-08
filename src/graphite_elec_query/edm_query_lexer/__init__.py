"""Query lexer public facade for EDM graphite search strings."""

from .contracts import (
    AlignedToken,
    LexedQuery,
    LexerError,
    QuerySpan,
    ZERO_WIDTH_CHARS,
)
from .service import EdmQueryLexerService, clean_and_align

__all__ = [
    "AlignedToken",
    "EdmQueryLexerService",
    "LexedQuery",
    "LexerError",
    "QuerySpan",
    "ZERO_WIDTH_CHARS",
    "clean_and_align",
]
