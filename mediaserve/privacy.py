"""Passcode hashing, signed unlock cookies, hidden-path matching, and macOS Touch ID auth."""
from __future__ import annotations

import hashlib
import hmac
import os
import posixpath
import secrets
import subprocess
import threading
import time
from collections import deque
from pathlib import Path

PBKDF2_ITERS = 200_000
PBKDF2_DKLEN = 32
UNLOCK_TTL_SECS = 1800  # 30 minutes
OPEN_TTL_SECS = 43200  # 12 hours


def normalize_hidden_path(raw: str) -> str:
    """Normalize a relative path for hidden-list storage (no leading/trailing slash)."""
    norm = posixpath.normpath("/" + (raw or "").strip()).lstrip("/")
    if norm in ("", ".", ".."):
        return ""
    return norm


def is_path_hidden(rel_path: str, hidden_paths: list[str]) -> bool:
    """True if rel_path matches or is inside any path in hidden_paths."""
    if not hidden_paths:
        return False
    norm = normalize_hidden_path(rel_path)
    if not norm:
        return False
    for h in hidden_paths:
        hn = normalize_hidden_path(h)
        if not hn:
            continue
        if norm == hn or norm.startswith(hn + "/"):
            return True
    return False


def hash_passcode(passcode: str) -> str:
    if not passcode:
        return ""
    salt = secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", passcode.encode("utf-8"), salt, PBKDF2_ITERS, dklen=PBKDF2_DKLEN)
    return f"pbkdf2_sha256:{PBKDF2_ITERS}:{salt.hex()}:{dk.hex()}"


def verify_passcode(passcode: str, stored_hash: str) -> bool:
    if not passcode or not stored_hash:
        return False
    parts = stored_hash.split(":")
    if len(parts) == 4 and parts[0] == "pbkdf2_sha256":
        try:
            iters = int(parts[1])
            salt = bytes.fromhex(parts[2])
            expected = bytes.fromhex(parts[3])
        except ValueError:
            return False
        dk = hashlib.pbkdf2_hmac("sha256", passcode.encode("utf-8"), salt, iters, dklen=len(expected))
        return hmac.compare_digest(dk, expected)
    return False


class UnlockManager:
    """Per-process signed unlock cookie manager with brute-force rate limiting."""

    MAX_FAILURES = 5
    FAILURE_WINDOW_SECS = 300.0

    def __init__(self, secret_path: Path | None = None) -> None:
        self._secret = self._load_or_create_secret(secret_path)
        self._lock = threading.Lock()
        self._failures: dict[str, deque[float]] = {}

    @staticmethod
    def _load_or_create_secret(secret_path: Path | None) -> bytes:
        if secret_path is None:
            secret_path = Path.home() / "Library" / "Application Support" / "MediaServe" / ".cookie-secret"
        try:
            if secret_path.is_file():
                raw = secret_path.read_bytes().strip()
                if len(raw) >= 32:
                    return raw[:32]
            secret_path.parent.mkdir(parents=True, exist_ok=True)
            key = secrets.token_bytes(32)
            fd = os.open(str(secret_path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            try:
                os.write(fd, key)
            finally:
                os.close(fd)
            return key
        except OSError:
            return secrets.token_bytes(32)

    def cookie_name(self, slug: str, scope: str = "unlock") -> str:
        return f"ms_{scope}_{slug}"

    def make_token(self, slug: str, passcode_hash: str, ttl: int = UNLOCK_TTL_SECS, scope: str = "unlock") -> str:
        exp = int(time.time()) + ttl
        msg = f"{scope}:{slug}:{exp}:{passcode_hash}".encode("utf-8")
        sig = hmac.new(self._secret, msg, hashlib.sha256).hexdigest()
        return f"{exp}.{sig}"

    def verify_token(self, slug: str, token: str, passcode_hash: str, scope: str = "unlock") -> bool:
        if not token or not passcode_hash or "." not in token:
            return False
        exp_str, sig = token.split(".", 1)
        try:
            exp = int(exp_str)
        except ValueError:
            return False
        if exp < int(time.time()):
            return False
        msg = f"{scope}:{slug}:{exp}:{passcode_hash}".encode("utf-8")
        expected = hmac.new(self._secret, msg, hashlib.sha256).hexdigest()
        return hmac.compare_digest(sig, expected)

    def check_and_record_attempt(self, slug: str, passcode: str, stored_hash: str, scope: str = "unlock") -> tuple[int, str]:
        """Returns (http_status, error_message_if_any)."""
        bucket = f"{scope}:{slug}"
        with self._lock:
            now = time.monotonic()
            dq = self._failures.setdefault(bucket, deque())
            cutoff = now - self.FAILURE_WINDOW_SECS
            while dq and dq[0] < cutoff:
                dq.popleft()
            if len(dq) >= self.MAX_FAILURES:
                return 429, "Too many failed attempts. Try again in a few minutes."
            if verify_passcode(passcode, stored_hash):
                dq.clear()
                return 200, ""
            dq.append(now)
        time.sleep(0.6)
        return 403, "Incorrect passcode."


def authenticate_local_owner(reason: str = "reset a MediaServe hidden-items passcode") -> tuple[bool, str]:
    """Authenticate the local Mac user via Touch ID / macOS Login Password (LocalAuthentication)."""
    # 1. Prefer compiled MediaServeAuth helper inside MediaServe.app/Contents/MacOS/
    app_helpers = [
        Path(__file__).resolve().parent.parent / "MacOS" / "MediaServeAuth",
        Path("/Applications/MediaServe.app/Contents/MacOS/MediaServeAuth"),
        Path.home() / "Applications" / "MediaServe.app" / "Contents" / "MacOS" / "MediaServeAuth",
    ]
    for helper in app_helpers:
        if helper.is_file() and os.access(helper, os.X_OK):
            try:
                proc = subprocess.run([str(helper), reason], capture_output=True, text=True, timeout=60)
                if proc.returncode == 0:
                    return True, ""
                err = (proc.stderr or proc.stdout).strip()
                return False, err or "Authentication cancelled."
            except subprocess.TimeoutExpired:
                return False, "Authentication timed out."
            except OSError:
                pass

    # 2. Fallback: inline Swift LocalAuthentication evaluation (for running from source)
    swift_code = (
        'import Foundation\n'
        'import LocalAuthentication\n'
        'let ctx = LAContext()\n'
        'let sem = DispatchSemaphore(value: 0)\n'
        'var ok = false\n'
        'var msg = "Authentication cancelled."\n'
        'let reason = CommandLine.arguments.count > 1 ? CommandLine.arguments[1] : "authenticate"\n'
        'ctx.evaluatePolicy(.deviceOwnerAuthentication, localizedReason: reason) { success, err in\n'
        '  ok = success\n'
        '  if let e = err { msg = e.localizedDescription }\n'
        '  sem.signal()\n'
        '}\n'
        'sem.wait()\n'
        'if !ok { fputs(msg + "\\n", stderr); exit(1) }\n'
    )
    try:
        proc = subprocess.run(["/usr/bin/swift", "-", reason], input=swift_code, capture_output=True, text=True, timeout=60)
        if proc.returncode == 0:
            return True, ""
        return False, (proc.stderr or "").strip() or "Authentication cancelled."
    except Exception as exc:
        return False, f"Touch ID / password authentication unavailable: {exc}"
