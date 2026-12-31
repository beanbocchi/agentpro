"""Tests for the login expiry in quota-server.py. Run: python3 -m unittest test_quota_server"""
import contextlib
import importlib.util
import io
import json
import os
import tempfile
import unittest
import urllib.error
from unittest import mock

spec = importlib.util.spec_from_file_location("quota_server", os.path.join(os.path.dirname(__file__), "quota-server.py"))
qs = importlib.util.module_from_spec(spec)
spec.loader.exec_module(qs)

DAY = 86400
NOW = 1_800_000_000


class LoginRecord(unittest.TestCase):
    def test_new_account_is_estimated_from_file_creation(self):
        rec = qs.login_record(None, NOW - 10 * DAY, dead=False, alive=True, now=NOW)
        self.assertEqual(rec, {"expires_at": NOW + 18 * DAY, "exact": False, "dead": False})

    def test_exact_record_is_kept(self):
        rec = {"expires_at": NOW + 5 * DAY, "exact": True, "dead": False}
        self.assertEqual(qs.login_record(rec, 0, dead=False, alive=True, now=NOW), rec)

    def test_dead_account_that_works_again_was_logged_in_now(self):
        rec = {"expires_at": NOW - DAY, "exact": True, "dead": True}
        self.assertEqual(
            qs.login_record(rec, 0, dead=False, alive=True, now=NOW),
            {"expires_at": NOW + 28 * DAY, "exact": False, "dead": False},
        )

    def test_dead_account_stays_dead_until_it_works(self):
        rec = {"expires_at": NOW - DAY, "exact": True, "dead": True}
        self.assertEqual(qs.login_record(rec, 0, dead=False, alive=False, now=NOW), rec)

    def test_access_token_outliving_the_refresh_token_is_not_a_login(self):
        rec = {"expires_at": NOW - 3600, "exact": True, "dead": False}
        self.assertEqual(qs.login_record(rec, 0, dead=False, alive=True, now=NOW), rec)

    def test_working_long_after_expiry_means_an_unseen_login(self):
        rec = {"expires_at": NOW - 2 * DAY, "exact": True, "dead": False}
        self.assertEqual(
            qs.login_record(rec, 0, dead=False, alive=True, now=NOW),
            {"expires_at": NOW + 28 * DAY, "exact": False, "dead": False},
        )


class Account(unittest.TestCase):
    def run_account(self, rec, windows, now=NOW):
        qs._usage_calls.clear()
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "claude-a@b.c.json")
            with open(path, "w") as f:
                f.write('{"type": "claude", "email": "a@b.c", "access_token": "x"}')
            with mock.patch.object(qs, "usage", return_value=(windows, None)), mock.patch.object(qs, "created_at", return_value=now):
                return qs.account(path, {"claude-a@b.c.json": {"status": "active"}}, {"claude-a@b.c.json": rec} if rec else {}, now)

    def test_expiring_within_three_days_is_flagged(self):
        entry, rec = self.run_account({"expires_at": NOW + 2 * DAY, "exact": True, "dead": False}, [])
        self.assertEqual(entry["health"], "expires soon")
        self.assertEqual(rec["expires_at"], NOW + 2 * DAY)

    def test_expiry_outranks_a_full_window(self):
        entry, _ = self.run_account({"expires_at": NOW + DAY, "exact": True, "dead": False}, [{"name": "weekly", "used": 100.0, "resets_at": None}])
        self.assertEqual(entry["health"], "expires soon")

    def test_far_expiry_is_ok(self):
        entry, _ = self.run_account(None, [])
        self.assertEqual((entry["health"], entry["login_expires_at"], entry["login_expires_exact"]), ("ok", NOW + 28 * DAY, False))


