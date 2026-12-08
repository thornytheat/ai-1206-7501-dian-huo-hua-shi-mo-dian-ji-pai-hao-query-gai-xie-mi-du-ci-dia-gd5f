"""End-to-end orchestrator wiring lexing, spec normalization, alias DAG, gate, calibration, vault, ledger, and eval."""

from __future__ import annotations

import json
import os
import tempfile
import uuid
from pathlib import Path

from graphite_elec_query.canary_release_arbiter import (
    AnnotationSample,
    CanaryArbitrationError,
    CanaryReleaseArbiterService,
    EditionRecommendation,
    ELIGIBLE,
    QueryProbe,
)
from graphite_elec_query.discharge_compat_gate import (
    DischargeCompatGateService,
    EdmProcessMode,
    ProcessThreshold,
    build_half_open_window,
)
from graphite_elec_query.edm_query_lexer import EdmQueryLexerService
from graphite_elec_query.edm_rewrite_ledger import EdmRewriteLedgerService
from graphite_elec_query.electrode_eval_probe import ElectrodeEvalProbeService
from graphite_elec_query.electrode_logit_cal import ElectrodeLogitCalService
from graphite_elec_query.grain_spec_norm import GrainSpecNormService, NormalizedGraphiteSpec
from graphite_elec_query.graphite_alias_dag import AliasEdge, GraphiteAliasDagService
from graphite_elec_query.graphite_dict_vault import GraphiteDictVaultService
from graphite_elec_query.wal_vault_db import StaleEditionError, WalVaultDB


def default_project_root() -> Path:
    return Path(__file__).resolve().parents[2]


