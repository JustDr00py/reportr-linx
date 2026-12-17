import math
from datetime import datetime, timedelta, timezone

import pytest

from reportr.core.models import Sample
from reportr.core.pipeline.rolling_mad import DetectorSettings, RollingMadDetector


def test_detector_warms_up_before_flagging(sample_factory):
    detector = RollingMadDetector(window_size=5, min_samples=3, threshold=3.0)

    assert detector.evaluate(sample_factory(10)) is None
    assert detector.evaluate(sample_factory(11, offset=1)) is None
    assert detector.evaluate(sample_factory(9, offset=2)) is None


def test_detector_flags_spike_with_robust_score(sample_factory):
    detector = RollingMadDetector(window_size=5, min_samples=3, threshold=3.0)
    for index, value in enumerate([10, 11, 9]):
        detector.evaluate(sample_factory(value, offset=index))

    anomaly = detector.evaluate(sample_factory(50, offset=3))

    assert anomaly is not None
    assert anomaly.node_id == "ns=2;s=Temperature"
    assert anomaly.value == 50
    assert anomaly.score > 3.0
    assert anomaly.threshold == 3.0


def test_detector_handles_constant_baseline(sample_factory):
    detector = RollingMadDetector(window_size=5, min_samples=2, threshold=3.0)
    detector.evaluate(sample_factory(10))
    detector.evaluate(sample_factory(10, offset=1))

    assert detector.evaluate(sample_factory(10, offset=2)) is None
    anomaly = detector.evaluate(sample_factory(11, offset=3))
    assert anomaly is not None
    assert math.isinf(anomaly.score)


def test_detector_ignores_bad_quality_and_non_finite_values(sample_factory):
    detector = RollingMadDetector(window_size=5, min_samples=2, threshold=3.0)
    detector.evaluate(sample_factory(10))
    detector.evaluate(sample_factory(10, offset=1))

    assert detector.evaluate(sample_factory(1000, quality="Bad", offset=2)) is None
    assert detector.evaluate(sample_factory(float("nan"), offset=3)) is None
    assert detector.evaluate(sample_factory(float("inf"), offset=4)) is None
    assert detector.evaluate(sample_factory(10, offset=5)) is None


def test_detector_keeps_independent_baselines(sample_factory):
    detector = RollingMadDetector(window_size=5, min_samples=2, threshold=3.0)
    detector.evaluate(sample_factory(10, node_id="ns=2;s=A"))
    detector.evaluate(sample_factory(100, node_id="ns=2;s=B"))
    detector.evaluate(sample_factory(10, node_id="ns=2;s=A", offset=1))
    detector.evaluate(sample_factory(100, node_id="ns=2;s=B", offset=1))

    assert detector.evaluate(sample_factory(10, node_id="ns=2;s=A", offset=2)) is None
    assert detector.evaluate(sample_factory(100, node_id="ns=2;s=B", offset=2)) is None


def test_detector_rejects_non_numeric_values(sample_factory):
    detector = RollingMadDetector(window_size=5, min_samples=1)

    assert detector.evaluate(sample_factory("running")) is None
    assert detector.evaluate(sample_factory(True)) is None


@pytest.mark.parametrize(
    "window_size, min_samples, threshold",
    [(1, 1, 6.0), (10, 0, 6.0), (10, 11, 6.0), (10, 5, 0.0), (10, 5, -1.0)],
)
def test_detector_settings_reject_invalid_values(window_size, min_samples, threshold):
    with pytest.raises(ValueError):
        DetectorSettings(window_size, min_samples, threshold)


def test_detector_exposes_its_settings():
    detector = RollingMadDetector(window_size=20, min_samples=5, threshold=4.5)

    assert detector.settings == DetectorSettings(20, 5, 4.5)


def test_shrinking_window_keeps_most_recent_history(sample_factory):
    detector = RollingMadDetector(window_size=6, min_samples=6, threshold=3.0)
    for index, value in enumerate([100, 100, 100, 10, 11, 9]):
        detector.evaluate(sample_factory(value, offset=index))

    detector.configure(DetectorSettings(window_size=3, min_samples=3, threshold=3.0))
    anomaly = detector.evaluate(sample_factory(50, offset=6))

    assert anomaly is not None
    assert anomaly.baseline == 10


def test_threshold_change_applies_to_next_sample_without_new_warm_up(sample_factory):
    detector = RollingMadDetector(window_size=10, min_samples=3, threshold=3.0)
    for index, value in enumerate([10, 11, 9]):
        detector.evaluate(sample_factory(value, offset=index))

    detector.configure(DetectorSettings(window_size=10, min_samples=3, threshold=1000.0))
    assert detector.evaluate(sample_factory(50, offset=3)) is None

    detector.configure(DetectorSettings(window_size=10, min_samples=3, threshold=3.0))
    anomaly = detector.evaluate(sample_factory(50, offset=4))
    assert anomaly is not None
    assert anomaly.threshold == 3.0


