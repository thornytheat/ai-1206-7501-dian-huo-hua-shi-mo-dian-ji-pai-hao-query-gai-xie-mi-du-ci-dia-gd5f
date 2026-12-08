"""Offline MRR, NDCG@k, Recall@k evaluator handling empty relevant/prediction/all-negative buckets."""

from __future__ import annotations

import math
from collections import Counter

from .contracts import (
    EvalProbeError,
    EvalQueryRecord,
    EvalReport,
    QueryEvalSlice,
)


def _dedup_preserve_order(items: tuple[str, ...]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        clean = item.strip()
        if clean and clean not in seen:
            seen.add(clean)
            out.append(clean)
    return out


def _compute_single_query(record: EvalQueryRecord, k: int) -> QueryEvalSlice:
    rel_set = {g.strip() for g in record.relevant_grades if g.strip()}
    preds = _dedup_preserve_order(record.predicted_grades)[:k]

    if not rel_set:
        return QueryEvalSlice(
            query_id=record.query_id,
            status="EMPTY_RELEVANT_SET",
            reciprocal_rank=None,
            ndcg_at_k=None,
            recall_at_k=None,
            precision_at_k=None,
        )

    if not preds:
        return QueryEvalSlice(
            query_id=record.query_id,
            status="EMPTY_PREDICTIONS",
            reciprocal_rank=0.0,
            ndcg_at_k=0.0,
            recall_at_k=0.0,
            precision_at_k=0.0,
        )

    rr = 0.0
    dcg = 0.0
    hits = 0
    for rank_idx, grade in enumerate(preds, start=1):
        if grade in rel_set:
            if rr == 0.0:
                rr = 1.0 / rank_idx
            dcg += 1.0 / math.log2(rank_idx + 1.0)
            hits += 1

    ideal_hits = min(len(rel_set), k)
    idcg = sum(1.0 / math.log2(i + 1.0) for i in range(1, ideal_hits + 1))
    ndcg = (dcg / idcg) if idcg > 0.0 else 0.0
    recall = hits / len(rel_set)
    precision = hits / len(preds)

    return QueryEvalSlice(
        query_id=record.query_id,
        status="OK",
        reciprocal_rank=round(rr, 6),
        ndcg_at_k=round(ndcg, 6),
        recall_at_k=round(recall, 6),
        precision_at_k=round(precision, 6),
    )


def evaluate_batch(records: list[EvalQueryRecord], k: int = 5) -> EvalReport:
    """Compute macro MRR, NDCG@k, Recall@k, Precision@k with zero-division and degenerate-bucket safety."""
    if not isinstance(k, int) or k <= 0:
        raise EvalProbeError("ERR_INVALID_K", f"Cutoff k must be a positive integer, got {k!r}")

    if not records:
        return EvalReport(
            k=k,
            total_queries=0,
            evaluated_queries=0,
            bucket_status="EMPTY_EVAL_BATCH",
            degraded=True,
            mrr=None,
            ndcg_at_k=None,
            recall_at_k=None,
            precision_at_k=None,
            status_counts={},
            per_query=(),
        )

    per_query = tuple(_compute_single_query(rec, k) for rec in records)
    counts = dict(Counter(item.status for item in per_query))

    # Queries with non-empty relevant sets form the valid denominator (EMPTY_PREDICTIONS counts as 0.0)
    scorable = [q for q in per_query if q.status != "EMPTY_RELEVANT_SET"]
    if not scorable:
        return EvalReport(
            k=k,
            total_queries=len(records),
            evaluated_queries=0,
            bucket_status="ALL_NEGATIVE_BUCKET",
            degraded=True,
            mrr=None,
            ndcg_at_k=None,
            recall_at_k=None,
            precision_at_k=None,
            status_counts=counts,
            per_query=per_query,
        )

    n_eval = len(scorable)
    mrr = round(sum(float(q.reciprocal_rank or 0.0) for q in scorable) / n_eval, 6)
    ndcg = round(sum(float(q.ndcg_at_k or 0.0) for q in scorable) / n_eval, 6)
    recall = round(sum(float(q.recall_at_k or 0.0) for q in scorable) / n_eval, 6)
    precision = round(sum(float(q.precision_at_k or 0.0) for q in scorable) / n_eval, 6)

    degraded = counts.get("EMPTY_RELEVANT_SET", 0) > 0 or counts.get("EMPTY_PREDICTIONS", 0) > 0
    bucket_status = "PARTIAL_DEGRADED" if degraded else "OK"

    return EvalReport(
        k=k,
        total_queries=len(records),
        evaluated_queries=n_eval,
        bucket_status=bucket_status,
        degraded=degraded,
        mrr=mrr,
        ndcg_at_k=ndcg,
        recall_at_k=recall,
        precision_at_k=precision,
        status_counts=counts,
        per_query=per_query,
    )


class ElectrodeEvalProbeService:
    """Service evaluating EDM graphite grade rewrites from structured dicts or records."""

    def evaluate_dicts(self, raw_records: list[dict[str, object]], *, k: int = 5) -> EvalReport:
        if not isinstance(raw_records, list):
            raise EvalProbeError("ERR_INVALID_RECORDS", "raw_records must be a list")
        parsed: list[EvalQueryRecord] = []
        for idx, item in enumerate(raw_records):
            if not isinstance(item, dict):
                raise EvalProbeError("ERR_INVALID_RECORD_ITEM", f"Record at index {idx} must be a dict")
            qid = str(item.get("query_id") or f"q-{idx}")
            rel = tuple(str(x) for x in (item.get("relevant_grades") or []))
            pred = tuple(str(x) for x in (item.get("predicted_grades") or []))
            parsed.append(EvalQueryRecord(query_id=qid, relevant_grades=rel, predicted_grades=pred))
        return evaluate_batch(parsed, k=k)
