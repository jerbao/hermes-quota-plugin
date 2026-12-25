"""Instant account switch (AccountControls in desktop/plugin.js): optimistic value in toggleAtom.

Offline: the widget is the real desktop/plugin.js driven by tests/widget_toggle.cjs, with quotaCli
and invalidateQueries held pending by the scenario. Run from the repo root:  python3 -m unittest tests.test_toggle
"""
from __future__ import annotations

import json
import shutil
import subprocess
import unittest
from pathlib import Path

TESTS = Path(__file__).resolve().parent
FAILED = "Could not update the account"
DRAIN_FAILED = "Could not drain: it is the last account taking new chats in its group"
DISABLE_NOW = "Turn off now: chats in progress move to another account"
SAVING = "saving quota until the reset"


@unittest.skipUnless(shutil.which("node"), "Node.js is required for widget render tests")
class WidgetToggleTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        p = subprocess.run(["node", str(TESTS / "widget_toggle.cjs")], capture_output=True, text=True, timeout=60)
        if p.returncode:
            raise AssertionError(p.stderr)
        cls.r = json.loads(p.stdout)

    def test_switch_shows_the_new_value_before_the_cli_answers(self):
        r = self.r["pending"]
        self.assertEqual((r["checkedBefore"], r["checkedNow"]), (True, False))
        self.assertEqual(json.loads(r["atomNow"]), {"a": False})
        self.assertEqual(r["cli"], [["quota", "account", "a", "--enabled", "false"]])

    def test_old_poll_and_remount_do_not_flip_it_back_while_pending(self):
        r = self.r["pending"]
        self.assertFalse(r["afterPoll"])
        self.assertFalse(r["afterRemount"])

    def test_success_clears_only_after_invalidate_then_follows_provider(self):
        r = self.r["pending"]
        self.assertEqual(r["afterCliBeforeInvalidate"], [False, '{"a":false}'])
        self.assertEqual(r["atomAfter"], "{}")
        self.assertEqual((r["followsProviderFalse"], r["followsProviderTrue"]), (False, True))
        self.assertEqual(r["invalidated"], 1)

    def test_failure_reverts_to_provider_value_and_toasts(self):
        for name in ("fail-ok-false", "fail-throws"):
            with self.subTest(name=name):
                r = self.r[name]
                self.assertFalse(r["checkedNow"])
                self.assertEqual(r["beforeInvalidate"], [True, "{}"])
                self.assertTrue(r["checkedAfter"])
                self.assertEqual(r["atomAfter"], "{}")
                self.assertEqual(r["toasts"], [FAILED])

    def test_invalidate_rejecting_still_clears_the_atom(self):
        r = self.r["invalidate-rejects"]
        self.assertEqual((r["atomAfter"], r["checkedAfter"], r["disabledAfter"]), ("{}", False, False))
        self.assertEqual(r["unhandled"], [])

    def test_remount_with_cli_pending_keeps_switch_disabled_until_done(self):
        r = self.r["pending"]
        self.assertTrue(r["disabledAfterRemount"])
        self.assertFalse(r["disabledAfter"])

    def test_remount_with_toggle_pending_keeps_rename_disabled_until_done(self):
        r = self.r["pending"]
        self.assertTrue(r["renameDisabledAfterRemount"])
        self.assertFalse(r["renameDisabledAfter"])

    def test_rename_runs_the_cli_and_leaves_toggle_atom_alone(self):
        r = self.r["rename"]
        self.assertEqual(r["cli"], [["quota", "account", "a", "--name", "newname"]])
        self.assertEqual((r["atomBefore"], r["atomDuring"], r["atomAfter"]), ("{}", "{}", "{}"))
        self.assertTrue(r["checkedAfter"])

    def test_drain_button_only_on_a_ready_account_and_draining_shows_text_with_switch_on(self):
        r = self.r["drainStates"]
        self.assertEqual(r["ready"], {"drain": True, "undrain": False, "checked": True, "label": "Enabled", "draining": False, "saving": False})
        self.assertEqual(r["draining"], {"drain": False, "undrain": True, "checked": True, "label": DISABLE_NOW, "draining": True, "saving": False})
        self.assertEqual(r["disabled"], {"drain": False, "undrain": False, "checked": False, "label": "Enabled", "draining": False, "saving": False})

    def test_auto_draining_shows_saving_text_and_keeps_the_ready_controls(self):
        self.assertEqual(self.r["drainStates"]["auto"], {"drain": True, "undrain": False, "checked": True,
                                                          "label": "Enabled", "draining": False, "saving": True})

    def plan_card(self, state):
        c = self.r["planCards"][state]
        self.assertEqual(c["cards"], 1)
        self.assertIn("alice", c["header"])
        return c["header"], c["card"]

    def test_auto_draining_with_plan_keeps_the_badge_in_the_header_and_the_text_below_it(self):
        header, card = self.plan_card("auto_draining")
        self.assertIn("Max", header)
        self.assertNotIn(SAVING, header)
        self.assertEqual(card.count(SAVING), 1)

    def test_manual_draining_with_plan_shows_draining_instead_of_the_badge(self):
        header, _ = self.plan_card("draining")
        self.assertIn("draining", header)
        self.assertNotIn("Max", header)

    def test_ready_with_plan_shows_the_badge_and_no_saving_text(self):
        header, card = self.plan_card("ready")
        self.assertIn("Max", header)
        self.assertNotIn(SAVING, card)

    def test_switch_label_is_disable_now_only_while_draining(self):
        r = self.r["drainStates"]
        self.assertEqual((r["ready"]["label"], r["draining"]["label"]), ("Enabled", DISABLE_NOW))
        self.assertEqual(self.r["switchInDraining"]["label"], DISABLE_NOW)

    def test_switch_click_in_draining_sends_enabled_false(self):
        self.assertEqual(self.r["switchInDraining"]["cli"], [["quota", "account", "a", "--enabled", "false"]])

    def test_failed_drain_toasts_drain_failed_and_failed_toggle_toasts_update_failed(self):
        self.assertEqual(self.r["drainFailsOk"], [DRAIN_FAILED])
        self.assertEqual(self.r["drainFailsThrows"], [DRAIN_FAILED])
        self.assertEqual(self.r["fail-ok-false"]["toasts"], [FAILED])

    def test_undrain_click_sends_enabled_true_and_locks_controls_until_done(self):
        r = self.r["undrainClick"]
        self.assertEqual(r["cli"], [["quota", "account", "a", "--enabled", "true"]])
        self.assertEqual(r["locked"], [True, True, True])
        self.assertEqual(r["lockedBeforeInvalidate"], [True, True, True])
        self.assertEqual(r["after"], {"sw": False, "rename": False, "undrain": False, "drain": True})

    def test_drain_click_runs_the_cli_and_locks_switch_rename_and_drain_until_done(self):
        r = self.r["drainClick"]
        self.assertEqual(r["cli"], [["quota", "account", "a", "--draining", "true"]])
        self.assertEqual(r["locked"], [True, True, True])
        self.assertEqual(r["lockedBeforeInvalidate"], [True, True, True])
        self.assertEqual(r["after"], {"sw": False, "rename": False, "drain": False})


if __name__ == "__main__":
    unittest.main()
