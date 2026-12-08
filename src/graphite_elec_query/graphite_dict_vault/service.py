"""Dictionary edition lifecycle (publish/canary/rollback) with optimistic lock and broadcast."""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone

from graphite_elec_query.discharge_compat_gate.service import (
    DischargeCompatGateService,
    build_half_open_window,
    check_window_overlaps,
)
from graphite_elec_query.edm_rewrite_ledger.service import EdmRewriteLedgerService
from graphite_elec_query.graphite_alias_dag.service import GraphiteAliasDagService
from graphite_elec_query.wal_vault_db import StaleEditionError, WalVaultDB

from .contracts import (
    ActiveEditionState,
    DictionaryEdition,
    EditionValidationError,
    InvalidationBroadcast,
    RouteDecision,
)


def compute_edition_hash(
    grades: list[dict[str, object]],
    alias_edges: list[dict[str, object]],
    effective_start_utc: str,
    effective_end_utc: str,
) -> str:
    """Compute deterministic SHA-256 config_hash over dictionary content and effective window."""
    canonical = json.dumps(
        {
            "grades": sorted(grades, key=lambda g: str(g.get("grade_code", ""))),
            "alias_edges": sorted(
                alias_edges,
                key=lambda e: (str(e.get("source", "")), str(e.get("target", "")), str(e.get("relation", ""))),
            ),
            "effective_start_utc": effective_start_utc,
            "effective_end_utc": effective_end_utc,
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]


def deterministic_canary_bucket(routing_key: str, salt: str = "graphite-edm-canary-v1") -> int:
    """Map routing_key deterministically to [0, 99] via SHA-256."""
    digest = hashlib.sha256(f"{salt}:{routing_key}".encode("utf-8")).digest()
    return int.from_bytes(digest[:4], "big") % 100


class GraphiteDictVaultService:
    """SQLite WAL edition vault enforcing optimistic locking and downstream cache invalidation."""

    def __init__(
        self,
        db: WalVaultDB,
        *,
        alias_dag: GraphiteAliasDagService | None = None,
        compat_gate: DischargeCompatGateService | None = None,
        rewrite_ledger: EdmRewriteLedgerService | None = None,
    ) -> None:
        self.db = db
        self._alias_dag = alias_dag
        self._compat_gate = compat_gate
        self._rewrite_ledger = rewrite_ledger
        self.last_broadcast: InvalidationBroadcast | None = None

    def attach_subscribers(
        self,
        *,
        alias_dag: GraphiteAliasDagService | None = None,
        compat_gate: DischargeCompatGateService | None = None,
        rewrite_ledger: EdmRewriteLedgerService | None = None,
    ) -> None:
        if alias_dag is not None:
            self._alias_dag = alias_dag
        if compat_gate is not None:
            self._compat_gate = compat_gate
        if rewrite_ledger is not None:
            self._rewrite_ledger = rewrite_ledger

    def _broadcast_invalidation(
        self,
        old_config_hash: str | None,
        new_config_hash: str,
    ) -> InvalidationBroadcast:
        purged: dict[str, int] = {}
        if self._alias_dag is not None:
            purged["graphite_alias_dag"] = self._alias_dag.invalidate_cache(old_config_hash)
        if self._compat_gate is not None:
            purged["discharge_compat_gate"] = self._compat_gate.invalidate_cache(old_config_hash)
        if self._rewrite_ledger is not None:
            purged["edm_rewrite_ledger"] = self._rewrite_ledger.invalidate_cache(old_config_hash)
        broadcast = InvalidationBroadcast(
            old_config_hash=old_config_hash,
            new_config_hash=new_config_hash,
            purged_counts=purged,
        )
        self.last_broadcast = broadcast
        return broadcast

    def seed_if_empty(self, seed_payload: dict[str, object]) -> DictionaryEdition:
        """Bootstrap initial seed edition atomically if active state does not exist yet."""
        existing = self.get_active_state()
        if existing is not None:
            edition = self.get_edition(existing.active_edition_id)
            if edition is not None:
                return edition

        edition_id = str(seed_payload.get("edition_id") or "ed-seed-v1")
        start_utc = str(seed_payload.get("effective_start_utc") or "2026-12-01T00:00:00Z")
        end_utc = str(seed_payload.get("effective_end_utc") or "2027-06-01T00:00:00Z")
        grades = list(seed_payload.get("grades") or [])
        edges = list(seed_payload.get("alias_edges") or [])
        build_half_open_window(edition_id, start_utc, end_utc)

        cfg_hash = compute_edition_hash(grades, edges, start_utc, end_utc)
        ts = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        body = json.dumps({"grades": grades, "alias_edges": edges}, ensure_ascii=False, sort_keys=True)

        with self.db.begin_immediate() as conn:
            row = conn.execute("SELECT active_edition_id FROM active_edition_state WHERE singleton_id = 1").fetchone()
            if row is None:
                conn.execute(
                    """
                    INSERT OR REPLACE INTO dictionary_editions (
                        edition_id, version_seq, config_hash, effective_start_utc,
                        effective_end_utc, payload_json, status, created_at_utc
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (edition_id, 1, cfg_hash, start_utc, end_utc, body, "ACTIVE", ts),
                )
                conn.execute(
                    """
                    INSERT INTO active_edition_state (
                        singleton_id, active_edition_id, version_seq, config_hash,
                        canary_edition_id, canary_percent, updated_at_utc
                    ) VALUES (1, ?, 1, ?, NULL, 0, ?)
                    """,
                    (edition_id, cfg_hash, ts),
                )
        return self.get_edition(edition_id)  # type: ignore[return-value]

    def publish_edition(
        self,
        *,
        edition_id: str,
        expected_version: int,
        grades: list[dict[str, object]],
        alias_edges: list[dict[str, object]],
        effective_start_utc: str,
        effective_end_utc: str,
        activate: bool = True,
        allow_window_overlap: bool = True,
    ) -> tuple[DictionaryEdition, InvalidationBroadcast | None]:
        """Publish a new dictionary edition under SQLite BEGIN IMMEDIATE optimistic lock."""
        if not edition_id or not edition_id.strip():
            raise EditionValidationError("ERR_EMPTY_EDITION_ID", "edition_id must be non-empty")
        cand_window = build_half_open_window(edition_id, effective_start_utc, effective_end_utc)
        if not grades:
            raise EditionValidationError("ERR_EMPTY_GRADES", "Dictionary edition must define at least one grade")

        cfg_hash = compute_edition_hash(grades, alias_edges, effective_start_utc, effective_end_utc)
        ts = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        body = json.dumps({"grades": grades, "alias_edges": alias_edges}, ensure_ascii=False, sort_keys=True)
        old_hash: str | None = None

        with self.db.begin_immediate() as conn:
            state_row = conn.execute(
                "SELECT * FROM active_edition_state WHERE singleton_id = 1"
            ).fetchone()
            current_ver = int(state_row["version_seq"]) if state_row is not None else 0
            if expected_version != current_ver:
                raise StaleEditionError(expected_version, current_ver, edition_id)

            if not allow_window_overlap:
                existing_rows = conn.execute(
                    "SELECT edition_id, effective_start_utc, effective_end_utc FROM dictionary_editions WHERE status IN ('ACTIVE', 'CANARY')"
                ).fetchall()
                windows = [cand_window]
                for r in existing_rows:
                    if str(r["edition_id"]) != edition_id:
                        windows.append(
                            build_half_open_window(
                                str(r["edition_id"]),
                                str(r["effective_start_utc"]),
                                str(r["effective_end_utc"]),
                            )
                        )
                conflicts = check_window_overlaps(windows)
                if conflicts:
                    raise EditionValidationError(
                        "ERR_EDITION_WINDOW_OVERLAP",
                        f"Effective window overlaps active/canary edition: {', '.join(conflicts)}",
                    )

            new_ver = current_ver + 1
            status = "ACTIVE" if activate else "STAGED"
            conn.execute(
                """
                INSERT INTO dictionary_editions (
                    edition_id, version_seq, config_hash, effective_start_utc,
                    effective_end_utc, payload_json, status, created_at_utc
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    edition_id,
                    new_ver,
                    cfg_hash,
                    effective_start_utc,
                    effective_end_utc,
                    body,
                    status,
                    ts,
                ),
            )

            if activate:
                if state_row is not None:
                    old_hash = str(state_row["config_hash"])
                    conn.execute(
                        "UPDATE dictionary_editions SET status = 'SUPERSEDED' WHERE edition_id = ? AND edition_id != ?",
                        (str(state_row["active_edition_id"]), edition_id),
                    )
                    conn.execute(
                        """
                        UPDATE active_edition_state
                        SET active_edition_id = ?, version_seq = ?, config_hash = ?,
                            canary_edition_id = NULL, canary_percent = 0, updated_at_utc = ?
                        WHERE singleton_id = 1
                        """,
                        (edition_id, new_ver, cfg_hash, ts),
                    )
                else:
                    conn.execute(
                        """
                        INSERT INTO active_edition_state (
                            singleton_id, active_edition_id, version_seq, config_hash,
                            canary_edition_id, canary_percent, updated_at_utc
                        ) VALUES (1, ?, ?, ?, NULL, 0, ?)
                        """,
                        (edition_id, new_ver, cfg_hash, ts),
                    )

        broadcast = self._broadcast_invalidation(old_hash, cfg_hash) if activate else None
        edition = self.get_edition(edition_id)
        return edition, broadcast  # type: ignore[return-value]

    def set_canary(
        self,
        *,
        canary_edition_id: str,
        canary_percent: int,
        expected_version: int,
    ) -> tuple[ActiveEditionState, InvalidationBroadcast]:
        """Configure deterministic canary routing for a staged dictionary edition."""
        pct = int(canary_percent)
        if pct < 0 or pct > 100:
            raise EditionValidationError("ERR_INVALID_CANARY_PERCENT", "canary_percent must be within [0, 100]")
        ts = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")

        with self.db.begin_immediate() as conn:
            state_row = conn.execute(
                "SELECT * FROM active_edition_state WHERE singleton_id = 1"
            ).fetchone()
            if state_row is None:
                raise EditionValidationError("ERR_NO_ACTIVE_EDITION", "No active edition initialized")
            current_ver = int(state_row["version_seq"])
            if expected_version != current_ver:
                raise StaleEditionError(expected_version, current_ver, canary_edition_id)

            target_row = conn.execute(
                "SELECT * FROM dictionary_editions WHERE edition_id = ?",
                (canary_edition_id,),
            ).fetchone()
            if target_row is None:
                raise EditionValidationError("ERR_EDITION_NOT_FOUND", f"Canary edition not found: {canary_edition_id}")

            new_ver = current_ver + 1
            old_hash = str(state_row["config_hash"])
            canary_hash = str(target_row["config_hash"])
            conn.execute(
                "UPDATE dictionary_editions SET status = 'CANARY' WHERE edition_id = ?",
                (canary_edition_id,),
            )
            conn.execute(
                """
                UPDATE active_edition_state
                SET version_seq = ?, canary_edition_id = ?, canary_percent = ?, updated_at_utc = ?
                WHERE singleton_id = 1
                """,
                (new_ver, canary_edition_id if pct > 0 else None, pct, ts),
            )

        broadcast = self._broadcast_invalidation(old_hash, canary_hash)
        return self.get_active_state(), broadcast  # type: ignore[return-value]

    def rollback_edition(
        self,
        *,
        target_edition_id: str,
        expected_version: int,
    ) -> tuple[ActiveEditionState, InvalidationBroadcast]:
        """Atomically roll back active edition to a prior edition and broadcast cache invalidation."""
        ts = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        with self.db.begin_immediate() as conn:
            state_row = conn.execute(
                "SELECT * FROM active_edition_state WHERE singleton_id = 1"
            ).fetchone()
            if state_row is None:
                raise EditionValidationError("ERR_NO_ACTIVE_EDITION", "No active edition initialized")
            current_ver = int(state_row["version_seq"])
            if expected_version != current_ver:
                raise StaleEditionError(expected_version, current_ver, target_edition_id)

            target_row = conn.execute(
                "SELECT * FROM dictionary_editions WHERE edition_id = ?",
                (target_edition_id,),
            ).fetchone()
            if target_row is None:
                raise EditionValidationError("ERR_EDITION_NOT_FOUND", f"Rollback target not found: {target_edition_id}")

            old_active = str(state_row["active_edition_id"])
            old_hash = str(state_row["config_hash"])
            target_hash = str(target_row["config_hash"])
            new_ver = current_ver + 1

            if old_active != target_edition_id:
                conn.execute(
                    "UPDATE dictionary_editions SET status = 'ROLLED_BACK' WHERE edition_id = ?",
                    (old_active,),
                )
            conn.execute(
                "UPDATE dictionary_editions SET status = 'ACTIVE' WHERE edition_id = ?",
                (target_edition_id,),
            )
            conn.execute(
                """
                UPDATE active_edition_state
                SET active_edition_id = ?, version_seq = ?, config_hash = ?,
                    canary_edition_id = NULL, canary_percent = 0, updated_at_utc = ?
                WHERE singleton_id = 1
                """,
                (target_edition_id, new_ver, target_hash, ts),
            )

        broadcast = self._broadcast_invalidation(old_hash, target_hash)
        return self.get_active_state(), broadcast  # type: ignore[return-value]

    def route_request(self, routing_key: str) -> RouteDecision:
        """Deterministically route a query request to active or canary dictionary edition."""
        state = self.get_active_state()
        if state is None:
            raise EditionValidationError("ERR_NO_ACTIVE_EDITION", "Vault has no active dictionary edition")
        bucket = deterministic_canary_bucket(routing_key or "default-workshop")
        if state.canary_edition_id and state.canary_percent > 0 and bucket < state.canary_percent:
            canary = self.get_edition(state.canary_edition_id)
            if canary is not None:
                return RouteDecision(
                    routing_key=routing_key,
                    bucket_0_to_99=bucket,
                    selected_edition_id=canary.edition_id,
                    selected_config_hash=canary.config_hash,
                    route_lane="CANARY",
                )
        return RouteDecision(
            routing_key=routing_key,
            bucket_0_to_99=bucket,
            selected_edition_id=state.active_edition_id,
            selected_config_hash=state.config_hash,
            route_lane="PRIMARY",
        )

    def get_active_state(self) -> ActiveEditionState | None:
        row = self.db.fetch_one("SELECT * FROM active_edition_state WHERE singleton_id = 1")
        if row is None:
            return None
        return ActiveEditionState(
            active_edition_id=str(row["active_edition_id"]),
            version_seq=int(row["version_seq"]),
            config_hash=str(row["config_hash"]),
            canary_edition_id=str(row["canary_edition_id"]) if row["canary_edition_id"] else None,
            canary_percent=int(row["canary_percent"]),
            updated_at_utc=str(row["updated_at_utc"]),
        )

    def get_edition(self, edition_id: str) -> DictionaryEdition | None:
        row = self.db.fetch_one(
            "SELECT * FROM dictionary_editions WHERE edition_id = ?",
            (edition_id,),
        )
        if row is None:
            return None
        payload = json.loads(str(row["payload_json"]))
        return DictionaryEdition(
            edition_id=str(row["edition_id"]),
            version_seq=int(row["version_seq"]),
            config_hash=str(row["config_hash"]),
            effective_start_utc=str(row["effective_start_utc"]),
            effective_end_utc=str(row["effective_end_utc"]),
            grades=tuple(payload.get("grades") or []),
            alias_edges=tuple(payload.get("alias_edges") or []),
            status=str(row["status"]),
            created_at_utc=str(row["created_at_utc"]),
        )

    def list_editions(self) -> list[DictionaryEdition]:
        rows = self.db.fetch_all("SELECT edition_id FROM dictionary_editions ORDER BY version_seq ASC")
        result: list[DictionaryEdition] = []
        for r in rows:
            ed = self.get_edition(str(r["edition_id"]))
            if ed is not None:
                result.append(ed)
        return result
