"""Pane layout of proxy accounts: email ordering, controls before the badge, disabled cards.

Runs the real desktop/plugin.js through tests/widget_multicard.cjs; offline, synthetic values.
"""
import json
import shutil
import unittest

from test_multicard_pane import flat, render
from widget_harness import text

OWNER = {'connectionId': 'c1', 'profile': 'p1'}


def acct(account_id, email=None, *, used=10.0, enabled=True, label=None):
    record = {
        'label': f'proxy-claude · {label or account_id}', 'provider': 'proxy-claude',
        'account_id': account_id, 'account_label': label or account_id, 'enabled': enabled,
        'windows': [] if used is None else [{'label': '5h', 'used_percent': used}],
    }
    if email:
        record['email'] = email
    return record


def data(*rows):
    return {'fetched_at': '2026-01-02T03:04:05Z', 'age_s': 3,
            'providers': {f'proxy-claude:{r["account_id"]}': r for r in rows}}


def labels(out):
    return out['labels']


@unittest.skipUnless(shutil.which('node'), 'Node.js is required for widget render tests')
class AccountControlsPaneTests(unittest.TestCase):
    def test_group_is_sorted_by_email_domain_then_user(self):
        out = render(data=data(
            acct('a', 'dev3gotiva@interjato.com.br'),
            acct('b', 'zed@gmail.com'),
            acct('c', 'dev2gotiva@interjato.com.br'),
        ), owner=OWNER)
        self.assertEqual(labels(out), ['b', 'c', 'a'])

    def test_entries_without_email_keep_backend_order(self):
        out = render(data=data(acct('z'), acct('y'), acct('x')), owner=OWNER)
        self.assertEqual(labels(out), ['z', 'y', 'x'])

    def test_single_account_card_gets_controls_switch_then_pencil_before_the_badge(self):
        out = render(data=data(acct('only', 'a@b.com')), owner=OWNER)
        self.assertEqual(labels(out), [])  # lone account stays the plain card path
        nodes = [n for n in flat(out['before']) if isinstance(n, dict)]
        types = [n.get('type') for n in nodes]
        switch = next(i for i, n in enumerate(nodes) if n.get('type') == 'input' and 'aria-label' in n['props'])
        pencil = next(i for i, n in enumerate(nodes) if n.get('type') == 'button' and text(n) == '✎')
        badge = next(i for i, n in enumerate(nodes)
                     if n.get('type') == 'span' and 'h-5 w-5' in n['props'].get('className', ''))
        self.assertLess(switch, pencil)
        self.assertLess(pencil, badge, types)

    def test_group_card_header_has_controls_before_the_badge(self):
        out = render(data=data(acct('a', 'a@b.com'), acct('b', 'b@b.com')), owner=OWNER)
        nodes = [n for n in flat(out['before']) if isinstance(n, dict)]
        first = nodes.index(next(n for n in nodes if n.get('type') == 'input' and 'aria-label' in n['props']))
        badge = next(i for i, n in enumerate(nodes)
                     if n.get('type') == 'span' and 'h-5 w-5' in n['props'].get('className', ''))
        self.assertLess(first, badge)

    def test_disabled_account_with_windows_renders_meters_dimmed_with_the_disabled_text(self):
        out = render(data=data(acct('a', 'a@b.com', used=30.0, enabled=False), acct('b', 'b@b.com')),
                     owner=OWNER)
        dim = [n for n in flat(out['before']) if isinstance(n, dict)
               and 'opacity-60' in (n.get('props', {}).get('className') or '')]
        self.assertEqual(len(dim), 1)
        self.assertIn('70% left', text(dim[0]))
        self.assertIn('disabled', text(dim[0]))
        self.assertNotIn('disabled', text(next(
            n for n in flat(out['before']) if isinstance(n, dict) and n.get('props', {}).get('data-account') == 'b')))

    def test_enabled_account_is_not_dimmed(self):
        out = render(data=data(acct('a', 'a@b.com'), acct('b', 'b@b.com')), owner=OWNER)
        self.assertNotIn('opacity-60', json.dumps(out['before']))
