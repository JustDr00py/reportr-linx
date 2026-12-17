# Vendored from OPC-AD (pipeline/explain.py); keep in sync by hand.

"""Plain-language explanations of detected anomalies.

Derived only from the stored Anomaly fields (plus the point's current detector
settings for window sizes), so it works for anomalies loaded from history too.
Possible causes are generic hints, never a diagnosis.

Outlier scores are robust z-scores: score = 0.6745 * |value - baseline| / MAD, so the
point's usual spread (robust standard deviation) is |value - baseline| / score.
"""

import math
from dataclasses import dataclass, field

from reportr.core.models import Anomaly
from reportr.core.pipeline.rolling_mad import DetectorSettings

CAUSES_TITLE = "Possible causes (not a diagnosis)"

_OUTLIER_CAUSES = [
    "a sensor fault or a bad reading",
    "equipment starting, stopping or changing mode",
    "a real process upset",
]
_STALE_CAUSES = [
    "a frozen or disconnected sensor",
    "lost communication between the device and what it reads from",
    "a value held in manual override",
]
_CYCLING_CAUSES = [
    "a control loop tuned too aggressively",
    "a setpoint or deadband that is too tight",
    "a sensor flickering around a switching point",
]


@dataclass(frozen=True)
class Explanation:
    headline: str
    details: list[str] = field(default_factory=list)
    causes: list[str] = field(default_factory=list)
    tip: str | None = None

    def as_text(self) -> str:
        lines = [self.headline, *self.details]
        if self.causes:
            lines.append(f"{CAUSES_TITLE}: " + "; ".join(self.causes) + ".")
        if self.tip:
            lines.append(f"Tip: {self.tip}")
        return "\n".join(lines)


def _n(value: float) -> str:
    return f"{value:.6g}"


def _q(value: float, unit: str) -> str:
    """A value with its engineering unit, e.g. "0.068 inH2O"."""
    return f"{_n(value)} {unit}" if unit else _n(value)


def explain(
    anomaly: Anomaly, name: str, settings: DetectorSettings | None = None, unit: str = ""
) -> Explanation:
    if anomaly.kind == "stale":
        return _stale(anomaly, name, unit)
    if anomaly.kind == "cycling":
        return _cycling(anomaly, name, settings)
    if anomaly.kind == "outlier":
        return _outlier(anomaly, name, settings, unit)
    return Explanation(
        headline=f"Unusual value ({anomaly.kind})",
        details=[
            f"{name} read {_q(anomaly.value, unit)}; reference {_q(anomaly.baseline, unit)}, "
            f"score {anomaly.score:g} (limit {anomaly.threshold:g})."
        ],
    )


def _outlier(
    anomaly: Anomaly, name: str, settings: DetectorSettings | None, unit: str
) -> Explanation:
    suffix = f" {unit}" if unit else ""
    value, baseline, score = anomaly.value, anomaly.baseline, anomaly.score
    difference = value - baseline
    if math.isinf(score):
        return Explanation(
            headline=f"Changed from constant {_q(baseline, unit)} to {_q(value, unit)}",
            details=[
                f"{name} had not changed at all over the recent samples (always "
                f"{_q(baseline, unit)}), so any change counts as unusual.",
                f"Change: {difference:+.6g}{suffix}.",
            ],
            causes=_OUTLIER_CAUSES,
            tip="If small steps like this are normal for this point, set a minimum change "
            "for it with a detection rule.",
        )
    up = difference >= 0
    window = (
        f"the median of the last {settings.window_size} samples"
        if settings is not None else "the median of recent samples"
    )
    change = f"Change: {difference:+.6g}{suffix}"
    if baseline != 0:
        change += f" ({difference / abs(baseline) * 100:+.0f}%)"
    details = [
        f"{name} {'jumped up' if up else 'dropped'} to {_q(value, unit)}.",
        f"Usual value: {_q(baseline, unit)} ({window}).",
        change + ".",
    ]
    if score > 0:
        spread = abs(difference) / score
        details.append(
            f"It normally varies by about ±{spread:.3g}{suffix}; this change was {score:.3g}× that "
            f"(alarm level {anomaly.threshold:g})."
        )
    return Explanation(
        headline=f"{'Spike up' if up else 'Drop'}: {_q(value, unit)} vs usual {_q(baseline, unit)}",
        details=details,
        causes=_OUTLIER_CAUSES,
        tip="If this happens whenever other equipment runs, add a rule that suppresses "
        "alarms on this point while that equipment is on (\"suppress while\").",
    )


def _stale(anomaly: Anomaly, name: str, unit: str) -> Explanation:
    return Explanation(
        headline=f"No change for {anomaly.score:.1f} h (limit {anomaly.threshold:g} h)",
        details=[
            f"{name} has stayed at {_q(anomaly.value, unit)} for {anomaly.score:.1f} hours; "
            f"the limit for this point is {anomaly.threshold:g} h."
        ],
        causes=_STALE_CAUSES,
        tip="For points that are constant by design (setpoints, configuration values), turn "
        "stale detection off for them with a detection rule.",
    )


def _cycling(anomaly: Anomaly, name: str, settings: DetectorSettings | None) -> Explanation:
    window = (
        f"in {settings.cycling_window_minutes:g} min"
        if settings is not None else "within the cycling window"
    )
    starts = f"{anomaly.score:g}"
    return Explanation(
        headline=f"Switched on {starts} times {window} (limit {anomaly.threshold:g})",
        details=[
            f"{name} switched on {starts} times {window}; {anomaly.threshold:g} or more "
            "starts in that time counts as short-cycling, which wears equipment."
        ],
        causes=_CYCLING_CAUSES,
    )
