"""Builds report files: trend/stats reports and monthly tenant billing reports (PDF + CSV)."""

from __future__ import annotations

import asyncio
import csv
import io
import re
from collections import defaultdict
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

from reportlab.lib import colors
from reportlab.lib.pagesizes import LETTER, landscape
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import inch
from reportlab.platypus import (
    Image,
    KeepTogether,
    PageBreak,
    Paragraph,
    SimpleDocTemplate,
    Spacer,
    Table,
    TableStyle,
)

from reportr.billing.invoices import PointCost, point_costs
from reportr.db.pool import Database
from reportr.db.timeseries import point_stats, trend_series
from reportr.reports.charts import daily_kwh_chart, trend_chart

PENS_PER_CHART = 4
FLAG_TEXT = {
    "estimated": "A boundary reading was estimated (interpolated across a data gap).",
    "partial": "Logging started after the period began; usage is counted from the first reading.",
    "counter_reset": "The counter went backwards (meter replaced or reset); please review.",
    "glitch_ignored": "A short bad reading was ignored.",
    "implausible_jump": "An implausible jump in the counter was ignored; please review.",
    "no_data": "No readings for this meter in the period.",
}

_styles = getSampleStyleSheet()
H1 = ParagraphStyle("h1", parent=_styles["Heading1"], fontSize=16, spaceAfter=4)
H2 = ParagraphStyle("h2", parent=_styles["Heading2"], fontSize=12, spaceBefore=8, spaceAfter=4)
BODY = ParagraphStyle("body", parent=_styles["BodyText"], fontSize=8.5, leading=11)
SMALL = ParagraphStyle("small", parent=BODY, fontSize=7.5, textColor=colors.HexColor("#4b5563"))
TABLE_STYLE = TableStyle([
    ("FONT", (0, 0), (-1, -1), "Helvetica", 8),
    ("FONT", (0, 0), (-1, 0), "Helvetica-Bold", 8),
    ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#f3f4f6")),
    ("LINEBELOW", (0, 0), (-1, 0), 0.6, colors.HexColor("#9ca3af")),
    ("LINEBELOW", (0, 1), (-1, -1), 0.25, colors.HexColor("#e5e7eb")),
    ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
    ("ALIGN", (1, 1), (-1, -1), "RIGHT"),
    ("TOPPADDING", (0, 0), (-1, -1), 3),
    ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
])


TOTAL_STYLE = TableStyle([
    ("FONT", (0, -1), (-1, -1), "Helvetica-Bold", 8),
    ("LINEABOVE", (0, -1), (-1, -1), 0.6, colors.HexColor("#9ca3af")),
])


def slug(text: str) -> str:
    return re.sub(r"[^A-Za-z0-9]+", "-", text).strip("-").lower() or "report"


def fmt(value: float | None, digits: int = 2) -> str:
    if value is None:
        return "–"
    return f"{value:,.{digits}f}"


def money(amount: Decimal, currency: str) -> str:
    symbol = {"USD": "$", "EUR": "€", "GBP": "£", "CAD": "$", "AUD": "$"}.get(currency, "")
    return f"{symbol}{amount:,.2f}" + ("" if symbol else f" {currency}")


def _image(png: bytes, width: float) -> Image:
    image = Image(io.BytesIO(png))
    ratio = image.imageHeight / image.imageWidth
    image.drawWidth, image.drawHeight = width, width * ratio
    return image


def _footer(text: str):
    def draw(canvas, document):
        canvas.saveState()
        canvas.setFont("Helvetica", 7)
        canvas.setFillColor(colors.HexColor("#6b7280"))
        canvas.drawString(document.leftMargin, 0.4 * inch, text)
        canvas.drawRightString(document.pagesize[0] - document.rightMargin, 0.4 * inch,
                               f"Page {document.page}")
        canvas.restoreState()
    return draw


def _period_text(start: datetime, end: datetime, tz: ZoneInfo) -> str:
    return (f"{start.astimezone(tz):%Y-%m-%d %H:%M} – {end.astimezone(tz):%Y-%m-%d %H:%M} "
            f"({tz.key})")


# --- Trend reports ------------------------------------------------------------------------