class Fallback(unittest.TestCase):
    STATE = {"status": "active", "model_quotas": {
        "claude-haiku-5-5": {"observed_at": "2026-11-17T20:43:26.199492126+07:00", "signals": {
            "Anthropic-Ratelimit-Unified-5h-Utilization": "0.10", "Anthropic-Ratelimit-Unified-7d-Utilization": "0.30"}},
        "claude-opus-5-5": {"observed_at": "2026-11-17T21:17:01.72859683+07:00", "signals": {
            "Anthropic-Ratelimit-Unified-5h-Utilization": "0.37", "Anthropic-Ratelimit-Unified-5h-Reset": str(NOW + 3600),
            "Anthropic-Ratelimit-Unified-7d-Utilization": "0.87", "Anthropic-Ratelimit-Unified-7d-Reset": str(NOW - 60)}},
    }}

    def setUp(self):
        qs._last_windows.clear()

    def run_account(self, state, windows=None, verdict=None):
        qs._usage_calls.clear()  # each run asks the endpoint again
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "claude-a@b.c.json")
            with open(path, "w") as f:
                f.write('{"type": "claude", "email": "a@b.c", "access_token": "x"}')
            ret = (windows or [], verdict)
            with mock.patch.object(qs, "usage", return_value=ret), mock.patch.object(qs, "created_at", return_value=NOW):
                return qs.account(path, {"claude-a@b.c.json": state}, {}, NOW)[0]

    def test_proxy_headers_stand_in_when_the_usage_endpoint_says_429(self):
        entry = self.run_account(self.STATE, verdict=("unavailable", "usage endpoint answered HTTP 429"))
        # The newest observation wins, and the weekly window has reset since then.
        self.assertEqual(entry["windows"], [
            {"name": "5-hour", "used": 37.0, "resets_at": NOW + 3600},
            {"name": "weekly", "used": 0.0, "resets_at": NOW - 60},
        ])
        self.assertEqual(entry["health"], "unavailable")
        self.assertTrue(entry["detail"].startswith("usage endpoint answered HTTP 429; figures from "))

    def test_the_last_good_answer_stands_in_when_newer(self):
        good = [{"name": "5-hour", "used": 21.0, "resets_at": NOW + 99}]
        self.run_account({"status": "active"}, windows=good)
        entry = self.run_account(self.STATE, verdict=("unavailable", "usage endpoint answered HTTP 429"))
        self.assertEqual((entry["windows"], entry["windows_at"]), (good, NOW))

    def test_a_dead_account_gets_no_stand_in(self):
        entry = self.run_account(self.STATE, verdict=("dead", "log in again"))
        self.assertEqual(entry["windows"], [])



