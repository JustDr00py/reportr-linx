"""PNG charts for PDF reports. Uses matplotlib's object API (no pyplot global state), so it
is safe to call from worker threads."""

from __future__ import annotations

import io
from datetime import datetime
from zoneinfo import ZoneInfo

import matplotlib

matplotlib.use("Agg")
from matplotlib.dates import AutoDateLocator, ConciseDateFormatter  # noqa: E402
from matplotlib.figure import Figure  # noqa: E402

PALETTE = ["#2563eb", "#dc2626", "#059669", "#d97706", "#7c3aed", "#0891b2", "#db2777", "#4b5563"]


def _png(figure: Figure) -> bytes:
    buffer = io.BytesIO()
    figure.savefig(buffer, format="png", dpi=150, bbox_inches="tight")
    return buffer.getvalue()


def trend_chart(
    series: list[tuple[str, str, list[tuple[datetime, float | None]]]],
    tz: ZoneInfo,
    title: str = "",
    step: bool = False,
) -> bytes:
    """``series``: (label, unit, points). Pens with the first unit use the left axis; other
    units share the right axis (labelled with all of them)."""
    figure = Figure(figsize=(10, 3.6))
    axis = figure.add_subplot(1, 1, 1)
    units: list[str] = []
    for _, unit, _ in series:
        if unit not in units:
            units.append(unit)
    right = axis.twinx() if len(units) > 1 else None
    for index, (label, unit, points) in enumerate(series):
        target = axis if (right is None or unit == units[0]) else right
        xs = [at.astimezone(tz) for at, _ in points]
        ys = [value for _, value in points]
        color = PALETTE[index % len(PALETTE)]
        name = f"{label} ({unit})" if unit else label
        if step:
            target.step(xs, ys, where="post", color=color, linewidth=1.2, label=name)
        else:
            target.plot(xs, ys, color=color, linewidth=1.2, label=name)
    axis.set_ylabel(units[0] if units else "")
    if right is not None:
        right.set_ylabel(" / ".join(unit for unit in units[1:] if unit))
    locator = AutoDateLocator(tz=tz)
    axis.xaxis.set_major_locator(locator)
    axis.xaxis.set_major_formatter(ConciseDateFormatter(locator, tz=tz))
    axis.grid(True, color="#e5e7eb", linewidth=0.6)
    axis.spines["top"].set_visible(False)
    handles, labels = axis.get_legend_handles_labels()
    if right is not None:
        more_handles, more_labels = right.get_legend_handles_labels()
        handles += more_handles
        labels += more_labels
    if handles:
        axis.legend(handles, labels, loc="upper left", fontsize=7, frameon=False,
                    ncol=min(len(handles), 3))
    if title:
        axis.set_title(title, fontsize=10, loc="left")
    return _png(figure)


def daily_kwh_chart(daily: list[tuple[str, float]], title: str = "Daily energy (kWh)") -> bytes:
    figure = Figure(figsize=(10, 2.8))
    axis = figure.add_subplot(1, 1, 1)
    labels = [day[5:] for day, _ in daily]  # MM-DD
    axis.bar(range(len(daily)), [value for _, value in daily], color=PALETTE[0], width=0.75)
    axis.set_xticks(range(len(daily)))
    axis.set_xticklabels(labels, rotation=90, fontsize=6)
    axis.set_ylabel("kWh")
    axis.grid(True, axis="y", color="#e5e7eb", linewidth=0.6)
    axis.set_axisbelow(True)
    axis.spines["top"].set_visible(False)
    axis.spines["right"].set_visible(False)
    axis.set_title(title, fontsize=10, loc="left")
    return _png(figure)
