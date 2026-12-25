"""Widget surfaces show ``last_good`` numbers, always muted and marked old."""
import json
import unittest

from test_widget_monitor import quota_payload, run, snapshot
from widget_harness import nodes, render, text, tooltip_text

HELD_AT = '2026-03-04T10:07:00+00:00'
MUTED = 'var(--ui-stroke-tertiary)'
LIVE_COLORS = ('var(--ui-green)', 'var(--ui-yellow)', 'var(--ui-red)')
BALANCE = {'currency': 'USD', 'total_balance': '12.50'}


def window(used=42):
    return {'label': 'Weekly', 'used_percent': used}


def held(windows=None, balances=(), **extra):
    return {'unavailable_reason': 'timeout', 'windows': [], 'details': [], **extra,
            'last_good': {'fetched_at': HELD_AT, 'plan': 'Max', 'account_balances': list(balances),
                          'windows': [window()] if windows is None else windows}}


def payload(**providers):
    return {'age_s': 0, 'providers': providers}


def props(tree, name):
    return [n['props'][name] for n in nodes(tree) if name in n.get('props', {})]


def chips(tree):
    return [n for n in nodes(tree) if n.get('type') == 'button' and 'aria-label' in n['props']]


def chip(tree, name):
    return next(c for c in chips(tree) if c['props']['aria-label'].startswith(name))


def struck(tree):
    return ' '.join(text(n) for n in nodes(tree)
                    if n.get('props', {}).get('style', {}).get('textDecoration') == 'line-through')


def lights(tree):
    return [n['props']['style']['background'] for n in nodes(tree)
            if 'rounded-full' in str(n.get('props', {}).get('className'))]


def dimmed(node):
    p = node['props']
    return 'opacity-60' in p.get('className', '') or p.get('style', {}).get('opacity', 1) < 1


def node_with(tree, name, value):
    return next(n for n in nodes(tree) if n.get('props', {}).get(name) == value)


class Base(unittest.TestCase):
    def assert_old_chip(self, button, value):
        self.assertIn(value, struck(button))
        self.assertIn('stale', button['props']['aria-label'])
        self.assertLessEqual(set(props(button, 'data-ring')), {'muted'})
        self.assertLessEqual(set(lights(button)), {MUTED})

    def assert_fresh_chip(self, button, value):
        self.assertIn(value, text(button))
        self.assertEqual(struck(button), '')
        self.assertNotIn('stale', button['props']['aria-label'])
        self.assertNotIn('muted', props(button, 'data-ring'))

    def assert_held_note(self, tree):
        note = text(next(n for n in nodes(tree) if 'data-held' in n.get('props', {})))
        for part in ('unavailable (timeout)', 'Checked', '10:07', 'stale'):
            self.assertIn(part, note)


class HeldRecordTest(Base):
    def test_status_all(self):
        tree = render(component='status', data=payload(anthropic=held()))
        self.assert_old_chip(chip(tree, 'Anthropic'), '58%')
        for part in ('unavailable (timeout)', '10:07', 'stale', '58% left'):
            self.assertIn(part, tooltip_text(tree))

    def test_status_worst(self):
        tree = render(component='status', statusMode='worst', data=payload(anthropic=held()))
        self.assert_old_chip(chip(tree, 'Anthropic'), '58%')
        self.assertIn('10:07', tooltip_text(tree))

    def test_balance_only_in_all_and_worst(self):
        for mode in ('all', 'worst'):
            with self.subTest(mode=mode):
                tree = render(component='status', statusMode=mode,
                              data=payload(deepseek=held([], [BALANCE])))
                self.assert_old_chip(chips(tree)[0], '12.50')

    def test_grouped_accounts_chip(self):
        data = payload(**{'anthropic': held(), 'anthropic:a': held([window(70)])})
        button = chips(render(component='status', data=data))[0]
        self.assert_old_chip(button, '30%')
        self.assertEqual(lights(button), [MUTED, MUTED])

    def test_pane(self):
        tree = run(component='pane', data=payload(anthropic=held()))['tree']
        card = node_with(tree, 'data-provider', 'anthropic')
        self.assertIn('58% left', text(card))
        self.assertTrue(dimmed(card))
        self.assertIn('muted', props(card, 'data-tone'))
        self.assert_held_note(card)

    def test_card_shows_number_and_note(self):
        tree = render(component='card', data=payload(anthropic=held()))
        row = node_with(tree, 'data-card-provider', 'anthropic')
        self.assertIn('58%', text(row))
        self.assert_held_note(row)

    def test_card_is_muted(self):
        tree = render(component='card', data=payload(anthropic=held()))
        row = node_with(tree, 'data-card-provider', 'anthropic')
        live = [c for c in LIVE_COLORS if c in json.dumps(row)]
        self.assertTrue(dimmed(row) or not live, f'old numbers drawn in live colour {live}')


