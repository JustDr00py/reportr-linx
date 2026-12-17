from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from reportr.reports.mailer import SmtpSettings, build_message
from reportr.reports.scheduler import latest_scheduled, period_for

TZ = ZoneInfo("America/Los_Angeles")


def definition(period, send_day=1, send_hour=6):
    return {"period": period, "send_day": send_day, "send_hour": send_hour}


def local(*args):
    return datetime(*args, tzinfo=TZ).astimezone(timezone.utc)


def test_daily_runs_at_send_hour_for_the_previous_day():
    now = local(2026, 12, 17, 5, 59)
    scheduled = latest_scheduled(definition("daily"), now, TZ)
    assert scheduled == local(2026, 12, 16, 6)
    assert period_for(definition("daily"), scheduled, TZ) == (local(2026, 12, 15), local(2026, 12, 16))
    assert latest_scheduled(definition("daily"), local(2026, 12, 17, 6), TZ) == local(2026, 12, 17, 6)


def test_weekly_runs_on_the_chosen_weekday():
    scheduled = latest_scheduled(definition("weekly", send_day=0), local(2026, 12, 17, 12), TZ)
    assert scheduled == local(2026, 12, 14, 6)  # Monday
    assert period_for(definition("weekly"), scheduled, TZ) == (local(2026, 12, 7), local(2026, 12, 14))


def test_monthly_covers_the_previous_calendar_month_across_dst():
    scheduled = latest_scheduled(definition("monthly", send_day=2), local(2026, 12, 17), TZ)
    assert scheduled == local(2026, 12, 2, 6)
    start, end = period_for(definition("monthly"), scheduled, TZ)
    assert (start, end) == (local(2026, 11, 1), local(2026, 12, 1))
    assert (end - start).total_seconds() == (30 * 24 + 1) * 3600


def test_message_has_attachments(tmp_path: Path):
    attachment = tmp_path / "report.pdf"
    attachment.write_bytes(b"%PDF-1.4 test")
    settings = SmtpSettings(host="smtp.example.invalid", sender="reports@example.invalid")
    message = build_message(settings, ["a@example.invalid"], "Subject", "Body", [attachment])
    parts = list(message.iter_attachments())
    assert [part.get_filename() for part in parts] == ["report.pdf"]
    assert parts[0].get_content_type() == "application/pdf"
