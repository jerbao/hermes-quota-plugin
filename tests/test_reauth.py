"""Reauth flow of GPT-Load proxy accounts: provider state, login API, CLI, monitor kinds, widget.

Offline: HTTP, config and the CLI bridge are mocked; the widget is the real desktop/plugin.js
driven by tests/widget_reauth.cjs. Run from the repo root:  python3 -m unittest tests.test_reauth
"""
from __future__ import annotations

import io
import json
import shutil
import subprocess
import sys
import types
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

import test_cli_proxy as base  # noqa: E402  (also wires the quota_plugin_under_test package)
from monitor_fixtures import load  # noqa: E402

cp = base.cp
URL = base.URL
accounts = load("quota_monitor.accounts")
TESTS = Path(__file__).resolve().parent


class AccountStateTests(base._Base):
    def test_reauth_required_keeps_windows_state_enabled_and_email(self):
        body = base._payload(providers={"claude": {"accounts": [
            {"id": "aaaaaa11", "state": "reauth_required", "enabled": True, "email": " Me@X.com ",
             "windows": [{"label": "5 hours", "used_percent": 9}]}]}})
        (acct,) = self.fetch(body=body).accounts
        self.assertEqual(acct.unavailable_reason, "reauth-required")
        self.assertEqual((acct.state, acct.enabled, acct.email), ("reauth_required", True, "me@x.com"))
        self.assertEqual([w.used_percent for w in acct.windows], [9])


class LoginTests(unittest.TestCase):
    def login(self, *args, cfg=None):
        with mock.patch.object(cp, "_config", return_value=base._config() if cfg is None else cfg), \
                mock.patch.object(cp, "_request", return_value={"ok": 1}) as req:
            out = cp.login(*args)
        return out, req

    def test_start_posts_family_to_login(self):
        for pid, family in (("proxy-claude", "claude"), ("proxy-codex", "codex")):
            out, req = self.login(pid)
            self.assertEqual(out, {"ok": 1})
            req.assert_called_once_with("POST", URL + "/accounts/login", {"family": family})

    def test_finish_posts_callback_to_quoted_stage(self):
        _, req = self.login("proxy-claude", "s/1 x", "http://localhost:1/cb?code=c")
        req.assert_called_once_with("POST", URL + "/accounts/login/s%2F1%20x/callback",
                                    {"callback_url": "http://localhost:1/cb?code=c"})

    def test_finish_without_callback_sends_empty_string(self):
        _, req = self.login("proxy-claude", "s1")
        self.assertEqual(req.call_args[0][2], {"callback_url": ""})

    def test_unknown_provider_and_missing_accounts_path_raise_before_any_request(self):
        for args, cfg in ((("proxy-gemini",), None), (("anthropic", "s1", "u"), None),
                          (("proxy-claude",), {}), (("proxy-claude",), {"proxy_usage": {"url": URL}})):
            with self.subTest(args=args, cfg=cfg), self.assertRaises(ValueError):
                _, req = self.login(*args, cfg=cfg)
        with mock.patch.object(cp, "_config", return_value={}), \
                mock.patch.object(cp, "_request") as req, self.assertRaises(ValueError):
            cp.login("proxy-claude")
        req.assert_not_called()


class LoginCommandTests(unittest.TestCase):
    def run_cli(self, **kw):
        cmd = base.importlib.import_module("quota_plugin_under_test.commands")
        args = types.SimpleNamespace(quota_command="login", provider="proxy-claude", stage=None, callback=None)
        patch = kw.pop("_login", None)
        vars(args).update(kw)
        with mock.patch.object(cp, "login", **(patch or {"return_value": {"stage_id": "s1"}})) as login, \
                mock.patch.object(cmd, "refresh_quota_cache") as refresh, \
                mock.patch("sys.stdout", new_callable=io.StringIO) as out:
            cmd._handle_cli(args)
        return login, refresh, out.getvalue()

    def test_start_prints_login_and_does_not_refresh(self):
        login, refresh, out = self.run_cli()
        login.assert_called_once_with("proxy-claude", None, None)
        refresh.assert_not_called()
        self.assertEqual(json.loads(out), {"ok": True, "login": {"stage_id": "s1"}})

    def test_finish_refreshes_the_cache_once(self):
        login, refresh, out = self.run_cli(stage="s1", callback="http://localhost:1/cb?code=SECRET")
        login.assert_called_once_with("proxy-claude", "s1", "http://localhost:1/cb?code=SECRET")
        refresh.assert_called_once_with()
        self.assertTrue(json.loads(out)["ok"])

    def test_failure_prints_only_the_exception_type(self):
        for stage in (None, "s1"):
            with self.subTest(stage=stage):
                err = RuntimeError("POST http://proxy/login/s1/callback code=SECRET failed")
                login, refresh, out = self.run_cli(stage=stage, callback="http://localhost:1/cb?code=SECRET",
                                                   _login={"side_effect": err})
                self.assertEqual(json.loads(out), {"ok": False, "error": "RuntimeError"})
                self.assertNotIn("SECRET", out)
                refresh.assert_not_called()


