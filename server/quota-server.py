#!/usr/bin/env python3
"""Plan-limit report for the accounts in CLIProxyAPI's auth dir.

GET /quota returns a text table, GET /quota.json the same data as JSON. Both
need one of the proxy's client keys (access.api-keys in config.yaml), sent as
"Authorization: Bearer <key>" or "x-api-key: <key>". Results are cached for
CACHE_SECONDS. Responses carry percentages and reset times, never the OAuth tokens.

POST /contribute/start ({"provider": "claude" | "codex"}) and
POST /contribute/finish ({"redirect_url": ...}) take the same keys and add an
account. The proxy's management API makes the login URL and exchanges the code;
this server passes them on, accepts only a state it issued in the last
PENDING_SECONDS, and records a new Claude login as expiring in 28 days.

Each account also gets a health verdict. The proxy's own view of it comes from
its management API on localhost (its key in MGMT_KEY_FILE). When the provider
rejects an account's access token, the proxy is asked to refresh that account,
at most once per REFRESH_EVERY seconds, and writes the new token itself; a
refresh token the provider no longer accepts marks the account dead.

A Claude refresh token stops working 28 days after the login that issued it,
however often it is refreshed. LOGINS keeps each Claude account's expiry. An
import that knows the exact time records it with `quota-server.py logged-in`.
Without a record the expiry is estimated as the auth file's creation time plus
28 days, and a dead account that works again is taken as logged in at that check.
"""
import fcntl
import glob
import hashlib
import json
import os
import re
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

BASE = os.path.expanduser("~/.local/share/cliproxyapi")
CONFIG = os.path.join(BASE, "config.yaml")
AUTH_DIR = os.path.join(BASE, "oauth")
PORT = int(os.environ.get("QUOTA_PORT", "8318"))
CACHE_SECONDS = 60
SERVER_NAME = "khoakomlem-internal"
MGMT = "http://127.0.0.1:8317/v0/management"
MGMT_KEY_FILE = os.path.expanduser("~/.config/cliproxyapi-management.key")
REFRESH_EVERY = 600
RECENT_BUCKETS = 6  # the proxy counts requests in 10-minute buckets
LOGINS = os.path.join(BASE, "logins.json")
# Anthropic's usage endpoint answers HTTP 429 when asked about once a minute per
# account, so each account is asked at most every USAGE_SECONDS, and after a 429
# the wait doubles from twice that up to USAGE_MAX_WAIT (or follows Retry-After).
USAGE_CACHE = os.path.join(BASE, "usage-cache.json")
USAGE_SECONDS = 300
USAGE_MAX_WAIT = 3600
LOGIN_LIFETIME = 28 * 86400
EXPIRES_SOON = 3 * 86400
# An access token lives 8 hours, so an account can keep working for that long
# after its refresh token has expired.
ACCESS_TOKEN_LIFETIME = 9 * 3600

# The server has an IPv6 default route that goes nowhere: every IPv6 connect
# hangs until the timeout. Resolve IPv4 only.
_getaddrinfo = socket.getaddrinfo
socket.getaddrinfo = lambda host, port, family=0, *a, **kw: _getaddrinfo(host, port, socket.AF_INET, *a, **kw)

_cache = {"at": 0.0, "data": None}
_lock = threading.Lock()
_refreshed = {}  # auth file name -> (time tried, error or None)


def client_keys():
    keys, inside = set(), False
    with open(CONFIG) as f:
        for line in f:
            if line.rstrip() == "  api-keys:":
                inside = True
                continue
            if inside:
                if line.startswith("    - "):
                    value = line[6:].strip()
                    if value and value[0] in "\"'" and value[0] in value[1:]:
                        value = value[1 : value.index(value[0], 1)]
                    else:
                        value = value.split(" #", 1)[0].strip()
                    keys.add(value)
                else:
                    break
    return keys


