"""Offline tests for the cli-proxy providers and the enabledProviders filter.

cli_proxy reads GET <proxy_usage.url>/v1/usage (schema 1) from a sidecar.
Config and HTTP are mocked; no network. quota_cache._enabled_providers decides
which fetchers refresh_quota_cache runs.

Run from the repo root:  python3 -m unittest tests.test_cli_proxy
"""

from __future__ import annotations

import importlib
import io
import json
import os
import sys
import tempfile
import types
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

_stub = types.ModuleType("hermes_constants")
_stub.get_hermes_home = lambda: Path(os.environ.get("HERMES_HOME") or tempfile.gettempdir())
sys.modules.setdefault("hermes_constants", _stub)

_pkg = types.ModuleType("quota_plugin_under_test")
_pkg.__path__ = [str(ROOT)]
sys.modules["quota_plugin_under_test"] = _pkg

cp = importlib.import_module("quota_plugin_under_test.quota_providers.cli_proxy")
qc = importlib.import_module("quota_plugin_under_test.quota_cache")
from quota_plugin_under_test.quota_providers.base import QuotaAccount, QuotaResult, QuotaWindow  # noqa: E402

URL = "http://proxy.local:8080"
RESET = "2026-11-23T03:10:00+00:00"


class _Resp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _now(delta_s: float = 0) -> str:
    return (datetime.now(timezone.utc) + timedelta(seconds=delta_s)).isoformat()


def _payload(**over) -> dict:
    data = {
        "schema": 1,
        "fetched_at": _now(),
        "providers": {
            "claude": {"accounts": [
                {"id": "502e84aaaa", "label": "Claude 502e84", "state": "ready", "resets_at": None,
                 "windows": [{"label": "5 hours", "used_percent": 5.0, "resets_at": RESET, "scope": "account"},
                             {"label": "7 days", "used_percent": 41, "resets_at": None, "scope": "account"}]},
                {"id": "9f1c33bbbb", "state": "ready",
                 "windows": [{"label": "5 hours", "used_percent": 0.0, "resets_at": RESET}]},
            ]},
            "codex": {"accounts": [
                {"id": "7a7a7acccc", "state": "ready",
                 "windows": [{"label": "weekly", "used_percent": 100, "resets_at": RESET}]},
                {"id": "4001a2dddd", "state": "unavailable", "reason": "Credential disabled", "windows": []},
            ]},
            # Removed provider: must be ignored by the plugin.
            "gemini": {"accounts": [
                {"id": "9e91e1eeee", "state": "ready", "windows": [{"label": "d", "used_percent": 1}]},
            ]},
        },
    }
    data.update(over)
    return data


def _config(url=URL, names=None) -> dict:
    cfg: dict = {}
    if url is not None:
        cfg["proxy_usage"] = {"url": url, "path": "/usage", "refresh_path": "/usage/refresh",
                              "accounts_path": "/accounts"}
    if names is not None:
        cfg["plugins"] = {"entries": {"quota": {"settings": {"accountNames": names}}}}
    return cfg


class _Base(unittest.TestCase):
    def fetch(self, provider="proxy-claude", cfg=None, body=None, raises=None):
        cfg = _config() if cfg is None else cfg
        raw = body if isinstance(body, bytes) else json.dumps(body if body is not None else _payload()).encode()
        opener = mock.Mock(side_effect=raises) if raises else mock.Mock(return_value=_Resp(raw))
        with mock.patch.object(cp, "_config", return_value=cfg), \
                mock.patch.object(cp, "urlopen_no_redirect", opener):
            result = cp.fetch_cli_proxy(provider)
        self.opener = opener
        return result


class AutoDrainingStateTests(_Base):
    def account(self, **entry):
        base = {"id": "abc123", "windows": [{"label": "5 hours", "used_percent": 40, "resets_at": RESET}]}
        body = _payload(providers={"claude": {"accounts": [dict(base, **entry)]}})
        return self.fetch(body=body).accounts[0]

    def test_draining_with_auto_draining_true_becomes_auto_draining_with_windows(self):
        a = self.account(state="draining", draining=True, auto_draining=True)
        self.assertEqual(a.state, "auto_draining")
        self.assertIsNone(a.unavailable_reason)
        self.assertEqual([(w.label, w.used_percent, w.reset_at) for w in a.windows], [("5 hours", 40.0, RESET)])

    def test_draining_without_a_boolean_true_stays_manual(self):
        for extra in ({}, {"auto_draining": False}, {"auto_draining": "true"}, {"auto_draining": 1}):
            with self.subTest(extra=extra):
                self.assertEqual(self.account(state="draining", draining=True, **extra).state, "draining")

    def test_auto_draining_flag_leaves_other_states_alone(self):
        for state in ("disabled", "reauth_required"):
            with self.subTest(state=state):
                self.assertEqual(self.account(state=state, auto_draining=True).state, state)


