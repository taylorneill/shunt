"""One shared camp password for viewing from outside, and signed login cookies."""

import asyncio
import hashlib
import hmac
import os
import secrets
import time
from pathlib import Path

COOKIE = "shunt_session"
SESSION_SECONDS = 30 * 86400
MIN_LENGTH = 10
MAX_WAITING = 10


def _hash(password: str, salt: bytes) -> bytes:
    return hashlib.scrypt(password.encode(), salt=salt, n=2**14, r=8, p=1)


def set_password(path: Path, password: str) -> None:
    if len(password) < MIN_LENGTH:
        raise ValueError(f"Use at least {MIN_LENGTH} characters.")
    salt = secrets.token_bytes(16)
    key = secrets.token_bytes(32)  # new key, so changing the password logs everyone out
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(".tmp")
    temp.unlink(missing_ok=True)
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(f"{salt.hex()}\n{_hash(password, salt).hex()}\n{key.hex()}\n")
    temp.replace(path)


class Auth:
    def __init__(self, path: Path, failure_delay: float = 1.0):
        self._salt, self._digest, self._key = map(bytes.fromhex, path.read_text().split())
        self._delay = failure_delay
        self._lock = asyncio.Lock()
        self._waiting = 0

    async def check(self, password: str) -> bool | None:
        """Whether the password is right, or None when too many tries are queued.

        Tries run one at a time with a pause after each wrong one, which limits
        guessing without trusting an address that a visitor could fake.
        """
        if self._waiting >= MAX_WAITING:
            return None
        self._waiting += 1
        try:
            async with self._lock:
                digest = await asyncio.to_thread(_hash, password, self._salt)
                if hmac.compare_digest(digest, self._digest):
                    return True
                await asyncio.sleep(self._delay)
                return False
        finally:
            self._waiting -= 1

    def _sign(self, expires: str) -> str:
        return hmac.new(self._key, expires.encode(), hashlib.sha256).hexdigest()

    def new_session(self) -> str:
        expires = str(int(time.time()) + SESSION_SECONDS)
        return f"{expires}.{self._sign(expires)}"

    def valid_session(self, cookie: str | None) -> bool:
        expires, _, signature = (cookie or "").partition(".")
        if not (expires.isascii() and expires.isdigit() and signature.isascii()):
            return False
        return hmac.compare_digest(signature, self._sign(expires)) and int(expires) > time.time()