class Throttle(unittest.TestCase):
    """How often the usage endpoint is asked."""

    def setUp(self):
        for d in (qs._last_windows, qs._usage_calls, qs._limited):
            d.clear()
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.path = os.path.join(self.dir.name, "claude-a@b.c.json")
        with open(self.path, "w") as f:
            f.write('{"type": "claude", "email": "a@b.c", "access_token": "x"}')
        self.asked = 0
        self.answer = [{"name": "5-hour", "used": 12.0, "resets_at": NOW + 3600}]
        self.headers = None

    def fetch(self, d):
        self.asked += 1
        if self.headers is not None:
            raise urllib.error.HTTPError("u", 429, "Too Many Requests", self.headers, io.BytesIO())
        return self.answer

    def run_at(self, now):
        with mock.patch.dict(qs.FETCHERS, {"claude": self.fetch}), mock.patch.object(qs, "created_at", return_value=NOW):
            return qs.account(self.path, {"claude-a@b.c.json": {"status": "active"}}, {}, now)[0]

    def test_an_answer_is_reused_for_five_minutes(self):
        self.run_at(NOW)
        entry = self.run_at(NOW + qs.USAGE_SECONDS - 1)
        self.assertEqual((self.asked, entry["windows"], entry["health"]), (1, self.answer, "ok"))
        self.run_at(NOW + qs.USAGE_SECONDS)
        self.assertEqual(self.asked, 2)

    def test_a_429_waits_twice_as_long_each_time(self):
        self.headers = {}
        self.run_at(NOW)
        self.run_at(NOW + 2 * qs.USAGE_SECONDS - 1)
        self.assertEqual(self.asked, 1)
        self.run_at(NOW + 2 * qs.USAGE_SECONDS)
        self.assertEqual(self.asked, 2)
        self.run_at(NOW + 2 * qs.USAGE_SECONDS + 4 * qs.USAGE_SECONDS - 1)
        self.assertEqual(self.asked, 2)

    def test_the_wait_follows_retry_after_and_stops_at_an_hour(self):
        self.headers = {"Retry-After": "2000"}
        self.run_at(NOW)
        self.run_at(NOW + 1999)
        self.assertEqual(self.asked, 1)
        self.headers = {"Retry-After": "99999"}
        self.run_at(NOW + 2000)
        self.assertEqual(self.asked, 2)
        self.assertEqual(qs._usage_calls["claude-a@b.c.json"]["next"], NOW + 2000 + qs.USAGE_MAX_WAIT)

    def test_while_waiting_the_last_figures_stand_in(self):
        self.run_at(NOW)
        self.headers = {}
        entry = self.run_at(NOW + qs.USAGE_SECONDS)
        entry = self.run_at(NOW + qs.USAGE_SECONDS + 60)
        self.assertEqual(self.asked, 2)
        self.assertEqual((entry["windows"], entry["windows_at"], entry["health"]), (self.answer, NOW, "unavailable"))

    def test_a_success_after_429s_resets_the_wait(self):
        self.headers = {}
        self.run_at(NOW)
        self.headers = None
        self.run_at(NOW + 2 * qs.USAGE_SECONDS)
        call = qs._usage_calls["claude-a@b.c.json"]
        self.assertEqual((call["next"], call["verdict"], call["strikes"]), (NOW + 3 * qs.USAGE_SECONDS, None, 0))

    def test_a_new_token_does_not_wait_out_the_old_ones_429(self):
        self.headers = {"Retry-After": "3000"}
        self.run_at(NOW)
        with open(self.path, "w") as f:
            f.write('{"type": "claude", "email": "a@b.c", "access_token": "y"}')
        self.headers = None
        entry = self.run_at(NOW + 60)
        self.assertEqual((self.asked, entry["windows"], entry["health"]), (2, self.answer, "ok"))

    def test_a_restart_keeps_the_state(self):
        cache = os.path.join(self.dir.name, "usage-cache.json")
        with mock.patch.object(qs, "USAGE_CACHE", cache):
            self.run_at(NOW)
            qs.save_usage_cache()
            for d in (qs._last_windows, qs._usage_calls):
                d.clear()
            with mock.patch.object(qs, "_usage_loaded", False):
                qs.load_usage_cache()
        entry = self.run_at(NOW + 60)
        self.assertEqual((self.asked, entry["windows"], entry["health"]), (1, self.answer, "ok"))

class ProxyVerdict(unittest.TestCase):
    def test_a_refused_refresh_token_is_dead_in_every_wording(self):
        for message in ("invalid grant (retrying)", "unauthorized (refresh token invalid)"):
            self.assertEqual(qs.proxy_verdict({"status": "error", "status_message": message, "unavailable": True})[0], "dead", message)


class Text(unittest.TestCase):
    def render(self, **account):
        base = {"provider": "claude", "email": "a@b.c", "plan": None, "windows": [], "health": "ok", "detail": None}
        with mock.patch.object(qs.time, "time", return_value=NOW):
            return qs.as_text({"server": "s", "fetched_at": NOW, "proxy_state": True, "accounts": [{**base, **account}]})

    def test_estimate_has_a_tilde(self):
        self.assertIn("login         expires in ~5d 0h", self.render(login_expires_at=NOW + 5 * DAY, login_expires_exact=False))

    def test_exact_has_none(self):
        self.assertIn("login         expires in 5d 0h", self.render(login_expires_at=NOW + 5 * DAY, login_expires_exact=True))

    def test_past_expiry_asks_for_a_login(self):
        self.assertIn("expired, log in again", self.render(login_expires_at=NOW - 60, login_expires_exact=True, health="expires soon"))

    def test_dead_account_has_no_login_line(self):
        self.assertNotIn("login ", self.render(login_expires_at=NOW + DAY, login_expires_exact=False, health="dead", detail="log in again"))


    def test_priority_is_shown_when_set(self):
        self.assertIn("[ok]  prio -10", self.render(priority=-10))
        self.assertNotIn("prio", self.render(priority=0))