async def load_points(db: Database, point_ids: list[int]) -> list[dict]:
    rows = await db.fetch(
        "SELECT p.id, p.key, p.display_name, p.path, p.unit, p.kind, d.name AS device "
        "FROM points p JOIN devices d ON d.id = p.device_id WHERE p.id = ANY(%s)",
        (list(point_ids),),
    )
    order = {point_id: index for index, point_id in enumerate(point_ids)}
    return sorted(rows, key=lambda row: order.get(row["id"], 0))


def point_label(point: dict) -> str:
    return f"{point['device']} · {point['display_name']}"


async def build_trend_report(
    db: Database, tz: ZoneInfo, definition: dict, start: datetime, end: datetime, out_dir: Path
) -> list[Path]:
    points = [p for p in await load_points(db, list(definition["point_ids"])) if p["kind"] != "text"]
    resolution, series = await trend_series(db, [point["key"] for point in points], start, end)
    # Energy counters picked for cost get a table row; they are only charted if also in point_ids.
    cost_points = [p for p in await load_points(db, list(definition.get("cost_point_ids") or []))
                   if p["kind"] == "energy_counter"]
    schedule = definition.get("cost_schedule") or "default"
    costs = await point_costs(db, cost_points, schedule, start, end, tz) if cost_points else {}
    charted = {point["id"] for point in points}
    rows = points + [point for point in cost_points if point["id"] not in charted]
    keys = [point["key"] for point in rows]
    binary = {p["key"] for p in rows if p["kind"] in ("binary", "multistate")}
    stats = await point_stats(db, keys, start, end, binary)
    anomalies = []
    if definition.get("include_anomalies", True) and keys:
        anomalies = await db.fetch(
            "SELECT node_id, timestamp, value, baseline, score, kind FROM anomalies "
            "WHERE node_id = ANY(%s) AND timestamp >= %s AND timestamp < %s ORDER BY timestamp",
            (keys, start, end),
        )
    name = definition["name"]
    stem = f"{slug(name)}_{start.astimezone(tz):%Y%m%d}-{end.astimezone(tz):%Y%m%d}"
    out_dir.mkdir(parents=True, exist_ok=True)
    formats = set(definition.get("formats") or ["pdf", "csv"])
    files: list[Path] = []
    if "pdf" in formats:
        path = out_dir / f"{stem}.pdf"
        await asyncio.to_thread(_trend_pdf, path, name, tz, start, end, points, series, stats,
                                anomalies, resolution, rows, costs, schedule)
        files.append(path)
    if "csv" in formats:
        files += _trend_csv(out_dir, stem, tz, points, series, stats, rows, costs)
    return files


def _cost_cells(cost: PointCost | None) -> list[str]:
    if cost is None:
        return ["", "", ""]
    return [f"{cost.kwh:,.3f}" if cost.kwh is not None else "–",
            f"{cost.rate:.4f}" if cost.rate is not None else "–",
            money(cost.amount, cost.currency) if cost.amount is not None else "–"]


def _cost_notes(rows: list[dict], costs: dict[int, PointCost], schedule: str, day: date) -> list[str]:
    notes = []
    if any(cost.rate is None for cost in costs.values()):
        notes.append(f"No rate in schedule '{schedule}' is effective on {day}. Add one on the Rates page.")
    else:
        notes.append(f"Cost = kWh used in the period × the '{schedule}' rate in effect on {day}.")
    for point in rows:
        for flag in costs[point["id"]].flags if point["id"] in costs else []:
            notes.append(f"{point_label(point)}: {FLAG_TEXT.get(flag, flag)}")
    return notes


