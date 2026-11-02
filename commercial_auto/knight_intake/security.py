"""Local security primitives. Keys and bootstrap credentials stay outside run data."""
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from hashlib import pbkdf2_hmac, sha256
from pathlib import Path
import base64
import hmac
import json
import os
import secrets
import tempfile
import threading
import time

from cryptography.fernet import Fernet, InvalidToken

PREFIX = b"KNIGHT-ENC-1\n"
PERMISSIONS = {
    "viewer": {"view_redacted"},
    "reviewer": {"view_redacted", "view_sensitive", "ingest", "correct", "analyze", "export_redacted"},
    "admin": {"view_redacted", "view_sensitive", "ingest", "correct", "analyze", "export_redacted", "export_sensitive", "retention"},
}


def private_write(path: Path, data: bytes):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as handle:
        pending = Path(handle.name)
        try:
            os.fchmod(handle.fileno(), 0o600)
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        except BaseException:
            pending.unlink(missing_ok=True)
            raise
    try:
        pending.replace(path)
    finally:
        pending.unlink(missing_ok=True)


class Vault:
    def __init__(self, key: bytes):
        self.fernet = Fernet(key)
        self.audit_key = hmac.digest(base64.urlsafe_b64decode(key), b"knight-audit-v1", "sha256")
        self.fingerprint = sha256(key).hexdigest()[:16]

    def encrypt(self, raw: bytes, context: str) -> bytes:
        return PREFIX + self.fernet.encrypt(context.encode() + b"\0" + raw)

    def decrypt(self, raw: bytes, context: str) -> bytes:
        if not raw.startswith(PREFIX):
            raise ValueError("Unencrypted data rejected by the secure store")
        try:
            value = self.fernet.decrypt(raw[len(PREFIX):])
        except InvalidToken:
            raise ValueError("Encrypted data failed integrity verification") from None
        prefix = context.encode() + b"\0"
        if not value.startswith(prefix):
            raise ValueError("Encrypted data context mismatch")
        return value[len(prefix):]

    def write(self, path: Path, raw: bytes, context: str):
        private_write(path, self.encrypt(raw, context))

    def read(self, path: Path, context: str) -> bytes:
        return self.decrypt(path.read_bytes(), context)


def cache_read(path: Path, vault=None) -> str:
    return (vault.read(path, "cache:" + path.name) if vault else path.read_bytes()).decode()


def cache_write(path: Path, text: str, vault=None):
    if vault:
        vault.write(path, text.encode(), "cache:" + path.name)
    else:
        private_write(path, text.encode())


@dataclass(frozen=True)
class Principal:
    username: str
    role: str

    def can(self, action: str) -> bool:
        return action in PERMISSIONS.get(self.role, set())

    def require(self, action: str):
        if not self.can(action):
            raise PermissionError("Your role does not permit this action")


def password_hash(password: str, *, salt=None) -> str:
    salt = salt or secrets.token_hex(16)
    digest = pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), 600_000).hex()
    return f"pbkdf2_sha256$600000${salt}${digest}"


def password_matches(password: str, encoded: str) -> bool:
    try:
        algorithm, rounds, salt, expected = encoded.split("$")
        if algorithm != "pbkdf2_sha256" or int(rounds) != 600_000:
            return False
        actual = pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), int(rounds)).hex()
        return hmac.compare_digest(actual, expected)
    except (ValueError, TypeError):
        return False


class Auth:
    """Password hashes, per-account throttling and server-side role resolution."""
    def __init__(self, users_file: Path):
        self.users_file = users_file
        self.failures = {}
        self.lock = threading.RLock()
        self.dummy_hash = password_hash(secrets.token_urlsafe(24))

    def user(self, username):
        users = json.loads(self.users_file.read_text())
        item = users.get(username)
        return Principal(username, item["role"]) if item and item.get("role") in PERMISSIONS else None

    def authenticate(self, username: str, password: str, *, clock=None):
        now = time.monotonic() if clock is None else clock
        # Unknown usernames share a bucket to avoid unbounded memory growth.
        users = json.loads(self.users_file.read_text())
        item = users.get(username)
        bucket = username if item else "__unknown__"
        with self.lock:
            count, until = self.failures.get(bucket, (0, 0))
            if until > now:
                return None
            if until:
                count = 0
            valid = password_matches(password, item.get("password_hash", self.dummy_hash) if item else self.dummy_hash)
            if valid and item.get("role") in PERMISSIONS:
                self.failures.pop(bucket, None)
                return Principal(username, item["role"])
            count += 1
            self.failures[bucket] = (count, now + 300 if count >= 5 else 0)
            return None


def bootstrap(implementation: Path, private: Path | None = None):
    """Create/load the local key and accounts. `private` (KNIGHT_PRIVATE_DIR) lets disposable test or
    demo profiles keep their own key and accounts away from the owner's real ones."""
    private = Path(private) if private else implementation / ".secrets"
    private.mkdir(mode=0o700, parents=True, exist_ok=True)
    private.chmod(0o700)
    key_file = private / "data.key"
    if not key_file.exists():
        private_write(key_file, Fernet.generate_key())
    key_file.chmod(0o600)
    users = private / "users.json"
    if not users.exists():
        accounts, instructions = {}, []
        for username, role in (("akshay", "admin"), ("reviewer", "reviewer"), ("viewer", "viewer")):
            password = secrets.token_urlsafe(20)
            accounts[username] = {"role": role, "password_hash": password_hash(password)}
            instructions.extend([f"Username: {username}", f"Role: {role}", f"Password: {password}", ""])
        private_write(users, json.dumps(accounts, indent=2).encode())
        private_write(private / "LOCAL_LOGIN.txt", ("Local bootstrap credentials. Keep off camera and out of Git.\n"
                      "After noting them, remove this bootstrap copy; users.json stores salted hashes only.\n\n" + "\n".join(instructions)).encode())
    return Vault(key_file.read_bytes().strip()), Auth(users), private
