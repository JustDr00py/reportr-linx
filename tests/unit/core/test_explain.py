from datetime import datetime, timezone

from reportr.core.models import Anomaly
from reportr.core.pipeline.explain import explain
from reportr.core.pipeline.rolling_mad import DetectorSettings

AT = datetime(2026, 1, 1, tzinfo=timezone.utc)


def outlier(value, baseline, score, threshold=6.0):
    return Anomaly("LINX-A|ns=1;i=1", AT, value, score, threshold, baseline)


def test_spike_up_explains_size_against_normal_variation():
    result = explain(outlier(0.068, 0.016, 7.4), "BldgStatic", DetectorSettings(window_size=100))

    assert result.headline == "Spike up: 0.068 vs usual 0.016"
    text = result.as_text()
    assert "BldgStatic jumped up to 0.068" in text
    assert "median of the last 100 samples" in text
    assert "+0.052" in text and "+325%" in text
    assert "±0.00703" in text and "7.4×" in text and "alarm level 6" in text
    assert result.causes and "Possible causes (not a diagnosis)" in text
    assert "suppress while" in result.tip


def test_drop_and_zero_baseline():
    drop = explain(outlier(2.0, 10.0, 8.0), "Pressure")
    assert drop.headline == "Drop: 2 vs usual 10"
    assert "Pressure dropped to 2" in drop.as_text() and "-80%" in drop.as_text()
    assert "recent samples" in drop.as_text()

    from_zero = explain(outlier(3.0, 0.0, 9.0), "Flow")
    assert "%" not in "".join(from_zero.details)


def test_change_from_a_constant_value():
    result = explain(outlier(5.0, 4.0, float("inf")), "Setpoint")

    assert result.headline == "Changed from constant 4 to 5"
    assert "had not changed at all" in result.as_text()
    assert "minimum change" in result.tip


def test_stale_value():
    stale = Anomaly("LINX-A|ns=1;i=2", AT, 4.7, 26.0, 24.0, 4.7, kind="stale")

    result = explain(stale, "Damper")

    assert result.headline == "No change for 26.0 h (limit 24 h)"
    assert "Damper has stayed at 4.7 for 26.0 hours" in result.as_text()
    assert any("communication" in cause for cause in result.causes)
    assert "stale detection off" in result.tip


def test_short_cycling_uses_the_points_window_when_known():
    cycling = Anomaly("LINX-A|ns=1;i=3", AT, 1.0, 7, 6, 0.0, kind="cycling")

    known = explain(cycling, "Fan", DetectorSettings(cycling_max_starts=6, cycling_window_minutes=45))
    unknown = explain(cycling, "Fan")

    assert known.headline == "Switched on 7 times in 45 min (limit 6)"
    assert unknown.headline == "Switched on 7 times within the cycling window (limit 6)"
    assert any("tuned" in cause for cause in known.causes)


def test_unknown_kind_falls_back_to_the_numbers():
    odd = Anomaly("LINX-A|ns=1;i=4", AT, 1.5, 2.5, 2.0, 1.0, kind="future-kind")

    result = explain(odd, "X")

    assert "future-kind" in result.headline
    assert "1.5" in result.as_text() and "2.5" in result.as_text()


def test_units_are_shown_with_every_value():
    spike = explain(outlier(0.068, 0.016, 7.4), "BldgStatic", DetectorSettings(window_size=100), unit="inH2O")

    assert spike.headline == "Spike up: 0.068 inH2O vs usual 0.016 inH2O"
    text = spike.as_text()
    assert "jumped up to 0.068 inH2O" in text and "Usual value: 0.016 inH2O" in text
    assert "+0.052 inH2O (+325%)" in text and "±0.00703 inH2O" in text

    stale = explain(Anomaly("A|n", AT, 4.7, 26.0, 24.0, 4.7, kind="stale"), "Damper", unit="%")
    assert "stayed at 4.7 %" in stale.as_text()
    constant = explain(outlier(5.0, 4.0, float("inf")), "SP", unit="°C")
    assert constant.headline == "Changed from constant 4 °C to 5 °C"
    assert explain(outlier(0.068, 0.016, 7.4), "X").headline == "Spike up: 0.068 vs usual 0.016"
