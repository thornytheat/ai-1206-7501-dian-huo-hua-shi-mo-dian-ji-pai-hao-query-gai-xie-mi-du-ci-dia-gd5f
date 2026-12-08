"""Contracts for tamper-evident EDM rewrite audit receipts and atomic JSON exports."""

from __future__ import annotations

from dataclasses import dataclass, field


GENESIS_HASH: str = "0" * 64


class LedgerExportError(RuntimeError):
    """Raised when atomic receipt export or ledger persistence fails."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True)
class LedgerReceipt:
    """Single hash-chained audit receipt persisted for an EDM electrode rewrite."""

    seq_no: int
    receipt_id: str
    query_id: str
    edition_id: str
    config_hash: str
    route_bucket: str
    prev_hash: str
    entry_hash: str
    payload: dict[str, object]
    created_at_utc: str

    def to_dict(self) -> dict[str, object]:
        return {
            "seq_no": self.seq_no,
            "receipt_id": self.receipt_id,
            "query_id": self.query_id,
            "edition_id": self.edition_id,
            "config_hash": self.config_hash,
            "route_bucket": self.route_bucket,
            "prev_hash": self.prev_hash,
            "entry_hash": self.entry_hash,
            "payload": dict(self.payload),
            "created_at_utc": self.created_at_utc,
        }


@dataclass(frozen=True)
class ChainVerificationResult:
    """Verification report across the full SHA-256 hash chain."""

    valid: bool
    checked_count: int
    broken_seq_no: int | None = None
    reason_code: str = "CHAIN_VALID"
    details: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, object]:
        return {
            "valid": self.valid,
            "checked_count": self.checked_count,
            "broken_seq_no": self.broken_seq_no,
            "reason_code": self.reason_code,
            "details": list(self.details),
        }