def get_json(url, headers):
    req = urllib.request.Request(url, headers={**headers, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=15) as r:
        return json.load(r)


def epoch(value):
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return int(value)
    return int(datetime.fromisoformat(value).timestamp())


def window_name(seconds):
    return {18000: "5-hour", 604800: "weekly"}.get(seconds, f"{round(seconds / 3600)}h")


def claude_windows(d):
    u = get_json(
        "https://api.anthropic.com/api/oauth/usage",
        {
            "Authorization": "Bearer " + d["access_token"],
            "anthropic-beta": "oauth-2025-04-20",
            "User-Agent": "claude-cli/2.1.296 (external, cli)",
        },
    )
    names = [("five_hour", "5-hour"), ("seven_day", "weekly"), ("seven_day_opus", "weekly Opus"), ("seven_day_sonnet", "weekly Sonnet")]
    return [
        {"name": label, "used": float(u[key]["utilization"]), "resets_at": epoch(u[key].get("resets_at"))}
        for key, label in names
        if isinstance(u.get(key), dict) and u[key].get("utilization") is not None
    ]


def codex_windows(d):
    u = get_json(
        "https://chatgpt.com/backend-api/wham/usage",
        {
            "Authorization": "Bearer " + d["access_token"],
            "chatgpt-account-id": d.get("account_id", ""),
            "User-Agent": "codex_cli_rs/0.80.0",
        },
    )
    rl = u.get("rate_limit") or {}
    return [
        {"name": window_name(w["limit_window_seconds"]), "used": float(w["used_percent"]), "resets_at": epoch(w.get("reset_at"))}
        for w in (rl.get("primary_window"), rl.get("secondary_window"))
        if w
    ]


FETCHERS = {"claude": claude_windows, "codex": codex_windows}


def mgmt(method, path, body=None):
    with open(MGMT_KEY_FILE) as f:
        key = f.read().strip()
    headers = {"Authorization": "Bearer " + key}
    data = None
    if body is not None:
        data, headers["Content-Type"] = json.dumps(body).encode(), "application/json"
    req = urllib.request.Request(MGMT + path, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=40) as r:
            return r.status, json.load(r)
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.load(e)
        except ValueError:
            return e.code, {}


def proxy_states():
    """The proxy's runtime view of each auth file, by file name, or None when unreachable."""
    try:
        code, body = mgmt("GET", "/auth-files")
    except Exception:
        return None
    return {f["name"]: f for f in body.get("files", [])} if code == 200 else None


def refresh(name):
    """Has the proxy refresh one account. Returns None on success, else the error."""
    tried, error = _refreshed.get(name, (0.0, None))
    if time.time() - tried < REFRESH_EVERY:
        return error
    try:
        # The success body carries the new tokens; only the error text is kept.
        code, body = mgmt("POST", "/auth-files/refresh?name=" + urllib.parse.quote(name))
        error = None if 200 <= code < 300 else str(body.get("error") or f"HTTP {code}")
    except Exception as e:
        error = type(e).__name__
    _refreshed[name] = (time.time(), error)
    return error


def is_invalid_grant(text):
    """A refresh token the provider refused. The proxy words it "invalid grant" or,
    since v8.1, "unauthorized (refresh token invalid)"."""
    text = (text or "").lower()
    return any(s in text for s in ("invalid_grant", "invalid grant", "refresh token invalid", "refresh token expired"))


def read_auth(path):
    with open(path) as f:
        return json.load(f)


def usage(path, d, kind):
    """Plan windows for one account, asking the proxy for a refresh once on a 401."""
    try:
        return FETCHERS[kind](d), None
    except urllib.error.HTTPError as e:
        if e.code != 401:
            if e.code == 429:
                _limited[os.path.basename(path)] = retry_after(e.headers)
            return [], ("unavailable", f"usage endpoint answered HTTP {e.code}")
    error = refresh(os.path.basename(path))
    if error:
        return [], ("dead", "log in again") if is_invalid_grant(error) else ("refresh failed", error[:160])
    try:
        return FETCHERS[kind](read_auth(path)), None
    except urllib.error.HTTPError as e:
        return [], ("dead", "token rejected after a refresh") if e.code == 401 else ("unavailable", f"HTTP {e.code}")


_last_windows = {}  # auth file name -> (time read, windows) from the last usage call that answered
_usage_calls = {}  # auth file name -> {"next": when to ask again, "verdict": the last answer's verdict, "strikes": 429s in a row, "token": hash of the access token asked with}
_limited = {}  # auth file name -> Retry-After seconds (0 when absent) of a 429 the last call got
_usage_loaded = False


def retry_after(headers):
    try:
        return max(0, int((headers or {}).get("Retry-After") or 0))
    except (TypeError, ValueError):
        return 0


def ask_usage(path, d, kind, now):
    """usage(), unless this account was asked less than USAGE_SECONDS ago or is
    waiting out a 429; then the last answer stands. A new access token (a login or
    a refresh) is asked at once: the old token's 429 says nothing about it."""
    name = os.path.basename(path)
    token = hashlib.sha256((d.get("access_token") or "").encode()).hexdigest()
    call = _usage_calls.get(name)
    if call and call.get("token") != token:
        call = None
    if call and now < call["next"]:
        if call["verdict"] is None and name in _last_windows:
            return _last_windows[name][1], None
        if call["verdict"] is not None:
            return [], call["verdict"]
    _limited.pop(name, None)
    try:
        windows, verdict = usage(path, d, kind)
    except Exception as e:
        windows, verdict = [], ("unavailable", type(e).__name__)
    if name in _limited:
        strikes = (call or {}).get("strikes", 0) + 1
        wait = min(USAGE_MAX_WAIT, max(_limited.pop(name), USAGE_SECONDS * 2 ** strikes))
    else:
        strikes, wait = 0, USAGE_SECONDS
    _usage_calls[name] = {"next": now + wait, "verdict": verdict, "strikes": strikes, "token": token}
    return windows, verdict


def load_usage_cache():
    """Restores the usage state a restart would otherwise drop, so it does not ask every account at once."""
    global _usage_loaded
    if _usage_loaded:
        return
    _usage_loaded = True
    try:
        with open(USAGE_CACHE) as f:
            saved = json.load(f)
    except (OSError, ValueError):
        return
    for name, (at, windows) in (saved.get("windows") or {}).items():
        _last_windows.setdefault(name, (at, windows))
    for name, call in (saved.get("calls") or {}).items():
        verdict = call.get("verdict")
        _usage_calls.setdefault(name, dict(call, verdict=tuple(verdict) if verdict else None))


def save_usage_cache():
    tmp = USAGE_CACHE + ".tmp"
    try:
        with open(tmp, "w") as f:
            json.dump({"windows": _last_windows, "calls": _usage_calls}, f)
        os.replace(tmp, USAGE_CACHE)
    except OSError:
        pass


def proxy_windows(state):
    """Claude windows from the rate-limit headers the proxy kept off its latest request, with their time."""
    best = None
    for q in ((state or {}).get("model_quotas") or {}).values():
        try:
            at = datetime.fromisoformat(re.sub(r"(\.\d{6})\d+", r"\1", q["observed_at"])).timestamp()
        except (KeyError, TypeError, ValueError):
            continue
        if best is None or at > best[0]:
            best = (at, q.get("signals") or {})
    if best is None:
        return None
    at, sig = best
    windows = []
    for key, label in (("5h", "5-hour"), ("7d", "weekly")):
        used = sig.get(f"Anthropic-Ratelimit-Unified-{key}-Utilization")
        if used is not None:
            reset = sig.get(f"Anthropic-Ratelimit-Unified-{key}-Reset")
            windows.append({"name": label, "used": round(float(used) * 100, 1), "resets_at": int(reset) if reset else None})
    return (at, windows) if windows else None


def fallback_windows(name, state, now):
    """The newest windows known for an account whose usage call failed, a passed reset read as 0%, and their time."""
    known = [w for w in (_last_windows.get(name), proxy_windows(state)) if w]
    if not known:
        return None
    at, windows = max(known, key=lambda w: w[0])
    return at, [dict(w, used=0.0) if w["resets_at"] and w["resets_at"] <= now else w for w in windows]


def created_at(path):
    """The file's creation time (statx birth time), or its mtime when the filesystem has none."""
    try:
        born = int(subprocess.run(["stat", "-c", "%W", path], capture_output=True, text=True, timeout=5).stdout.strip())
    except (OSError, ValueError, subprocess.SubprocessError):
        born = 0
    return born or int(os.path.getmtime(path))


def login_record(rec, born, dead, alive, now):
    """The expiry record for one Claude account after a check."""
    if rec is None:
        rec = {"expires_at": born + LOGIN_LIFETIME, "exact": False}
    elif alive and (rec.get("dead") or now - rec["expires_at"] > ACCESS_TOKEN_LIFETIME):
        rec = {"expires_at": now + LOGIN_LIFETIME, "exact": False}
    return {**rec, "dead": dead or (bool(rec.get("dead")) and not alive)}


class Logins:
    """LOGINS under an exclusive lock, so the server and `logged-in` do not overwrite each other."""

    def __enter__(self):
        self.lock = open(LOGINS + ".lock", "w")
        fcntl.flock(self.lock, fcntl.LOCK_EX)
        try:
            with open(LOGINS) as f:
                self.data = json.load(f)
        except (OSError, ValueError):
            self.data = {}
        return self

    def save(self):
        tmp = LOGINS + ".tmp"
        with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
            json.dump(self.data, f, indent=1, sort_keys=True)
        os.replace(tmp, LOGINS)

    def __exit__(self, *exc):
        self.lock.close()


def proxy_verdict(state):
    if state is None:
        return "not loaded", "the proxy has no such account"
    if state.get("disabled"):
        return "disabled", None
    message = state.get("status_message") or ""
    if is_invalid_grant(message):
        return "dead", "log in again"
    # A credential resting after a 429 also reads as status "error"; the cooldown is the real answer.
    rests = [c for c in state.get("cooldowns") or [] if isinstance(c, dict) and c.get("scope") == "credential"]
    if rests:
        left = max(int(c.get("remaining_seconds") or 0) for c in rests)
        return "cooling down", f"the proxy skips it for {until(int(time.time()) + left, int(time.time()))}"
    if state.get("status") == "error" or state.get("unavailable"):
        return "unavailable", message or state.get("status")
    models = [c for c in state.get("cooldowns") or [] if isinstance(c, dict) and c.get("model_key")]
    if models:
        return "cooling down", ", ".join(sorted({str(c["model_key"]) for c in models}))
    recent = (state.get("recent_requests") or [])[-RECENT_BUCKETS:]
    failed, ok = sum(b.get("failed", 0) for b in recent), sum(b.get("success", 0) for b in recent)
    if failed and not ok:
        return "failing", f"{failed} failed requests in the last hour, none succeeded"
    return None


SEVERITY = ["dead", "disabled", "not loaded", "unavailable", "refresh failed", "expires soon", "limit reached", "cooling down", "failing", "ok"]


# Rows are grouped as usable, then limited, then needing a login or a fix; each group by priority.
OUT = {"dead", "disabled", "not loaded"}
LIMITED = {"limit reached", "cooling down"}


def standing(entry):
    """0 usable, 1 limited, 2 out. A full window counts even when a worse verdict names the row."""
    if entry["health"] in OUT:
        return 2
    if entry["health"] in LIMITED or any(w["used"] >= 100 for w in entry["windows"]):
        return 1
    return 0


def in_order(accounts):
    """Per provider: usable, limited, then out; within each, the order the proxy uses them."""
    return sorted(accounts, key=lambda a: (a["provider"], standing(a), -a.get("priority", 0)))


def priority(auth):
    """The auth file's routing priority: the proxy picks higher values first, default 0."""
    try:
        return int(auth.get("priority") or 0)
    except (TypeError, ValueError):
        return 0


def account(path, states, logins, now):
    """One account's report entry, plus its new LOGINS record (None for non-Claude accounts)."""
    name = os.path.basename(path)
    try:
        d = read_auth(path)
    except (OSError, ValueError):
        return {"provider": "?", "email": name, "plan": None, "priority": 0, "windows": [], "health": "unavailable", "detail": "unreadable auth file"}, None
    kind = d.get("type", "?")
    entry = {"provider": kind, "email": d.get("email", name), "plan": d.get("plan_type"), "priority": priority(d), "windows": []}
    verdicts, usage_ok = [], False
    if d.get("disabled"):
        verdicts.append(("disabled", None))
    elif kind not in FETCHERS:
        verdicts.append(("unavailable", "no usage endpoint known for this provider"))
    else:
        call = _usage_calls.get(name)
        entry["windows"], verdict = ask_usage(path, d, kind, now)
        usage_ok = verdict is None
        if usage_ok:
            if _usage_calls.get(name) is not call:  # a fresh answer, not the stored one
                _last_windows[name] = (now, entry["windows"])
        elif verdict[0] == "unavailable":
            # The usage endpoint limits how often it is asked (HTTP 429); the account itself may be fine.
            known = fallback_windows(name, (states or {}).get(name), now)
            if known:
                entry["windows"], entry["windows_at"] = known[1], int(known[0])
                verdict = (verdict[0], f"{verdict[1]}; figures from {until(now, int(known[0]))} ago")
        if verdict:
            verdicts.append(verdict)
    if states is not None:
        verdict = proxy_verdict(states.get(name))
        if verdict:
            verdicts.append(verdict)
    full = [w for w in entry["windows"] if w["used"] >= 100]
    if full:
        verdicts.append(("limit reached", ", ".join(w["name"] for w in full)))
    rec = None
    if kind == "claude":
        dead = any(v[0] == "dead" for v in verdicts)
        rec = login_record(logins.get(name), created_at(path), dead, usage_ok and not dead, now)
        entry["login_expires_at"], entry["login_expires_exact"] = rec["expires_at"], rec["exact"]
        if not dead and rec["expires_at"] - now < EXPIRES_SOON:
            verdicts.append(("expires soon", None))
    entry["health"], entry["detail"] = min(verdicts or [("ok", None)], key=lambda v: SEVERITY.index(v[0]))
    return entry, rec


def report():
    with _lock:
        if _cache["data"] and time.time() - _cache["at"] < CACHE_SECONDS:
            return _cache["data"]
        files = sorted(f for f in glob.glob(os.path.join(AUTH_DIR, "*.json")))
        states = proxy_states()
        now = int(time.time())
        load_usage_cache()
        with Logins() as logins:
            # One account after another, so a cold start does not hit the usage endpoint in a burst.
            results = [account(f, states, logins.data, now) for f in files]
            for f, (_, rec) in zip(files, results):
                if rec is not None:
                    logins.data[os.path.basename(f)] = rec
            logins.save()
        save_usage_cache()
        accounts = in_order(entry for entry, _ in results)
        data = {"server": SERVER_NAME, "fetched_at": int(time.time()), "proxy_state": states is not None, "accounts": accounts}
        _cache.update(at=time.time(), data=data)
        return _cache["data"]


def short_email(email):
    user, _, domain = email.partition("@")
    return (user[:6] + "…" if len(user) > 7 else user) + ("@" + domain if domain else "")


def until(ts, now):
    s = max(0, ts - now)
    d, h, m = s // 86400, s % 86400 // 3600, s % 3600 // 60
    return f"{d}d {h}h" if d else f"{h}h {m}m" if h else f"{m}m"


def bar(pct, width=10):
    filled = min(width, max(0, round(pct / 100 * width)))
    return "█" * filled + "░" * (width - filled)


def as_text(data):
    now = int(time.time())
    lines = [f"Quota on {data['server']} (checked {now - data['fetched_at']}s ago)"]
    if not data["proxy_state"]:
        lines.append("The proxy's management API did not answer; health covers the usage endpoints only.")
    lines.append("")
    for a in data["accounts"]:
        plan = f" ({a['plan']})" if a.get("plan") else ""
        health = a["health"].upper() if a["health"] in ("dead", "disabled", "not loaded") else a["health"]
        prio = f"  prio {a['priority']}" if a.get("priority") else ""
        lines.append(f"{a['provider'].capitalize():<7} {short_email(a['email'])}{plan}  [{health}]{prio}")
        if a["detail"] and a["health"] != "limit reached":  # the full bar already says which window
            lines.append(f"  {a['detail']}")
        for w in a["windows"]:
            reset = f"  resets in {until(w['resets_at'], now)}" if w["resets_at"] and w["used"] > 0 else ""
            lines.append(f"  {w['name']:<13} {bar(w['used'])} {w['used']:>4.0f}%{reset}")
        expires = a.get("login_expires_at")
        if expires and a["health"] != "dead":
            about = "" if a.get("login_expires_exact") else "~"
            when = f"expires in {about}{until(expires, now)}" if expires > now else "expired, log in again"
            lines.append(f"  {'login':<13} {when}")
    return "\n".join(lines)


# Contributing an account: the proxy runs the OAuth flow (its management API
# issues the URL and exchanges the code), this server only relays it to holders
# of a client key. The provider redirects the browser to a localhost port
# nobody listens on, so the person pastes that address back.
AUTH_URL = {"claude": "/anthropic-auth-url?is_webui=true", "codex": "/codex-auth-url?is_webui=true"}
CALLBACK_PROVIDER = {"claude": "anthropic", "codex": "codex"}
PENDING_SECONDS = 900
_pending = {}  # OAuth state -> {"provider", "at"}


def auth_tokens():
    """Each auth file's name and a hash of its refresh token. A login writes a new
    token; a metadata edit (priority, disabled) keeps it."""
    out = {}
    for f in glob.glob(os.path.join(AUTH_DIR, "*.json")):
        try:
            token = read_auth(f).get("refresh_token") or ""
        except (OSError, ValueError):
            continue
        out[os.path.basename(f)] = hashlib.sha256(token.encode()).hexdigest()
    return out


def contribute_start(provider):
    if provider not in AUTH_URL:
        return 400, {"error": f"provider must be one of {', '.join(AUTH_URL)}"}
    code, body = mgmt("GET", AUTH_URL[provider])
    if code != 200 or not body.get("url") or not body.get("state"):
        return 502, {"error": body.get("error") or f"the proxy answered HTTP {code}"}
    now = time.time()
    for state in [s for s, p in _pending.items() if now - p["at"] > PENDING_SECONDS]:
        del _pending[state]
    _pending[body["state"]] = {"provider": provider, "at": now}
    return 200, {"provider": provider, "url": body["url"], "state": body["state"]}


def contribute_finish(redirect_url, wait=60):
    query = urllib.parse.parse_qs(urllib.parse.urlsplit((redirect_url or "").strip()).query)
    state = (query.get("state") or [""])[0]
    pending = _pending.get(state)
    if not pending or not (query.get("code") or [""])[0]:
        return 400, {"error": "paste the whole address the browser landed on (it holds code= and state=), from a login started with /contribute in the last 15 minutes"}
    # Taken just before the exchange, so a refresh or edit earlier in the
    # 15-minute window does not read as this login.
    before = auth_tokens()
    code, body = mgmt("POST", "/oauth-callback", {"provider": CALLBACK_PROVIDER[pending["provider"]], "redirect_url": redirect_url.strip(), "state": state})
    if code != 200 or body.get("status") == "error":
        return 502, {"error": body.get("error") or f"the proxy answered HTTP {code}"}
    status = {}
    for _ in range(wait):
        code, status = mgmt("GET", "/get-auth-status?state=" + urllib.parse.quote(state))
        if status.get("status") != "wait":
            break
        time.sleep(1)
    if status.get("status") == "wait":
        return 504, {"error": "the proxy is still exchanging the code; try /quota in a minute"}
    if status.get("status") == "error":
        _pending.pop(state, None)
        return 502, {"error": status.get("error") or "the login failed"}
    del _pending[state]
    changed = [n for n, t in auth_tokens().items() if before.get(n) != t]
    accounts = []
    for name in changed:
        try:
            d = read_auth(os.path.join(AUTH_DIR, name))
        except (OSError, ValueError):
            continue
        accounts.append(d.get("email", name))
        if d.get("type") == "claude":
            # A fresh proxy login: the proxy holds the only token pair, valid 28 days.
            with Logins() as logins:
                logins.data[name] = {"expires_at": int(time.time()) + LOGIN_LIFETIME, "exact": True, "dead": False}
                logins.save()
    with _lock:
        _cache.update(at=0.0, data=None)
    return 200, {"status": "ok", "provider": pending["provider"], "accounts": accounts}


class Handler(BaseHTTPRequestHandler):
    def authorized(self):
        auth = self.headers.get("Authorization", "")
        key = auth[7:] if auth.startswith("Bearer ") else self.headers.get("x-api-key", "")
        return bool(key) and key in client_keys()

    def do_POST(self):
        path = self.path.split("?")[0]
        if path not in ("/contribute/start", "/contribute/finish"):
            return self.reply(404, "not found")
        if not self.authorized():
            return self.reply(401, "invalid key")
        try:
            body = json.loads(self.rfile.read(min(int(self.headers.get("Content-Length") or 0), 65536)) or b"{}")
        except ValueError:
            return self.reply(400, json.dumps({"error": "the body is not JSON"}), "application/json")
        try:
            if path == "/contribute/start":
                code, out = contribute_start(str(body.get("provider") or "claude"))
            else:
                code, out = contribute_finish(str(body.get("redirect_url") or ""))
        except Exception as e:
            code, out = 502, {"error": f"{type(e).__name__}: {e}"}
        self.reply(code, json.dumps(out), "application/json")

    def do_GET(self):
        path = self.path.split("?")[0]
        if path not in ("/quota", "/quota.json"):
            return self.reply(404, "not found")
        if not self.authorized():
            return self.reply(401, "invalid key")
        data = report()
        if path == "/quota.json":
            return self.reply(200, json.dumps(data), "application/json")
        self.reply(200, as_text(data))

    def reply(self, code, body, ctype="text/plain; charset=utf-8"):
        raw = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def log_message(self, fmt, *args):
        sys.stderr.write("%s %s\n" % (self.address_string(), fmt % args))


def logged_in(args):
    """`logged-in <auth file or email> [expiry epoch]` records a login; the expiry defaults to 28 days from now."""
    name = os.path.basename(args[0])
    if not name.endswith(".json"):
        name = f"claude-{name}.json"
    if not os.path.exists(os.path.join(AUTH_DIR, name)):
        sys.exit(f"no auth file {name} in {AUTH_DIR}")
    expires = int(args[1]) if len(args) > 1 else int(time.time()) + LOGIN_LIFETIME
    with Logins() as logins:
        logins.data[name] = {"expires_at": expires, "exact": True, "dead": False}
        logins.save()
    print(f"{name}: login expires {datetime.fromtimestamp(expires).astimezone().isoformat(timespec='seconds')}")


if __name__ == "__main__":
    if sys.argv[1:2] == ["logged-in"] and len(sys.argv) in (3, 4):
        logged_in(sys.argv[2:])
    elif len(sys.argv) > 1:
        sys.exit("usage: quota-server.py [logged-in <auth file or email> [expiry epoch]]")
    else:
        ThreadingHTTPServer(("", PORT), Handler).serve_forever()
