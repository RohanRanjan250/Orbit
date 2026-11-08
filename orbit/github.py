"""GitHub: OAuth sign-in (who you are) and the GitHub App (which repos Orbit may read)."""
import base64
import time

import httpx
import jwt

from . import config

_tokens: dict[int, tuple[str, float]] = {}


def oauth_enabled() -> bool:
    return bool(config.GITHUB_CLIENT_ID and config.GITHUB_CLIENT_SECRET)


def app_enabled() -> bool:
    return bool(config.GITHUB_APP_ID and config.GITHUB_APP_PRIVATE_KEY)


def authorize_url(state: str, redirect_uri: str) -> str:
    q = httpx.QueryParams({"client_id": config.GITHUB_CLIENT_ID, "redirect_uri": redirect_uri,
                           "state": state, "scope": "read:user", "allow_signup": "false"})
    return f"https://github.com/login/oauth/authorize?{q}"


def exchange_code(code: str, redirect_uri: str) -> dict:
    """Code -> user token -> GitHub profile. The user token is used once and never stored."""
    r = httpx.post("https://github.com/login/oauth/access_token", timeout=10, headers={"Accept": "application/json"},
                   data={"client_id": config.GITHUB_CLIENT_ID, "client_secret": config.GITHUB_CLIENT_SECRET,
                         "code": code, "redirect_uri": redirect_uri})
    r.raise_for_status()
    tok = r.json().get("access_token")
    if not tok:
        raise ValueError(r.json().get("error_description", "OAuth exchange failed"))
    u = httpx.get(f"{config.GITHUB_API}/user", timeout=10,
                  headers={"Authorization": f"Bearer {tok}", "Accept": "application/vnd.github+json"})
    u.raise_for_status()
    return u.json()


def app_jwt() -> str:
    now = int(time.time())
    return jwt.encode({"iat": now - 60, "exp": now + 540, "iss": config.GITHUB_APP_ID},
                      config.GITHUB_APP_PRIVATE_KEY, algorithm="RS256")


def installation_token(installation_id: int) -> str:
    """Short-lived (1h) token scoped to the repos the user granted. Cached until 5 minutes before expiry."""
    cached = _tokens.get(installation_id)
    if cached and cached[1] > time.time() + 300:
        return cached[0]
    r = httpx.post(f"{config.GITHUB_API}/app/installations/{installation_id}/access_tokens", timeout=10,
                   headers={"Authorization": f"Bearer {app_jwt()}", "Accept": "application/vnd.github+json"})
    r.raise_for_status()
    body = r.json()
    from datetime import datetime
    exp = datetime.fromisoformat(body["expires_at"].replace("Z", "+00:00")).timestamp()
    _tokens[installation_id] = (body["token"], exp)
    return body["token"]


def list_repos(installation_id: int) -> list[dict]:
    tok = installation_token(installation_id)
    out, page = [], 1
    while True:
        r = httpx.get(f"{config.GITHUB_API}/installation/repositories", params={"per_page": 100, "page": page},
                      timeout=10, headers={"Authorization": f"Bearer {tok}", "Accept": "application/vnd.github+json"})
        r.raise_for_status()
        repos = r.json()["repositories"]
        out += [{"full_name": x["full_name"], "private": x["private"], "default_branch": x["default_branch"],
                 "clone_url": x["clone_url"]} for x in repos]
        if len(repos) < 100:
            return out
        page += 1


def branch_head(installation_id: int, full_name: str, branch: str) -> str | None:
    tok = installation_token(installation_id)
    r = httpx.get(f"{config.GITHUB_API}/repos/{full_name}/branches/{branch}", timeout=10,
                  headers={"Authorization": f"Bearer {tok}", "Accept": "application/vnd.github+json"})
    return r.json()["commit"]["sha"] if r.status_code == 200 else None


def git_auth_header(installation_id: int) -> str:
    """For `git -c http.extraHeader=...`: keeps the token out of the clone URL (and out of git's error output)."""
    basic = base64.b64encode(f"x-access-token:{installation_token(installation_id)}".encode()).decode()
    return f"Authorization: Basic {basic}"


def install_url() -> str | None:
    return f"https://github.com/apps/{config.GITHUB_APP_SLUG}/installations/new" if config.GITHUB_APP_SLUG else None