class MonitorKindTests(unittest.TestCase):
    def test_reason_kinds(self):
        self.assertEqual(accounts.reason_kind("disabled"), "disabled")
        self.assertEqual(accounts.reason_kind("reauth-required"), "reauth")
        self.assertEqual(accounts.reason_kind("something-else"), "error")

    def test_disabled_sorts_after_every_other_kind(self):
        reasons = ["disabled", "boom", "rate-limited", "opt-in-disabled", "reauth-required", "no-credentials"]
        items = [{"provider": "p%d" % i, "unavailable": r} for i, r in enumerate(reasons)]
        out = accounts._unavailable(items, Path("/nonexistent"), 0.0)
        self.assertEqual([e["kind"] for e in out],
                         ["signin", "reauth", "optin", "rate_limited", "error", "disabled"])


class ProxySigninActionTests(unittest.TestCase):
    CMD = "hermes quota login %s"

    def test_reauth_points_to_quota_login_and_pane(self):
        for pid in ("proxy-claude", "proxy-codex"):
            with self.subTest(pid=pid):
                a = accounts.signin_action(pid, "reauth")
                self.assertEqual((a["command"], a["external_tool"]), (self.CMD % pid, "Quota pane"))

    def test_other_kinds_have_no_command(self):
        for pid in ("proxy-claude", "proxy-codex"):
            for kind in ("disabled", "error", "rate_limited"):
                with self.subTest(pid=pid, kind=kind):
                    self.assertIsNone(accounts.signin_action(pid, kind)["command"])

    def test_unavailable_proxy_row_is_reauth_with_login_command(self):
        for base_id in ("proxy-claude", "proxy-codex"):
            with self.subTest(base=base_id):
                (e,) = accounts._unavailable(
                    [{"provider": base_id + ":aaaaaa11", "unavailable": "reauth-required"}],
                    Path("/nonexistent"), 0.0)
                self.assertEqual((e["kind"], e["base"], e["command"], e["external_tool"]),
                                 ("reauth", base_id, self.CMD % base_id, "Quota pane"))

    def test_accounts_payload_carries_the_proxy_reauth_row(self):
        with mock.patch.object(accounts.trial, "require_enrollment"), \
                mock.patch.object(accounts.trial, "scoped_root", side_effect=lambda r: r), \
                mock.patch.object(accounts.trial, "allowed_homes", return_value=[]):
            p = accounts.accounts_payload(
                [{"provider": "proxy-claude:aaaaaa11", "unavailable": "reauth-required"}],
                now=0.0, root=Path("/nonexistent"))
        (e,) = p["unavailable"]
        self.assertEqual((e["kind"], e["command"]), ("reauth", self.CMD % "proxy-claude"))


@unittest.skipUnless(shutil.which("node"), "Node.js is required for widget render tests")
class WidgetReauthTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        p = subprocess.run(["node", str(TESTS / "widget_reauth.cjs")], capture_output=True, text=True, timeout=60)
        if p.returncode:
            raise AssertionError(p.stderr)
        cls.r = json.loads(p.stdout)

    def test_reauth_account_shows_text_and_button_and_ready_does_not(self):
        r = self.r["render"]
        self.assertIn("needs sign-in", r["reauthText"])
        self.assertTrue(r["hasButton"])
        self.assertLess(r["reauthText"].index("✎"), r["reauthText"].index("Sign in again"))
        self.assertFalse(r["readyHasButton"])
        self.assertFalse(r["disabledHasButton"])
        self.assertNotIn("needs sign-in", r["readyText"])

    def test_pasted_text_survives_polls_and_a_remount(self):
        r = self.r["refresh"]
        self.assertTrue(r["panel"])
        self.assertEqual(r["opened"], ["https://claude.ai/x"])
        want = "http://localhost:1455/cb?code=abc&state=xyz"
        self.assertEqual([r[k] for k in ("typed", "afterPoll", "afterSecondPoll", "afterRemount")], [want] * 4)

    def test_non_https_authorization_url_is_refused(self):
        r = self.r["non-https"]
        self.assertEqual(r["panels"], [False] * 4)
        self.assertEqual(r["opened"], [])
        self.assertEqual(len(r["toasts"]), 4)

    def test_connected_closes_the_panel_and_sends_the_trimmed_callback(self):
        r = self.r["submit-ok"]
        self.assertFalse(r["panelAfter"])
        self.assertEqual(r["toasts"], [])
        self.assertEqual(r["cli"][-1], ["quota", "login", "proxy-claude", "--stage", "s1",
                                        "--callback", "http://localhost:1455/cb?code=SECRET"])

    def test_not_connected_or_error_toasts_and_closes(self):
        for name in ("submit-pending", "submit-throws", "submit-error"):
            with self.subTest(name=name):
                self.assertFalse(self.r[name]["panelAfter"])
                self.assertEqual(self.r[name]["toasts"], ["Sign-in failed; start again"])


if __name__ == "__main__":
    unittest.main()
