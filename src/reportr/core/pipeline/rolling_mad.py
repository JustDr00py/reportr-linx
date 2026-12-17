# Vendored from OPC-AD (pipeline/rolling_mad.py); keep in sync by hand.

import threading
from collections import deque
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from fnmatch import fnmatchcase
from statistics import median

from reportr.core.models import Anomaly, Sample


@dataclass(frozen=True, slots=True)
class DetectorSettings:
    window_size: int = 100
    min_samples: int = 30
    threshold: float = 6.0
    # Minimum time between anomalies on the same point, measured on sample timestamps so
    # live runs and replays behave identically. 0 disables the cooldown.
    cooldown_minutes: float = 10.0
    # Flag a point whose value has not changed for this long (0 = off). Off by default
    # because many points (setpoints, registers) are legitimately constant.
    stale_after_hours: float = 0.0
    # Flag a point that switches on (above 0 / True) this many times within the window
    # (0 = off), e.g. a damper or fan command short-cycling.
    cycling_max_starts: int = 0
    cycling_window_minutes: float = 60.0
    # Suppress outlier alarms while a monitored point matching this path pattern is on
    # (value > 0), and for suppress_minutes after it turns off. Set per rule.
    suppress_while: str | None = None
    suppress_minutes: float = 5.0
    # Smallest difference from the baseline, in the point's engineering units, that can
    # alarm. Gates out single sensor steps on a constant (zero-MAD) baseline and tiny
    # moves on near-zero counters. 0 = no gate; set per rule because units differ.
    min_change: float = 0.0
    # Rolling-MAD outlier alarms; off for e.g. command points where only stale and
    # cycling detection are meaningful.
    outliers: bool = True

    def __post_init__(self) -> None:
        if self.window_size < 2:
            raise ValueError("window_size must be at least 2")
        if not 1 <= self.min_samples <= self.window_size:
            raise ValueError("min_samples must be between 1 and window_size")
        if self.threshold <= 0:
            raise ValueError("threshold must be positive")
        if self.cooldown_minutes < 0:
            raise ValueError("cooldown_minutes must not be negative")
        if self.stale_after_hours < 0:
            raise ValueError("stale_after_hours must not be negative")
        if self.cycling_max_starts < 0:
            raise ValueError("cycling_max_starts must not be negative")
        if self.cycling_window_minutes <= 0:
            raise ValueError("cycling_window_minutes must be positive")
        if self.suppress_minutes < 0:
            raise ValueError("suppress_minutes must not be negative")
        if self.min_change < 0:
            raise ValueError("min_change must not be negative")


@dataclass(frozen=True, slots=True)
class DetectionRule:
    """Per-point detection settings selected by a glob on the point's browse path.

    ``None`` fields inherit the default settings; ``enabled=False`` turns detection off.
    """

    pattern: str
    enabled: bool = True
    outliers: bool | None = None
    threshold: float | None = None
    window_size: int | None = None
    min_samples: int | None = None
    cooldown_minutes: float | None = None
    stale_after_hours: float | None = None
    cycling_max_starts: int | None = None
    cycling_window_minutes: float | None = None
    suppress_while: str | None = None
    suppress_minutes: float | None = None
    min_change: float | None = None

    def __post_init__(self) -> None:
        if not self.pattern.strip():
            raise ValueError("A rule needs a path pattern")
        if self.suppress_while is not None and not self.suppress_while.strip():
            raise ValueError("suppress_while needs a path pattern")
        if self.suppress_minutes is not None and self.suppress_minutes < 0:
            raise ValueError("suppress_minutes must not be negative")
        if self.min_change is not None and self.min_change < 0:
            raise ValueError("min_change must not be negative")

    def matches(self, path: str) -> bool:
        return fnmatchcase(path.casefold(), self.pattern.casefold())

    def apply_to(self, default: DetectorSettings) -> DetectorSettings:
        overrides = {
            name: value
            for name in (
                "threshold", "window_size", "min_samples", "cooldown_minutes",
                "stale_after_hours", "cycling_max_starts", "cycling_window_minutes",
                "suppress_while", "suppress_minutes", "min_change", "outliers",
            )
            if (value := getattr(self, name)) is not None
        }
        return replace(default, **overrides)


def resolve_settings(
    default: DetectorSettings, rules: Iterable[DetectionRule], path: str
) -> DetectorSettings | None:
    """Effective settings for a path: first matching rule wins; None means detection off.

    Raises ValueError when a matching rule combines with the default into invalid settings.
    """
    for rule in rules:
        if not rule.matches(path):
            continue
        return rule.apply_to(default) if rule.enabled else None
    return default


