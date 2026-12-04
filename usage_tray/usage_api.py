import json
import logging
import os
import shutil
import time
import urllib.error
import urllib.request
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path

CLAUDE_DIR = Path.home() / ".claude"
CREDENTIALS = CLAUDE_DIR / ".credentials.json"
USAGE_URL = "https://api.anthropic.com/api/oauth/usage"
TOKEN_URL = "https://platform.claude.com/v1/oauth/token"
CLIENT_ID = "9d1c250a-e61b-44d9-88ed-5944d1962f5e"
USER_AGENT = "claude-usage-tray/1.0"
LOCK_STALE_SECONDS = 60
LOCK_WAIT_SECONDS = 10
WRITE_ATTEMPTS = 5
KIND_ORDER = {
    "session": 0,
    "weekly_all": 1,
    "weekly_scoped": 2,
}

log = logging.getLogger("usage_tray")
dead_refresh_tokens: set[str] = set()


class TokenUnavailable(Exception):
    pass


def load_oauth() -> dict:
    data = json.loads(CREDENTIALS.read_text(encoding="utf-8"))
    return data["claudeAiOauth"]


def is_expired(oauth: dict) -> bool:
    return oauth.get("expiresAt", 0) / 1000 <= time.time()


def usable_refresh_token(oauth: dict) -> str:
    refresh_token = oauth.get("refreshToken")
    if not refresh_token or refresh_token in dead_refresh_tokens:
        raise TokenUnavailable("no usable refresh token")
    return refresh_token


def lock_paths() -> list[Path]:
    return [CLAUDE_DIR / ".oauth_refresh.lock", Path(f"{CLAUDE_DIR.resolve()}.lock")]


def acquire_lock(path: Path) -> None:
    deadline = time.monotonic() + LOCK_WAIT_SECONDS
    while True:
        try:
            path.mkdir()
            return
        except FileExistsError:
            pass
        try:
            age = time.time() - path.stat().st_mtime
        except FileNotFoundError:
            continue
        if age > LOCK_STALE_SECONDS:
            shutil.rmtree(path, ignore_errors=True)
            continue
        if time.monotonic() >= deadline:
            raise TokenUnavailable("another process is refreshing the login")
        time.sleep(0.5)


@contextmanager
def refresh_lock() -> Generator[None]:
    held: list[Path] = []
    try:
        for path in lock_paths():
            acquire_lock(path)
            held.append(path)
        yield
    finally:
        for path in reversed(held):
            shutil.rmtree(path, ignore_errors=True)


def request_tokens(oauth: dict, refresh_token: str) -> dict:
    body = {
        "grant_type": "refresh_token",
        "refresh_token": refresh_token,
        "client_id": oauth.get("clientId") or CLIENT_ID,
    }
    scopes = oauth.get("scopes") or []
    if scopes:
        body["scope"] = " ".join(scopes)
    request = urllib.request.Request(
        TOKEN_URL,
        data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json", "User-Agent": USER_AGENT},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            payload = json.load(response)
    except urllib.error.HTTPError as error:
        if error.code in (400, 401):
            dead_refresh_tokens.add(refresh_token)
            raise TokenUnavailable(f"refresh rejected (HTTP {error.code})") from error
        raise TokenUnavailable(f"refresh failed (HTTP {error.code})") from error
    now_ms = int(time.time() * 1000)
    tokens = {
        "accessToken": payload["access_token"],
        "refreshToken": payload.get("refresh_token") or refresh_token,
        "expiresAt": now_ms + int(payload["expires_in"]) * 1000,
    }
    if payload.get("refresh_token_expires_in") is not None:
        tokens["refreshTokenExpiresAt"] = now_ms + int(payload["refresh_token_expires_in"]) * 1000
    if payload.get("scope"):
        tokens["scopes"] = payload["scope"].split()
    return tokens


def write_credentials(text: str) -> None:
    temp = CREDENTIALS.with_name(f"{CREDENTIALS.name}.tray.tmp")
    temp.write_text(text, encoding="utf-8")
    for _ in range(WRITE_ATTEMPTS):
        try:
            os.replace(temp, CREDENTIALS)
            return
        except PermissionError:
            time.sleep(0.2)
    CREDENTIALS.write_text(text, encoding="utf-8")
    temp.unlink(missing_ok=True)


def save_tokens(posted_refresh_token: str, tokens: dict) -> bool:
    data = json.loads(CREDENTIALS.read_text(encoding="utf-8"))
    current = data.get("claudeAiOauth") or {}
    if current.get("refreshToken") not in ("", posted_refresh_token):
        return False
    data["claudeAiOauth"] = {**current, **tokens}
    write_credentials(json.dumps(data, separators=(",", ":")))
    return True


def refresh_access_token() -> str:
    with refresh_lock():
        oauth = load_oauth()
        if not is_expired(oauth):
            return oauth["accessToken"]
        refresh_token = usable_refresh_token(oauth)
        tokens = request_tokens(oauth, refresh_token)
        try:
            saved = save_tokens(refresh_token, tokens)
        except OSError:
            log.exception("login refreshed but the new tokens could not be saved")
            raise
        if saved:
            log.info("login refreshed")
        else:
            log.warning("login refreshed, but another process saved a newer login first")
        return tokens["accessToken"]


def access_token() -> str:
    oauth = load_oauth()
    if not is_expired(oauth):
        return oauth["accessToken"]
    usable_refresh_token(oauth)
    return refresh_access_token()


def fetch_limits() -> list[dict]:
    request = urllib.request.Request(
        USAGE_URL,
        headers={
            "Authorization": f"Bearer {access_token()}",
            "anthropic-beta": "oauth-2025-04-20",
            "User-Agent": USER_AGENT,
        },
    )
    with urllib.request.urlopen(request, timeout=20) as response:
        payload = json.load(response)
    limits = payload.get("limits") or []
    return sorted(limits, key=lambda item: KIND_ORDER.get(item.get("kind"), len(KIND_ORDER)))


def retry_after(error: urllib.error.HTTPError) -> int:
    try:
        return max(int(error.headers.get("Retry-After") or 0), 0)
    except ValueError:
        return 0
