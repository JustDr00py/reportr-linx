from datetime import datetime, timedelta, timezone

import pytest

from reportr.core.models import Sample
from reportr.core.pipeline.rolling_mad import DetectionRule, DetectorSettings, RollingMadDetector

T0 = datetime(2026, 11, 19, 0, 0, tzinfo=timezone.utc)
DAMPER = "Loytec ROOT/CEA709 Port/Datapoints/UHC400-7/nvoOA_DmprCMD"


def at(value, minutes, node_id="ns=1;i=7"):
    timestamp = T0 + timedelta(minutes=minutes)
    return Sample(node_id, value, timestamp, timestamp, "Good")


def pulses(detector, starts, every_minutes, value=2.1, node_id="ns=1;i=7", first_minute=0):
    """Feed `starts` on/off pulses; return the anomalies raised."""
    found = []
    for index in range(starts):
        minute = first_minute + index * every_minutes
        for sample in (at(value, minute, node_id), at(0, minute + 1, node_id)):
            if (anomaly := detector.evaluate(sample)) is not None:
                found.append(anomaly)
    return found


def cycling(max_starts=4, window=60.0):
    return RollingMadDetector(cycling_max_starts=max_starts, cycling_window_minutes=window)


def test_reaching_start_limit_within_window_raises_one_cycling_anomaly():
    detector = cycling()
    detector.evaluate(at(0, -1))

    found = pulses(detector, starts=6, every_minutes=5)

    assert len(found) == 1
    anomaly = found[0]
    assert anomaly.kind == "cycling"
    assert anomaly.score == 4
    assert anomaly.threshold == 4
    assert anomaly.timestamp == T0 + timedelta(minutes=15)


def test_starts_spread_wider_than_window_do_not_alarm():
    detector = cycling()
    detector.evaluate(at(0, -1))

    assert pulses(detector, starts=6, every_minutes=20) == []


def test_alarm_rearms_after_start_count_falls_below_limit():
    detector = cycling()
    detector.evaluate(at(0, -1))
    assert len(pulses(detector, starts=4, every_minutes=5)) == 1

    assert len(pulses(detector, starts=4, every_minutes=5, first_minute=200)) == 1


def test_value_changes_while_on_are_not_new_starts():
    detector = cycling(max_starts=2)
    detector.evaluate(at(0, 0))
    for minute, value in enumerate([2.1, 3.0, 4.7, 2.2, 5.0], start=1):
        assert detector.evaluate(at(value, minute)) is None


def test_boolean_points_cycle():
    detector = cycling(max_starts=3)
    found = []
    for minute in range(8):
        anomaly = detector.evaluate(at(minute % 2 == 1, minute))
        if anomaly is not None:
            found.append(anomaly)

    assert [anomaly.kind for anomaly in found] == ["cycling"]


def test_cycling_detection_is_off_by_default():
    detector = RollingMadDetector(cooldown_minutes=0)
    detector.evaluate(at(0, -1))

    assert DetectorSettings().cycling_max_starts == 0
    assert all(anomaly.kind != "cycling" for anomaly in pulses(detector, starts=20, every_minutes=2))


def test_rule_enables_cycling_for_matching_points_only():
    detector = RollingMadDetector()
    detector.configure(DetectorSettings(), [DetectionRule("*/nvoOA_DmprCMD", cycling_max_starts=4)])
    detector.set_point_paths({"ns=1;i=7": DAMPER, "ns=1;i=8": "Loytec ROOT/Other/Valve"})
    for node in ("ns=1;i=7", "ns=1;i=8"):
        detector.evaluate(at(0, -1, node))

    assert len(pulses(detector, 6, 5, node_id="ns=1;i=7")) == 1
    assert pulses(detector, 6, 5, node_id="ns=1;i=8") == []


@pytest.mark.parametrize("settings", [{"cycling_max_starts": -1}, {"cycling_window_minutes": 0}])
def test_cycling_settings_are_validated(settings):
    with pytest.raises(ValueError):
        DetectorSettings(**settings)


def test_count_hovering_at_the_limit_does_not_realarm():
    detector = cycling(max_starts=4, window=60)
    detector.evaluate(at(0, -1))
    found = []
    # Starts at 0, 10, 20, 30 alarm at 30; at 70 the window holds 3 starts, at 75 four again.
    for minute in (0, 10, 20, 30, 70, 75):
        for sample in (at(2.1, minute), at(0, minute + 1)):
            if (anomaly := detector.evaluate(sample)) is not None:
                found.append(anomaly)

    assert [anomaly.timestamp for anomaly in found] == [T0 + timedelta(minutes=30)]