class Order(unittest.TestCase):
    def test_accounts_follow_the_proxy_priority_within_each_provider(self):
        with tempfile.TemporaryDirectory() as d:
            for name, prio in (("claude-a.json", -10), ("claude-b.json", 0), ("claude-c.json", 30), ("codex-d.json", 0), ("claude-e.json", 30)):
                with open(os.path.join(d, name), "w") as f:
                    json.dump({"type": name.split("-")[0], "email": name[:-5], "priority": prio}, f)
            qs._cache.update(at=0.0, data=None)
            qs._usage_calls.clear()
            with mock.patch.object(qs, "AUTH_DIR", d), mock.patch.object(qs, "LOGINS", os.path.join(d, "logins.json")), \
                    mock.patch.object(qs, "USAGE_CACHE", os.path.join(d, "usage-cache.json")), mock.patch.object(qs, "_usage_loaded", True), \
                    mock.patch.object(qs, "proxy_states", return_value=None), mock.patch.object(qs, "usage", return_value=([], None)):
                data = qs.report()
            qs._cache.update(at=0.0, data=None)
        self.assertEqual([a["email"] for a in data["accounts"]], ["claude-c", "claude-e", "claude-b", "claude-a", "codex-d"])

    def test_usable_then_limited_then_out_each_by_priority(self):
        full = [{"name": "weekly", "used": 100, "resets_at": None}]
        rows = [("dead-hi", "dead", [], 30), ("ok-lo", "ok", [], -10), ("full-hi", "limit reached", full, 20),
                ("ok-hi", "ok", [], 20), ("cool", "cooling down", [], 0), ("expiring-full", "expires soon", full, 50),
                ("dead-lo", "dead", [], -10)]
        accounts = [{"provider": "claude", "email": e, "health": h, "windows": w, "priority": p} for e, h, w, p in rows]
        self.assertEqual([a["email"] for a in qs.in_order(accounts)],
                         ["ok-hi", "ok-lo", "expiring-full", "full-hi", "cool", "dead-hi", "dead-lo"])