def _trend_pdf(path, name, tz, start, end, points, series, stats, anomalies, resolution,
               table_points, costs, schedule) -> None:
    document = SimpleDocTemplate(str(path), pagesize=landscape(LETTER), leftMargin=0.5 * inch,
                                 rightMargin=0.5 * inch, topMargin=0.5 * inch,
                                 bottomMargin=0.6 * inch, title=name)
    width = document.width
    story = [Paragraph(name, H1),
             Paragraph(f"Period: {_period_text(start, end, tz)} · chart resolution: {resolution}", SMALL),
             Paragraph("Summary", H2)]
    rows = [["Point", "Unit", "Min", "Max", "Average", "Last", "Runtime h", "Starts", "Data %"]
            + (["kWh used", "Rate/kWh", "Cost"] if costs else [])]
    any_samples = False
    for point in table_points:
        item = stats[point["key"]]
        availability = 100.0 * item.good_count / item.count if item.count else None
        any_samples = any_samples or item.count > 0
        rows.append([
            Paragraph(point_label(point), BODY), point["unit"], fmt(item.min), fmt(item.max),
            fmt(item.avg), fmt(item.last),
            fmt(item.on_hours, 1) if item.on_hours is not None else "",
            str(item.starts) if item.starts is not None else "", fmt(availability, 1),
            *(_cost_cells(costs.get(point["id"])) if costs else []),
        ])
    widths = [0.21] + [0.07] * 5 + [0.065, 0.05, 0.055, 0.09, 0.07, 0.11] if costs else [0.34] + [0.0825] * 8
    amounts = [cost for cost in costs.values() if cost.amount is not None]
    if len(amounts) > 1:
        rows.append(["Total", *[""] * 8, f"{sum(cost.kwh for cost in amounts):,.3f}", "",
                     money(sum(cost.amount for cost in amounts), amounts[0].currency)])
    table = Table(rows, colWidths=[width * part for part in widths], repeatRows=1)
    table.setStyle(TABLE_STYLE)
    if len(amounts) > 1:
        table.setStyle(TOTAL_STYLE)
    story.append(table)
    if costs:
        story.append(Spacer(1, 4))
        story += [Paragraph(note, SMALL)
                  for note in _cost_notes(table_points, costs, schedule, start.astimezone(tz).date())]
    if not any_samples:
        story.append(Paragraph("No samples were recorded for these points in this period.", BODY))

    groups: dict[str, list[dict]] = defaultdict(list)
    for point in points:
        groups["_state" if point["kind"] in ("binary", "multistate") else point["unit"]].append(point)
    if points:
        story.append(Paragraph("Trends", H2))
    for unit, members in groups.items():
        for index in range(0, len(members), PENS_PER_CHART):
            chunk = members[index:index + PENS_PER_CHART]
            data = [(point_label(p), "" if unit == "_state" else p["unit"],
                     [(s.at, s.avg) for s in series[p["key"]]]) for p in chunk]
            if not any(values for _, _, values in data):
                continue
            png = trend_chart(data, tz, step=unit == "_state")
            story.append(KeepTogether([_image(png, width), Spacer(1, 6)]))
    if anomalies:
        labels = {point["key"]: point_label(point) for point in table_points}
        story.append(Paragraph(f"Anomalies ({len(anomalies)})", H2))
        rows = [["Time", "Point", "Kind", "Value", "Baseline", "Score"]]
        for anomaly in anomalies[:200]:
            rows.append([f"{anomaly['timestamp'].astimezone(tz):%Y-%m-%d %H:%M}",
                         Paragraph(labels.get(anomaly["node_id"], anomaly["node_id"]), BODY),
                         anomaly["kind"], fmt(anomaly["value"]), fmt(anomaly["baseline"]),
                         fmt(anomaly["score"], 1)])
        table = Table(rows, colWidths=[width * 0.15, width * 0.45] + [width * 0.1] * 4, repeatRows=1)
        table.setStyle(TABLE_STYLE)
        story.append(table)
    footer = _footer(f"reportr · {name} · generated {datetime.now(tz):%Y-%m-%d %H:%M %Z}")
    document.build(story, onFirstPage=footer, onLaterPages=footer)


def _cost_csv(cost: PointCost | None) -> list:
    if cost is None:
        return [""] * 5
    return [cost.kwh, cost.rate, cost.currency, cost.amount, " ".join(cost.flags)]


