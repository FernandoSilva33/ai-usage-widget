"""Testes da lógica de dados (sem GUI e sem rede). Rodar: python3 -m unittest -v"""
import json
import os
import tempfile
import time
import unittest
from unittest import mock

import ai_usage_widget as w


class WindowLogic(unittest.TestCase):
    def test_reading_older_than_reset_is_unknown_for_every_source(self):
        now = time.time()
        win = w.Window(80, now - 10, w.FIVE_HOURS)
        for src in ("api", "local", "cache"):
            self.assertIsNone(w.Usage("codex", win, None, source=src).used(win, now))

    def test_never_shows_100_before_exhausted(self):
        self.assertEqual(w.fmt_pct(99.99), "99,9%")
        self.assertEqual(w.fmt_pct_short(99.97), "99,9%")
        self.assertEqual(w.fmt_pct_short(100), "100%")
        self.assertEqual(w.fmt_pct_short(55), "55%")

    def test_json_exposes_only_used_percent(self):
        u = w.Usage("codex", w.Window(30, time.time() + 99, w.FIVE_HOURS), None, source="api")
        d = u.to_dict()["five_hour"]
        self.assertEqual(d["effective_used"], 30)
        self.assertNotIn("remaining", d)

    def test_missing_window_is_unknown_not_free(self):
        u = w.Usage("codex", None, w.Window(10, time.time() + 99, w.ONE_WEEK), source="api")
        self.assertIsNone(u.used(u.five_hour))
        self.assertIsNone(u.to_dict()["five_hour"])

    def test_release_uses_latest_reset_of_exhausted_windows(self):
        now = time.time()
        five = w.Window(100, now + 7200, w.FIVE_HOURS)
        week = w.Window(100, now + 600, w.ONE_WEEK)
        self.assertAlmostEqual(w.release_seconds([five, week], now), 7200, delta=1)

    def test_exhausted_flag(self):
        now = time.time()
        u = w.Usage("claude", w.Window(40, now + 99, w.FIVE_HOURS),
                    w.Window(100, now + 999, w.ONE_WEEK), source="api")
        self.assertTrue(w.exhausted(u))


class ClaudeParsing(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        with open(os.path.join(self.tmp.name, ".credentials.json"), "w") as fh:
            json.dump({"claudeAiOauth": {"accessToken": "x",
                                          "expiresAt": (time.time() + 3600) * 1000,
                                          "subscriptionType": "pro"}}, fh)
        self.env = mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": self.tmp.name})
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def test_unexpected_shape_is_error_not_zero(self):
        with mock.patch.object(w, "http_json", return_value={"foo": 1}):
            with self.assertRaises(w.ProviderError):
                w.fetch_claude()

    def test_valid_and_null_window(self):
        resp = {"five_hour": None,
                "seven_day": {"utilization": 72.0, "utilization_precise": 71.9,
                              "resets_at": "2030-01-01T00:00:00+00:00"}}
        with mock.patch.object(w, "http_json", return_value=resp):
            u = w.fetch_claude()
        self.assertEqual(u.five_hour.used, 0.0)
        self.assertEqual(u.weekly.used, 71.9)
        self.assertEqual(u.plan, "pro")


class CodexLocal(unittest.TestCase):
    def _event(self, ts, used):
        return json.dumps({"timestamp": ts, "type": "event_msg", "payload": {
            "type": "token_count", "rate_limits": {
                "primary": {"used_percent": used, "window_minutes": 300, "resets_at": 4102444800},
                "secondary": {"used_percent": 5, "window_minutes": 10080, "resets_at": 4102444800}}}})

    def test_newest_event_wins_across_files(self):
        with tempfile.TemporaryDirectory() as d:
            sess = os.path.join(d, "sessions", "2026", "12", "09")
            os.makedirs(sess)
            old = os.path.join(sess, "old.jsonl")   # evento novo, arquivo tocado antes
            new = os.path.join(sess, "new.jsonl")   # evento velho, arquivo tocado depois
            with open(old, "w") as fh:
                fh.write(self._event("2026-12-09T12:00:00Z", 40) + "\n")
            with open(new, "w") as fh:
                fh.write(self._event("2026-12-01T12:00:00Z", 90) + "\n")
            t = time.time()
            os.utime(old, (t - 10, t - 10))
            os.utime(new, (t, t))
            with mock.patch.dict(os.environ, {"CODEX_HOME": d}):
                u = w.fetch_codex_local()
        self.assertEqual(u.five_hour.used, 40)
        self.assertEqual(u.source, "local")


def _jwt(exp, acct="acc-1"):
    import base64
    enc = lambda d: base64.urlsafe_b64encode(json.dumps(d).encode()).decode().rstrip("=")
    return f"{enc({'alg': 'none'})}.{enc({'exp': exp, 'https://api.openai.com/auth': {'chatgpt_account_id': acct}})}.sig"


class CodexCredentials(unittest.TestCase):
    def test_skips_expired_codex_file_and_uses_hermes_login(self):
        with tempfile.TemporaryDirectory() as d:
            codex, hermes = os.path.join(d, "codex"), os.path.join(d, "hermes")
            os.makedirs(codex)
            os.makedirs(hermes)
            with open(os.path.join(codex, "auth.json"), "w") as fh:
                json.dump({"tokens": {"access_token": _jwt(time.time() - 3600)}}, fh)
            with open(os.path.join(hermes, "auth.json"), "w") as fh:
                json.dump({"providers": {"openai-codex": {"tokens": {
                    "access_token": _jwt(time.time() + 3600, "acc-hermes")}}}}, fh)
            env = {"CODEX_HOME": codex, "HERMES_HOME": hermes, "HOME": d, "USERPROFILE": d}
            with mock.patch.dict(os.environ, env):
                cands = w.codex_tokens()
                seen = {}

                def fake_http(url, headers, timeout=15):
                    seen.update(headers)
                    return {"plan_type": "plus", "rate_limit": {
                        "primary_window": {"used_percent": 55, "limit_window_seconds": 18000,
                                           "reset_at": 4102444800},
                        "secondary_window": {"used_percent": 80, "limit_window_seconds": 604800,
                                             "reset_at": 4102444800}}}

                with mock.patch.object(w, "http_json", side_effect=fake_http):
                    u = w.fetch_codex_api()
        self.assertEqual(len(cands), 1)
        self.assertTrue(cands[0][0].startswith(hermes))
        self.assertEqual(seen["ChatGPT-Account-Id"], "acc-hermes")
        self.assertEqual((u.five_hour.used, u.weekly.used), (55, 80))


class Collector429(unittest.TestCase):
    def test_force_does_not_bypass_retry_after(self):
        with tempfile.TemporaryDirectory() as d, \
                mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": d, "APPDATA": d}):
            col = w.Collector()
            calls = []

            def boom():
                calls.append(1)
                raise w.ProviderError("429", retry_after=300)

            with mock.patch.object(w, "fetch_claude", side_effect=boom), \
                    mock.patch.object(w, "_cred_mtime", return_value=1.0):
                col.collect("claude", force=True)
                col.collect("claude", force=True)
            self.assertEqual(len(calls), 1)


if __name__ == "__main__":
    unittest.main()