class ConfigTests(_Base):
    def test_no_url_is_no_credentials_and_makes_no_request(self):
        for cfg in ({}, {"proxy_usage": {}}, {"proxy_usage": {"url": 5}}, _config(url=None)):
            with self.subTest(cfg=cfg):
                r = self.fetch(cfg=cfg)
                self.assertEqual(r.unavailable_reason, "no-credentials")
                self.opener.assert_not_called()

    def test_unsafe_urls_are_rejected_before_any_request(self):
        # path/query/credential/scheme: the sidecar URL must be a bare origin.
        for url in ("http://proxy/api", "http://u:p@proxy:8080", "http://u@proxy", "http://proxy?x=1",
                    "http://proxy#f", "ftp://proxy", "file:///etc/passwd", "proxy:8080", ""):
            with self.subTest(url=url):
                r = self.fetch(cfg=_config(url=url))
                self.assertEqual(r.unavailable_reason, "no-credentials")
                self.opener.assert_not_called()

    def test_trailing_slash_origin_requests_configured_usage_path(self):
        for url in (URL, URL + "/", "  " + URL + "  "):
            with self.subTest(url=url):
                self.fetch(cfg=_config(url=url))
                self.assertEqual(self.opener.call_args.args[0].full_url, URL + "/usage")

    def test_custom_path_is_used(self):
        self.fetch(cfg={"proxy_usage": {"url": URL, "path": "/x/usage"}})
        self.assertEqual(self.opener.call_args.args[0].full_url, URL + "/x/usage")

    def test_missing_or_invalid_path_disables_the_provider(self):
        for path in (None, "usage", 5, ""):
            with self.subTest(path=path):
                section = {"url": URL} if path is None else {"url": URL, "path": path}
                r = self.fetch(cfg={"proxy_usage": section})
                self.assertEqual(r.unavailable_reason, "no-credentials")
                self.opener.assert_not_called()

    def test_bearer_key_is_sent_only_when_configured(self):
        for key, want in (("  k1  ", "Bearer k1"), (None, None)):
            with self.subTest(key=key), mock.patch.object(cp, "_usage_key", return_value=key.strip() if key else None):
                self.fetch()
                self.assertEqual(self.opener.call_args.args[0].get_header("Authorization"), want)


class TransportTests(_Base):
    def test_sidecar_down_is_proxy_unreachable(self):
        r = self.fetch(raises=OSError("refused"))
        self.assertEqual(r.unavailable_reason, "proxy-unreachable")
        self.assertFalse(r.accounts)

    def test_bad_json_and_wrong_schema(self):
        cases = {"not json": b"{nope", "array": b"[1]", "schema 2": json.dumps(_payload(schema=2)).encode(),
                 "no schema": json.dumps({"fetched_at": _now(), "providers": {}}).encode(),
                 "schema '1'": json.dumps(_payload(schema="1")).encode(),
                 "oversize": json.dumps(_payload()).encode() + b" " * cp._MAX_BYTES}
        for name, body in cases.items():
            with self.subTest(case=name):
                self.assertEqual(self.fetch(body=body).unavailable_reason, "bad-json")

    def test_stale_future_or_missing_timestamp_is_stale_data(self):
        for name, stamp in {"301s old": _now(-301), "future": _now(+120), "garbage": "yesterday",
                            "none": None, "number": 12345}.items():
            with self.subTest(case=name):
                self.assertEqual(self.fetch(body=_payload(fetched_at=stamp)).unavailable_reason, "stale-data")

    def test_fresh_within_limit_is_accepted(self):
        self.assertEqual(len(self.fetch(body=_payload(fetched_at=_now(-290))).accounts), 2)