def _trend_csv(out_dir, stem, tz, points, series, stats, table_points, costs) -> list[Path]:
    data_path = out_dir / f"{stem}_data.csv"
    with data_path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(["timestamp", "device", "point", "path", "unit", "avg", "min", "max"])
        for point in points:
            for item in series[point["key"]]:
                writer.writerow([item.at.astimezone(tz).isoformat(), point["device"],
                                 point["display_name"], point["path"], point["unit"],
                                 item.avg, item.min, item.max])
    summary_path = out_dir / f"{stem}_summary.csv"
    with summary_path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(["device", "point", "path", "unit", "min", "max", "avg", "last",
                         "runtime_hours", "starts", "samples", "good_samples"]
                        + (["kwh_used", "rate", "currency", "cost", "kwh_flags"] if costs else []))
        for point in table_points:
            item = stats[point["key"]]
            writer.writerow([point["device"], point["display_name"], point["path"], point["unit"],
                             item.min, item.max, item.avg, item.last, item.on_hours, item.starts,
                             item.count, item.good_count]
                            + (_cost_csv(costs.get(point["id"])) if costs else []))
    return [data_path, summary_path]


# --- Billing reports ----------------------------------------------------------------------

async def build_billing_report(
    db: Database, tz: ZoneInfo, year: int, month: int, tenant_ids: list[int] | None,
    out_dir: Path, formats: list[str] | None = None, title: str = "Tenant energy billing",
) -> list[Path]:
    period_start = date(year, month, 1)
    invoices = await db.fetch(
        "SELECT i.*, t.name AS tenant, t.notes FROM invoices i JOIN tenants t ON t.id = i.tenant_id "
        "WHERE i.period_start = %s AND (%s::bigint[] IS NULL OR i.tenant_id = ANY(%s)) "
        "ORDER BY t.name",
        (period_start, tenant_ids or None, tenant_ids or None),
    )
    stem = f"{slug(title)}_{year}-{month:02d}"
    out_dir.mkdir(parents=True, exist_ok=True)
    formats_set = set(formats or ["pdf", "csv"])
    files: list[Path] = []
    if "pdf" in formats_set:
        path = out_dir / f"{stem}.pdf"
        await asyncio.to_thread(_billing_pdf, path, title, tz, period_start, invoices)
        files.append(path)
    if "csv" in formats_set:
        files.append(_billing_csv(out_dir / f"{stem}.csv", invoices))
    return files


def _billing_pdf(path: Path, title: str, tz: ZoneInfo, period_start: date, invoices: list[dict]) -> None:
    document = SimpleDocTemplate(str(path), pagesize=LETTER, leftMargin=0.6 * inch,
                                 rightMargin=0.6 * inch, topMargin=0.6 * inch,
                                 bottomMargin=0.7 * inch, title=title)
    width = document.width
    month_name = f"{period_start:%B %Y}"
    story = [Paragraph(f"{title} — {month_name}", H1),
             Paragraph(f"Billing period: {period_start:%Y-%m-%d} 00:00 to the 1st of the next "
                       f"month 00:00 ({tz.key})", SMALL),
             Paragraph("Summary", H2)]
    rows = [["Tenant", "kWh", "Rate", "Amount", "Status"]]
    totals: dict[str, Decimal] = defaultdict(Decimal)
    total_kwh = Decimal(0)
    for invoice in invoices:
        review = " · review" if invoice["details"].get("needs_review") else ""
        rows.append([Paragraph(invoice["tenant"], BODY), f"{invoice['kwh']:,.3f}",
                     f"{invoice['rate']:.4f}", money(invoice["amount"], invoice["currency"]),
                     invoice["status"] + review])
        totals[invoice["currency"]] += invoice["amount"]
        total_kwh += invoice["kwh"]
    rows.append(["Total", f"{total_kwh:,.3f}", "",
                 " + ".join(money(amount, currency) for currency, amount in totals.items()) or "–", ""])
    table = Table(rows, colWidths=[width * 0.4, width * 0.15, width * 0.12, width * 0.18, width * 0.15],
                  repeatRows=1)
    table.setStyle(TABLE_STYLE)
    table.setStyle(TOTAL_STYLE)
    story.append(table)
    if not invoices:
        story.append(Paragraph("No invoices exist for this month yet.", BODY))
    for invoice in invoices:
        story.append(PageBreak())
        story += _tenant_page(invoice, width, month_name)
    footer = _footer(f"reportr · {title} · {month_name} · generated {datetime.now(tz):%Y-%m-%d %H:%M %Z}")
    document.build(story, onFirstPage=footer, onLaterPages=footer)


