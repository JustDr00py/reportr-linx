"""Encryption for secrets kept in the database (device and SMTP passwords).

The key comes from REPORTR_SECURITY_SECRET_KEY, or <data_dir>/secret.key which is created
on first start with owner-only permissions. Losing the key means re-entering the passwords;
it is never stored in the database.
"""

from __future__ import annotations

import os
from pathlib import Path

from cryptography.fernet import Fernet, InvalidToken

KEY_FILE = "secret.key"


class SecretBox:
    def __init__(self, key: str | bytes) -> None:
        self._fernet = Fernet(key.encode() if isinstance(key, str) else key)

    def encrypt(self, plain: str) -> str:
        return self._fernet.encrypt(plain.encode("utf-8")).decode("ascii") if plain else ""

    def decrypt(self, token: str) -> str:
        if not token:
            return ""
        try:
            return self._fernet.decrypt(token.encode("ascii")).decode("utf-8")
        except InvalidToken as error:
            raise ValueError(
                "A stored password cannot be decrypted with this secret key. Re-enter it, or "
                "restore the original secret key."
            ) from error


def load_or_create_key(configured: str, data_dir: Path) -> str:
    if configured:
        Fernet(configured.encode())  # validate early
        return configured
    path = data_dir / KEY_FILE
    if path.exists():
        return path.read_text("ascii").strip()
    data_dir.mkdir(parents=True, exist_ok=True)
    key = Fernet.generate_key()
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "wb") as handle:
        handle.write(key)
    return key.decode("ascii")
