from datetime import datetime, timedelta, timezone

import pytest

from reportr.core.models import Sample
from reportr.core.pipeline.rolling_mad import DetectionRule, DetectorSettings, RollingMadDetector

T0 = datetime(2026, 11, 19, 0, 0, tzinfo=timezone.utc)
VFD3 = "Loytec ROOT/CEA709 Port/Datapoints/VFD-3/nvoDrvSpeed"


def sample(value, received, changed=None, node_id="ns=1;i=3", quality="Good"):
    return Sample(node_id, value, received, changed, quality)


def stale_detector(hours=6.0):
    return RollingMadDetector(stale_after_hours=hours)


def test_point_unchanged_longer_than_limit_is_flagged_once():
    detector = stale_detector()
    detector.evaluate(sample(68.33, T0, T0))

    assert detector.check_stale(T0 + timedelta(hours=5, minutes=59)) == []
    [anomaly] = detector.check_stale(T0 + timedelta(hours=6))
    assert anomaly.kind == "stale"
    assert anomaly.node_id == "ns=1;i=3"
    assert anomaly.value == 68.33
    assert anomaly.score == pytest.approx(6.0)
    assert anomaly.threshold == 6.0
    assert detector.check_stale(T0 + timedelta(hours=9)) == []


def test_source_timestamp_of_first_value_sets_last_change():
    detector = stale_detector()
    # Subscribing returns the current value; its source timestamp is when it last changed.
    detector.evaluate(sample(68.33, T0 + timedelta(hours=1), changed=T0 - timedelta(days=3)))

    [anomaly] = detector.check_stale(T0 + timedelta(hours=1))
    assert anomaly.score == pytest.approx(73.0)


def test_value_change_resets_and_rearms_stale_flag():
    detector = stale_detector()
    detector.evaluate(sample(68.33, T0, T0))
    assert len(detector.check_stale(T0 + timedelta(hours=7))) == 1

    changed_at = T0 + timedelta(hours=8)
    detector.evaluate(sample(70.0, changed_at, changed_at))
    assert detector.check_stale(T0 + timedelta(hours=13)) == []
    assert len(detector.check_stale(changed_at + timedelta(hours=6))) == 1


def test_repeated_identical_value_does_not_reset_last_change():
    detector = stale_detector()
    detector.evaluate(sample(68.33, T0, T0))
    detector.evaluate(sample(68.33, T0 + timedelta(hours=4), T0 + timedelta(hours=4)))

    assert len(detector.check_stale(T0 + timedelta(hours=6))) == 1


def test_stale_detection_is_off_by_default():
    detector = RollingMadDetector()
    detector.evaluate(sample(68.33, T0, T0))

    assert DetectorSettings().stale_after_hours == 0
    assert detector.check_stale(T0 + timedelta(days=30)) == []


def test_rule_enables_stale_detection_for_matching_points_only():
    detector = RollingMadDetector()
    detector.configure(DetectorSettings(), [DetectionRule("*/VFD-*/nvoDrvSpeed", stale_after_hours=6)])
    detector.set_point_paths({"ns=1;i=3": VFD3, "ns=1;i=9": "Loytec ROOT/System Registers/Time Zone"})
    detector.evaluate(sample(68.33, T0, T0, node_id="ns=1;i=3"))
    detector.evaluate(sample(1.0, T0, T0, node_id="ns=1;i=9"))

    assert [a.node_id for a in detector.check_stale(T0 + timedelta(hours=7))] == ["ns=1;i=3"]


def test_disabled_rule_and_non_numeric_values_are_not_tracked():
    detector = stale_detector()
    detector.configure(DetectorSettings(stale_after_hours=6), [DetectionRule("*/VFD-3/*", enabled=False)])
    detector.set_point_paths({"ns=1;i=3": VFD3})
    detector.evaluate(sample(68.33, T0, T0, node_id="ns=1;i=3"))
    detector.evaluate(sample("text", T0, T0, node_id="ns=1;i=4"))
    detector.evaluate(sample(5.0, T0, T0, node_id="ns=1;i=5", quality="Bad"))

    assert detector.check_stale(T0 + timedelta(days=2)) == []


def test_boolean_points_can_be_stale():
    detector = stale_detector()
    detector.evaluate(sample(True, T0, T0))

    [anomaly] = detector.check_stale(T0 + timedelta(hours=6))
    assert anomaly.value == 1.0


@pytest.mark.parametrize("hours", [-1, -0.1])
def test_stale_after_must_not_be_negative(hours):
    with pytest.raises(ValueError):
        DetectorSettings(stale_after_hours=hours)