class AccountsTests(_Base):
    def test_happy_path_claude_two_accounts_exact_windows(self):
        r = self.fetch("proxy-claude")
        self.assertEqual(r.label, "proxy-claude")
        # The parent row is a placeholder ("no-credentials"); data lives in accounts.
        self.assertEqual(r.unavailable_reason, "no-credentials")
        self.assertEqual([a.id for a in r.accounts], ["502e84aaaa", "9f1c33bbbb"])
        # label comes from the payload; without one, the short id hash
        self.assertEqual([a.label for a in r.accounts], ["Claude 502e84", "9f1c33"])
        w = [(x.label, x.used_percent, x.reset_at) for x in r.accounts[0].windows]
        self.assertEqual(w, [("5 hours", 5.0, RESET), ("7 days", 41.0, None)])
        self.assertIsInstance(r.accounts[0].windows[1].used_percent, float)
        self.assertEqual([(x.label, x.used_percent, x.reset_at) for x in r.accounts[1].windows],
                         [("5 hours", 0.0, RESET)])

    def test_each_provider_reads_only_its_own_family(self):
        codex = self.fetch("proxy-codex")
        self.assertEqual([a.id for a in codex.accounts], ["7a7a7acccc", "4001a2dddd"])
        self.assertEqual(codex.accounts[0].windows[0].used_percent, 100.0)

    def test_gemini_is_not_registered_and_its_payload_data_is_ignored(self):
        from quota_plugin_under_test.quota_providers.registry import PROVIDER_FETCHERS as reg
        self.assertEqual(set(cp.FAMILIES), {"proxy-claude", "proxy-codex"})
        self.assertNotIn("proxy-gemini", reg)
        self.assertNotIn("proxy-gemini", cp.FAMILIES)
        for pid in cp.FAMILIES:
            ids = [a.id for a in self.fetch(pid).accounts]
            self.assertNotIn("9e91e1eeee", ids)

    def test_account_names_by_prefix_become_label(self):
        names = {"502": "too short", "502E84": "  Work  ", "9f1c33": "Home", "7a7a7a": "", "4001a2": 7}
        r = self.fetch(cfg=_config(names=names))
        self.assertEqual([a.label for a in r.accounts], ["Work", "Home"])
        self.assertEqual(self.fetch("proxy-codex", cfg=_config(names=names)).accounts[0].label, "7a7a7a")
        self.assertEqual(self.fetch("proxy-codex", cfg=_config(names=names)).accounts[1].label, "4001a2")

    def test_account_name_is_capped_at_64(self):
        r = self.fetch(cfg=_config(names={"502e84": "x" * 100}))
        self.assertEqual(r.accounts[0].label, "x" * 64)

    def test_unavailable_account_carries_reason_in_details(self):
        a = self.fetch("proxy-codex").accounts[1]
        self.assertEqual(a.unavailable_reason, "proxy-unavailable")
        self.assertEqual(a.details, ["Credential disabled"])
        self.assertEqual(a.windows, [])

    def test_unavailable_without_reason_has_no_details_and_long_reason_is_cut(self):
        body = _payload(providers={"codex": {"accounts": [
            {"id": "aaaaaa11", "state": "unavailable"},
            {"id": "bbbbbb22", "state": "unavailable", "reason": "r" * 500}]}})
        a, b = self.fetch("proxy-codex", body=body).accounts
        self.assertEqual(a.details, [])
        self.assertEqual(b.details, ["r" * 120])

    def test_ready_without_valid_windows_is_no_data_and_bad_windows_are_dropped(self):
        body = _payload(providers={"claude": {"accounts": [
            {"id": "aaaaaa11", "state": "ready", "windows": []},
            {"id": "bbbbbb22", "state": "ready", "windows": [
                {"label": "x", "used_percent": True}, {"label": "x", "used_percent": 101},
                {"label": "x", "used_percent": -1}, {"label": "x", "used_percent": "5"}, "junk",
                {"used_percent": 7, "resets_at": ""}]},
            {"id": "", "state": "ready", "windows": [{"used_percent": 1}]},
            "junk", {"state": "ready"}]}})
        accounts = self.fetch(body=body).accounts
        self.assertEqual([a.id for a in accounts], ["aaaaaa11", "bbbbbb22"])
        self.assertEqual(accounts[0].unavailable_reason, "no-data")
        self.assertEqual([(w.label, w.used_percent, w.reset_at) for w in accounts[1].windows], [("Quota", 7.0, None)])

    def test_all_entries_invalid_is_no_data(self):
        body = _payload(providers={"claude": {"accounts": ["junk", {"id": 3}]}})
        self.assertEqual(self.fetch(body=body).unavailable_reason, "no-data")

    def test_missing_family_or_empty_accounts_is_no_credentials(self):
        for name, providers in {"missing": {"codex": {"accounts": [{"id": "aaaaaa"}]}}, "empty": {"claude": {"accounts": []}},
                                "not a dict": {"claude": []}, "providers list": []}.items():
            with self.subTest(case=name):
                r = self.fetch(body=_payload(providers=providers))
                self.assertEqual(r.unavailable_reason, "no-credentials")

    def test_account_count_is_capped(self):
        many = [{"id": "%06x" % i, "windows": [{"used_percent": 1}]} for i in range(cp._MAX_ACCOUNTS + 5)]
        r = self.fetch(body=_payload(providers={"claude": {"accounts": many}}))
        self.assertEqual(len(r.accounts), cp._MAX_ACCOUNTS)

    def test_registered_fetchers_exist_and_return_results(self):
        from quota_plugin_under_test.quota_providers.registry import PROVIDER_FETCHERS as reg
        for pid in cp.FAMILIES:
            self.assertIn(pid, reg)
        with mock.patch.object(cp, "_config", return_value={}):
            self.assertEqual(reg["proxy-codex"]().unavailable_reason, "no-credentials")

    def test_disabled_account_keeps_its_windows_and_only_empty_ones_get_the_reason(self):
        body = _payload(providers={"claude": {"accounts": [
            {"id": "aaaaaa11", "state": "disabled", "enabled": False, "windows": [{"used_percent": 9}]},
            {"id": "dddddd44", "state": "disabled", "enabled": False, "windows": []},
            {"id": "bbbbbb22", "state": "ready", "enabled": True, "windows": [{"used_percent": 9}]},
            {"id": "cccccc33", "state": "ready", "enabled": "yes", "windows": [{"used_percent": 9}]}]}})
        a, d, b, c = self.fetch(body=body).accounts
        self.assertEqual((a.unavailable_reason, a.state, a.enabled, len(a.windows)), (None, "disabled", False, 1))
        self.assertEqual((d.unavailable_reason, d.state, d.enabled, d.windows), ("disabled", "disabled", False, []))
        self.assertEqual((b.unavailable_reason, b.state, b.enabled, len(b.windows)), (None, "ready", True, 1))
        self.assertIsNone(c.enabled)

    def test_email_is_lowercased_and_stripped_or_none(self):
        body = _payload(providers={"claude": {"accounts": [
            {"id": "aaaaaa11", "email": "  Dev2@Interjato.com.BR ", "windows": [{"used_percent": 1}]},
            {"id": "bbbbbb22", "email": "   ", "windows": [{"used_percent": 1}]},
            {"id": "cccccc33", "email": 7, "windows": [{"used_percent": 1}]},
            {"id": "dddddd44", "state": "disabled", "email": "X@Y.com", "windows": []}]}})
        a, b, c, d = self.fetch(body=body).accounts
        self.assertEqual((a.email, b.email, c.email, d.email), ("dev2@interjato.com.br", None, None, "x@y.com"))

    def test_cache_writes_email_in_nested_record_and_expanded_row(self):
        res = QuotaResult(label="proxy-claude", accounts=[
            QuotaAccount(id="a1", label="A", windows=[QuotaWindow(label="w", used_percent=1.0)], email="a@b.com")])
        record = qc._result_to_record(res)
        self.assertEqual(record["accounts"][0]["email"], "a@b.com")
        rows = qc._expand_accounts("proxy-claude", record)
        self.assertEqual(rows["proxy-claude:a1"]["email"], "a@b.com")

    def test_payload_label_is_trimmed_and_capped_at_64(self):
        body = _payload(providers={"claude": {"accounts": [
            {"id": "aaaaaa11", "label": "  " + "x" * 100 + "  ", "windows": [{"used_percent": 1}]}]}})
        self.assertEqual(self.fetch(body=body).accounts[0].label, "x" * 64)


