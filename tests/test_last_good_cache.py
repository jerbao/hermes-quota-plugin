"""After a transient failure the cache keeps the last good numbers under ``last_good``."""
import importlib
import json
import threading
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

from monitor_fixtures import Home, load
from test_refresh_sweep import _SweepTest, qc
from quota_plugin_under_test.quota_providers.base import (
    AccountBalance, QuotaAccount, QuotaResult, QuotaWindow, build_unavailable,
)


def good(used=42.0, accounts=(), reason=None):
    return QuotaResult(
        label='anthropic', plan='Max', unavailable_reason=reason, accounts=list(accounts),
        windows=[] if reason else [QuotaWindow('Weekly', used)],
        account_balances=[] if reason else [AccountBalance('USD', '12.50')])


def account(aid, used=None, reason=None):
    return QuotaAccount(aid, label=aid, plan='Pro', unavailable_reason=reason,
                        windows=[] if used is None else [QuotaWindow('Weekly', used)])


def failing(reason):
    return lambda: build_unavailable('anthropic', reason)


def lost(reason, provider='anthropic'):
    """A failure that happened before the accounts could be listed."""
    return lambda: build_unavailable(provider, reason, accounts_unknown=True)


def boom():
    raise RuntimeError('synthetic')


def used(record):
    return [w['used_percent'] for w in record['last_good']['windows']]