def test_raising_warm_up_defers_detection_until_history_is_long_enough(sample_factory):
    detector = RollingMadDetector(window_size=10, min_samples=3, threshold=3.0)
    for index, value in enumerate([10, 11, 9]):
        detector.evaluate(sample_factory(value, offset=index))

    detector.configure(DetectorSettings(window_size=10, min_samples=5, threshold=3.0))

    assert detector.evaluate(sample_factory(50, offset=3)) is None
    assert detector.evaluate(sample_factory(10, offset=4)) is None
    assert detector.evaluate(sample_factory(50, offset=5)) is not None


def warmed(sample_factory, values, **settings):
    detector = RollingMadDetector(**settings)
    for index, value in enumerate(values):
        assert detector.evaluate(sample_factory(value, offset=index)) is None
    return detector, len(values)


def test_sustained_shift_raises_one_anomaly_per_episode(sample_factory):
    detector, offset = warmed(
        sample_factory, [10, 11, 9] * 4, window_size=100, min_samples=12, threshold=6.0
    )

    results = [detector.evaluate(sample_factory(30, offset=offset + i)) for i in range(5)]

    assert sum(result is not None for result in results) == 1
    assert results[0] is not None


def test_episode_ends_when_score_falls_below_half_threshold(sample_factory):
    detector, offset = warmed(
        sample_factory,
        [10, 11, 9] * 10,
        window_size=100,
        min_samples=30,
        threshold=6.0,
        cooldown_minutes=0,
    )
    assert detector.evaluate(sample_factory(30, offset=offset)) is not None
    assert detector.evaluate(sample_factory(30, offset=offset + 1)) is None

    assert detector.evaluate(sample_factory(10, offset=offset + 2)) is None
    assert detector.evaluate(sample_factory(30, offset=offset + 3)) is not None


def test_episodes_are_tracked_per_node(sample_factory):
    detector = RollingMadDetector(window_size=10, min_samples=3, threshold=3.0)
    for node in ("ns=2;s=A", "ns=2;s=B"):
        for index, value in enumerate([10, 11, 9]):
            detector.evaluate(sample_factory(value, node_id=node, offset=index))

    assert detector.evaluate(sample_factory(50, node_id="ns=2;s=A", offset=3)) is not None
    assert detector.evaluate(sample_factory(50, node_id="ns=2;s=B", offset=3)) is not None


def timed(value, minutes, node_id="ns=2;s=Temperature"):
    timestamp = datetime(2026, 1, 1, tzinfo=timezone.utc) + timedelta(minutes=minutes)
    return Sample(node_id, value, timestamp, timestamp, "Good")


def warmed_timed(minutes_per_sample=0.5, **settings):
    detector = RollingMadDetector(**settings)
    minute = 0.0
    for value in [10, 11, 9] * 10:
        assert detector.evaluate(timed(value, minute)) is None
        minute += minutes_per_sample
    return detector, minute


def test_cooldown_suppresses_new_episode_on_same_point(sample_factory):
    detector, minute = warmed_timed(threshold=6.0, cooldown_minutes=10)

    assert detector.evaluate(timed(30, minute)) is not None
    assert detector.evaluate(timed(10, minute + 1)) is None  # episode re-arms
    assert detector.evaluate(timed(30, minute + 2)) is None  # but cooldown holds
    assert detector.evaluate(timed(10, minute + 9)) is None
    assert detector.evaluate(timed(30, minute + 10.5)) is not None


def test_zero_cooldown_allows_each_new_episode():
    detector, minute = warmed_timed(threshold=6.0, cooldown_minutes=0)

    assert detector.evaluate(timed(30, minute)) is not None
    assert detector.evaluate(timed(10, minute + 1)) is None
    assert detector.evaluate(timed(30, minute + 2)) is not None


def test_cooldown_is_tracked_per_point():
    detector = RollingMadDetector(window_size=50, min_samples=3, threshold=3.0, cooldown_minutes=10)
    for node in ("ns=2;s=A", "ns=2;s=B"):
        for index, value in enumerate([10, 11, 9]):
            detector.evaluate(timed(value, index, node))

    assert detector.evaluate(timed(50, 4, "ns=2;s=A")) is not None
    assert detector.evaluate(timed(50, 5, "ns=2;s=B")) is not None


@pytest.mark.parametrize("cooldown_minutes", [-1, -0.5])
def test_cooldown_must_not_be_negative(cooldown_minutes):
    with pytest.raises(ValueError):
        DetectorSettings(cooldown_minutes=cooldown_minutes)


def test_detector_settings_have_no_spread_floor():
    assert not hasattr(DetectorSettings(), "spread_floor")