class ManualRefreshTests(unittest.TestCase):
    REFRESH = URL + "/usage/refresh"
    USAGE = URL + "/usage"

    @staticmethod
    def _snap(pct):
        return _payload(providers={f: {"accounts": [{"id": "aaaaaa11", "windows": [{"used_percent": pct}]}]}
                                   for f in ("claude", "codex")})

    def run_refresh(self, refresh_body, cfg=None, usage_pct=10):
        calls = []

        def opener(req, timeout=None):
            calls.append((req.full_url, timeout))
            body = refresh_body if req.full_url.endswith("/refresh") else self._snap(usage_pct)
            if isinstance(body, Exception):
                raise body
            return _Resp(body if isinstance(body, bytes) else json.dumps(body).encode())

        seen = []

        def sweep():
            seen.append({p: cp.fetch_cli_proxy(p) for p in cp.FAMILIES})
            seen.append(dict(cp._refreshed))

        with mock.patch.object(cp, "_config", return_value=_config() if cfg is None else cfg), \
                mock.patch.object(cp, "urlopen_no_redirect", opener):
            cp.manual_refresh(sweep)
        return calls, seen[0], seen[1]

    def test_refresh_path_is_used_with_long_timeout_and_its_payload_feeds_the_sweep(self):
        calls, res, inside = self.run_refresh(self._snap(77))
        self.assertEqual(calls, [(self.REFRESH, cp._REFRESH_TIMEOUT_S)])
        self.assertGreater(cp._REFRESH_TIMEOUT_S, 12)
        self.assertIsNone(inside["reason"])
        for p in cp.FAMILIES:
            self.assertEqual(res[p].accounts[0].windows[0].used_percent, 77.0)
            self.assertEqual(res[p].accounts[0].details, [])
        self.assertEqual(cp._refreshed, {})

    def test_custom_refresh_path_is_used(self):
        cfg = {"proxy_usage": {"url": URL, "path": "/usage", "refresh_path": "/u/refresh"}}
        calls, _, _ = self.run_refresh(self._snap(1), cfg=cfg)
        self.assertEqual(calls[0][0], URL + "/u/refresh")

    def test_missing_or_invalid_refresh_path_skips_refresh_and_sweep_runs(self):
        for rp in (None, "u/refresh", 5):
            with self.subTest(refresh_path=rp):
                section = {"url": URL, "path": "/usage"}
                if rp is not None:
                    section["refresh_path"] = rp
                calls, res, _ = self.run_refresh(self._snap(1), cfg={"proxy_usage": section})
                self.assertEqual({u for u, _ in calls}, {self.USAGE})
                self.assertEqual(res["proxy-claude"].accounts[0].windows[0].used_percent, 10.0)

    def test_failed_refresh_shows_last_snapshot_with_warning(self):
        for reason, body in (("proxy-unreachable", OSError("down")), ("bad-json", b"nope"),
                             ("stale-data", _payload(fetched_at=_now(-301)))):
            with self.subTest(reason=reason):
                calls, res, _ = self.run_refresh(body, usage_pct=10)
                self.assertEqual(calls[0], (self.REFRESH, cp._REFRESH_TIMEOUT_S))
                self.assertEqual({u for u, _ in calls[1:]}, {self.USAGE})
                for p in cp.FAMILIES:
                    self.assertEqual(res[p].accounts[0].windows[0].used_percent, 10.0)
                    self.assertEqual(res[p].accounts[0].details,
                                     [f"manual refresh failed ({reason}), showing the last snapshot"])
                self.assertEqual(cp._refreshed, {})

    def test_refreshed_is_cleared_even_if_sweep_raises(self):
        with mock.patch.object(cp, "_config", return_value=_config()), \
                mock.patch.object(cp, "urlopen_no_redirect", lambda r, timeout=None: _Resp(json.dumps(self._snap(1)).encode())):
            with self.assertRaises(RuntimeError):
                cp.manual_refresh(lambda: (_ for _ in ()).throw(RuntimeError("boom")))
        self.assertEqual(cp._refreshed, {})

    def test_without_url_no_request_is_made_and_sweep_still_runs(self):
        calls, res, _ = self.run_refresh(self._snap(1), cfg={})
        self.assertEqual(calls, [])
        self.assertEqual(res["proxy-claude"].unavailable_reason, "no-credentials")


