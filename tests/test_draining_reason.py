"""The draining reason in quota_monitor.accounts: classification, ordering, no sign-in command."""
from __future__ import annotations

import unittest
from pathlib import Path

from monitor_fixtures import load

accounts = load("quota_monitor.accounts")


class DrainingReasonTests(unittest.TestCase):
    def test_reason_kind_draining(self):
        self.assertEqual(accounts.reason_kind("draining"), "draining")
        self.assertEqual(accounts.reason_kind(" Draining "), "draining")

    def test_draining_sorts_after_error_and_before_disabled(self):
        items = [{"provider": "p-%s" % r, "unavailable": r} for r in ("disabled", "draining", "boom", "rate-limited")]
        kinds = [e["kind"] for e in accounts._unavailable(items, Path("."), 0.0)]
        self.assertEqual(kinds, ["rate_limited", "error", "draining", "disabled"])

    def test_draining_has_no_sign_in_command(self):
        # nous has a sign-in command; draining must not inherit it
        self.assertIsNotNone(accounts.signin_action("nous", "signin")["command"])
        self.assertIsNone(accounts.signin_action("nous", "draining")["command"])


if __name__ == "__main__":
    unittest.main()