def _reading_cell(item: dict | None) -> str:
    if not item:
        return "–"
    return f"{item['value']:,.3f}\n{item['at'][:16].replace('T', ' ')} ({item['method']})"


def _tenant_page(invoice: dict, width: float, month_name: str) -> list:
    meters = invoice["details"].get("meters", [])
    story = [Paragraph(f"{invoice['tenant']} — {month_name}", H1)]
    if invoice["status"] == "draft":
        story.append(Paragraph("<b>DRAFT</b> — not yet finalized.", BODY))
    summary = [["Energy used", f"{invoice['kwh']:,.3f} kWh"],
               ["Rate", f"{invoice['rate']:.4f} {invoice['currency']}/kWh"],
               ["Amount due", money(invoice["amount"], invoice["currency"])]]
    table = Table(summary, colWidths=[width * 0.3, width * 0.3], hAlign="LEFT")
    table.setStyle(TableStyle([("FONT", (0, 0), (-1, -1), "Helvetica", 10),
                               ("FONT", (0, -1), (-1, -1), "Helvetica-Bold", 11),
                               ("ALIGN", (1, 0), (1, -1), "RIGHT"),
                               ("LINEABOVE", (0, -1), (-1, -1), 0.6, colors.HexColor("#9ca3af"))]))
    story += [Spacer(1, 6), table, Paragraph("Meter readings", H2)]
    rows = [["Meter", "Start reading", "End reading", "kWh", "Peak kW", "Device kWh"]]
    notes: list[str] = []
    daily_total: dict[str, float] = defaultdict(float)
    for meter in meters:
        rows.append([Paragraph(meter["name"], BODY), _reading_cell(meter.get("start")),
                     _reading_cell(meter.get("end")), f"{Decimal(meter['kwh']):,.3f}",
                     fmt(meter.get("peak_kw")), fmt(meter.get("check_kwh"), 1)])
        for flag in meter.get("flags", []):
            notes.append(f"{meter['name']}: {FLAG_TEXT.get(flag, flag)}")
        if meter.get("check_kwh") is not None:
            difference = Decimal(meter["kwh"]) - Decimal(str(meter["check_kwh"]))
            if abs(difference) > max(Decimal("1"), Decimal(meter["kwh"]) * Decimal("0.02")):
                notes.append(f"{meter['name']}: differs from the device's own monthly total by "
                             f"{difference:,.1f} kWh.")
        for day, value in meter.get("daily", []):
            daily_total[day] += value
    table = Table(rows, colWidths=[width * 0.22, width * 0.22, width * 0.22, width * 0.12,
                                   width * 0.11, width * 0.11], repeatRows=1)
    table.setStyle(TABLE_STYLE)
    story.append(table)
    if daily_total:
        story += [Spacer(1, 8), _image(daily_kwh_chart(sorted(daily_total.items())), width)]
    if notes:
        story.append(Paragraph("Notes", H2))
        story += [Paragraph(f"• {note}", BODY) for note in notes]
    if invoice.get("notes"):
        story.append(Paragraph(invoice["notes"], SMALL))
    return story


def _billing_csv(path: Path, invoices: list[dict]) -> Path:
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(["tenant", "meter", "period_start", "period_end", "start_reading",
                         "start_method", "end_reading", "end_method", "meter_kwh", "tenant_kwh",
                         "rate", "currency", "tenant_amount", "status", "flags"])
        for invoice in invoices:
            for meter in invoice["details"].get("meters", []) or [{}]:
                start, end = meter.get("start") or {}, meter.get("end") or {}
                writer.writerow([
                    invoice["tenant"], meter.get("name", ""), invoice["period_start"],
                    invoice["period_end"], start.get("value", ""), start.get("method", ""),
                    end.get("value", ""), end.get("method", ""), meter.get("kwh", ""),
                    invoice["kwh"], invoice["rate"], invoice["currency"], invoice["amount"],
                    invoice["status"], " ".join(meter.get("flags", [])),
                ])
    return path
