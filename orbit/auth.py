"""Who is calling: session cookie (browser), personal API token, or the bootstrap admin token."""
import hashlib
import hmac
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from fastapi import HTTPException, Request

from . import config, db

SESSION_COOKIE = "orbit_session"


@dataclass
class User:
    id: int
    login: str
    is_admin: bool
    avatar_url: str | None = None


def _h(raw: str) -> str:
    return hashlib.sha256(raw.encode()).hexdigest()


def _row_to_user(r) -> User:
    return User(id=r["id"], login=r["login"], is_admin=r["is_admin"], avatar_url=r.get("avatar_url"))


def admin_user() -> User:
    with db.pool().connection() as c:
        return _row_to_user(c.execute("SELECT * FROM users WHERE login = 'admin'").fetchone())


def create_session(user_id: int) -> str:
    raw = secrets.token_urlsafe(32)
    with db.pool().connection() as c:
        c.execute("INSERT INTO sessions (id_hash, user_id, expires_at) VALUES (%s, %s, %s)",
                  (_h(raw), user_id, datetime.now(timezone.utc) + timedelta(days=config.SESSION_DAYS)))
    return raw


def end_session(raw: str) -> None:
    with db.pool().connection() as c:
        c.execute("DELETE FROM sessions WHERE id_hash = %s", (_h(raw),))


def create_api_token(user_id: int, name: str) -> str:
    raw = "orb_" + secrets.token_urlsafe(30)
    with db.pool().connection() as c:
        c.execute("INSERT INTO api_tokens (user_id, name, token_hash) VALUES (%s, %s, %s)", (user_id, name, _h(raw)))
    return raw


def resolve_token(bearer: str) -> User | None:
    if config.API_TOKEN and hmac.compare_digest(bearer, config.API_TOKEN):
        return admin_user()
    with db.pool().connection() as c:
        r = c.execute("""UPDATE api_tokens t SET last_used_at = now() FROM users u
                         WHERE t.token_hash = %s AND u.id = t.user_id RETURNING u.*""", (_h(bearer),)).fetchone()
    return _row_to_user(r) if r else None


def resolve(request: Request) -> User | None:
    bearer = (request.headers.get("authorization") or "").removeprefix("Bearer ").strip()
    bearer = bearer or request.query_params.get("token", "")
    if bearer:
        return resolve_token(bearer)
    raw = request.cookies.get(SESSION_COOKIE)
    if raw:
        with db.pool().connection() as c:
            r = c.execute("""SELECT u.* FROM sessions s JOIN users u ON u.id = s.user_id
                             WHERE s.id_hash = %s AND s.expires_at > now()""", (_h(raw),)).fetchone()
        return _row_to_user(r) if r else None
    return None


def current_user(request: Request) -> User:
    user = resolve(request)
    if not user:
        raise HTTPException(401, "not signed in")
    return user


def set_session_cookie(response, raw: str) -> None:
    response.set_cookie(SESSION_COOKIE, raw, max_age=config.SESSION_DAYS * 86400, httponly=True,
                        secure=config.COOKIE_SECURE, samesite="lax", path="/")