class PatchAccountTests(unittest.TestCase):
    def run_patch(self, *args, cfg=None, **kw):
        calls = []

        def opener(req, timeout=None):
            calls.append((req.get_method(), req.full_url, req.data, req.get_header("Content-type")))
            return _Resp(json.dumps({"accounts": [{"id": "AbC/123"}, {"id": "other"}]}
                                    if req.get_method() == "GET" else {"ok": True}).encode())

        with mock.patch.object(cp, "_config", return_value=_config() if cfg is None else cfg), \
                mock.patch.object(cp, "urlopen_no_redirect", opener):
            return calls, cp.patch_account(*args, **kw)

    def test_resolves_real_id_case_insensitively_and_patches_name_and_enabled(self):
        calls, out = self.run_patch("abc/123", name="Work", enabled=False)
        base = URL + "/accounts"
        self.assertEqual(out, {"ok": True})
        self.assertEqual([c[:2] for c in calls], [("GET", base), ("PATCH", base + "/AbC%2F123")])
        self.assertEqual(json.loads(calls[1][2]), {"name": "Work", "enabled": False})
        self.assertEqual(calls[1][3], "application/json")

    def test_only_given_fields_are_sent_and_false_is_not_dropped(self):
        calls, _ = self.run_patch("other", enabled=False)
        self.assertEqual(json.loads(calls[1][2]), {"enabled": False})
        calls, _ = self.run_patch("other", name="N")
        self.assertEqual(json.loads(calls[1][2]), {"name": "N"})

    def test_draining_true_sends_only_draining(self):
        calls, _ = self.run_patch("other", draining=True)
        self.assertEqual(json.loads(calls[1][2]), {"draining": True})

    def test_accounts_path_is_configurable(self):
        calls, _ = self.run_patch("other", enabled=True, cfg={"proxy_usage": {"url": URL, "accounts_path": "/a"}})
        self.assertEqual([c[1] for c in calls], [URL + "/a", URL + "/a/other"])

    def test_missing_or_invalid_accounts_path_raises_before_any_request(self):
        for ap in (None, "accounts", 5):
            with self.subTest(accounts_path=ap):
                section = {"url": URL, "path": "/usage", "refresh_path": "/usage/refresh"}
                if ap is not None:
                    section["accounts_path"] = ap
                calls = []
                with mock.patch.object(cp, "_config", return_value={"proxy_usage": section}), \
                        mock.patch.object(cp, "urlopen_no_redirect", lambda r, timeout=None: calls.append(r)):
                    with self.assertRaises(ValueError):
                        cp.patch_account("other", name="x")
                self.assertEqual(calls, [])

    def test_unknown_account_and_missing_url_raise_without_patching(self):
        with self.assertRaises(ValueError):
            self.run_patch("nope", name="x")
        with self.assertRaises(ValueError):
            self.run_patch("other", name="x", cfg={})