def check_rules(default: DetectorSettings, rules: Iterable[DetectionRule]) -> None:
    """Raise ValueError naming the first rule (1-based) that is invalid with this default."""
    for number, rule in enumerate(rules, start=1):
        if rule.enabled:
            try:
                rule.apply_to(default)
            except ValueError as error:
                raise ValueError(f"Rule {number}: {error}") from error


# An episode ends when the score falls below this fraction of the threshold. The gap
# between raising and clearing levels prevents alarms flapping around the threshold.
EPISODE_CLEAR_FRACTION = 0.5


class RollingMadDetector:
    """Per-node rolling median/MAD detector.

    `evaluate` runs on the pipeline writer thread while `configure` and
    `set_point_paths` are called from the GUI thread, so all hold a lock. Each node's
    effective settings come from the default plus the first rule matching its browse
    path. Reconfiguring keeps each node's history: a smaller window keeps the most
    recent values, and warm-up continues from the current length.

    Each node raises one anomaly per episode: once its score reaches the threshold it
    stays quiet until the score drops below EPISODE_CLEAR_FRACTION of the threshold.
    A new episode within the cooldown of the node's last anomaly is not reported, but
    still counts as an episode, so an excursion spanning the cooldown's end stays quiet.
    """

    def __init__(
        self,
        window_size: int = 100,
        min_samples: int = 30,
        threshold: float = 6.0,
        cooldown_minutes: float = 10.0,
        stale_after_hours: float = 0.0,
        cycling_max_starts: int = 0,
        cycling_window_minutes: float = 60.0,
        min_change: float = 0.0,
    ) -> None:
        self._settings = DetectorSettings(
            window_size, min_samples, threshold, cooldown_minutes, stale_after_hours,
            cycling_max_starts, cycling_window_minutes, min_change=min_change,
        )
        self._is_on: dict[str, bool] = {}
        self._off_since: dict[str, datetime] = {}
        self._starts: dict[str, deque[datetime]] = {}
        self._cycling_flagged: set[str] = set()
        # Last observed value and when it last changed, for stale detection.
        self._last_value: dict[str, tuple[float, datetime]] = {}
        self._stale_flagged: set[str] = set()
        self._rules: tuple[DetectionRule, ...] = ()
        self._paths: dict[str, str] = {}
        self._effective: dict[str, DetectorSettings | None] = {}
        self._history: dict[str, deque[float]] = {}
        self._in_episode: set[str] = set()
        self._last_anomaly: dict[str, datetime] = {}
        self._lock = threading.Lock()

    @property
    def settings(self) -> DetectorSettings:
        return self._settings

    @property
    def rules(self) -> tuple[DetectionRule, ...]:
        return self._rules

    def configure(
        self, settings: DetectorSettings, rules: Iterable[DetectionRule] | None = None
    ) -> None:
        with self._lock:
            self._settings = settings
            if rules is not None:
                self._rules = tuple(rules)
            self._re_resolve()

    def set_point_paths(self, paths: Mapping[str, str]) -> None:
        with self._lock:
            self._paths = dict(paths)
            self._re_resolve()

    def settings_for(self, node_id: str) -> DetectorSettings | None:
        """The point's effective settings (rules applied); None if detection is off."""
        with self._lock:
            return self._resolve(node_id)

    def _resolve(self, node_id: str) -> DetectorSettings | None:
        if node_id not in self._effective:
            path = self._paths.get(node_id)
            self._effective[node_id] = (
                self._settings
                if path is None
                else resolve_settings(self._settings, self._rules, path)
            )
        return self._effective[node_id]

    def _re_resolve(self) -> None:
        # Caller holds the lock. Drop cached settings and fit histories to new windows.
        self._effective.clear()
        for node_id, history in list(self._history.items()):
            effective = self._resolve(node_id)
            if effective is not None and history.maxlen != effective.window_size:
                self._history[node_id] = deque(history, maxlen=effective.window_size)

    def check_stale(self, now: datetime) -> list[Anomaly]:
        """Anomalies for points unchanged for at least their stale limit, once per episode.

        Time-driven because OPC UA subscriptions only report changes: a flatlined point
        sends nothing after its initial value.
        """
        found = []
        with self._lock:
            for node_id, (value, changed_at) in self._last_value.items():
                settings = self._resolve(node_id)
                if settings is None or not settings.stale_after_hours or node_id in self._stale_flagged:
                    continue
                hours = (now - changed_at).total_seconds() / 3600
                if hours >= settings.stale_after_hours:
                    self._stale_flagged.add(node_id)
                    found.append(Anomaly(
                        node_id=node_id,
                        timestamp=now,
                        value=value,
                        score=hours,
                        threshold=settings.stale_after_hours,
                        baseline=value,
                        kind="stale",
                    ))
        return found

    def _track_change(self, sample: Sample, value: float) -> None:
        # Caller holds the lock. The source timestamp is when the server saw the change.
        previous = self._last_value.get(sample.node_id)
        if previous is None or previous[0] != value:
            self._last_value[sample.node_id] = (value, sample.source_timestamp or sample.timestamp)
            self._stale_flagged.discard(sample.node_id)

    def evaluate(self, sample: Sample) -> Anomaly | None:
        if sample.quality != "Good" or not isinstance(sample.value, (int, float)):
            return None
        value = float(sample.value)
        if not -float("inf") < value < float("inf"):
            return None

        with self._lock:
            # On/off state is tracked even for points with detection off, because other
            # points' suppression conditions may refer to them.
            was_on = self._is_on.get(sample.node_id)
            on = value > 0
            self._is_on[sample.node_id] = on
            when = sample.source_timestamp or sample.timestamp
            if on:
                self._off_since.pop(sample.node_id, None)
            elif was_on:
                self._off_since[sample.node_id] = when
            settings = self._resolve(sample.node_id)
            if settings is None:
                return None
            self._track_change(sample, value)
            cycling = self._track_cycling(sample, value, settings, was_on, on)
            if isinstance(sample.value, bool):
                return cycling  # booleans are tracked for staleness and cycling only
            outlier = (
                self._evaluate_outlier(sample, value, settings) if settings.outliers else None
            )
        # Rare: one sample raising both; the cycling alarm wins (outlier state is updated).
        return cycling or outlier

    def _condition_active(self, pattern: str, when: datetime, hold_minutes: float) -> bool:
        # Caller holds the lock. True while a monitored point matching the pattern is on,
        # or turned off less than hold_minutes before `when`.
        hold = timedelta(minutes=hold_minutes)
        for node_id, path in self._paths.items():
            if not fnmatchcase(path.casefold(), pattern.casefold()):
                continue
            if self._is_on.get(node_id):
                return True
            off_since = self._off_since.get(node_id)
            if off_since is not None and when - off_since < hold:
                return True
        return False

    def _track_cycling(
        self, sample: Sample, value: float, settings: DetectorSettings,
        was_on: bool | None, on: bool,
    ) -> Anomaly | None:
        # Caller holds the lock. "On" means above zero (True for booleans); a start is an
        # off-to-on transition, counted in a rolling window ending at this sample's time.
        if not settings.cycling_max_starts:
            return None
        when = sample.source_timestamp or sample.timestamp
        window = timedelta(minutes=settings.cycling_window_minutes)
        starts = self._starts.setdefault(sample.node_id, deque())
        while starts and when - starts[0] >= window:
            starts.popleft()
        if was_on is False and on:
            starts.append(when)
        if sample.node_id in self._cycling_flagged:
            # Re-arm only well below the limit so a count hovering at it cannot flap.
            if len(starts) <= settings.cycling_max_starts * EPISODE_CLEAR_FRACTION:
                self._cycling_flagged.discard(sample.node_id)
            return None
        if len(starts) < settings.cycling_max_starts:
            return None
        self._cycling_flagged.add(sample.node_id)
        return Anomaly(
            node_id=sample.node_id,
            timestamp=when,
            value=value,
            score=len(starts),
            threshold=settings.cycling_max_starts,
            baseline=0.0,
            kind="cycling",
        )

    def _evaluate_outlier(
        self, sample: Sample, value: float, settings: DetectorSettings
    ) -> Anomaly | None:
        # Caller holds the lock.
        history = self._history.setdefault(sample.node_id, deque(maxlen=settings.window_size))
        if len(history) < settings.min_samples:
            history.append(value)
            return None

        baseline = median(history)
        deviation = median(abs(item - baseline) for item in history)
        history.append(value)

        difference = value - baseline
        if deviation == 0:
            score = 0.0 if difference == 0 else float("inf")
        else:
            score = abs(0.6745 * difference / deviation)

        if sample.node_id in self._in_episode:
            if score < settings.threshold * EPISODE_CLEAR_FRACTION:
                self._in_episode.discard(sample.node_id)
            return None
        if score < settings.threshold or abs(difference) < settings.min_change:
            return None
        self._in_episode.add(sample.node_id)
        if settings.suppress_while and self._condition_active(
            settings.suppress_while,
            sample.source_timestamp or sample.timestamp,
            settings.suppress_minutes,
        ):
            # Explained by the condition point; entering the episode keeps a value that
            # stays high after the hold from alarming mid-excursion.
            return None
        last = self._last_anomaly.get(sample.node_id)
        if last is not None and sample.timestamp - last < timedelta(minutes=settings.cooldown_minutes):
            return None
        self._last_anomaly[sample.node_id] = sample.timestamp
        return Anomaly(
            node_id=sample.node_id,
            timestamp=sample.timestamp,
            value=value,
            score=score,
            threshold=settings.threshold,
            baseline=baseline,
        )
