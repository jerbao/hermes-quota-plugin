"""A disabled proxy account keeps its windows but is not counted: quota item, routing advice, status bar, tooltip, summary.

Python side runs quota_monitor directly; widget side runs the real desktop/plugin.js (offline, synthetic values).
"""
import shutil
import unittest

from monitor_fixtures import load
from test_account_controls_pane import OWNER, acct, data, labels
from test_multicard_pane import render as pane_render
from test_widget_monitor import run as monitor_run, snapshot
from widget_harness import nodes, render, text, tooltip_text

advice = load('quota_monitor.advice')
quotas = load('quota_monitor.quotas')
trial = load('quota_monitor.trial')


def cache(**enabled):
    rec = lambda en: {'label': 'x', 'enabled': en, 'windows': [{'label': '5h', 'used_percent': 10.0}]}
    return {'fetched_at': '2026-01-02T03:04:05Z', 'providers': {k: rec(v) for k, v in enabled.items()}}


class QuotaItemDisabledTests(unittest.TestCase):
    def items(self, **enabled):
        # enrollment gate is not under test here
        from unittest import mock
        with mock.patch.object(trial, 'require_enrollment'):
            return {i['provider']: i for i in quotas.items_from_cache(cache(**enabled))}

    def test_enabled_false_is_unavailable_disabled_but_keeps_windows(self):
        it = self.items(off=False)['off']
        self.assertEqual(it['unavailable'], 'disabled')
        self.assertEqual(len(it['windows']), 1)

    def test_enabled_true_or_missing_stays_available(self):
        items = self.items(on=True, unset=None)
        self.assertIsNone(items['on']['unavailable'])
        self.assertIsNone(items['unset']['unavailable'])

    def test_draining_state_is_unavailable_draining_and_disabled_wins(self):
        from unittest import mock
        rec = {'label': 'x', 'state': 'draining', 'enabled': True, 'windows': [{'label': '5h', 'used_percent': 10.0}]}
        with mock.patch.object(trial, 'require_enrollment'):
            items = quotas.items_from_cache({'fetched_at': '2026-01-02T03:04:05Z', 'providers': {
                'drn': rec, 'off': dict(rec, enabled=False)}})
        by = {i['provider']: i for i in items}
        self.assertEqual((by['drn']['unavailable'], by['off']['unavailable']), ('draining', 'disabled'))
        self.assertEqual(quotas.readings([by['drn']]), [])
        self.assertEqual(len(quotas.readings([dict(by['drn'], unavailable=None)])), 1)

    def test_auto_draining_stays_available_and_is_read(self):
        from unittest import mock
        rec = {'label': 'x', 'state': 'auto_draining', 'enabled': True, 'windows': [{'label': '5h', 'used_percent': 10.0}]}
        with mock.patch.object(trial, 'require_enrollment'):
            items = quotas.items_from_cache({'providers': {'auto': rec}})
        self.assertIsNone(items[0]['unavailable'])
        self.assertEqual(quotas.readings(items), [('auto', '5h', 10.0, None)])

    def test_draining_account_is_outside_quota_rows_and_recommendation(self):
        from unittest import mock
        with mock.patch.object(trial, 'require_enrollment'):
            items = quotas.items_from_cache({'providers': {
                'proxy-a': {'label': 'a', 'state': 'draining', 'windows': [{'label': '5h', 'used_percent': 5.0}]},
                'proxy-b': {'label': 'b', 'windows': [{'label': '5h', 'used_percent': 99.0}]}}})
        health = {'accounts': [], 'models': [
            {'model': 'm-a', 'provider': 'proxy-a', 'status': 'ok', 'calls_7d': 5, 'calls_24h': 5, 'errors_24h': 0,
             'error_rate': 0, 'profiles': [], 'fallback_for': []}]}
        self.assertEqual([r['provider'] for r in advice.quota_rows(items, [], health)], ['proxy-b'])
        for p in advice.recommend_model(items, [], health)['recommended']:
            self.assertNotIn('95% quota left', p['reasons'])


class AdviceSkipsDisabledTests(unittest.TestCase):
    def setUp(self):
        from unittest import mock
        with mock.patch.object(trial, 'require_enrollment'):
            self.items = quotas.items_from_cache({'providers': {
                'proxy-a': {'label': 'a', 'enabled': False, 'windows': [{'label': '5h', 'used_percent': 5.0}]},
                'proxy-b': {'label': 'b', 'enabled': True, 'windows': [{'label': '5h', 'used_percent': 99.0}]},
            }})
        self.health = {'accounts': [], 'models': [
            {'model': 'm-a', 'provider': 'proxy-a', 'status': 'ok', 'calls_7d': 5, 'calls_24h': 5, 'errors_24h': 0,
             'error_rate': 0, 'profiles': [], 'fallback_for': []},
            {'model': 'm-b', 'provider': 'proxy-b', 'status': 'ok', 'calls_7d': 5, 'calls_24h': 5, 'errors_24h': 0,
             'error_rate': 0, 'profiles': [], 'fallback_for': []}]}

    def test_quota_rows_drops_the_disabled_account(self):
        rows = advice.quota_rows(self.items, [], self.health)
        self.assertEqual([r['provider'] for r in rows], ['proxy-b'])

    def test_recommend_model_does_not_pick_the_roomy_disabled_account(self):
        # b is exhausted (1% left) and a is disabled: no model may be recommended from the disabled a's headroom
        out = advice.recommend_model(self.items, [], self.health)
        by_model = {p['model']: p for p in out['recommended']}
        self.assertIn('m-b', [e['model'] for e in out['excluded']])
        self.assertNotIn('m-b', by_model)
        for p in out['recommended']:
            if p['model'] == 'm-a':
                self.assertNotIn('95% quota left', p['reasons'])
                self.assertIn('no quota window reported', p['reasons'])


