"""Hash-chained SQLite WAL receipt ledger with config_hash cache and atomic fsync export."""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
import uuid
from datetime import datetime, timezone
from pathlib import Path

from graphite_elec_query.wal_vault_db import WalVaultDB

from .contracts import (
    ChainVerificationResult,
    GENESIS_HASH,
    LedgerExportError,
    LedgerReceipt,
)


def compute_entry_hash(
    *,
    receipt_id: str,
    query_id: str,
    edition_id: str,
    config_hash: str,
    route_bucket: str,
    prev_hash: str,
    payload: dict[str, object],
    created_at_utc: str,
) -> str:
    """Compute canonical SHA-256 hash over receipt fields and previous link hash."""
    canonical = json.dumps(
        {
            "receipt_id": receipt_id,
            "query_id": query_id,
            "edition_id": edition_id,
            "config_hash": config_hash,
            "route_bucket": route_bucket,
            "prev_hash": prev_hash,
            "payload": payload,
            "created_at_utc": created_at_utc,
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def atomic_write_json(target_path: str | Path, data: object) -> Path:
    """Write JSON atomically via temp file + flush + os.fsync + os.replace."""
    target = Path(target_path)
    parent = target.parent
    try:
        if parent.exists() and not parent.is_dir():
            raise NotADirectoryError(f"Export parent path is a regular file: {parent}")
        parent.mkdir(parents=True, exist_ok=True)
        if target.exists() and target.is_dir():
            raise IsADirectoryError(f"Export target path is a directory: {target}")
    except OSError as exc:
        raise LedgerExportError("ERR_EXPORT_PATH_UNWRITABLE", str(exc)) from exc

    serialized = json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    tmp_path: Path | None = None
    try:
        fd, raw_tmp = tempfile.mkstemp(prefix=".ledger_", suffix=".tmp", dir=str(parent))
        tmp_path = Path(raw_tmp)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(serialized)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, target)
    except OSError as exc:
        if tmp_path is not None and tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
        raise LedgerExportError("ERR_ATOMIC_EXPORT_FAILED", str(exc)) from exc
    return target


class EdmRewriteLedgerService:
    """Persists SHA-256 hash-chained rewrite receipts and caches lookups by config_hash."""

    def __init__(self, db: WalVaultDB) -> None:
        self.db = db
        self._cache: dict[tuple[str, int], list[LedgerReceipt]] = {}
        self.cache_hits = 0
        self.cache_misses = 0

    def invalidate_cache(self, old_config_hash: str | None = None) -> int:
        """Invalidate receipt query cache when dictionary edition config_hash changes."""
        if old_config_hash is None:
            removed = len(self._cache)
            self._cache.clear()
            return removed
        stale_keys = [k for k in self._cache if k[0] == old_config_hash]
        for k in stale_keys:
            del self._cache[k]
        return len(stale_keys)

    def cache_size(self) -> int:
        return len(self._cache)

    def find_receipt_by_query(self, query_id: str) -> LedgerReceipt | None:
        """Return the existing receipt for a query_id, enabling idempotent publish retries."""
        row = self.db.fetch_one(
            "SELECT * FROM rewrite_receipts WHERE query_id = ? ORDER BY seq_no ASC LIMIT 1",
            (query_id,),
        )
        if row is None:
            return None
        return self._row_to_receipt(row)

    def append_receipt(
        self,
        *,
        query_id: str,
        edition_id: str,
        config_hash: str,
        route_bucket: str,
        payload: dict[str, object],
        created_at_utc: str | None = None,
        idempotent: bool = False,
    ) -> LedgerReceipt:
        """Append a tamper-evident receipt inside a BEGIN IMMEDIATE WAL transaction.

        When ``idempotent`` is True, a retry carrying an already-recorded query_id returns the
        original receipt instead of appending a duplicate ledger entry.
        """
        if idempotent:
            existing = self.find_receipt_by_query(query_id)
            if existing is not None:
                return existing
        ts = created_at_utc or datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        receipt_id = f"rcpt-{uuid.uuid4().hex[:16]}"
        payload_json = json.dumps(payload, ensure_ascii=False, sort_keys=True)

        with self.db.begin_immediate() as conn:
            last_row = conn.execute(
                "SELECT entry_hash FROM rewrite_receipts ORDER BY seq_no DESC LIMIT 1"
            ).fetchone()
            prev_hash = str(last_row["entry_hash"]) if last_row is not None else GENESIS_HASH
            entry_hash = compute_entry_hash(
                receipt_id=receipt_id,
                query_id=query_id,
                edition_id=edition_id,
                config_hash=config_hash,
                route_bucket=route_bucket,
                prev_hash=prev_hash,
                payload=payload,
                created_at_utc=ts,
            )
            cur = conn.execute(
                """
                INSERT INTO rewrite_receipts (
                    receipt_id, query_id, edition_id, config_hash,
                    route_bucket, prev_hash, entry_hash, payload_json, created_at_utc
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    receipt_id,
                    query_id,
                    edition_id,
                    config_hash,
                    route_bucket,
                    prev_hash,
                    entry_hash,
                    payload_json,
                    ts,
                ),
            )
            seq_no = int(cur.lastrowid)

        self.invalidate_cache(config_hash)
        return LedgerReceipt(
            seq_no=seq_no,
            receipt_id=receipt_id,
            query_id=query_id,
            edition_id=edition_id,
            config_hash=config_hash,
            route_bucket=route_bucket,
            prev_hash=prev_hash,
            entry_hash=entry_hash,
            payload=dict(payload),
            created_at_utc=ts,
        )

    def list_receipts(
        self,
        *,
        config_hash: str | None = None,
        limit: int = 50,
    ) -> tuple[list[LedgerReceipt], bool]:
        """Return recent receipts, using config_hash-keyed cache when filtering by active config_hash."""
        eff_limit = max(1, min(500, int(limit)))
        if config_hash is not None:
            key = (config_hash, eff_limit)
            cached = self._cache.get(key)
            if cached is not None:
                self.cache_hits += 1
                return list(cached), True
            self.cache_misses += 1
            rows = self.db.fetch_all(
                "SELECT * FROM rewrite_receipts WHERE config_hash = ? ORDER BY seq_no DESC LIMIT ?",
                (config_hash, eff_limit),
            )
            receipts = [self._row_to_receipt(r) for r in rows]
            self._cache[key] = receipts
            return list(receipts), False

        rows = self.db.fetch_all(
            "SELECT * FROM rewrite_receipts ORDER BY seq_no DESC LIMIT ?",
            (eff_limit,),
        )
        return [self._row_to_receipt(r) for r in rows], False

    def verify_chain(self) -> ChainVerificationResult:
        """Recompute every SHA-256 link in order to detect payload tampering or broken prev_hash."""
        rows = self.db.fetch_all("SELECT * FROM rewrite_receipts ORDER BY seq_no ASC")
        expected_prev = GENESIS_HASH
        for row in rows:
            seq_no = int(row["seq_no"])
            if str(row["prev_hash"]) != expected_prev:
                return ChainVerificationResult(
                    valid=False,
                    checked_count=seq_no,
                    broken_seq_no=seq_no,
                    reason_code="CHAIN_PREV_HASH_MISMATCH",
                    details=(f"seq_no={seq_no} expected prev_hash={expected_prev}, got {row['prev_hash']}",),
                )
            payload = json.loads(str(row["payload_json"]))
            recomputed = compute_entry_hash(
                receipt_id=str(row["receipt_id"]),
                query_id=str(row["query_id"]),
                edition_id=str(row["edition_id"]),
                config_hash=str(row["config_hash"]),
                route_bucket=str(row["route_bucket"]),
                prev_hash=expected_prev,
                payload=payload,
                created_at_utc=str(row["created_at_utc"]),
            )
            if recomputed != str(row["entry_hash"]):
                return ChainVerificationResult(
                    valid=False,
                    checked_count=seq_no,
                    broken_seq_no=seq_no,
                    reason_code="CHAIN_TAMPER_DETECTED",
                    details=(f"seq_no={seq_no} entry_hash mismatch after payload recomputation",),
                )
            expected_prev = recomputed

        return ChainVerificationResult(
            valid=True,
            checked_count=len(rows),
            broken_seq_no=None,
            reason_code="CHAIN_VALID",
            details=(),
        )

    def export_receipts_atomic(self, target_path: str | Path) -> dict[str, object]:
        """Verify chain integrity and export all receipts atomically to JSON."""
        verification = self.verify_chain()
        receipts, _ = self.list_receipts(limit=500)
        bundle = {
            "exported_at_utc": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
            "verification": verification.to_dict(),
            "receipt_count": len(receipts),
            "receipts": [r.to_dict() for r in reversed(receipts)],
        }
        written = atomic_write_json(target_path, bundle)
        return {
            "path": str(written),
            "receipt_count": len(receipts),
            "chain_valid": verification.valid,
        }

    @staticmethod
    def _row_to_receipt(row: dict[str, object]) -> LedgerReceipt:
        return LedgerReceipt(
            seq_no=int(row["seq_no"]),
            receipt_id=str(row["receipt_id"]),
            query_id=str(row["query_id"]),
            edition_id=str(row["edition_id"]),
            config_hash=str(row["config_hash"]),
            route_bucket=str(row["route_bucket"]),
            prev_hash=str(row["prev_hash"]),
            entry_hash=str(row["entry_hash"]),
            payload=json.loads(str(row["payload_json"])),
            created_at_utc=str(row["created_at_utc"]),
        )
