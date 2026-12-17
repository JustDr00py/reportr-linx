from datetime import datetime, timedelta, timezone

import pytest

from reportr.core.models import Sample
from reportr.core.pipeline.rolling_mad import DetectionRule, DetectorSettings, RollingMadDetector

T0 = datetime(2026, 11, 19, tzinfo=timezone.utc)
STATIC, DAMPER = "ns=1;i=1", "ns=1;i=2"
PATHS = {
    STATIC: "Loytec ROOT/CEA709 Port/Datapoints/UHC400-7/BldgStatic",
    DAMPER: "Loytec ROOT/CEA709 Port/Datapoints/UHC400-7/nvoOA_DmprCMD",
}
SUPPRESS = DetectionRule("*/BldgStatic", suppress_while="*/nvoOA_DmprCMD", suppress_minutes=5)
DEFAULT = DetectorSettings(window_size=100, min_samples=10, threshold=6.0, cooldown_minutes=0)


def at(node_id, value, minutes):
    timestamp = T0 + timedelta(minutes=minutes)
    return Sample(node_id, value, timestamp, timestamp, "Good")


def detector(rules=(SUPPRESS,), paths=PATHS):
    result = RollingMadDetector()
    result.configure(DEFAULT, list(rules))
    result.set_point_paths(paths)
    # Balanced noise around 0.018 (median 0.018, MAD 0.002), like BldgStatic at rest.
    for minute, value in enumerate([0.016, 0.020] * 5):
        result.evaluate(at(STATIC, value, minute))
    result.evaluate(at(DAMPER, 0, 0))
    return result


def test_outlier_is_suppressed_while_condition_point_is_on():
    d = detector()
    d.evaluate(at(DAMPER, 2.1, 20))

    assert d.evaluate(at(STATIC, 0.068, 20)) is None


def test_outlier_is_raised_when_condition_point_is_off():
    d = detector()

    anomaly = d.evaluate(at(STATIC, 0.068, 20))
    assert anomaly is not None and anomaly.kind == "outlier"


def test_suppression_holds_after_condition_turns_off_then_expires():
    d = detector()
    d.evaluate(at(DAMPER, 2.1, 20))
    d.evaluate(at(DAMPER, 0, 21))

    assert d.evaluate(at(STATIC, 0.068, 25)) is None  # 4 min after damper closed
    assert d.evaluate(at(STATIC, 0.018, 26)) is None  # back to normal: episode re-arms
    assert d.evaluate(at(STATIC, 0.068, 27)) is not None  # 6 min after: hold expired


def test_suppression_needs_the_condition_point_to_be_monitored():
    d = detector(paths={STATIC: PATHS[STATIC]})
    d.evaluate(at(DAMPER, 2.1, 20))  # unknown path, cannot match the pattern

    assert d.evaluate(at(STATIC, 0.068, 20)) is not None


def test_points_without_suppression_rule_are_unaffected():
    d = detector(rules=())
    d.evaluate(at(DAMPER, 2.1, 20))

    assert d.evaluate(at(STATIC, 0.068, 20)) is not None


def test_suppression_does_not_hide_stale_or_cycling_detection():
    d = RollingMadDetector()
    d.configure(DEFAULT, [DetectionRule(
        "*/BldgStatic", suppress_while="*/nvoOA_DmprCMD", stale_after_hours=1,
    )])
    d.set_point_paths(PATHS)
    d.evaluate(at(DAMPER, 2.1, 0))
    d.evaluate(at(STATIC, 0.02, 0))

    assert [a.kind for a in d.check_stale(T0 + timedelta(hours=2))] == ["stale"]


@pytest.mark.parametrize("fields", [{"suppress_minutes": -1}, {"suppress_while": "  "}])
def test_suppression_fields_are_validated(fields):
    with pytest.raises(ValueError):
        DetectionRule("*", **fields)


def test_detector_settings_reject_negative_suppress_minutes():
    with pytest.raises(ValueError):
        DetectorSettings(suppress_minutes=-1)
