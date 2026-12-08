"""End-to-end orchestrator wiring lexing, spec normalization, alias DAG, gate, calibration, vault, ledger, and eval."""

from __future__ import annotations

import json
import os
import tempfile
import uuid
from pathlib import Path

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
    ) -> dict[str, object]:
        qid = query_id or f"q-{uuid.uuid4().hex[:10]}"
        route = self.vault.route_request(routing_key)
        edition = self.vault.get_edition(route.selected_edition_id)
        if edition is None:
            raise RuntimeError(f"Selected edition missing: {route.selected_edition_id}")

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

        # Merge canonical rewrite targets with explicitly scored grades for compatibility gating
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

        # Build logit map restricted to compat-allowed grades (or explicit OOD raw logits)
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

        receipt_payload = {
            "process_mode": process_mode,
            "normalized_query": lexed.normalized_text,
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

        return {
            "query_id": qid,
            "route_decision": route.to_dict(),
            "lexed": lexed.to_dict(),
            "normalized_spec": norm_spec.to_dict(),
            "rewrite_tree": tree.to_dict(),
            "compat_gate": gate_res.to_dict(),
            "blocked_logit_grades": blocked_from_logits,
            "calibration": cal_dict,
            "ledger_receipt": receipt.to_dict(),
        }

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
