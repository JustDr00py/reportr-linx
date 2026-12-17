import pytest

from reportr.core.pipeline.rolling_mad import (
    DetectionRule,
    DetectorSettings,
    RollingMadDetector,
    resolve_settings,
)

DEFAULT = DetectorSettings(window_size=100, min_samples=3, threshold=3.0, cooldown_minutes=0)
VFD = "Loytec ROOT/CEA709 Port/Datapoints/VFD-1/nvoSpeed"
STATS = "Loytec ROOT/CEA709 Port/Statistics/Packet Rate"


def test_rule_matches_path_glob_case_insensitively():
    rule = DetectionRule("*/datapoints/vfd-*/*")

    assert rule.matches(VFD)
    assert not rule.matches(STATS)


def test_first_matching_rule_wins_and_unmatched_paths_use_default():
    rules = [DetectionRule("*/VFD-1/*", threshold=9.0), DetectionRule("*/VFD-*/*", threshold=5.0)]

    assert resolve_settings(DEFAULT, rules, VFD).threshold == 9.0
    assert resolve_settings(DEFAULT, rules, STATS) == DEFAULT


def test_rule_overrides_inherit_unset_fields_from_default():
    settings = resolve_settings(DEFAULT, [DetectionRule("*", window_size=60, cooldown_minutes=15)], VFD)

    assert settings == DetectorSettings(60, 3, 3.0, 15)


def test_disabled_rule_turns_detection_off():
    assert resolve_settings(DEFAULT, [DetectionRule("*/Statistics/*", enabled=False)], STATS) is None


def test_rule_that_produces_invalid_settings_is_rejected():
    with pytest.raises(ValueError):
        resolve_settings(DEFAULT, [DetectionRule("*", window_size=5, min_samples=10)], VFD)


def test_rule_requires_a_pattern():
    with pytest.raises(ValueError):
        DetectionRule("  ")


def spike_after_warm_up(detector, sample_factory, node_id):
    for index, value in enumerate([10, 11, 9]):
        detector.evaluate(sample_factory(value, node_id=node_id, offset=index))
    return detector.evaluate(sample_factory(50, node_id=node_id, offset=3))


def test_detector_skips_points_whose_rule_disables_detection(sample_factory):
    detector = RollingMadDetector(100, 3, 3.0, 0)
    detector.configure(DEFAULT, [DetectionRule("*/Statistics/*", enabled=False)])
    detector.set_point_paths({"ns=1;i=1": STATS, "ns=1;i=2": VFD})

    assert spike_after_warm_up(detector, sample_factory, "ns=1;i=1") is None
    assert spike_after_warm_up(detector, sample_factory, "ns=1;i=2") is not None


def test_detector_applies_per_point_threshold_override(sample_factory):
    detector = RollingMadDetector(100, 3, 3.0, 0)
    detector.configure(DEFAULT, [DetectionRule("*/VFD-*/*", threshold=1000.0)])
    detector.set_point_paths({"ns=1;i=1": STATS, "ns=1;i=2": VFD})

    assert spike_after_warm_up(detector, sample_factory, "ns=1;i=2") is None
    anomaly = spike_after_warm_up(detector, sample_factory, "ns=1;i=1")
    assert anomaly is not None and anomaly.threshold == 3.0


def test_points_without_known_path_use_default(sample_factory):
    detector = RollingMadDetector(100, 3, 3.0, 0)
    detector.configure(DEFAULT, [DetectionRule("*", enabled=False)])

    # A path rule cannot match a point whose path is unknown, so the default applies.
    assert spike_after_warm_up(detector, sample_factory, "ns=1;i=9") is not None


def test_rule_window_override_trims_existing_history(sample_factory):
    detector = RollingMadDetector(6, 6, 3.0, 0)
    detector.set_point_paths({"ns=1;i=1": VFD})
    for index, value in enumerate([100, 100, 100, 10, 11, 9]):
        detector.evaluate(sample_factory(value, node_id="ns=1;i=1", offset=index))

    detector.configure(
        DetectorSettings(6, 6, 3.0, 0), [DetectionRule("*/VFD-*/*", window_size=3, min_samples=3)]
    )
    anomaly = detector.evaluate(sample_factory(50, node_id="ns=1;i=1", offset=6))

    assert anomaly is not None and anomaly.baseline == 10


def test_configure_without_rules_keeps_current_rules():
    detector = RollingMadDetector()
    rules = (DetectionRule("*/Statistics/*", enabled=False),)
    detector.configure(DetectorSettings(), list(rules))

    detector.configure(DetectorSettings(threshold=8.0))

    assert detector.rules == rules


def test_rule_can_turn_outliers_off_but_keep_cycling(sample_factory):
    from datetime import datetime, timedelta, timezone

    from reportr.core.models import Sample

    detector = RollingMadDetector(100, 3, 3.0, 0)
    detector.configure(DEFAULT, [DetectionRule("*/nvo*CMD", outliers=False, cycling_max_starts=2)])
    detector.set_point_paths({"ns=1;i=1": "Loytec ROOT/CEA709 Port/Datapoints/UHC400-7/nvoOA_DmprCMD"})
    start = datetime(2026, 11, 19, tzinfo=timezone.utc)
    kinds = []
    for minute, value in enumerate([0, 0, 0, 0, 5, 0, 5, 0]):
        stamp = start + timedelta(minutes=minute)
        if (anomaly := detector.evaluate(Sample("ns=1;i=1", value, stamp, stamp, "Good"))) is not None:
            kinds.append(anomaly.kind)

    assert kinds == ["cycling"]


def test_outliers_are_on_by_default():
    assert DetectorSettings().outliers is True
    assert DetectionRule("*").apply_to(DEFAULT).outliers is True


def test_detector_reports_each_points_effective_settings():
    from reportr.core.pipeline.rolling_mad import DetectorSettings, RollingMadDetector

    detector = RollingMadDetector(100, 3, 3.0, 0)
    detector.configure(DetectorSettings(window_size=100, min_samples=3, threshold=3.0, cooldown_minutes=0), [
        DetectionRule("*/Fans/*", cycling_max_starts=4, cycling_window_minutes=30),
        DetectionRule("*/Statistics/*", enabled=False),
    ])
    detector.set_point_paths({"A|fan": "A/Fans/F1", "A|stat": "A/Statistics/S1"})

    assert detector.settings_for("A|fan").cycling_window_minutes == 30
    assert detector.settings_for("A|stat") is None
    assert detector.settings_for("A|unknown").window_size == 100