class HealthyNeighbourTest(Base):
    DATA = payload(anthropic=held(), zai={'windows': [window(90)]})

    def test_status_all(self):
        tree = render(component='status', data=self.DATA)
        self.assert_old_chip(chip(tree, 'Anthropic'), '58%')
        other = next(c for c in chips(tree) if not c['props']['aria-label'].startswith('Anthropic'))
        self.assert_fresh_chip(other, '10%')

    def test_status_worst_picks_the_healthy_one_unmarked(self):
        tree = render(component='status', statusMode='worst', data=self.DATA)
        self.assert_fresh_chip(chips(tree)[0], '10%')

    def test_card_and_pane(self):
        for name, tree, attr in (
                ('card', render(component='card', data=self.DATA), 'data-card-provider'),
                ('pane', run(component='pane', data=self.DATA)['tree'], 'data-provider')):
            with self.subTest(surface=name):
                other = node_with(tree, attr, 'zai')
                self.assertEqual(props(other, 'data-held'), [])
                self.assertNotIn('stale', text(other))
                self.assertFalse(dimmed(other))
                self.assertEqual(props(node_with(tree, attr, 'anthropic'), 'data-held'), ['timeout'])


class FailedPollTest(Base):
    def test_all_mode_keeps_non_codex_providers_marked_old(self):
        data = payload(anthropic={'windows': [window()]},
                       deepseek={'windows': [], 'account_balances': [BALANCE]})
        for flag in ('isError', 'isPlaceholderData'):
            with self.subTest(flag=flag):
                tree = render(component='status', data=data, **{flag: True})
                self.assertEqual(len(chips(tree)), 2)
                self.assert_old_chip(chip(tree, 'Anthropic'), '58%')
                self.assert_old_chip(chip(tree, 'DeepSeek'), '12.50')


class HeldCodexAccountTest(Base):
    RESET = {'label': 'Weekly', 'used_percent': 42, 'reset_at': '2099-01-01T00:00:00+00:00'}

    def data(self, account):
        return payload(**{'openai-codex': {'accounts': [account]}})

    def test_bar_strikes_and_mutes_and_tip_drops_resets(self):
        old = self.data({**held([self.RESET]), 'label': 'Amber'})
        fresh = self.data({'label': 'Amber', 'windows': [self.RESET]})
        for mode in ('all', 'worst'):
            with self.subTest(mode=mode):
                control = render(component='status', statusMode=mode, data=fresh)
                self.assertIn('reset', tooltip_text(control))
                tree = render(component='status', statusMode=mode, data=old)
                self.assert_old_chip(chips(tree)[0], '58%')
                tip = tooltip_text(tree)
                for part in ('58% left', 'stale', 'timeout'):
                    self.assertIn(part, tip)
                self.assertNotIn('reset', tip)


class NoAlertOrForecastTest(Base):
    def surfaces(self, data):
        out = {mode: run(component='status', data=data, monitor=snapshot(),
                         storage={'statusbarMode': mode})['tree'] for mode in ('all', 'worst')}
        out['pane'] = run(component='pane', data=data, monitor=snapshot())['tree']
        out['card'] = run(expr='QuotaCard({close() {}})', data=data, monitor=snapshot())['value']
        return out

    def marks(self, tree):
        return (props(tree, 'data-chip-reset') + props(tree, 'data-chip-full')
                + props(tree, 'data-card-forecast')
                + [t for t in ('fills', 'full in', 'full ~') if t in text(tree)])

    def test_old_numbers_raise_no_reset_alert_or_forecast(self):
        live = quota_payload()
        record = live['providers']['anthropic']
        live['providers'] = {'anthropic': record}
        failed = {**live, 'providers': {'anthropic': held(record['windows'], account_label='work')}}
        for name, tree in self.surfaces(live).items():
            self.assertTrue(self.marks(tree), f'control: {name} shows nothing for fresh data')
        for name, tree in self.surfaces(failed).items():
            with self.subTest(surface=name):
                self.assertIn('4%', text(tree))
                self.assertEqual(self.marks(tree), [])


class NoLastGoodTest(Base):
    def test_failure_without_last_good_is_unchanged(self):
        bare = {'unavailable_reason': 'timeout', 'windows': [], 'details': []}
        for extra in ({}, {'last_good': 'garbage'}, {'last_good': [window()]}):
            data = payload(anthropic={**bare, **extra})
            with self.subTest(extra=extra):
                status = render(component='status', data=data)
                self.assertIn('unavailable', text(chips(status)[0]))
                self.assertNotIn('%', text(status))
                self.assertEqual(struck(status), '')
                self.assertEqual(text(render(component='status', statusMode='worst', data=data)), 'Q:none')
                card = render(component='card', data=data)
                pane = run(component='pane', data=data)['tree']
                self.assertIn('unavailable (timeout)', text(card))
                self.assertIn('unavailable (timeout)', text(pane))
                for tree in (status, card, pane):
                    self.assertEqual(props(tree, 'data-held'), [])
                    self.assertNotIn('stale', text(tree))


if __name__ == '__main__':
    unittest.main()
