import math

import pytest

from reportr.core.pipeline.rolling_mad import DetectionRule, DetectorSettings, RollingMadDetector


def warmed(sample_factory, values, **settings):
    detector = RollingMadDetector(cooldown_minutes=0, **settings)
    for index, value in enumerate(values):
        assert detector.evaluate(sample_factory(value, offset=index)) is None
    return detector, len(values)


def test_min_change_ignores_one_sensor_step_on_constant_baseline(sample_factory):
    detector, offset = warmed(
        sample_factory, [0.024] * 10, window_size=50, min_samples=10, threshold=6.0, min_change=0.01
    )

    assert detector.evaluate(sample_factory(0.020, offset=offset)) is None


def test_min_change_still_flags_change_at_least_that_large(sample_factory):
    detector, offset = warmed(
        sample_factory, [0.024] * 10, window_size=50, min_samples=10, threshold=6.0, min_change=0.01
    )

    anomaly = detector.evaluate(sample_factory(0.068, offset=offset))  # a damper-sized jump
    assert anomaly is not None and anomaly.kind == "outlier"


def test_min_change_gates_high_scores_on_small_changes(sample_factory):
    detector, offset = warmed(
        sample_factory, [10, 11, 9] * 4, window_size=50, min_samples=12, threshold=6.0, min_change=25.0
    )

    assert detector.evaluate(sample_factory(30, offset=offset)) is None  # score 13.5, change 20
    assert detector.evaluate(sample_factory(10, offset=offset + 1)) is None
    assert detector.evaluate(sample_factory(60, offset=offset + 2)) is not None  # change 50


def test_default_keeps_infinite_score_for_change_from_constant_baseline(sample_factory):
    detector, offset = warmed(sample_factory, [0.024] * 10, window_size=50, min_samples=10, threshold=6.0)

    anomaly = detector.evaluate(sample_factory(0.020, offset=offset))
    assert anomaly is not None and math.isinf(anomaly.score)


def test_rule_sets_min_change_per_point():
    detector = RollingMadDetector()
    detector.configure(DetectorSettings(), [DetectionRule("*/BldgStatic", min_change=0.01)])

    assert detector.rules[0].apply_to(DetectorSettings()).min_change == 0.01


@pytest.mark.parametrize("make", [
    lambda: DetectorSettings(min_change=-0.1),
    lambda: DetectionRule("*", min_change=-0.1),
])
def test_min_change_must_not_be_negative(make):
    with pytest.raises(ValueError):
        make()
