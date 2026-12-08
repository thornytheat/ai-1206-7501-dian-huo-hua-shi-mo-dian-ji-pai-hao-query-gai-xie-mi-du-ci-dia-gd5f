"""Canary release arbitration service.

Runs the same batch of workshop queries against both the stable (old) and canary (new)
dictionary editions, compares their actual recommendations, and decides per query whether
traffic may switch to the new edition. Late annotation samples can overturn an earlier
ELIGIBLE verdict; a rolled-back release can never be reopened by a late PASS. Release
creation is idempotent: retrying the same release_id reuses the original receipt and never
appends a duplicate ledger entry.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from datetime import datetime, timezone
from typing import Callable

from graphite_elec_query.wal_vault_db import WalVaultDB

from .contracts import (
    AnnotationSample,
    ArbitrationReport,
    CanaryArbitrationError,
    EditionRecommendation,
    ELIGIBLE,
    FINALIZED,
    HELD_ON_STABLE,
    OPEN,
    QueryDecision,
    QueryProbe,
    REASON_LATE_ANNOTATION_OVERTURN,
    REASON_RECOMMENDATION_DIVERGENCE,
    REASON_RECOMMENDATION_MATCH,
    REASON_ROLLBACK_PREVENTS_REOPEN,
    REASON_SHARED_ALIAS_UNTESTED,
    REVOKED,
    ROLLED_BACK,
    ReleaseScope,
    RoutingOverride,
)


# A recommendation runner receives (edition_id, probe) and returns the actual recommendation
# produced by the full rewrite pipeline for that edition.
RecommendationRunner = Callable[[str, QueryProbe], EditionRecommendation]


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def compute_idempotency_key(release_id: str, stable_edition_id: str, canary_edition_id: str) -> str:
    """Deterministic key so retries of the same publish resolve to the same stored receipt."""
    canonical = json.dumps(
        {
            "release_id": release_id,
            "stable_edition_id": stable_edition_id,
            "canary_edition_id": canary_edition_id,
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def diff_alias_edges(
    stable_edges: tuple[dict[str, object], ...],
    canary_edges: tuple[dict[str, object], ...],
) -> tuple[set[str], set[str], set[str]]:
    """Return (added, removed, changed-weight) alias edge identity signals between editions."""

    def index(edges: tuple[dict[str, object], ...]) -> dict[tuple[str, str, str], float]:
        out: dict[tuple[str, str, str], float] = {}
        for e in edges:
            key = (
                str(e.get("source", "")).strip(),
                str(e.get("target", "")).strip(),
                str(e.get("relation", "EQUIV_GRADE")).strip(),
            )
            out[key] = float(e.get("weight", 0.5))
        return out

    stable_idx = index(stable_edges)
    canary_idx = index(canary_edges)
    added = {f"{s}->{t}({r})" for (s, t, r) in canary_idx.keys() - stable_idx.keys()}
    removed = {f"{s}->{t}({r})" for (s, t, r) in stable_idx.keys() - canary_idx.keys()}
    changed = {
        f"{s}->{t}({r})"
        for (s, t, r) in stable_idx.keys() & canary_idx.keys()
        if abs(stable_idx[(s, t, r)] - canary_idx[(s, t, r)]) > 1e-9
    }
    return added, removed, changed


def _alias_signals_for_query(
    query_text: str,
    seed_terms: tuple[str, ...],
    changed_signals: tuple[str, ...],
) -> tuple[str, ...]:
    """Keep only changed alias edges whose source/target token actually appears in the query."""
    haystack = query_text
    hits: list[str] = []
    for signal in changed_signals:
        # signal shape: "SOURCE->TARGET(RELATION)"
        head = signal.split("(", 1)[0]
        if "->" not in head:
            continue
        source, target = head.split("->", 1)
        if source in haystack or target in haystack or source in seed_terms or target in seed_terms:
            hits.append(signal)
    return tuple(sorted(hits))


class CanaryReleaseArbiterService:
    """Persists per-query canary scope decisions and enforces late-annotation / rollback ordering."""

    def __init__(self, db: WalVaultDB) -> None:
        self.db = db

    # ------------------------------------------------------------------ scope creation

    def create_or_get_release(
        self,
        *,
        release_id: str,
        stable_edition_id: str,
        canary_edition_id: str,
        idempotency_key: str | None = None,
    ) -> tuple[ReleaseScope, bool]:
        """Idempotently create a release scope.

        Returns ``(scope, created)``. A retry carrying the same release_id returns the
        original scope and receipt without inserting another ledger row.
        """
        if not release_id or not release_id.strip():
            raise CanaryArbitrationError("ERR_EMPTY_RELEASE_ID", "release_id must be non-empty")
        if stable_edition_id == canary_edition_id:
            raise CanaryArbitrationError(
                "ERR_SAME_EDITION",
                "stable_edition_id and canary_edition_id must differ",
            )

        existing = self.get_release(release_id)
        if existing is not None:
            return existing, False

        idem_key = idempotency_key or compute_idempotency_key(
            release_id, stable_edition_id, canary_edition_id
        )
        ts = _utc_now()
        receipt_id = f"canary-rcpt-{uuid.uuid4().hex[:16]}"
        payload = {
            "event": "CANARY_RELEASE_OPENED",
            "release_id": release_id,
            "stable_edition_id": stable_edition_id,
            "canary_edition_id": canary_edition_id,
        }
        with self.db.begin_immediate() as conn:
            # Re-check inside the write transaction to close the race window.
            row = conn.execute(
                "SELECT release_id FROM canary_release_scopes WHERE release_id = ?",
                (release_id,),
            ).fetchone()
            if row is not None:
                pass
            else:
                conn.execute(
                    """
                    INSERT INTO canary_release_scopes (
                        release_id, stable_edition_id, canary_edition_id, status,
                        annotation_seq, receipt_id, created_at_utc, updated_at_utc
                    ) VALUES (?, ?, ?, ?, 0, ?, ?, ?)
                    """,
                    (release_id, stable_edition_id, canary_edition_id, OPEN, receipt_id, ts, ts),
                )
                conn.execute(
                    """
                    INSERT INTO canary_release_receipts (
                        release_id, receipt_id, idempotency_key, payload_json, created_at_utc
                    ) VALUES (?, ?, ?, ?, ?)
                    """,
                    (release_id, receipt_id, idem_key, json.dumps(payload, ensure_ascii=False, sort_keys=True), ts),
                )
        scope = self.get_release(release_id)
        assert scope is not None
        return scope, True

    def get_release(self, release_id: str) -> ReleaseScope | None:
        row = self.db.fetch_one(
            "SELECT * FROM canary_release_scopes WHERE release_id = ?",
            (release_id,),
        )
        if row is None:
            return None
        return ReleaseScope(
            release_id=str(row["release_id"]),
            stable_edition_id=str(row["stable_edition_id"]),
            canary_edition_id=str(row["canary_edition_id"]),
            status=str(row["status"]),
            annotation_seq=int(row["annotation_seq"]),
            created_at_utc=str(row["created_at_utc"]),
            updated_at_utc=str(row["updated_at_utc"]),
            receipt_id=str(row["receipt_id"]),
        )

    def get_release_receipt(self, release_id: str) -> dict[str, object] | None:
        """Return the stored idempotent receipt for a release (used by retries)."""
        row = self.db.fetch_one(
            "SELECT * FROM canary_release_receipts WHERE release_id = ?",
            (release_id,),
        )
        if row is None:
            return None
        return {
            "release_id": str(row["release_id"]),
            "receipt_id": str(row["receipt_id"]),
            "idempotency_key": str(row["idempotency_key"]),
            "payload": json.loads(str(row["payload_json"])),
            "created_at_utc": str(row["created_at_utc"]),
        }

    def count_release_receipts(self, release_id: str) -> int:
        row = self.db.fetch_one(
            "SELECT COUNT(*) AS n FROM canary_release_receipts WHERE release_id = ?",
            (release_id,),
        )
        return int(row["n"]) if row else 0

    # ------------------------------------------------------------------ arbitration

    def arbitrate_batch(
        self,
        *,
        release_id: str,
        probes: list[QueryProbe],
        runner: RecommendationRunner,
        stable_edges: tuple[dict[str, object], ...],
        canary_edges: tuple[dict[str, object], ...],
    ) -> ArbitrationReport:
        """Evaluate every probe on both editions and persist an ELIGIBLE / HELD decision per query."""
        scope = self.get_release(release_id)
        if scope is None:
            raise CanaryArbitrationError(
                "ERR_RELEASE_NOT_FOUND",
                f"Release scope not found: {release_id}",
            )
        if scope.status != OPEN:
            raise CanaryArbitrationError(
                "ERR_RELEASE_NOT_OPEN",
                f"Release {release_id} is {scope.status}; arbitration batches are rejected",
            )

        added, removed, changed = diff_alias_edges(stable_edges, canary_edges)
        all_changed = tuple(sorted(added | removed | changed))

        decisions: list[QueryDecision] = []
        ts = _utc_now()
        with self.db.begin_immediate() as conn:
            for probe in probes:
                stable_reco = runner(scope.stable_edition_id, probe)
                canary_reco = runner(scope.canary_edition_id, probe)

                seed_terms = tuple(probe.raw_query.split())
                query_alias_hits = _alias_signals_for_query(
                    probe.raw_query, seed_terms, all_changed
                )

                # A shared alias changed for a process mode this query was never tested in:
                # the new edition could swap material for an untested workshop process, so
                # the query stays on the stable edition even if top grades happen to match.
                untested_alias = bool(query_alias_hits) and (
                    not probe.tested_process_modes
                    or probe.process_mode not in probe.tested_process_modes
                )

                if untested_alias:
                    decision = HELD_ON_STABLE
                    reason = REASON_SHARED_ALIAS_UNTESTED
                elif stable_reco.top_grade == canary_reco.top_grade and stable_reco.top_grade is not None:
                    decision = ELIGIBLE
                    reason = REASON_RECOMMENDATION_MATCH
                else:
                    decision = HELD_ON_STABLE
                    reason = REASON_RECOMMENDATION_DIVERGENCE

                prior_row = conn.execute(
                    "SELECT decision, reason_code, annotation_seq FROM canary_query_decisions "
                    "WHERE release_id = ? AND query_id = ?",
                    (release_id, probe.query_id),
                ).fetchone()
                prior_seq = int(prior_row["annotation_seq"]) if prior_row else 0
                # Monotonicity: a decision already revoked by a late annotation (or by rollback)
                # must never be silently reopened by re-running the arbitration batch.
                if prior_row is not None and str(prior_row["decision"]) == REVOKED:
                    decision = REVOKED
                    reason = str(prior_row["reason_code"])
                conn.execute(
                    """
                    INSERT OR REPLACE INTO canary_query_decisions (
                        release_id, query_id, routing_key, decision, reason_code,
                        stable_edition_id, canary_edition_id, stable_top_grade, canary_top_grade,
                        stable_reco_json, canary_reco_json, changed_alias_signals_json,
                        annotation_seq, updated_at_utc
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        release_id,
                        probe.query_id,
                        probe.routing_key,
                        decision,
                        reason,
                        scope.stable_edition_id,
                        scope.canary_edition_id,
                        stable_reco.top_grade,
                        canary_reco.top_grade,
                        json.dumps(stable_reco.to_dict(), ensure_ascii=False, sort_keys=True),
                        json.dumps(canary_reco.to_dict(), ensure_ascii=False, sort_keys=True),
                        json.dumps(list(query_alias_hits), ensure_ascii=False),
                        prior_seq,
                        ts,
                    ),
                )
                decisions.append(
                    QueryDecision(
                        query_id=probe.query_id,
                        routing_key=probe.routing_key,
                        decision=decision,
                        reason_code=reason,
                        stable_edition_id=scope.stable_edition_id,
                        canary_edition_id=scope.canary_edition_id,
                        stable_recommendation=stable_reco,
                        canary_recommendation=canary_reco,
                        changed_alias_signals=query_alias_hits,
                        annotation_seq=prior_seq,
                        updated_at_utc=ts,
                    )
                )
        return self.build_report(release_id)

    # ------------------------------------------------------------------ late annotations

    def apply_annotation_for_release(
        self,
        release_id: str,
        sample: AnnotationSample,
    ) -> QueryDecision:
        """Apply a late annotation within a specific release scope."""
        scope = self.get_release(release_id)
        if scope is None:
            raise CanaryArbitrationError(
                "ERR_RELEASE_NOT_FOUND",
                f"Release scope not found: {release_id}",
            )

        existing = self.get_decision(release_id, sample.query_id)
        if existing is None:
            raise CanaryArbitrationError(
                "ERR_QUERY_NOT_IN_SCOPE",
                f"Query {sample.query_id} has no arbitration decision in release {release_id}",
            )

        ts = _utc_now()
        with self.db.begin_immediate() as conn:
            dup = conn.execute(
                "SELECT annotation_id FROM canary_annotation_events WHERE annotation_id = ?",
                (sample.annotation_id,),
            ).fetchone()
            if dup is not None:
                # Idempotent annotation replay: return current decision without re-applying.
                return self.get_decision(release_id, sample.query_id)  # type: ignore[return-value]

            new_seq = scope.annotation_seq + 1
            decision = existing.decision
            reason = existing.reason_code

            if sample.verdict == "FAIL":
                # A late FAIL always overturns an ELIGIBLE verdict; already-revoked stays revoked.
                if existing.decision == ELIGIBLE:
                    decision = REVOKED
                    reason = REASON_LATE_ANNOTATION_OVERTURN
                elif existing.decision == REVOKED:
                    decision = REVOKED
                    reason = existing.reason_code
                else:
                    # HELD queries remain held; the FAIL simply reinforces the stable lane.
                    decision = HELD_ON_STABLE
                    reason = existing.reason_code
            elif sample.verdict == "PASS":
                if scope.status == ROLLED_BACK:
                    # Late approval must not reopen a withdrawn edition.
                    if existing.decision == REVOKED:
                        decision = REVOKED
                        reason = REASON_ROLLBACK_PREVENTS_REOPEN
                    else:
                        decision = existing.decision
                        reason = existing.reason_code
                elif existing.decision == REVOKED:
                    # A PASS cannot un-revoke: revocation stands until a fresh release.
                    decision = REVOKED
                    reason = existing.reason_code
                else:
                    decision = existing.decision
                    reason = existing.reason_code
            else:
                raise CanaryArbitrationError(
                    "ERR_INVALID_ANNOTATION_VERDICT",
                    f"annotation verdict must be PASS or FAIL, got {sample.verdict!r}",
                )

            conn.execute(
                """
                INSERT INTO canary_annotation_events (
                    annotation_id, release_id, query_id, expected_grade, verdict,
                    arrived_at_utc, applied
                ) VALUES (?, ?, ?, ?, ?, ?, 1)
                """,
                (
                    sample.annotation_id,
                    release_id,
                    sample.query_id,
                    sample.expected_grade,
                    sample.verdict,
                    sample.arrived_at_utc,
                ),
            )
            conn.execute(
                """
                UPDATE canary_query_decisions
                SET decision = ?, reason_code = ?, annotation_seq = ?, updated_at_utc = ?
                WHERE release_id = ? AND query_id = ?
                """,
                (decision, reason, new_seq, ts, release_id, sample.query_id),
            )
            conn.execute(
                """
                UPDATE canary_release_scopes
                SET annotation_seq = ?, updated_at_utc = ?
                WHERE release_id = ?
                """,
                (new_seq, ts, release_id),
            )

        updated = self.get_decision(release_id, sample.query_id)
        assert updated is not None
        return updated

    def mark_release_rolled_back(self, release_id: str) -> ReleaseScope:
        """Mark a release ROLLED_BACK. Subsequent late PASS annotations cannot reopen it."""
        scope = self.get_release(release_id)
        if scope is None:
            raise CanaryArbitrationError(
                "ERR_RELEASE_NOT_FOUND",
                f"Release scope not found: {release_id}",
            )
        ts = _utc_now()
        with self.db.begin_immediate() as conn:
            conn.execute(
                """
                UPDATE canary_release_scopes
                SET status = ?, updated_at_utc = ?
                WHERE release_id = ?
                """,
                (ROLLED_BACK, ts, release_id),
            )
            # Every ELIGIBLE query is withdrawn to the stable lane at rollback time.
            conn.execute(
                """
                UPDATE canary_query_decisions
                SET decision = ?, reason_code = ?, updated_at_utc = ?
                WHERE release_id = ? AND decision = ?
                """,
                (REVOKED, REASON_ROLLBACK_PREVENTS_REOPEN, ts, release_id, ELIGIBLE),
            )
        updated = self.get_release(release_id)
        assert updated is not None
        return updated

    def finalize_release(self, release_id: str) -> ReleaseScope:
        """Seal a release once all annotation samples have settled."""
        scope = self.get_release(release_id)
        if scope is None:
            raise CanaryArbitrationError(
                "ERR_RELEASE_NOT_FOUND",
                f"Release scope not found: {release_id}",
            )
        ts = _utc_now()
        with self.db.begin_immediate() as conn:
            conn.execute(
                "UPDATE canary_release_scopes SET status = ?, updated_at_utc = ? WHERE release_id = ?",
                (FINALIZED, ts, release_id),
            )
        updated = self.get_release(release_id)
        assert updated is not None
        return updated

    # ------------------------------------------------------------------ reads

    def get_decision(self, release_id: str, query_id: str) -> QueryDecision | None:
        row = self.db.fetch_one(
            "SELECT * FROM canary_query_decisions WHERE release_id = ? AND query_id = ?",
            (release_id, query_id),
        )
        if row is None:
            return None
        stable_reco = EditionRecommendation(**json.loads(str(row["stable_reco_json"])))
        canary_reco = EditionRecommendation(**json.loads(str(row["canary_reco_json"])))
        return QueryDecision(
            query_id=str(row["query_id"]),
            routing_key=str(row["routing_key"]),
            decision=str(row["decision"]),
            reason_code=str(row["reason_code"]),
            stable_edition_id=str(row["stable_edition_id"]),
            canary_edition_id=str(row["canary_edition_id"]),
            stable_recommendation=stable_reco,
            canary_recommendation=canary_reco,
            changed_alias_signals=tuple(json.loads(str(row["changed_alias_signals_json"]))),
            annotation_seq=int(row["annotation_seq"]),
            updated_at_utc=str(row["updated_at_utc"]),
        )

    def list_decisions(self, release_id: str) -> list[QueryDecision]:
        rows = self.db.fetch_all(
            "SELECT query_id FROM canary_query_decisions WHERE release_id = ? ORDER BY rowid ASC",
            (release_id,),
        )
        out: list[QueryDecision] = []
        for r in rows:
            d = self.get_decision(release_id, str(r["query_id"]))
            if d is not None:
                out.append(d)
        return out

    def list_annotations(self, release_id: str) -> list[AnnotationSample]:
        rows = self.db.fetch_all(
            "SELECT * FROM canary_annotation_events WHERE release_id = ? ORDER BY rowid ASC",
            (release_id,),
        )
        return [
            AnnotationSample(
                annotation_id=str(r["annotation_id"]),
                query_id=str(r["query_id"]),
                expected_grade=str(r["expected_grade"]) if r["expected_grade"] is not None else None,
                verdict=str(r["verdict"]),
                arrived_at_utc=str(r["arrived_at_utc"]),
            )
            for r in rows
        ]

    def build_report(self, release_id: str) -> ArbitrationReport:
        scope = self.get_release(release_id)
        if scope is None:
            raise CanaryArbitrationError(
                "ERR_RELEASE_NOT_FOUND",
                f"Release scope not found: {release_id}",
            )
        decisions = self.list_decisions(release_id)
        eligible = tuple(d.query_id for d in decisions if d.decision == ELIGIBLE)
        held = tuple(d.query_id for d in decisions if d.decision == HELD_ON_STABLE)
        revoked = tuple(d.query_id for d in decisions if d.decision == REVOKED)
        return ArbitrationReport(
            scope=scope,
            decisions=tuple(decisions),
            eligible_query_ids=eligible,
            held_query_ids=held,
            revoked_query_ids=revoked,
        )

    def routing_overrides(self, release_id: str) -> list[RoutingOverride]:
        """Translate non-ELIGIBLE decisions into forced stable-edition routing overrides."""
        scope = self.get_release(release_id)
        if scope is None:
            return []
        overrides: list[RoutingOverride] = []
        for d in self.list_decisions(release_id):
            if d.decision != ELIGIBLE:
                overrides.append(
                    RoutingOverride(
                        routing_key=d.routing_key,
                        query_id=d.query_id,
                        forced_edition_id=scope.stable_edition_id,
                        reason_code=d.reason_code,
                    )
                )
        return overrides