class AccountCommandTests(unittest.TestCase):
    def test_account_enabled_refreshes_cache_without_hitting_the_broker_refresh(self):
        cmd = importlib.import_module("quota_plugin_under_test.commands")
        args = types.SimpleNamespace(quota_command="account", id="x", name=None, enabled="false", draining=None)
        with mock.patch.object(cp, "patch_account", return_value={"ok": True}) as patch, \
                mock.patch.object(cmd, "manual_refresh") as manual, \
                mock.patch.object(cmd, "refresh_quota_cache") as refresh, \
                mock.patch("sys.stdout", new_callable=io.StringIO) as out:
            cmd._handle_cli(args)
        patch.assert_called_once_with("x", None, False, None)
        manual.assert_not_called()
        refresh.assert_called_once_with()
        self.assertEqual(json.loads(out.getvalue()), {"ok": True, "account": {"ok": True}})

    def test_account_draining_true_patches_only_draining_refreshes_cache_and_prints_ok(self):
        cmd = importlib.import_module("quota_plugin_under_test.commands")
        args = types.SimpleNamespace(quota_command="account", id="x", name=None, enabled=None, draining="true")
        with mock.patch.object(cp, "patch_account", return_value={"ok": True}) as patch, \
                mock.patch.object(cmd, "refresh_quota_cache") as refresh, \
                mock.patch("sys.stdout", new_callable=io.StringIO) as out:
            cmd._handle_cli(args)
        patch.assert_called_once_with("x", None, None, True)
        refresh.assert_called_once_with()
        self.assertEqual(json.loads(out.getvalue()), {"ok": True, "account": {"ok": True}})


class EnabledProvidersTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.cache = Path(self._tmp.name) / "quota_cache.json"

    def _ok(self, label):
        return lambda: QuotaResult(label=label, windows=[QuotaWindow(label="w", used_percent=1.0)])

    def _sweep(self, fetchers, enabled):
        cfg = {"plugins": {"entries": {"quota": {"settings": {"enabledProviders": enabled}}}}}
        with mock.patch.object(qc, "_cache_path", return_value=str(self.cache)), \
                mock.patch.dict(qc.PROVIDER_FETCHERS, fetchers, clear=True), \
                self._patched_cfg(cfg, fetchers):
            return qc.refresh_quota_cache(budget=2)

    def _patched_cfg(self, cfg, fetchers):
        # hermes_cli is absent in the test env: inject a stub module for the lazy import.
        mod = types.ModuleType("hermes_cli.config")
        mod.load_config_readonly = lambda: cfg
        parent = types.ModuleType("hermes_cli")
        parent.config = mod
        return mock.patch.dict(sys.modules, {"hermes_cli": parent, "hermes_cli.config": mod})

    def test_enabled_providers_parsing(self):
        for value, expected in ((["a", " b ", "", 3], {"a", "b", "3"}), ([], None), (["", "  "], None),
                                ("a", None), (None, None)):
            with self.subTest(value=value):
                cfg = {"plugins": {"entries": {"quota": {"settings": {"enabledProviders": value}}}}}
                with self._patched_cfg(cfg, {}):
                    self.assertEqual(qc._enabled_providers(), expected)

    def test_missing_setting_or_config_error_means_all(self):
        with self._patched_cfg({}, {}):
            self.assertIsNone(qc._enabled_providers())
        mod = types.ModuleType("hermes_cli.config")
        mod.load_config_readonly = mock.Mock(side_effect=RuntimeError("boom"))
        with mock.patch.dict(sys.modules, {"hermes_cli": types.ModuleType("hermes_cli"), "hermes_cli.config": mod}):
            self.assertIsNone(qc._enabled_providers())

    def test_only_listed_fetchers_run(self):
        ran = []
        fetchers = {pid: (lambda p=pid: (ran.append(p), self._ok(p)())[1]) for pid in ("a", "b", "c")}
        cache = self._sweep(fetchers, ["a", "c"])
        self.assertEqual(sorted(ran), ["a", "c"])
        self.assertEqual(sorted(cache["providers"]), ["a", "c"])

    def test_empty_list_runs_everything(self):
        ran = []
        fetchers = {pid: (lambda p=pid: (ran.append(p), self._ok(p)())[1]) for pid in ("a", "b")}
        cache = self._sweep(fetchers, [])
        self.assertEqual(sorted(ran), ["a", "b"])
        self.assertEqual(sorted(cache["providers"]), ["a", "b"])

    def test_unlisted_orphans_are_dropped_but_listed_orphans_are_carried(self):
        self.cache.write_text(json.dumps({"providers": {
            "gone": {"label": "gone", "windows": [{"label": "w", "used_percent": 9}]},
            "gone:acct": {"label": "gone acct", "windows": []},
            "kept": {"label": "kept", "windows": [{"label": "w", "used_percent": 9}]},
            "a": {"label": "a", "windows": []}}}), encoding="utf-8")
        # "kept" is enabled but has no fetcher in this registry -> not-refreshed;
        # "gone" is not enabled -> discarded entirely (also its ":acct" rows).
        cache = self._sweep({"a": self._ok("a"), "b": self._ok("b")}, ["a", "kept"])
        self.assertEqual(sorted(cache["providers"]), ["a", "kept"])
        self.assertEqual(cache["providers"]["kept"]["unavailable_reason"], "not-refreshed")
        self.assertEqual(cache["providers"]["kept"]["windows"], [])
        self.assertIsNone(cache["providers"]["a"]["unavailable_reason"])

    def test_without_setting_orphans_still_carried_as_not_refreshed(self):
        self.cache.write_text(json.dumps({"providers": {
            "gone": {"label": "gone", "windows": [{"label": "w", "used_percent": 9}]}}}), encoding="utf-8")
        cache = self._sweep({"a": self._ok("a")}, None)
        self.assertEqual(cache["providers"]["gone"]["unavailable_reason"], "not-refreshed")


if __name__ == "__main__":
    unittest.main(verbosity=2)
