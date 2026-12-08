"""EDM discharge compatibility gate, coarse-grain blocking, UTC half-open window validation, and cache."""

from __future__ import annotations

from datetime import datetime, timezone

from graphite_elec_query.grain_spec_norm.contracts import GrainTier, NormalizedGraphiteSpec

from .contracts import (
    CompatBlockTicket,
    CompatGateResult,
    EdmProcessMode,
    HalfOpenUtcWindow,
    ProcessThreshold,
    WindowOverlapError,
)


def parse_utc_timestamp(ts_str: str) -> datetime:
    """Parse ISO-8601 timestamp (supporting Z or offset) and normalize to UTC."""
    if not isinstance(ts_str, str) or not ts_str.strip():
        raise WindowOverlapError("ERR_INVALID_TIMESTAMP", f"Empty or invalid timestamp: {ts_str!r}")
    normalized = ts_str.strip()
    if normalized.endswith("Z"):
        normalized = normalized[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(normalized)
    except ValueError as exc:
        raise WindowOverlapError("ERR_INVALID_TIMESTAMP", f"Malformed ISO timestamp: {ts_str}") from exc
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def build_half_open_window(window_id: str, start_str: str, end_str: str) -> HalfOpenUtcWindow:
    start_dt = parse_utc_timestamp(start_str)
    end_dt = parse_utc_timestamp(end_str)
    if start_dt >= end_dt:
        raise WindowOverlapError(
            "ERR_EMPTY_OR_REVERSED_WINDOW",
            f"Half-open window '{window_id}' requires start < end ({start_str} >= {end_str})",
        )
    return HalfOpenUtcWindow(window_id=window_id, start_utc=start_dt, end_utc=end_dt)


def check_window_overlaps(windows: list[HalfOpenUtcWindow]) -> list[str]:
    """Detect all pairwise overlaps among half-open [start, end) intervals."""
    ordered = sorted(windows, key=lambda w: (w.start_utc, w.end_utc, w.window_id))
    conflicts: list[str] = []
    for i in range(len(ordered)):
        for j in range(i + 1, len(ordered)):
            if ordered[j].start_utc >= ordered[i].end_utc:
                break
            if ordered[i].overlaps(ordered[j]):
                conflicts.append(
                    f"OVERLAP_WINDOW_CONFLICT:{ordered[i].window_id}<->{ordered[j].window_id}"
                )
    return conflicts


DEFAULT_THRESHOLDS: dict[EdmProcessMode, ProcessThreshold] = {
    EdmProcessMode.MIRROR_EDM: ProcessThreshold(
        mode=EdmProcessMode.MIRROR_EDM,
        max_grain_um=5.0,
        min_density_g_cm3=1.78,
        max_resistivity_uohm_m=16.5,
        min_shore_hsd=64.0,
        forbidden_tiers=(GrainTier.MEDIUM.value, GrainTier.COARSE.value),
    ),
    EdmProcessMode.FINE_FINISHING: ProcessThreshold(
        mode=EdmProcessMode.FINE_FINISHING,
        max_grain_um=9.0,
        min_density_g_cm3=1.76,
        max_resistivity_uohm_m=16.0,
        min_shore_hsd=55.0,
        forbidden_tiers=(GrainTier.COARSE.value,),
    ),
    EdmProcessMode.SEMI_FINISH: ProcessThreshold(
        mode=EdmProcessMode.SEMI_FINISH,
        max_grain_um=14.0,
        min_density_g_cm3=1.74,
        max_resistivity_uohm_m=15.5,
        min_shore_hsd=50.0,
        forbidden_tiers=(GrainTier.COARSE.value,),
    ),
    EdmProcessMode.ROUGHING: ProcessThreshold(
        mode=EdmProcessMode.ROUGHING,
        max_grain_um=35.0,
        min_density_g_cm3=1.68,
        max_resistivity_uohm_m=18.0,
        min_shore_hsd=38.0,
        forbidden_tiers=(),
    ),
}


class DischargeCompatGateService:
    """Enforces mirror/fine EDM coarse-grain protection and UTC half-open window checks."""

    def __init__(self, thresholds: dict[EdmProcessMode, ProcessThreshold] | None = None) -> None:
        self.thresholds = dict(thresholds or DEFAULT_THRESHOLDS)
        self._cache: dict[tuple[str, str, tuple[str, ...], str], CompatGateResult] = {}
        self.cache_hits = 0
        self.cache_misses = 0

    def invalidate_cache(self, old_config_hash: str | None = None) -> int:
        """Invalidate cached gate verdicts when dictionary config_hash rotates."""
        if old_config_hash is None:
            removed = len(self._cache)
            self._cache.clear()
            return removed
        keys = [k for k in self._cache if k[0] == old_config_hash]
        for k in keys:
            del self._cache[k]
        return len(keys)

    def cache_size(self) -> int:
        return len(self._cache)

    def _resolve_mode(self, mode: EdmProcessMode | str) -> EdmProcessMode:
        if isinstance(mode, EdmProcessMode):
            return mode
        try:
            return EdmProcessMode(str(mode).upper())
        except ValueError as exc:
            raise WindowOverlapError("ERR_UNKNOWN_EDM_MODE", f"Unsupported EDM process mode: {mode}") from exc

    def evaluate_candidate(
        self,
        grade_code: str,
        spec: NormalizedGraphiteSpec | None,
        process_mode: EdmProcessMode | str,
        *,
        active_window: HalfOpenUtcWindow | None = None,
        instant_utc: datetime | None = None,
    ) -> CompatBlockTicket:
        mode = self._resolve_mode(process_mode)
        limit = self.thresholds[mode]
        reasons: list[str] = []

        if active_window is not None and instant_utc is not None:
            if not active_window.contains(instant_utc):
                reasons.append("ERR_OUTSIDE_EFFECTIVE_WINDOW")

        if spec is None:
            reasons.append("ERR_GRADE_SPEC_MISSING")
            return CompatBlockTicket(
                candidate_grade=grade_code,
                process_mode=mode.value,
                allowed=False,
                reason_codes=tuple(reasons),
                grain_size_um=None,
                grain_tier=GrainTier.UNKNOWN.value,
                bulk_density_g_cm3=None,
                resistivity_uohm_m=None,
                shore_hsd=None,
                summary=f"Blocked {grade_code} for {mode.value}: missing physical spec",
            )

        grain_f = float(spec.grain_size_um) if spec.grain_size_um is not None else None
        dens_f = float(spec.bulk_density_g_cm3) if spec.bulk_density_g_cm3 is not None else None
        res_f = float(spec.resistivity_uohm_m) if spec.resistivity_uohm_m is not None else None
        shore_f = float(spec.shore_hsd) if spec.shore_hsd is not None else None

        if spec.grain_tier.value in limit.forbidden_tiers:
            if mode == EdmProcessMode.MIRROR_EDM:
                reasons.append("ERR_COARSE_FORBIDDEN_IN_MIRROR")
            else:
                reasons.append("ERR_COARSE_FORBIDDEN_IN_FINE")

        if grain_f is None:
            reasons.append("ERR_GRAIN_SIZE_MISSING")
        elif grain_f > limit.max_grain_um and "ERR_COARSE_FORBIDDEN_IN_MIRROR" not in reasons:
            reasons.append("ERR_GRAIN_EXCEEDS_PROCESS_LIMIT")

        if dens_f is not None and dens_f < limit.min_density_g_cm3:
            reasons.append("ERR_BULK_DENSITY_TOO_LOW")

        if res_f is not None and res_f > limit.max_resistivity_uohm_m:
            reasons.append("ERR_RESISTIVITY_TOO_HIGH")

        if shore_f is not None and shore_f < limit.min_shore_hsd:
            reasons.append("ERR_SHORE_HARDNESS_TOO_LOW")

        allowed = len(reasons) == 0
        summary = (
            f"Allowed {grade_code} ({grain_f}um, {spec.grain_tier.value}) for {mode.value}"
            if allowed
            else f"Blocked {grade_code} ({grain_f}um, {spec.grain_tier.value}) for {mode.value}: {', '.join(reasons)}"
        )
        return CompatBlockTicket(
            candidate_grade=grade_code,
            process_mode=mode.value,
            allowed=allowed,
            reason_codes=tuple(reasons),
            grain_size_um=grain_f,
            grain_tier=spec.grain_tier.value,
            bulk_density_g_cm3=dens_f,
            resistivity_uohm_m=res_f,
            shore_hsd=shore_f,
            summary=summary,
        )

    def gate_candidates(
        self,
        candidate_grades: list[str],
        grade_specs: dict[str, NormalizedGraphiteSpec],
        process_mode: EdmProcessMode | str,
        *,
        config_hash: str,
        timestamp_utc: str = "2026-12-10T00:00:00Z",
        windows: list[HalfOpenUtcWindow] | None = None,
    ) -> CompatGateResult:
        mode = self._resolve_mode(process_mode)
        instant = parse_utc_timestamp(timestamp_utc)
        iso_ts = instant.isoformat().replace("+00:00", "Z")
        grade_key = tuple(candidate_grades)
        cache_key = (config_hash, mode.value, grade_key, iso_ts)

        if windows is None:
            cached = self._cache.get(cache_key)
            if cached is not None:
                self.cache_hits += 1
                return CompatGateResult(
                    process_mode=cached.process_mode,
                    config_hash=cached.config_hash,
                    cache_hit=True,
                    checked_at_utc=cached.checked_at_utc,
                    window_conflicts=cached.window_conflicts,
                    allowed_grades=cached.allowed_grades,
                    block_tickets=cached.block_tickets,
                )

        self.cache_misses += 1
        window_conflicts: list[str] = []
        active_window: HalfOpenUtcWindow | None = None
        if windows:
            window_conflicts = check_window_overlaps(windows)
            for w in windows:
                if w.contains(instant):
                    active_window = w
                    break

        tickets: list[CompatBlockTicket] = []
        allowed_grades: list[str] = []
        for grade in candidate_grades:
            ticket = self.evaluate_candidate(
                grade,
                grade_specs.get(grade),
                mode,
                active_window=active_window if windows else None,
                instant_utc=instant if windows else None,
            )
            if windows and active_window is None and "ERR_OUTSIDE_EFFECTIVE_WINDOW" not in ticket.reason_codes:
                reasons = ticket.reason_codes + ("ERR_OUTSIDE_EFFECTIVE_WINDOW",)
                ticket = CompatBlockTicket(
                    candidate_grade=ticket.candidate_grade,
                    process_mode=ticket.process_mode,
                    allowed=False,
                    reason_codes=reasons,
                    grain_size_um=ticket.grain_size_um,
                    grain_tier=ticket.grain_tier,
                    bulk_density_g_cm3=ticket.bulk_density_g_cm3,
                    resistivity_uohm_m=ticket.resistivity_uohm_m,
                    shore_hsd=ticket.shore_hsd,
                    summary=f"Blocked {grade} for {mode.value}: {', '.join(reasons)}",
                )
            tickets.append(ticket)
            if ticket.allowed and not window_conflicts:
                allowed_grades.append(grade)

        result = CompatGateResult(
            process_mode=mode.value,
            config_hash=config_hash,
            cache_hit=False,
            checked_at_utc=iso_ts,
            window_conflicts=tuple(window_conflicts),
            allowed_grades=tuple(allowed_grades),
            block_tickets=tuple(tickets),
        )
        if windows is None:
            self._cache[cache_key] = result
        return result
