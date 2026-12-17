"""SMTP delivery of report files."""

from __future__ import annotations

import json
import mimetypes
import ssl
from dataclasses import asdict, dataclass
from email.message import EmailMessage
from pathlib import Path

import aiosmtplib
import certifi

from reportr.db.pool import Database
from reportr.secrets_store import SecretBox

MAX_ATTACHMENT_BYTES = 20 * 1024 * 1024


@dataclass
class SmtpSettings:
    host: str = ""
    port: int = 587
    security: str = "starttls"   # starttls / tls / none
    username: str = ""
    password: str = ""
    sender: str = ""

    @property
    def configured(self) -> bool:
        return bool(self.host and self.sender)


async def load_smtp(db: Database, secrets: SecretBox) -> SmtpSettings:
    row = await db.fetchone("SELECT value FROM settings WHERE key = 'smtp'")
    if row is None:
        return SmtpSettings()
    value = dict(row["value"])
    password = secrets.decrypt(value.pop("password_enc", ""))
    known = {key: value[key] for key in ("host", "port", "security", "username", "sender") if key in value}
    return SmtpSettings(password=password, **known)


async def save_smtp(db: Database, secrets: SecretBox, settings: SmtpSettings) -> None:
    value = asdict(settings)
    value["password_enc"] = secrets.encrypt(value.pop("password"))
    await db.execute(
        "INSERT INTO settings (key, value) VALUES ('smtp', %s) "
        "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value",
        (json.dumps(value),),
    )


def build_message(settings: SmtpSettings, recipients: list[str], subject: str, body: str,
                  attachments: list[Path]) -> EmailMessage:
    message = EmailMessage()
    message["From"] = settings.sender
    message["To"] = ", ".join(recipients)
    message["Subject"] = subject
    message.set_content(body)
    total = 0
    for path in attachments:
        data = path.read_bytes()
        total += len(data)
        if total > MAX_ATTACHMENT_BYTES:
            raise ValueError("Attachments are larger than 20 MB; send fewer points or a shorter period")
        content_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        main, sub = content_type.split("/", 1)
        message.add_attachment(data, maintype=main, subtype=sub, filename=path.name)
    return message


async def send_mail(settings: SmtpSettings, recipients: list[str], subject: str, body: str,
                    attachments: list[Path] | None = None) -> None:
    if not settings.configured:
        raise ValueError("Email is not set up: enter the SMTP server on the Settings page")
    if not recipients:
        raise ValueError("No recipients")
    message = build_message(settings, recipients, subject, body, attachments or [])
    context = ssl.create_default_context(cafile=certifi.where())
    await aiosmtplib.send(
        message,
        hostname=settings.host,
        port=int(settings.port),
        username=settings.username or None,
        password=settings.password or None,
        use_tls=settings.security == "tls",
        start_tls=settings.security == "starttls",
        tls_context=context,
        timeout=60,
    )
