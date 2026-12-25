"""Persistent HMAC-SHA256 HttpOnly cookie sessions & login UI for CrossPoint Manga Sync."""

from __future__ import annotations

import base64
import hashlib
import hmac
import html
import secrets
import time
import urllib.parse

from crosspoint_manga_sync.config import Settings

SESSION_COOKIE = "ms_session"
MAX_LOGIN_BODY_BYTES = 4096


def parse_basic_auth_utf8(header: str | None) -> tuple[str, str] | None:
    """Parse RFC 7617 HTTP Basic Authorization header with full UTF-8 support."""
    if not header:
        return None
    scheme, _, param = header.strip().partition(" ")
    if scheme.lower() != "basic" or not param:
        return None
    try:
        decoded = base64.b64decode(param.strip(), validate=True).decode("utf-8")
    except (ValueError, UnicodeDecodeError):
        return None
    username, sep, password = decoded.partition(":")
    return (username, password) if sep else None


def _session_signing_key(api_secret: str, cfg: Settings) -> bytes:
    """Derive a session signing key bound to api_secret AND credentials.

    Survives container restarts (via persisted `api_secret`), while immediately
    revoking all active cookies whenever `WEB_USER`, `WEB_PASS`, or `api_secret` rotates.
    """
    material = f"ms_session_v1:{cfg.web_user}:{cfg.web_pass}".encode()
    return hmac.new(api_secret.encode("utf-8"), material, hashlib.sha256).digest()


def create_session_token(api_secret: str, cfg: Settings, *, now: float | None = None) -> str:
    """Mint a signed `<exp_unix>.<hex_hmac>` session cookie valid for `cfg.session_ttl_days`."""
    ts = time.time() if now is None else now
    exp = int(ts) + max(1, cfg.session_ttl_days) * 86_400
    payload = str(exp)
    sig = hmac.new(_session_signing_key(api_secret, cfg), payload.encode("ascii"), hashlib.sha256).hexdigest()
    return f"{payload}.{sig}"


def verify_session_token(
    token: str | None,
    api_secret: str,
    cfg: Settings,
    *,
    now: float | None = None,
) -> bool:
    """Return True iff `token` carries a valid unexpired HMAC signature for current credentials."""
    if not token or not cfg.web_pass or "." not in token:
        return False
    payload, sep, sig = token.partition(".")
    if not sep or not (1 <= len(payload) <= 20) or not (payload.isascii() and payload.isdigit()):
        return False
    if len(sig) != 64 or not sig.isascii():
        return False
    exp = int(payload)
    ts = time.time() if now is None else now
    if exp <= int(ts):
        return False
    expected = hmac.new(_session_signing_key(api_secret, cfg), payload.encode("ascii"), hashlib.sha256).hexdigest()
    return secrets.compare_digest(sig.encode("ascii"), expected.encode("ascii"))


def safe_next_path(raw: str | None) -> str:
    """Clamp post-login redirect target to a safe local relative path (blocks open redirects)."""
    if not raw:
        return "/"
    val = raw.strip()
    if not val.startswith("/") or val.startswith("//") or "\\" in val or any(ord(c) < 32 or ord(c) == 127 for c in val):
        return "/"
    return val


def _norm_host(host: str, scheme: str) -> str:
    h = host.strip().lower()
    if scheme == "https" and h.endswith(":443"):
        return h[:-4]
    if scheme == "http" and h.endswith(":80"):
        return h[:-3]
    return h


def is_same_origin_header(
    origin: str | None,
    request_host: str | None,
    *,
    expected_scheme: str | None = None,
    sec_fetch_site: str | None = None,
    require_signal: bool = False,
) -> bool:
    """Verify Origin/Sec-Fetch-Site matches Host & scheme with default-port normalization (H-SYS-11)."""
    if not request_host:
        return not require_signal
    if origin:
        parsed = urllib.parse.urlsplit(origin.strip())
        scheme = parsed.scheme.lower()
        if scheme not in ("http", "https") or not parsed.netloc:
            return False
        if expected_scheme and scheme != expected_scheme.lower():
            return False
        eff_scheme = (expected_scheme or scheme).lower()
        return _norm_host(parsed.netloc, scheme) == _norm_host(request_host, eff_scheme)
    if sec_fetch_site:
        return sec_fetch_site.strip().lower() in ("same-origin", "none")
    return not require_signal


def parse_login_form(raw_body: bytes) -> tuple[str, str, str]:
    """Parse bounded `application/x-www-form-urlencoded` login form without external deps."""
    if len(raw_body) > MAX_LOGIN_BODY_BYTES:
        return "", "", "/"
    try:
        parsed = urllib.parse.parse_qs(raw_body.decode("utf-8"), keep_blank_values=True)
    except UnicodeDecodeError:
        return "", "", "/"
    user = (parsed.get("username") or [""])[0]
    pw = (parsed.get("password") or [""])[0]
    nxt = safe_next_path((parsed.get("next") or ["/"])[0])
    return user, pw, nxt


def render_login_html(device_name: str, next_path: str, *, error: str = "", ttl_days: int = 30) -> str:
    """Render a clean dark-mode login page matching the dashboard with password-manager autofill."""
    err_box = f'<div class="err">{html.escape(error)}</div>' if error else ""
    safe_nxt = html.escape(safe_next_path(next_path))
    title = html.escape(f"Sign in - CrossPoint Manga Sync ({device_name})")
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<link rel="icon" href="data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 32 32'%3E%3Crect width='32' height='32' rx='6' fill='%23c97a16'/%3E%3Ctext x='16' y='22' font-size='18' text-anchor='middle' fill='%23fff' font-family='sans-serif'%3EM%3C/text%3E%3C/svg%3E">
<title>{title}</title>
<style>
body{{font-family:-apple-system,system-ui,sans-serif;background:#121417;color:#e8eaed;margin:0;min-height:100vh;display:grid;place-items:center;padding:24px;box-sizing:border-box}}
.card{{background:#1b1f25;border:1px solid #2b313a;border-radius:12px;padding:28px;width:100%;max-width:360px;box-shadow:0 8px 32px rgba(0,0,0,.35)}}
h1{{margin:0 0 6px;font-size:20px}} small{{color:#9aa0a6;display:block;margin-bottom:20px}}
label{{display:block;font-size:13px;color:#c9d1d9;margin:12px 0 6px}}
input[type=text],input[type=password]{{width:100%;box-sizing:border-box;background:#121417;color:#e8eaed;border:1px solid #444c56;border-radius:8px;padding:10px 12px;font-size:15px}}
input:focus{{outline:none;border-color:#c97a16}}
button{{width:100%;margin-top:18px;background:#c97a16;color:#fff;border:1px solid #c97a16;border-radius:8px;padding:10px 14px;font-size:15px;font-weight:600;cursor:pointer}}
button:hover{{background:#d98824}}
.err{{background:#4a1515;color:#ffb4a2;padding:10px 12px;border-radius:8px;margin-bottom:14px;font-size:13px}}
</style></head><body>
<form class="card" method="post" action="/login">
  <h1>CrossPoint Manga Sync</h1>
  <small>{html.escape(device_name)} &middot; stays signed in for {int(ttl_days)} days</small>
  {err_box}
  <input type="hidden" name="next" value="{safe_nxt}">
  <label for="u">Username</label>
  <input id="u" name="username" type="text" autocomplete="username" autofocus required>
  <label for="p">Password</label>
  <input id="p" name="password" type="password" autocomplete="current-password" required>
  <button type="submit">Sign In</button>
</form>
</body></html>"""
