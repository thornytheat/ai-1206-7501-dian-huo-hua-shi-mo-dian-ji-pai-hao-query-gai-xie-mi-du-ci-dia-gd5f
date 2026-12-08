"""Numerically stable shifted LogSumExp/Softmax, Temperature Scaling, ECE, and OOD energy gate."""

from __future__ import annotations

import math
from decimal import Decimal, localcontext

from .contracts import (
    CalibrationError,
    CalibrationOutcome,
    ScoredElectrodeCandidate,
)


def _validate_logits(logits: list[float], temperature: float) -> list[float]:
    if temperature <= 0.0 or not math.isfinite(temperature):
        raise CalibrationError("ERR_INVALID_TEMPERATURE", f"Temperature must be positive finite, got {temperature}")
    if not logits:
        raise CalibrationError("ERR_EMPTY_LOGITS", "Logit vector cannot be empty")
    cleaned: list[float] = []
    for val in logits:
        fval = float(val)
        if not math.isfinite(fval):
            raise CalibrationError("ERR_NON_FINITE_LOGIT", f"Non-finite logit detected: {val}")
        cleaned.append(fval)
    return cleaned


def stable_logsumexp(logits: list[float], temperature: float = 1.0) -> float:
    """Compute log(sum(exp(x / T))) using max-shift stabilization for extreme logits."""
    vals = _validate_logits(logits, temperature)
    scaled = [x / temperature for x in vals]
    max_val = max(scaled)
    acc = 0.0
    for s in scaled:
        diff = s - max_val
        if diff >= -745.0:
            acc += math.exp(diff)
    return max_val + math.log(acc)


def stable_softmax(logits: list[float], temperature: float = 1.0) -> list[float]:
    """Compute shifted Softmax(logits / T) free from ±500 overflow/underflow."""
    vals = _validate_logits(logits, temperature)
    scaled = [x / temperature for x in vals]
    max_val = max(scaled)
    exps = [math.exp(s - max_val) if (s - max_val) >= -745.0 else 0.0 for s in scaled]
    denom = sum(exps)
    if denom <= 0.0 or not math.isfinite(denom):
        raise CalibrationError("ERR_SOFTMAX_UNDERFLOW", "Softmax denominator collapsed")
    return [e / denom for e in exps]


def decimal_logsumexp_oracle(logits: list[float], temperature: float = 1.0) -> float:
    """High-precision Decimal reference oracle (50 digits) for shifted LogSumExp verification."""
    vals = _validate_logits(logits, temperature)
    with localcontext() as ctx:
        ctx.prec = 50
        t_dec = Decimal(str(temperature))
        scaled = [Decimal(str(x)) / t_dec for x in vals]
        m = max(scaled)
        total = sum((s - m).exp() for s in scaled)
        return float(m + total.ln())


def decimal_softmax_oracle(logits: list[float], temperature: float = 1.0) -> list[float]:
    """High-precision Decimal reference oracle (50 digits) for Softmax verification."""
    vals = _validate_logits(logits, temperature)
    with localcontext() as ctx:
        ctx.prec = 50
        t_dec = Decimal(str(temperature))
        scaled = [Decimal(str(x)) / t_dec for x in vals]
        m = max(scaled)
        exps = [(s - m).exp() for s in scaled]
        denom = sum(exps)
        return [float(e / denom) for e in exps]


def helmholtz_free_energy(logits: list[float], temperature: float = 1.0) -> float:
    """Compute Helmholtz free energy E(x; T) = -T * logsumexp(logits / T)."""
    lse = stable_logsumexp(logits, temperature=temperature)
    return -temperature * lse


def compute_ece(
    logits_batch: list[list[float]],
    labels: list[int],
    *,
    temperature: float = 1.0,
    num_bins: int = 10,
) -> float:
    """Compute Expected Calibration Error (ECE) over multi-class logits and ground-truth indices."""
    if len(logits_batch) != len(labels):
        raise CalibrationError("ERR_ECE_LENGTH_MISMATCH", "logits_batch and labels length mismatch")
    if not logits_batch:
        return 0.0

    bins: list[list[tuple[float, int]]] = [[] for _ in range(max(1, num_bins))]
    n = len(logits_batch)
    for row, target_idx in zip(logits_batch, labels):
        probs = stable_softmax(row, temperature=temperature)
        pred_idx = max(range(len(probs)), key=lambda i: probs[i])
        conf = probs[pred_idx]
        correct = 1 if pred_idx == target_idx else 0
        b_idx = min(len(bins) - 1, int(conf * len(bins)))
        bins[b_idx].append((conf, correct))

    ece = 0.0
    for bucket in bins:
        if not bucket:
            continue
        avg_conf = sum(c for c, _ in bucket) / len(bucket)
        avg_acc = sum(a for _, a in bucket) / len(bucket)
        ece += (len(bucket) / n) * abs(avg_acc - avg_conf)
    return ece


