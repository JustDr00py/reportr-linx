# Vendored from OPC-AD (models.py); keep in sync by hand.

from dataclasses import dataclass
from datetime import datetime


@dataclass(frozen=True, slots=True)
class DataPoint:
    node_id: str
    browse_name: str
    display_name: str
    data_type: str
    # Browse path below Objects, e.g. "Loytec ROOT/CEA709 Port/nvoOSARH". Distinguishes
    # same-named points and is what detection rules match against.
    path: str = ""
    # Engineering unit, e.g. "°C" or "inH2O": from the server's EngineeringUnits property
    # when it publishes one, or set by hand. "" when unknown.
    unit: str = ""


@dataclass(frozen=True, slots=True)
class Sample:
    node_id: str
    value: float | int | str | bool | None
    timestamp: datetime
    source_timestamp: datetime | None
    quality: str


@dataclass(frozen=True, slots=True)
class Anomaly:
    node_id: str
    timestamp: datetime
    value: float
    score: float
    threshold: float
    baseline: float
    # "outlier" (rolling MAD score) or "stale" (value unchanged too long; score = hours).
    kind: str = "outlier"