@unittest.skipUnless(shutil.which('node'), 'Node.js is required for widget render tests')
class WidgetDisabledCountingTests(unittest.TestCase):
    PAYLOAD = {'age_s': 0, 'providers': {
        'proxy-claude:off': dict(acct('off', 'off@x.com', used=95.0, enabled=False), email='off@x.com'),
        'proxy-claude:on': acct('on', 'on@x.com', used=20.0)}}

    def test_status_bar_worst_ignores_disabled_account(self):
        tree = render(component='status', statusMode='worst', data=self.PAYLOAD)
        buttons = ' '.join(text(n) for n in nodes(tree) if n.get('type') == 'button')
        self.assertIn('on 80%', buttons)
        self.assertNotIn('5%', buttons)

    def test_status_bar_worst_ignores_draining_account(self):
        payload = {'age_s': 0, 'providers': {
            'proxy-claude:dr': dict(acct('dr', 'dr@x.com', used=95.0), state='draining'),
            'proxy-claude:on': acct('on', 'on@x.com', used=20.0)}}
        tree = render(component='status', statusMode='worst', data=payload)
        buttons = ' '.join(text(n) for n in nodes(tree) if n.get('type') == 'button')
        self.assertIn('on 80%', buttons)
        self.assertNotIn('5%', buttons)

    def test_summary_lowest_left_ignores_draining_account(self):
        payload = {'age_s': 0, 'providers': {
            'proxy-claude:dr': dict(acct('dr', 'dr@x.com', used=95.0), state='draining'),
            'proxy-claude:on': acct('on', 'on@x.com', used=20.0)}}
        tree = monitor_run(component='pane', data=payload, monitor=snapshot())['tree']
        pill = [text(n) for n in nodes(tree) if n.get('props', {}).get('data-summary') == 'quota']
        self.assertTrue(pill, 'summary strip quota pill missing')
        self.assertIn('80%', pill[0])
        self.assertNotIn('5%', pill[0])

    def test_status_bar_and_summary_count_an_auto_draining_account(self):
        payload = {'age_s': 0, 'providers': {
            'proxy-claude:au': dict(acct('au', 'au@x.com', used=95.0), state='auto_draining'),
            'proxy-claude:on': acct('on', 'on@x.com', used=20.0)}}
        tree = render(component='status', statusMode='worst', data=payload)
        buttons = ' '.join(text(n) for n in nodes(tree) if n.get('type') == 'button')
        self.assertIn('au 5%', buttons)
        tree = monitor_run(component='pane', data=payload, monitor=snapshot())['tree']
        pill = [text(n) for n in nodes(tree) if n.get('props', {}).get('data-summary') == 'quota']
        self.assertTrue(pill, 'summary strip quota pill missing')
        self.assertIn('5%', pill[0])

    def test_worst_tooltip_omits_the_disabled_account(self):
        tip = tooltip_text(render(component='status', statusMode='worst', data=self.PAYLOAD))
        self.assertIn('5h · 80% left', tip)
        self.assertNotIn('5% left', tip)

    def test_summary_lowest_left_ignores_disabled_account(self):
        tree = monitor_run(component='pane', data=self.PAYLOAD, monitor=snapshot())['tree']
        pill = [text(n) for n in nodes(tree) if n.get('props', {}).get('data-summary') == 'quota']
        self.assertTrue(pill, 'summary strip quota pill missing')
        self.assertIn('80%', pill[0])
        self.assertNotIn('5%', pill[0])

    def test_disabled_card_still_renders_its_meter(self):
        out = pane_render(data=data(acct('a', 'a@b.com', used=30.0, enabled=False), acct('b', 'b@b.com')), owner=OWNER)
        self.assertIn('70% left', text(out['before']))

    def test_accounts_without_email_go_last_after_sorted_ones(self):
        out = pane_render(data=data(acct('z', 'z@z.com'), acct('none'), acct('a', 'a@a.com')), owner=OWNER)
        self.assertEqual(labels(out), ['a', 'z', 'none'])


if __name__ == '__main__':
    unittest.main()