class LastGoodTest(_SweepTest):
    def sweep(self, fetcher, **kwargs):
        cache, _ = self._run({'anthropic': fetcher} if callable(fetcher) else fetcher, **kwargs)
        return cache

    def assert_kept(self, record, reason, fetched_at):
        self.assertEqual(record['unavailable_reason'], reason)
        self.assertEqual(record['windows'], [])
        kept = record['last_good']
        self.assertEqual(kept['fetched_at'], fetched_at)
        self.assertEqual(kept['plan'], 'Max')
        self.assertEqual(used(record), [42.0])
        self.assertEqual([b['total_balance'] for b in kept['account_balances']], ['12.50'])

    def test_transient_failures_keep_the_good_reading(self):
        release = threading.Event()
        self.addCleanup(release.set)
        cases = {'timeout': (lambda: release.wait(5) and None, {'budget': 0.2}),
                 'fetch-error': (boom, {}),
                 'http-503': (failing('http-503'), {}),
                 'proxy-unreachable': (failing('proxy-unreachable'), {})}
        for reason, (fetcher, kwargs) in cases.items():
            with self.subTest(reason=reason):
                first = self.sweep(good)
                second = self.sweep(fetcher, **kwargs)
                self.assert_kept(second['providers']['anthropic'], reason, first['fetched_at'])
                self.assertEqual(self._cache()['providers'], second['providers'])

    def test_second_failure_keeps_the_original_reading_and_time(self):
        first = self.sweep(good)
        self.sweep(failing('timeout'))
        third = self.sweep(failing('http-502'))
        self.assertNotEqual(third['fetched_at'], first['fetched_at'])
        self.assert_kept(third['providers']['anthropic'], 'http-502', first['fetched_at'])

    def test_recovery_drops_last_good(self):
        self.sweep(good)
        self.assertIn('last_good', self.sweep(failing('timeout'))['providers']['anthropic'])
        record = self.sweep(lambda: good(10.0))['providers']['anthropic']
        self.assertNotIn('last_good', record)
        self.assertEqual(record['windows'][0]['used_percent'], 10.0)

    def test_non_transient_reason_drops_the_numbers_for_good(self):
        for reason in ('no-credentials', 'not-logged-in', 'reauth-required', 'http-401'):
            with self.subTest(reason=reason):
                self.sweep(good)
                self.assertIn('last_good', self.sweep(failing('timeout'))['providers']['anthropic'])
                self.assertNotIn('last_good', self.sweep(failing(reason))['providers']['anthropic'])
                self.assertNotIn('last_good', self.sweep(failing('timeout'))['providers']['anthropic'])

    def test_failure_before_listing_accounts_keeps_each_accounts_own_numbers(self):
        def zai():
            return good(accounts=[account('a', 33.0)])

        first = self.sweep({'anthropic': lambda: good(accounts=[account('a', 11.0), account('b', 22.0)]),
                            'zai': zai})
        rows = self.sweep({'anthropic': boom, 'zai': zai})['providers']
        for key, value in (('anthropic', 42.0), ('anthropic:a', 11.0), ('anthropic:b', 22.0)):
            with self.subTest(key=key):
                self.assertEqual(rows[key]['unavailable_reason'], 'fetch-error')
                self.assertEqual(rows[key]['windows'], [])
                self.assertEqual(used(rows[key]), [value])
                self.assertEqual(rows[key]['last_good']['fetched_at'], first['fetched_at'])
        self.assertIsNone(rows['zai:a']['unavailable_reason'])
        self.assertNotIn('last_good', rows['zai:a'])
        rows = self.sweep({'anthropic': boom, 'zai': boom})['providers']
        self.assertEqual(used(rows['anthropic:a']), [11.0])
        self.assertEqual(used(rows['zai:a']), [33.0])
        self.assertEqual(rows['anthropic:a']['last_good']['fetched_at'], first['fetched_at'])

    def test_account_only_provider_keeps_its_base_row_hidden(self):
        self.sweep(lambda: good(reason='no-credentials', accounts=[account('a', 11.0)]))
        rows = self.sweep(lost('timeout'))['providers']
        self.assertEqual(rows['anthropic']['unavailable_reason'], 'no-credentials')
        self.assertNotIn('last_good', rows['anthropic'])
        self.assertEqual(used(rows['anthropic:a']), [11.0])

    def test_one_listed_account_failing_keeps_only_its_numbers(self):
        self.sweep(lambda: good(accounts=[account('a', 11.0), account('b', 22.0)]))
        rows = self.sweep(lambda: good(accounts=[account('a', reason='timeout'),
                                                 account('b', 23.0)]))['providers']
        self.assertEqual(used(rows['anthropic:a']), [11.0])
        self.assertNotIn('last_good', rows['anthropic:b'])

    def test_saved_codex_accounts_keep_their_numbers_after_a_failed_fetch(self):
        from widget_harness import render, text, tooltip_text
        accounts = [QuotaResult(label=name, windows=[QuotaWindow('Weekly', value)])
                    for name, value in (('Amber', 21.0), ('Blue', 42.0))]
        self.sweep({'openai-codex': lambda: QuotaResult(label='openai-codex', accounts=accounts)})
        cache = self.sweep({'openai-codex': lost('timeout', 'openai-codex')})
        tree = render(component='status', data={**cache, 'age_s': 0})
        self.assertIn('79%', text(tree) + tooltip_text(tree))

    def test_one_saved_codex_account_failing_keeps_its_number(self):
        from widget_harness import render, text, tooltip_text

        def codex(blue):
            return lambda: QuotaResult(label='openai-codex', accounts=[
                QuotaResult(label='Amber', windows=[QuotaWindow('Weekly', 21.0)]), blue])

        self.sweep({'openai-codex': codex(QuotaResult(label='Blue', windows=[QuotaWindow('Weekly', 42.0)]))})
        cache = self.sweep({'openai-codex': codex(
            QuotaResult(label='Blue', unavailable_reason='timeout'))})
        tree = render(component='status', data={**cache, 'age_s': 0})
        self.assertIn('58%', text(tree) + tooltip_text(tree))

    def codex(self, *accounts, reason=None, unknown=False):
        """One sweep; each account is (label, used percent or failure reason)."""
        rows = [QuotaResult(label=label, unavailable_reason=value) if isinstance(value, str)
                else QuotaResult(label=label, windows=[QuotaWindow('Weekly', value)])
                for label, value in accounts]
        result = (build_unavailable('openai-codex', reason, accounts_unknown=unknown) if reason
                  else QuotaResult(label='openai-codex', accounts=rows))
        return self.sweep({'openai-codex': lambda: result})['providers']['openai-codex']

    def test_codex_account_takes_last_good_by_label_not_position(self):
        self.codex(('Amber', 21.0), ('Blue', 42.0))
        blue, amber = self.codex(('Blue', 'timeout'), ('Amber', 23.0))['accounts']
        self.assertEqual(used(blue), [42.0])
        self.assertNotIn('last_good', amber)
        self.assertEqual(amber['windows'][0]['used_percent'], 23.0)

    def test_codex_failure_before_listing_keeps_each_accounts_numbers(self):
        self.codex(('Amber', 21.0), ('Blue', 42.0))
        for reason in ('timeout', 'http-503'):
            record = self.codex(reason=reason, unknown=True)
            self.assertEqual(record['unavailable_reason'], reason)
            self.assertEqual([a['label'] for a in record['accounts']], ['Amber', 'Blue'])
            self.assertEqual([used(a) for a in record['accounts']], [[21.0], [42.0]])
            self.assertEqual([a['windows'] for a in record['accounts']], [[], []])
        self.assertNotIn('accounts', self.codex(reason='no-credentials'))

    def test_codex_positional_or_repeated_label_gets_no_last_good(self):
        for labels in (('Account 1', 'Account 2'), ('Same', 'Same')):
            with self.subTest(labels=labels):
                self.codex((labels[0], 21.0), (labels[1], 42.0))
                record = self.codex((labels[0], 'timeout'), (labels[1], 'timeout'))
                self.assertEqual([a.get('last_good') for a in record['accounts']], [None, None])

    def test_row_that_may_be_another_account_gets_no_last_good(self):
        def row(aid, label, value=None):
            return QuotaAccount(aid, label=label, unavailable_reason=None if value else 'timeout',
                                windows=[QuotaWindow('Weekly', value)] if value else [])

        cases = {'generated id without label': (row('', '', 11.0), row('', ''),
                                                'anthropic:__invalid-1'),
                 'same key, other label': (row('a', 'work', 11.0), row('a', 'home'), 'anthropic:a')}
        for name, (before, after, key) in cases.items():
            with self.subTest(name):
                self.sweep(lambda: good(accounts=[before]))
                rows = self.sweep(lambda: good(accounts=[after]))['providers']
                self.assertEqual(rows[key]['unavailable_reason'], 'timeout')
                self.assertNotIn('last_good', rows[key])
        with self.subTest('generated id, failure before listing'):
            self.sweep(lambda: good(accounts=[row('', '', 11.0)]))
            rows = self.sweep(boom)['providers']
            self.assertNotIn('last_good', rows['anthropic:__invalid-1'])

    def test_unswept_provider_gets_last_good(self):
        first = self.sweep(good)
        for _ in range(2):
            record = self.sweep({'zai': good})['providers']['anthropic']
            self.assert_kept(record, 'not-refreshed', first['fetched_at'])
            self.assertEqual(record['account_balances'], [])


    def primary(self, label, used_percent=None):
        """Sweep a base row that names its account; no percent means it timed out."""
        return self.sweep(lambda: QuotaResult(
            label='anthropic', account_label=label, accounts=[account('x', 5.0)],
            unavailable_reason=None if used_percent else 'timeout',
            windows=[QuotaWindow('Weekly', used_percent)] if used_percent else []))['providers']['anthropic']

    def test_general_failure_does_not_lend_numbers_to_another_account(self):
        for before, after in (('work', 'home'), (None, 'home'), ('work', None)):
            with self.subTest(before=before, after=after):
                self.primary(before, 90.0)
                self.sweep(boom)
                self.assertNotIn('last_good', self.primary(after))

    def test_general_failure_keeps_the_same_accounts_numbers(self):
        self.primary('work', 90.0)
        self.assertEqual(used(self.sweep(boom)['providers']['anthropic']), [90.0])
        self.assertEqual(used(self.primary('work')), [90.0])

    def test_codex_accounts_replaced_by_another_do_not_come_back(self):
        self.codex(('Amber', 21.0), ('Blue', 42.0))

        def green():
            return QuotaResult(label='openai-codex', account_label='Green', unavailable_reason='timeout')

        for attempt in (1, 2):
            with self.subTest(attempt=attempt):
                record = self.sweep({'openai-codex': green})['providers']['openai-codex']
                self.assertNotIn('accounts', record)
                self.assertNotIn('last_good', record)

    def test_removed_extra_accounts_return_only_when_nothing_was_listed(self):
        for fetcher, keys in ((failing('timeout'), []), (lost('timeout'), ['anthropic:a', 'anthropic:b'])):
            with self.subTest(keys=keys):
                self.sweep(lambda: good(accounts=[account('a', 11.0), account('b', 22.0)]))
                for _ in range(2):
                    rows = self.sweep(fetcher)['providers']
                self.assertEqual(sorted(k for k in rows if ':' in k), keys)
                if keys:
                    self.assertEqual([used(rows[k]) for k in keys], [[11.0], [22.0]])

    def test_unlisted_account_drops_current_data_and_limited_state(self):
        self.sweep(lambda: good(accounts=[
            QuotaAccount(aid, label=aid, state=state, details=['$5 left'])
            for aid, state in (('a', 'limited'), ('b', 'draining'))]))
        rows = self.sweep(lost('timeout'))['providers']
        for key, state in (('anthropic:a', None), ('anthropic:b', 'draining')):
            with self.subTest(key=key):
                self.assertEqual(rows[key]['unavailable_reason'], 'timeout')
                self.assertEqual(rows[key]['details'], [])
                self.assertEqual(rows[key]['state'], state)

    def test_unknown_accounts_signal_is_not_written_to_the_cache(self):
        self.sweep(lambda: good(accounts=[account('a', 11.0)]))
        rows = self.sweep(lost('timeout'))['providers']
        self.assertEqual(rows['anthropic']['unavailable_reason'], 'timeout')
        self.assertNotIn('accounts_unknown', json.dumps(self._cache()))

    def test_unreachable_cli_proxy_keeps_its_accounts(self):
        cp = importlib.import_module(qc.__package__ + '.quota_providers.cli_proxy')
        # port 1 refuses the connection, so the real read path fails
        config = {'proxy_usage': {'url': 'http://127.0.0.1:1', 'path': '/usage'}}
        listed = QuotaResult(label='proxy-claude', unavailable_reason='no-credentials',
                             accounts=[account('a', 11.0)])
        self.sweep({'proxy-claude': lambda: listed})
        with mock.patch.object(cp, '_config', lambda: config), mock.patch.object(cp, '_usage_key', lambda: None):
            for _ in range(2):
                rows = self.sweep({'proxy-claude': lambda: cp.fetch_cli_proxy('proxy-claude')})['providers']
                self.assertEqual(rows['proxy-claude:a']['unavailable_reason'], 'proxy-unreachable')
                self.assertEqual(used(rows['proxy-claude:a']), [11.0])

    def rejected(self, pid, fetcher, module, boundary, expected):
        """Sweep good numbers, then the real fetcher with its boundary patched."""
        self.sweep({pid: lambda: QuotaResult(label=pid, windows=[QuotaWindow('Weekly', 42.0)])})
        with mock.patch.multiple(module, **boundary):
            record = self.sweep({pid: fetcher})['providers'][pid]
        self.assertEqual(record['unavailable_reason'], expected)
        self.assertEqual('last_good' in record, expected == 'no-data')

    def test_opencode_go_rejected_keys(self):
        oc = importlib.import_module(qc.__package__ + '.quota_providers.opencode_go')
        for second, expected in (('auth-failed', 'auth-failed'), ('timeout', 'no-data')):
            with self.subTest(second=second):
                answers = {'k1': 'auth-failed', 'k2': second}
                self.rejected('opencode-go', oc.fetch_opencode_go_quota, oc, {
                    '_pool_entries': lambda: [('k1', 'key1'), ('k2', 'key2')],
                    'fetch_usage': lambda token, **_: build_unavailable('opencode-go', answers[token]),
                }, expected)

    def test_openrouter_rejected_keys(self):
        router = importlib.import_module(qc.__package__ + '.quota_providers.openrouter')

        def answer(second):
            def urlopen(request, *args, **kwargs):
                if second == 'timeout' and 'fake-two' in request.get_header('Authorization'):
                    raise TimeoutError('synthetic')
                raise urllib.error.HTTPError(request.full_url, 401, 'no', {}, None)
            return urlopen

        for second, expected in (('auth-failed', 'auth-failed'), ('timeout', 'no-data')):
            with self.subTest(second=second):
                self.rejected('openrouter', router.fetch_openrouter_quota, router, {
                    '_resolve_credentials': lambda: [('key1', 'fake-one'), ('key2', 'fake-two')],
                    '_urlopen': answer(second),
                }, expected)


class HistoryIgnoresLastGoodTest(unittest.TestCase):
    def test_readings_do_not_record_last_good_numbers(self):
        home = Home()
        self.addCleanup(home.close)
        home.enroll()
        self.addCleanup(setattr, qc, 'PROVIDER_FETCHERS', qc.PROVIDER_FETCHERS)
        quotas = load('quota_monitor.quotas')

        def sweep(fetcher):
            qc.PROVIDER_FETCHERS = {'anthropic': fetcher}
            qc.refresh_quota_cache()
            return json.loads((Path(home.root) / 'quota_cache.json').read_text())

        healthy = sweep(lambda: good(accounts=[account('a', 11.0)]))
        self.assertEqual(len(quotas.readings(quotas.items_from_cache(healthy))), 2)
        failed = sweep(boom)
        self.assertIn('last_good', failed['providers']['anthropic'])
        self.assertIn('last_good', failed['providers']['anthropic:a'])
        self.assertEqual(quotas.readings(quotas.items_from_cache(failed)), [])


if __name__ == '__main__':
    unittest.main()