class ElectrodeLogitCalService:
    """Calibrates electrode logits via Temperature Scaling and enforces energy-based OOD rejection."""

    def __init__(
        self,
        *,
        temperature: float = 1.35,
        ood_energy_threshold: float = -2.0,
        min_confidence: float = 0.35,
    ) -> None:
        if temperature <= 0.0:
            raise CalibrationError("ERR_INVALID_TEMPERATURE", "Temperature must be > 0")
        self.temperature = float(temperature)
        self.ood_energy_threshold = float(ood_energy_threshold)
        self.min_confidence = float(min_confidence)

    def fit_temperature(
        self,
        logits_batch: list[list[float]],
        labels: list[int],
        *,
        t_min: float = 0.5,
        t_max: float = 5.0,
        steps: int = 90,
    ) -> float:
        """Fit scalar Temperature Scaling factor by minimizing validation NLL deterministically."""
        if not logits_batch or len(logits_batch) != len(labels):
            raise CalibrationError("ERR_INVALID_CAL_DATASET", "Validation batch and labels must match and be non-empty")

        best_t = self.temperature
        best_nll = float("inf")
        step_size = (t_max - t_min) / max(1, steps)
        for i in range(steps + 1):
            cand_t = t_min + i * step_size
            nll = 0.0
            for row, target_idx in zip(logits_batch, labels):
                if target_idx < 0 or target_idx >= len(row):
                    raise CalibrationError("ERR_LABEL_INDEX_OOB", f"Label index {target_idx} out of bounds")
                lse = stable_logsumexp(row, temperature=cand_t)
                nll += lse - (row[target_idx] / cand_t)
            nll /= len(logits_batch)
            if nll < best_nll:
                best_nll = nll
                best_t = round(cand_t, 6)

        self.temperature = best_t
        return best_t

    def calibrate(
        self,
        grade_logits: dict[str, float],
        *,
        temperature: float | None = None,
        ood_energy_threshold: float | None = None,
    ) -> CalibrationOutcome:
        """Score candidates with shifted softmax and reject flat/low-energy OOD queries."""
        t = float(self.temperature if temperature is None else temperature)
        thresh = float(self.ood_energy_threshold if ood_energy_threshold is None else ood_energy_threshold)

        if not grade_logits:
            return CalibrationOutcome(
                temperature=t,
                logsumexp_value=0.0,
                helmholtz_free_energy=float("inf"),
                ood_energy_threshold=thresh,
                is_ood=True,
                action="REJECT_OOD",
                top_grade=None,
                top_confidence=0.0,
                candidates=(),
                reason_codes=("EMPTY_CANDIDATE_LOGITS", "OOD_REJECTED"),
            )

        ordered_items = sorted(grade_logits.items(), key=lambda kv: (-float(kv[1]), kv[0]))
        grades = [k for k, _ in ordered_items]
        raw_vals = [float(v) for _, v in ordered_items]

        lse = stable_logsumexp(raw_vals, temperature=t)
        probs = stable_softmax(raw_vals, temperature=t)
        free_energy = -t * lse

        scored = tuple(
            ScoredElectrodeCandidate(
                grade_code=grade,
                raw_logit=raw_val,
                calibrated_prob=round(prob, 8),
                rank=idx + 1,
            )
            for idx, (grade, raw_val, prob) in enumerate(zip(grades, raw_vals, probs))
        )

        reasons: list[str] = []
        is_ood = free_energy > thresh
        if is_ood:
            reasons.append("OOD_REJECTED")
            action = "REJECT_OOD"
        elif scored[0].calibrated_prob < self.min_confidence:
            reasons.append("LOW_CALIBRATED_CONFIDENCE")
            action = "ABSTAIN_LOW_CONFIDENCE"
        else:
            action = "ACCEPT_CALIBRATED"

        return CalibrationOutcome(
            temperature=t,
            logsumexp_value=lse,
            helmholtz_free_energy=free_energy,
            ood_energy_threshold=thresh,
            is_ood=is_ood,
            action=action,
            top_grade=None if is_ood else scored[0].grade_code,
            top_confidence=scored[0].calibrated_prob,
            candidates=scored,
            reason_codes=tuple(reasons),
        )
