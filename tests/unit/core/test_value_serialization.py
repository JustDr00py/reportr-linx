import json
from datetime import datetime, timezone

import pytest

from reportr.core.storage.serialization import to_json_text, to_numeric_value


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (datetime(2026, 1, 1, tzinfo=timezone.utc), "2026-01-01T00:00:00+00:00"),
        (b"\x00\xff", "AP8="),
        ([1, b"\x02"], [1, "Ag=="]),
        (float("nan"), "NaN"),
        (float("inf"), "Infinity"),
        (float("-inf"), "-Infinity"),
    ],
)
def test_opcua_values_are_stored_in_json_safe_form(raw, expected):
    assert json.loads(to_json_text(raw)) == expected


def test_numeric_value_rejects_non_finite_and_non_numbers():
    assert to_numeric_value(2) == 2.0
    assert to_numeric_value(float("nan")) is None
    assert to_numeric_value("x") is None
    assert to_numeric_value(True) is None