class GraphiteQueryPipeline:
    """Coordinates all eight EDM graphite query subsystems over a shared SQLite WAL vault."""

    def __init__(
        self,
        *,
        db_path: str | Path | None = None,
        config_dir: str | Path | None = None,
        fallback_to_memory: bool = True,
    ) -> None:
        root = default_project_root()
        self.config_dir = Path(config_dir or os.environ.get("EDM_CONFIG_DIR") or (root / "configs"))
        self.sample_dir = root / "sample_data"
        resolved_db = db_path or os.environ.get("EDM_VAULT_DB") or ":memory:"

        self.policy = self._load_json(self.config_dir / "edm_policy.json")
        self.seed_data = self._load_json(self.config_dir / "graphite_seed.json")

        self.db = WalVaultDB(resolved_db, fallback_to_memory=fallback_to_memory)
        self.lexer = EdmQueryLexerService()
        self.spec_norm = GrainSpecNormService()
        self.alias_dag = GraphiteAliasDagService(
            beam_width=int(self.policy.get("beam_width", 6)),
            max_depth=int(self.policy.get("max_rewrite_depth", 4)),
            length_norm_alpha=float(self.policy.get("length_norm_alpha", 0.65)),
            repeat_ngram_size=int(self.policy.get("repeat_ngram_size", 2)),
        )
        self.compat_gate = DischargeCompatGateService(self._build_thresholds())
        cal_cfg = dict(self.policy.get("calibration") or {})
        self.logit_cal = ElectrodeLogitCalService(
            temperature=float(cal_cfg.get("default_temperature", 1.35)),
            ood_energy_threshold=float(cal_cfg.get("ood_energy_threshold", -2.0)),
            min_confidence=float(cal_cfg.get("min_calibrated_confidence", 0.35)),
        )
        self.ledger = EdmRewriteLedgerService(self.db)
        self.vault = GraphiteDictVaultService(
            self.db,
            alias_dag=self.alias_dag,
            compat_gate=self.compat_gate,
            rewrite_ledger=self.ledger,
        )
        self.arbiter = CanaryReleaseArbiterService(self.db)
        self.eval_probe = ElectrodeEvalProbeService()
        self.vault.seed_if_empty(self.seed_data)

    @staticmethod
    def _load_json(path: Path) -> dict[str, object]:
        if not path.is_file():
            return {}
        return json.loads(path.read_text(encoding="utf-8"))

    def _build_thresholds(self) -> dict[EdmProcessMode, ProcessThreshold]:
        raw_limits = dict(self.policy.get("process_limits") or {})
        thresholds: dict[EdmProcessMode, ProcessThreshold] = {}
        for mode in EdmProcessMode:
            cfg = raw_limits.get(mode.value)
            if not isinstance(cfg, dict):
                continue
            thresholds[mode] = ProcessThreshold(
                mode=mode,
                max_grain_um=float(cfg["max_grain_um"]),
                min_density_g_cm3=float(cfg["min_density_g_cm3"]),
                max_resistivity_uohm_m=float(cfg["max_resistivity_uohm_m"]),
                min_shore_hsd=float(cfg["min_shore_hsd"]),
                forbidden_tiers=tuple(str(t) for t in (cfg.get("forbidden_tiers") or [])),
            )
        return thresholds

    def _edition_lookups(
        self,
        grades: tuple[dict[str, object], ...],
        alias_edges: tuple[dict[str, object], ...],
    ) -> tuple[dict[str, NormalizedGraphiteSpec], dict[str, int], list[AliasEdge]]:
        specs: dict[str, NormalizedGraphiteSpec] = {}
        priorities: dict[str, int] = {}
        for item in grades:
            code = str(item.get("grade_code", "")).strip()
            if not code:
                continue
            specs[code] = self.spec_norm.normalize_record(item)
            priorities[code] = int(item.get("priority", 50))

        edges = [
            AliasEdge(
                source=str(e.get("source", "")),
                target=str(e.get("target", "")),
                weight=float(e.get("weight", 0.5)),
                relation=str(e.get("relation", "EQUIV_GRADE")),
            )
            for e in alias_edges
        ]
        return specs, priorities, edges

    def _evaluate_edition(
        self,
        edition,
        *,
        raw_query: str,
        process_mode: str,
        spec_text: str,
        raw_logits: dict[str, float] | None,
        timestamp_utc: str,
    ) -> dict[str, object]:
        """Run lex -> alias DAG -> compat gate -> calibration against one specific edition.

        Shared by the live rewrite path and the canary arbiter's dual-edition comparison so
        both lanes evaluate the exact same recommendation chain.
        """
        grade_specs, priorities, edges = self._edition_lookups(edition.grades, edition.alias_edges)
        lexed = self.lexer.lex(raw_query)
        norm_spec = self.spec_norm.normalize_text(spec_text or lexed.normalized_text)
        seed_terms = self.lexer.extract_grade_candidates(lexed)

        tree = self.alias_dag.build_rewrite_tree(
            seed_terms,
            edges,
            priorities,
            config_hash=edition.config_hash,
        )

        candidates: list[str] = list(tree.canonical_grades)
        if raw_logits:
            for g in raw_logits:
                if g not in candidates:
                    candidates.append(g)

        ed_window = build_half_open_window(
            edition.edition_id,
            edition.effective_start_utc,
            edition.effective_end_utc,
        )
        gate_res = self.compat_gate.gate_candidates(
            candidates,
            grade_specs,
            process_mode,
            config_hash=edition.config_hash,
            timestamp_utc=timestamp_utc,
            windows=[ed_window],
        )

        if raw_logits is not None:
            eligible_logits = {
                g: float(v) for g, v in raw_logits.items() if g in gate_res.allowed_grades
            }
            blocked_from_logits = [g for g in raw_logits if g not in gate_res.allowed_grades]
        else:
            eligible_logits = {
                br.target_grade: round(br.length_norm_score * 6.0 + 1.5, 6)
                for br in tree.branches
                if br.target_grade in gate_res.allowed_grades
            }
            blocked_from_logits = [
                br.target_grade for br in tree.branches if br.target_grade not in gate_res.allowed_grades
            ]

        if eligible_logits:
            cal_outcome = self.logit_cal.calibrate(eligible_logits)
            cal_dict = cal_outcome.to_dict()
        else:
            cal_dict = {
                "temperature": self.logit_cal.temperature,
                "logsumexp_value": 0.0,
                "helmholtz_free_energy": float("inf"),
                "ood_energy_threshold": self.logit_cal.ood_energy_threshold,
                "is_ood": True,
                "action": "BLOCKED_OR_EMPTY_CANDIDATES",
                "top_grade": None,
                "top_confidence": 0.0,
                "candidates": [],
                "reason_codes": ["NO_COMPATIBLE_GRADE_CANDIDATES"],
            }

        return {
            "lexed": lexed,
            "normalized_spec": norm_spec,
            "rewrite_tree": tree,
            "compat_gate": gate_res,
            "blocked_logit_grades": blocked_from_logits,
            "calibration": cal_dict,
        }

    def recommend_for_edition(self, edition_id: str, probe: QueryProbe) -> EditionRecommendation:
        """Produce an EditionRecommendation for an arbitrary edition (arbiter runner)."""
        edition = self.vault.get_edition(edition_id)
        if edition is None:
            raise RuntimeError(f"Arbitration edition missing: {edition_id}")
        outcome = self._evaluate_edition(
            edition,
            raw_query=probe.raw_query,
            process_mode=probe.process_mode,
            spec_text=probe.spec_text,
            raw_logits=dict(probe.raw_logits) if probe.raw_logits else None,
            timestamp_utc=probe.timestamp_utc,
        )
        gate_res = outcome["compat_gate"]
        cal_dict = outcome["calibration"]
        tree = outcome["rewrite_tree"]
        return EditionRecommendation(
            edition_id=edition.edition_id,
            config_hash=edition.config_hash,
            top_grade=cal_dict["top_grade"],
            canonical_grades=tuple(tree.canonical_grades),
            allowed_grades=tuple(gate_res.allowed_grades),
            blocked_grades=tuple(t.candidate_grade for t in gate_res.block_tickets if not t.allowed),
            calibration_action=str(cal_dict["action"]),
        )

    def rewrite_query(
        self,
        raw_query: str,
        *,
        process_mode: str = "MIRROR_EDM",
        spec_text: str = "",
        routing_key: str = "workshop-default",
        query_id: str | None = None,
        raw_logits: dict[str, float] | None = None,
        timestamp_utc: str = "2026-12-10T08:30:00Z",
        release_id: str | None = None,
    ) -> dict[str, object]:
        qid = query_id or f"q-{uuid.uuid4().hex[:10]}"
        route = self.vault.route_request(routing_key)

        # A canary arbitration scope may force this query back onto the stable edition even when
        # its SHA-256 bucket would otherwise land in the canary lane.
        arbitration_override: dict[str, object] | None = None
        if release_id is not None:
            decision = self.arbiter.get_decision(release_id, qid)
            if decision is not None and decision.decision != ELIGIBLE:
                forced = self.vault.get_edition(decision.stable_edition_id)
                if forced is not None:
                    route = type(route)(
                        routing_key=route.routing_key,
                        bucket_0_to_99=route.bucket_0_to_99,
                        selected_edition_id=forced.edition_id,
                        selected_config_hash=forced.config_hash,
                        route_lane="ARBITRATED_STABLE",
                    )
                    arbitration_override = {
                        "release_id": release_id,
                        "decision": decision.decision,
                        "reason_code": decision.reason_code,
                        "forced_edition_id": forced.edition_id,
                    }

        edition = self.vault.get_edition(route.selected_edition_id)
        if edition is None:
            raise RuntimeError(f"Selected edition missing: {route.selected_edition_id}")

        outcome = self._evaluate_edition(
            edition,
            raw_query=raw_query,
            process_mode=process_mode,
            spec_text=spec_text,
            raw_logits=raw_logits,
            timestamp_utc=timestamp_utc,
        )
        cal_dict = outcome["calibration"]
        gate_res = outcome["compat_gate"]
        tree = outcome["rewrite_tree"]

        receipt_payload = {
            "process_mode": process_mode,
            "normalized_query": outcome["lexed"].normalized_text,
            "canonical_grades": list(tree.canonical_grades),
            "allowed_grades": list(gate_res.allowed_grades),
            "blocked_grades": [t.candidate_grade for t in gate_res.block_tickets if not t.allowed],
            "calibration_action": cal_dict["action"],
            "top_grade": cal_dict["top_grade"],
        }
        receipt = self.ledger.append_receipt(
            query_id=qid,
            edition_id=edition.edition_id,
            config_hash=edition.config_hash,
            route_bucket=route.route_lane,
            payload=receipt_payload,
        )

        result = {
            "query_id": qid,
            "route_decision": route.to_dict(),
            "lexed": outcome["lexed"].to_dict(),
            "normalized_spec": outcome["normalized_spec"].to_dict(),
            "rewrite_tree": tree.to_dict(),
            "compat_gate": gate_res.to_dict(),
            "blocked_logit_grades": outcome["blocked_logit_grades"],
            "calibration": cal_dict,
            "ledger_receipt": receipt.to_dict(),
        }
        if arbitration_override is not None:
            result["arbitration_override"] = arbitration_override
        return result

    def check_compat(
        self,
        *,
        candidate_grades: list[str],
        process_mode: str = "MIRROR_EDM",
        timestamp_utc: str = "2026-12-10T08:30:00Z",
        routing_key: str = "workshop-default",
    ) -> dict[str, object]:
        route = self.vault.route_request(routing_key)
        edition = self.vault.get_edition(route.selected_edition_id)
        if edition is None:
            raise RuntimeError(f"Selected edition missing: {route.selected_edition_id}")
        grade_specs, _, _ = self._edition_lookups(edition.grades, edition.alias_edges)
        ed_window = build_half_open_window(
            edition.edition_id,
            edition.effective_start_utc,
            edition.effective_end_utc,
        )
        res = self.compat_gate.gate_candidates(
            candidate_grades,
            grade_specs,
            process_mode,
            config_hash=edition.config_hash,
            timestamp_utc=timestamp_utc,
            windows=[ed_window],
        )
        return res.to_dict()

    # ---------------------------------------------------------- canary release arbitration

    def open_canary_release(
        self,
        *,
        release_id: str,
        stable_edition_id: str,
        canary_edition_id: str,
    ) -> dict[str, object]:
        """Open (or idempotently re-fetch) a canary release scope and return its receipt."""
        scope, created = self.arbiter.create_or_get_release(
            release_id=release_id,
            stable_edition_id=stable_edition_id,
            canary_edition_id=canary_edition_id,
        )
        receipt = self.arbiter.get_release_receipt(release_id)
        return {
            "created": created,
            "scope": scope.to_dict(),
            "receipt": receipt,
            "receipt_count": self.arbiter.count_release_receipts(release_id),
        }

    def arbitrate_canary_batch(
        self,
        *,
        release_id: str,
        probes: list[QueryProbe],
    ) -> dict[str, object]:
        """Run the same probe batch through both editions' real recommendation chains."""
        scope = self.arbiter.get_release(release_id)
        if scope is None:
            raise CanaryArbitrationError(
                "ERR_RELEASE_NOT_FOUND",
                f"Release scope not found: {release_id}",
            )
        stable = self.vault.get_edition(scope.stable_edition_id)
        canary = self.vault.get_edition(scope.canary_edition_id)
        if stable is None or canary is None:
            raise CanaryArbitrationError(
                "ERR_EDITION_NOT_FOUND",
                "Both stable and canary editions must exist in the vault",
            )
        report = self.arbiter.arbitrate_batch(
            release_id=release_id,
            probes=probes,
            runner=self.recommend_for_edition,
            stable_edges=stable.alias_edges,
            canary_edges=canary.alias_edges,
        )
        return report.to_dict()

    def submit_canary_annotation(
        self,
        *,
        release_id: str,
        annotation: AnnotationSample,
    ) -> dict[str, object]:
        decision = self.arbiter.apply_annotation_for_release(release_id, annotation)
        return decision.to_dict()

    def rollback_canary_release(self, release_id: str) -> dict[str, object]:
        """Withdraw a canary release; late PASS annotations can no longer reopen its edition."""
        scope = self.arbiter.mark_release_rolled_back(release_id)
        report = self.arbiter.build_report(release_id)
        return {
            "scope": scope.to_dict(),
            "revoked_query_ids": list(report.revoked_query_ids),
            "routing_overrides": [o.to_dict() for o in self.arbiter.routing_overrides(release_id)],
        }

    def canary_release_report(self, release_id: str) -> dict[str, object]:
        return self.arbiter.build_report(release_id).to_dict()

    def run_demo(self, sample_path: str | Path | None = None) -> dict[str, object]:
        path = Path(sample_path or (self.sample_dir / "edm_workshop_queries.json"))
        data = self._load_json(path)
        queries = list(data.get("queries") or [])
        results = [
            self.rewrite_query(
                str(q.get("raw_query", "")),
                process_mode=str(q.get("process_mode", "MIRROR_EDM")),
                spec_text=str(q.get("spec_text", "")),
                routing_key=str(q.get("operator_role", "demo-operator")),
                query_id=str(q.get("query_id")),
                raw_logits=q.get("raw_logits"),
                timestamp_utc=str(q.get("timestamp_utc", "2026-12-10T08:30:00Z")),
            )
            for q in queries
        ]
        verification = self.ledger.verify_chain()
        return {
            "mode": "demo",
            "storage": self.db.storage_status(),
            "active_edition": self.vault.get_active_state().to_dict(),  # type: ignore[union-attr]
            "processed_count": len(results),
            "chain_verification": verification.to_dict(),
            "results": results,
        }

    def run_degraded(self) -> dict[str, object]:
        """Demonstrate dirty inputs, stale lock rejection, OOD rejection, empty eval, and unwritable DB fallback."""
        demo_out = self.run_demo()
        eval_data = self._load_json(self.sample_dir / "electrode_eval_bench.json")
        partial_eval = self.eval_probe.evaluate_dicts(list(eval_data.get("records") or []), k=5)
        all_neg_eval = self.eval_probe.evaluate_dicts(list(eval_data.get("all_negative_slice") or []), k=5)

        stale_error: dict[str, object] = {}
        try:
            self.vault.publish_edition(
                edition_id="ed-stale-attempt",
                expected_version=999,
                grades=list(self.seed_data.get("grades") or []),
                alias_edges=list(self.seed_data.get("alias_edges") or []),
                effective_start_utc="2026-12-10T00:00:00Z",
                effective_end_utc="2027-01-01T00:00:00Z",
            )
        except StaleEditionError as exc:
            stale_error = {"code": exc.code, "expected": exc.expected, "actual": exc.actual}

        with tempfile.TemporaryDirectory() as tmp:
            blocker = Path(tmp) / "regular_file_blocker"
            blocker.write_text("blocker", encoding="utf-8")
            unwritable_db = WalVaultDB(blocker / "nested.sqlite", fallback_to_memory=True)
            unwritable_status = unwritable_db.storage_status()
            unwritable_db.close()

        return {
            "mode": "degraded",
            "queries_processed": demo_out["processed_count"],
            "ood_actions": [
                {
                    "query_id": r["query_id"],
                    "action": r["calibration"]["action"],
                    "is_ood": r["calibration"]["is_ood"],
                    "blocked": [
                        t["candidate_grade"]
                        for t in r["compat_gate"]["block_tickets"]
                        if not t["allowed"]
                    ],
                }
                for r in demo_out["results"]
            ],
            "eval_partial_degraded": partial_eval.to_dict(),
            "eval_all_negative": all_neg_eval.to_dict(),
            "stale_lock_rejection": stale_error,
            "unwritable_storage_fallback": unwritable_status,
        }

    def close(self) -> None:
        self.db.close()
