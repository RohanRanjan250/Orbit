import hashlib
import hmac
import re

from cryptography.fernet import Fernet

from . import config

_SLUG_BAD = re.compile(r"[^a-z0-9-]+")
NAME_RE = re.compile(r"^[a-z0-9]([a-z0-9-]{0,30}[a-z0-9])?$")


def slugify(s: str, max_len: int = 63) -> str:
    """DNS-label-safe slug. Long names are truncated and get a short hash so they stay unique."""
    out = _SLUG_BAD.sub("-", s.lower().replace("/", "-").replace("_", "-"))
    out = re.sub(r"-{2,}", "-", out).strip("-") or "x"
    if len(out) > max_len:
        h = hashlib.sha1(s.encode()).hexdigest()[:6]
        out = out[: max_len - 7].rstrip("-") + "-" + h
    return out


def environment_for(branch: str, production_branch: str) -> str:
    return "production" if branch == production_branch else f"preview:{branch}"


def hostname_for(project: str, environment: str, domain: str = config.DOMAIN) -> str:
    """production -> myapp.<domain>; preview:feat/x -> feat-x--myapp.<domain>.

    '--' keeps previews one DNS label deep, so a single wildcard cert *.<domain> covers them.
    """
    if environment == "production":
        return f"{project}.{domain}"
    branch = environment.split(":", 1)[1]
    budget = 63 - len(project) - 2  # whole label must be <= 63 chars
    return f"{slugify(branch, max_len=budget)}--{project}.{domain}"


def verify_github_signature(secret: str, body: bytes, header: str | None) -> bool:
    if not secret or not header or not header.startswith("sha256="):
        return False
    expected = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, header)  # constant-time


# --- secrets -------------------------------------------------------------------------------

def _fernet() -> Fernet:
    if not config.SECRET_KEY:
        raise RuntimeError("ORBIT_SECRET_KEY is not set")
    return Fernet(config.SECRET_KEY.encode())


def encrypt(value: str) -> bytes:
    return _fernet().encrypt(value.encode())


def decrypt(token: bytes) -> str:
    return _fernet().decrypt(bytes(token)).decode()


_KEYLIKE = [
    re.compile(r"sk-ant-[A-Za-z0-9_\-]{10,}"),
    re.compile(r"gh[pousr]_[A-Za-z0-9]{20,}"),
    re.compile(r"AKIA[0-9A-Z]{16}"),
    re.compile(r"(?i)(password|passwd|secret|token|api[_-]?key)(\s*[=:]\s*)(\S+)"),
    re.compile(r"(?i)(postgres(?:ql)?|mysql|redis)://[^:\s/]+:[^@\s]+@"),
]


def redact(text: str, secret_values: list[str] | None = None) -> str:
    """Replace known secret values and key-like patterns with [REDACTED]."""
    for v in sorted(secret_values or [], key=len, reverse=True):
        if v and len(v) >= 4:
            text = text.replace(v, "[REDACTED]")
    for pat in _KEYLIKE:
        if pat.groups >= 3:
            text = pat.sub(lambda m: m.group(1) + m.group(2) + "[REDACTED]", text)
        elif pat.groups == 1:
            text = pat.sub(lambda m: m.group(1) + "://[REDACTED]@", text)
        else:
            text = pat.sub("[REDACTED]", text)
    return text
