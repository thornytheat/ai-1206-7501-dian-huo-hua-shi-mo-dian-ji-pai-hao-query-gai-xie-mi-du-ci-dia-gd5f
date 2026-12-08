"""EDM process compatibility gate and coarse-grain mis-substitution blocker."""

from .contracts import (
    CompatBlockTicket,
    CompatGateResult,
    EdmProcessMode,
    HalfOpenUtcWindow,
    ProcessThreshold,
    WindowOverlapError,
)
from .service import (
    DischargeCompatGateService,
    build_half_open_window,
    check_window_overlaps,
    parse_utc_timestamp,
)

__all__ = [
    "CompatBlockTicket",
    "CompatGateResult",
    "DischargeCompatGateService",
    "EdmProcessMode",
    "HalfOpenUtcWindow",
    "ProcessThreshold",
    "WindowOverlapError",
    "build_half_open_window",
    "check_window_overlaps",
    "parse_utc_timestamp",
]
