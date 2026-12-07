"""Operator authentication and authorization for the human approval gate.

- Operators live in data/operators.json (git-ignored): username, role, PBKDF2-SHA256 password hash.
  Create them with:  python scripts/manage_operators.py add <username> <role>
- Roles (each includes the ones below it):
      viewer     : read investigations and work orders
      operator   : start investigations, approve / edit / reject work orders, log field outcomes
      supervisor : everything above + lab valve isolation, manual valve commands, fault injection, calibration
- A login returns a signed session token (HMAC-SHA256 with AQUAGUARD_SECRET_KEY, 8 h expiry).
  The approving operator's identity comes from this token, never from a name typed in the request.
- Repeated failed logins lock the username for a few minutes.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import threading
import time
from pathlib import Path

from . import config

# 'demo' is the anonymous public-demo role: no account, signed short-lived token, lowest privilege.
ROLES = {"demo": 0, "viewer": 1, "operator": 2, "supervisor": 3}
ACCOUNT_ROLES = ("viewer", "operator", "supervisor")
DEMO_PREFIX = "demo-"
GUEST_ADMIN_PREFIX = "guest-admin-"     # password-free supervisor sessions (config.OPEN_ADMIN)
PBKDF2_ROUNDS = 240_000
SESSION_SECONDS = 8 * 3600
MAX_FAILED = 5
LOCK_SECONDS = 300

_fail_lock = threading.Lock()
_failures: dict[str, list[float]] = {}


class AuthError(Exception):
    def __init__(self, status: int, detail: str):
        super().__init__(detail)
        self.status, self.detail = status, detail


# ------------------------------------------------------------------ operator store
def operators_file() -> Path:
    return config.OPERATORS_FILE


def load_operators() -> dict:
    p = operators_file()
    if not p.exists():
        return {}
    return json.loads(p.read_text(encoding="utf-8"))


def _save(ops: dict) -> None:
    p = operators_file()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(ops, indent=2, ensure_ascii=False), encoding="utf-8")
    tmp.replace(p)


def hash_password(password: str, salt: bytes | None = None) -> str:
    salt = salt or secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, PBKDF2_ROUNDS)
    return f"pbkdf2_sha256${PBKDF2_ROUNDS}${salt.hex()}${dk.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        algo, rounds, salt, digest = stored.split("$")
        if algo != "pbkdf2_sha256":
            return False
        dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), bytes.fromhex(salt), int(rounds))
        return hmac.compare_digest(dk.hex(), digest)
    except (ValueError, TypeError):
        return False


def add_operator(username: str, role: str, password: str) -> None:
    if role not in ACCOUNT_ROLES:
        raise ValueError(f"role must be one of {list(ACCOUNT_ROLES)}")
    if username.lower().startswith((DEMO_PREFIX, GUEST_ADMIN_PREFIX)):
        raise ValueError(f"usernames starting with '{DEMO_PREFIX}' or '{GUEST_ADMIN_PREFIX}' are reserved for sessions without an account")
    if len(password) < 10:
        raise ValueError("password must be at least 10 characters")
    if not username.replace("_", "").replace("-", "").replace(".", "").isalnum() or not 2 <= len(username) <= 40:
        raise ValueError("username: 2-40 letters, digits, '.', '-' or '_'")
    ops = load_operators()
    ops[username] = {"role": role, "password": hash_password(password), "created_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                     "active": True}
    _save(ops)


def remove_operator(username: str) -> bool:
    ops = load_operators()
    if username not in ops:
        return False
    del ops[username]
    _save(ops)
    return True


# ------------------------------------------------------------------ sessions
def _secret() -> bytes:
    key = config.SECRET_KEY
    if not key or len(key) < 32:
        raise AuthError(503, "AQUAGUARD_SECRET_KEY is not configured (run setup or scripts/manage_operators.py init)")
    return key.encode("utf-8")


def _b64(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).decode().rstrip("=")


def _unb64(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def issue_token(username: str, role: str, now: float | None = None, ttl: int | None = None) -> str:
    now = now or time.time()
    payload = {"sub": username, "role": role, "iat": int(now), "exp": int(now + (ttl or SESSION_SECONDS)),
               "jti": secrets.token_hex(8)}
    body = _b64(json.dumps(payload, separators=(",", ":")).encode())
    sig = _b64(hmac.new(_secret(), body.encode(), hashlib.sha256).digest())
    return f"{body}.{sig}"


def read_token(token: str) -> dict:
    try:
        body, sig = token.split(".")
    except (ValueError, AttributeError):
        raise AuthError(401, "invalid session token") from None
    good = _b64(hmac.new(_secret(), body.encode(), hashlib.sha256).digest())
    if not hmac.compare_digest(sig, good):
        raise AuthError(401, "invalid session token")
    payload = json.loads(_unb64(body))
    if payload.get("exp", 0) < time.time():
        raise AuthError(401, "session expired, log in again")
    if payload.get("role") == "demo":
        # anonymous demo session: no account behind it, so it can never carry more than the demo role
        if not config.PUBLIC_DEMO:
            raise AuthError(401, "the public demo is disabled on this server")
        if not str(payload.get("sub", "")).startswith(DEMO_PREFIX):
            raise AuthError(401, "invalid session token")
        return payload
    if str(payload.get("sub", "")).startswith(GUEST_ADMIN_PREFIX):
        # password-free admin session: valid only while open admin is switched on, and only as supervisor
        if not config.OPEN_ADMIN or payload.get("role") != "supervisor":
            raise AuthError(401, "password-free admin access is switched off; log in with an account")
        return payload
    op = load_operators().get(payload.get("sub"))
    if not op or not op.get("active", True):
        raise AuthError(401, "operator no longer active")
    payload["role"] = op["role"]          # role changes take effect immediately
    return payload


def login(username: str, password: str) -> dict:
    with _fail_lock:
        recent = [t for t in _failures.get(username, []) if time.time() - t < LOCK_SECONDS]
        _failures[username] = recent
        if len(recent) >= MAX_FAILED:
            raise AuthError(429, "too many failed attempts, try again in a few minutes")
    op = load_operators().get(username)
    # always run one hash so the response time does not reveal whether the user exists
    ok = verify_password(password, op["password"] if op else hash_password("x" * 12))
    if not op or not ok or not op.get("active", True):
        with _fail_lock:
            _failures.setdefault(username, []).append(time.time())
        raise AuthError(401, "wrong username or password")
    with _fail_lock:
        _failures.pop(username, None)
    return {"token": issue_token(username, op["role"]), "username": username, "role": op["role"],
            "expires_in": SESSION_SECONDS}


def issue_demo_session() -> dict:
    if not config.PUBLIC_DEMO:
        raise AuthError(403, "the public demo is disabled on this server")
    sub = DEMO_PREFIX + secrets.token_hex(6)
    return {"token": issue_token(sub, "demo", ttl=config.DEMO_SESSION_SECONDS), "username": sub, "role": "demo",
            "expires_in": config.DEMO_SESSION_SECONDS}


def issue_guest_admin_session() -> dict:
    if not config.OPEN_ADMIN:
        raise AuthError(403, "password-free admin access is switched off on this server")
    sub = GUEST_ADMIN_PREFIX + secrets.token_hex(4)
    return {"token": issue_token(sub, "supervisor", ttl=config.GUEST_ADMIN_SECONDS), "username": sub,
            "role": "supervisor", "expires_in": config.GUEST_ADMIN_SECONDS}


def is_guest(sub: str | None) -> bool:
    """Sessions without an account (public demo and password-free admin): they share the quota limits."""
    return str(sub or "").startswith((DEMO_PREFIX, GUEST_ADMIN_PREFIX))


def require(authorization: str | None, min_role: str) -> dict:
    """Validate an 'Authorization: Bearer <token>' header and check the role. Returns the session."""
    if not authorization or not authorization.lower().startswith("bearer "):
        raise AuthError(401, "login required")
    sess = read_token(authorization.split(" ", 1)[1].strip())
    if ROLES.get(sess["role"], -1) < ROLES[min_role]:
        raise AuthError(403, f"role '{sess['role']}' cannot do this (needs {min_role})")
    return sess


# ------------------------------------------------------------------ service-to-service tokens
WEAK_TOKENS = {"", "change-me-lab-token", "change-me", "changeme", "secret", "token", "test"}


def strong(token: str | None) -> bool:
    return bool(token) and token not in WEAK_TOKENS and len(token) >= 24


def check_shared_token(given: str | None, expected: str | None, what: str) -> None:
    """Constant-time check of a service token. Fails closed when the server has no strong token configured."""
    if not strong(expected):
        raise AuthError(503, f"{what} is not configured on the server; device control is disabled")
    if not given or not hmac.compare_digest(given.encode(), expected.encode()):
        raise AuthError(401, f"bad {what}")


def sign_command(command_id: int, device_id: str, command: str, expires: int) -> str:
    """HMAC tag the device can verify (device token as key) so a forged or altered command is rejected."""
    msg = f"{command_id}|{device_id}|{command}|{expires}".encode()
    return hmac.new(config.DEVICE_TOKEN.encode(), msg, hashlib.sha256).hexdigest()