class LoggedIn(unittest.TestCase):
    def test_records_exact_expiry(self):
        with tempfile.TemporaryDirectory() as d:
            open(os.path.join(d, "claude-a@b.c.json"), "w").close()
            with mock.patch.object(qs, "AUTH_DIR", d), mock.patch.object(qs, "LOGINS", os.path.join(d, "logins.json")):
                with contextlib.redirect_stdout(io.StringIO()):
                    qs.logged_in(["a@b.c", str(NOW)])
                with qs.Logins() as logins:
                    self.assertEqual(logins.data, {"claude-a@b.c.json": {"expires_at": NOW, "exact": True, "dead": False}})

    def test_unknown_account_is_refused(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.object(qs, "AUTH_DIR", d):
            with self.assertRaises(SystemExit):
                qs.logged_in(["nobody@x.y"])


class Contribute(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        qs._pending.clear()
        self.calls = []
        for patch in (mock.patch.object(qs, "AUTH_DIR", self.dir.name), mock.patch.object(qs, "LOGINS", os.path.join(self.dir.name, "logins.json"))):
            patch.start()
            self.addCleanup(patch.stop)

    def fake_mgmt(self, method, path, body=None):
        self.calls.append((method, path, body))
        if path.startswith("/anthropic-auth-url"):
            return 200, {"status": "ok", "state": "st1", "url": "https://claude.ai/oauth/authorize?state=st1"}
        if path == "/oauth-callback":
            # The proxy writes the account's auth file once it has the tokens.
            with open(os.path.join(self.dir.name, "claude-new@x.y.json"), "w") as f:
                f.write('{"type": "claude", "email": "new@x.y", "refresh_token": "fresh"}')
            return 200, {"status": "ok"}
        if path.startswith("/get-auth-status"):
            return 200, {"status": "ok"}
        raise AssertionError(path)

    def test_start_then_finish_records_the_login(self):
        with mock.patch.object(qs, "mgmt", self.fake_mgmt), mock.patch.object(qs.time, "time", return_value=NOW):
            code, out = qs.contribute_start("claude")
            self.assertEqual((code, out["state"]), (200, "st1"))
            code, out = qs.contribute_finish("http://localhost:54545/callback?code=abc&state=st1")
        self.assertEqual(out, {"status": "ok", "provider": "claude", "accounts": ["new@x.y"]})
        self.assertIn(("POST", "/oauth-callback", {"provider": "anthropic", "redirect_url": "http://localhost:54545/callback?code=abc&state=st1", "state": "st1"}), self.calls)
        with qs.Logins() as logins:
            self.assertEqual(logins.data["claude-new@x.y.json"], {"expires_at": NOW + qs.LOGIN_LIFETIME, "exact": True, "dead": False})
        self.assertEqual(qs._pending, {})

    def write(self, name, **fields):
        with open(os.path.join(self.dir.name, name), "w") as f:
            json.dump({"type": "claude", **fields}, f)

    def test_other_accounts_changed_during_the_window_are_not_logins(self):
        self.write("claude-old@x.y.json", email="old@x.y", refresh_token="r1")
        self.write("claude-edited@x.y.json", email="edited@x.y", refresh_token="e1")
        with mock.patch.object(qs, "mgmt", self.fake_mgmt), mock.patch.object(qs.time, "time", return_value=NOW):
            qs.contribute_start("claude")
            # Between start and finish the proxy refreshes one account and
            # someone sets another's priority.
            self.write("claude-old@x.y.json", email="old@x.y", refresh_token="r2")
            self.write("claude-edited@x.y.json", email="edited@x.y", refresh_token="e1", priority=-10)
            code, out = qs.contribute_finish("http://localhost:54545/callback?code=abc&state=st1")
        self.assertEqual(out["accounts"], ["new@x.y"])
        with qs.Logins() as logins:
            self.assertEqual(sorted(logins.data), ["claude-new@x.y.json"])

    def test_logging_in_again_to_a_known_account_is_recorded(self):
        self.write("claude-new@x.y.json", email="new@x.y", refresh_token="old")
        with mock.patch.object(qs, "mgmt", self.fake_mgmt), mock.patch.object(qs.time, "time", return_value=NOW):
            qs.contribute_start("claude")
            code, out = qs.contribute_finish("http://localhost:54545/callback?code=abc&state=st1")
        self.assertEqual(out["accounts"], ["new@x.y"])
        with qs.Logins() as logins:
            self.assertEqual(logins.data["claude-new@x.y.json"]["expires_at"], NOW + qs.LOGIN_LIFETIME)

    def test_finish_refuses_a_state_it_did_not_issue(self):
        with mock.patch.object(qs, "mgmt", self.fake_mgmt):
            code, _ = qs.contribute_finish("http://localhost:54545/callback?code=abc&state=forged")
        self.assertEqual(code, 400)
        self.assertEqual(self.calls, [])

    def test_unknown_provider_is_refused(self):
        self.assertEqual(qs.contribute_start("gemini")[0], 400)



class ClientKeys(unittest.TestCase):
    def test_quotes_and_trailing_comments_are_dropped(self):
        config = (
            "access:\n"
            "  api-keys:\n"
            "    - sk-plain\n"
            "    - 'sk-single'\n"
            "    - \"sk-quoted\" # someone, added 2026-11-18\n"
            "    - sk-bare # a comment\n"
            "# next section\n"
            "    - sk-not-a-key\n"
        )
        with tempfile.NamedTemporaryFile("w", suffix=".yaml", delete=False) as f:
            f.write(config)
        self.addCleanup(os.unlink, f.name)
        with mock.patch.object(qs, "CONFIG", f.name):
            self.assertEqual(qs.client_keys(), {"sk-plain", "sk-single", "sk-quoted", "sk-bare"})


if __name__ == "__main__":
    unittest.main()
