"""After a transient failure the cache keeps the last good numbers under ``last_good``."""
import base64
import importlib
import json
import sys
import threading
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

from monitor_fixtures import Home, load
from test_refresh_sweep import _SweepTest, qc
from quota_plugin_under_test.quota_providers.base import (
    AccountBalance, QuotaAccount, QuotaResult, QuotaWindow, build_unavailable, note_account_logins,
    note_login,
)


def good(used=42.0, accounts=(), reason=None):
    return QuotaResult(
        label='anthropic', plan='Max', unavailable_reason=reason, accounts=list(accounts),
        windows=[] if reason else [QuotaWindow('Weekly', used)],
        account_balances=[] if reason else [AccountBalance('USD', '12.50')])


def account(aid, used=None, reason=None, key=None):
    return QuotaAccount(aid, label=aid, plan='Pro', unavailable_reason=reason, account_key=key,
                        windows=[] if used is None else [QuotaWindow('Weekly', used)])


def keyed(aid, used=None, reason=None):
    """An account with its login fingerprint, as the real Claude fetcher lists it."""
    return account(aid, used, reason, key=f'key-{aid}')


def listed(fetcher, *ids):
    """A fake that reports each listed account's login by id before reading, as Claude does."""
    def fetch():
        note_account_logins({aid: f'key-{aid}' for aid in ids})
        return fetcher()
    return fetch


def failing(reason):
    return lambda: build_unavailable('anthropic', reason)


def lost(reason, provider='anthropic'):
    """A failure that happened before the accounts could be listed."""
    return lambda: build_unavailable(provider, reason, accounts_unknown=True)


def boom():
    raise RuntimeError('synthetic')


def logged(fetcher, *secrets):
    """A fake that reports its login before reading, as the real fetchers do."""
    def fetch():
        note_login(*(secrets or ('synthetic-login',)))
        return fetcher()
    return fetch


def known(fetcher, *keys):
    """A fake that reports each nested account's login before reading, as Codex does."""
    def fetch():
        note_account_logins({key: key for key in keys})
        return fetcher()
    return fetch


def used(record):
    return [w['used_percent'] for w in record['last_good']['windows']]


def token(who, serial=1):
    """Synthetic JWT: same ``who`` is the same login, ``serial`` is a renewal."""
    claims = {'sub': f'synthetic-sub-{who}', 'serial': serial, 'exp': 4102444800,
              'https://api.openai.com/auth': {'chatgpt_account_id': f'synthetic-account-{who}'}}
    return 'h.' + base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip('=') + '.s'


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
                first = self.sweep(logged(good))
                second = self.sweep(logged(fetcher), **kwargs)
                self.assert_kept(second['providers']['anthropic'], reason, first['fetched_at'])
                self.assertEqual(self._cache()['providers'], second['providers'])

    def test_second_failure_keeps_the_original_reading_and_time(self):
        first = self.sweep(logged(good))
        self.sweep(logged(failing('timeout')))
        third = self.sweep(logged(failing('http-502')))
        self.assertNotEqual(third['fetched_at'], first['fetched_at'])
        self.assert_kept(third['providers']['anthropic'], 'http-502', first['fetched_at'])

    def test_recovery_drops_last_good(self):
        self.sweep(logged(good))
        self.assertIn('last_good', self.sweep(logged(failing('timeout')))['providers']['anthropic'])
        record = self.sweep(logged(lambda: good(10.0)))['providers']['anthropic']
        self.assertNotIn('last_good', record)
        self.assertEqual(record['windows'][0]['used_percent'], 10.0)

    def test_non_transient_reason_drops_the_numbers_for_good(self):
        for reason in ('no-credentials', 'not-logged-in', 'reauth-required', 'http-401'):
            with self.subTest(reason=reason):
                self.sweep(logged(good))
                self.assertIn('last_good', self.sweep(logged(failing('timeout')))['providers']['anthropic'])
                self.assertNotIn('last_good', self.sweep(logged(failing(reason)))['providers']['anthropic'])
                self.assertNotIn('last_good', self.sweep(logged(failing('timeout')))['providers']['anthropic'])

    def test_failure_before_listing_accounts_keeps_each_accounts_own_numbers(self):
        def zai():
            return good(accounts=[keyed('a', 33.0)])

        first = self.sweep({'anthropic': logged(lambda: good(accounts=[keyed('a', 11.0), keyed('b', 22.0)])),
                            'zai': zai})
        rows = self.sweep({'anthropic': listed(logged(boom), 'a', 'b'), 'zai': zai})['providers']
        for key, value in (('anthropic', 42.0), ('anthropic:a', 11.0), ('anthropic:b', 22.0)):
            with self.subTest(key=key):
                self.assertEqual(rows[key]['unavailable_reason'], 'fetch-error')
                self.assertEqual(rows[key]['windows'], [])
                self.assertEqual(used(rows[key]), [value])
                self.assertEqual(rows[key]['last_good']['fetched_at'], first['fetched_at'])
        self.assertIsNone(rows['zai:a']['unavailable_reason'])
        self.assertNotIn('last_good', rows['zai:a'])
        rows = self.sweep({'anthropic': listed(logged(boom), 'a', 'b'), 'zai': listed(boom, 'a')})['providers']
        self.assertEqual(used(rows['anthropic:a']), [11.0])
        self.assertEqual(used(rows['zai:a']), [33.0])
        self.assertEqual(rows['anthropic:a']['last_good']['fetched_at'], first['fetched_at'])

    def test_account_only_provider_keeps_its_base_row_hidden(self):
        self.sweep(lambda: good(reason='no-credentials', accounts=[keyed('a', 11.0)]))
        rows = self.sweep(listed(lost('timeout'), 'a'))['providers']
        self.assertEqual(rows['anthropic']['unavailable_reason'], 'no-credentials')
        self.assertNotIn('last_good', rows['anthropic'])
        self.assertEqual(used(rows['anthropic:a']), [11.0])

    def test_one_listed_account_failing_keeps_only_its_numbers(self):
        self.sweep(lambda: good(accounts=[keyed('a', 11.0), keyed('b', 22.0)]))
        rows = self.sweep(lambda: good(accounts=[keyed('a', reason='timeout'),
                                                 keyed('b', 23.0)]))['providers']
        self.assertEqual(used(rows['anthropic:a']), [11.0])
        self.assertNotIn('last_good', rows['anthropic:b'])

    def test_saved_codex_accounts_keep_their_numbers_after_a_failed_fetch(self):
        from widget_harness import render, text, tooltip_text
        accounts = [QuotaResult(label=name, account_key=f'key-{name}', windows=[QuotaWindow('Weekly', value)])
                    for name, value in (('Amber', 21.0), ('Blue', 42.0))]
        self.sweep({'openai-codex': lambda: QuotaResult(label='openai-codex', accounts=accounts)})
        cache = self.sweep({'openai-codex': known(lost('timeout', 'openai-codex'), 'key-Amber', 'key-Blue')})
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

    def codex(self, *accounts, reason=None, unknown=False, logins=()):
        """One sweep; each account is (label, used percent or failure reason).

        ``logins`` names the accounts that have an identity, listed or only read.
        """
        keys = {label: f'key-{label}' for label in logins}
        rows = [QuotaResult(label=label, account_key=keys.get(label), unavailable_reason=value)
                if isinstance(value, str)
                else QuotaResult(label=label, account_key=keys.get(label),
                                 windows=[QuotaWindow('Weekly', value)])
                for label, value in accounts]
        result = (build_unavailable('openai-codex', reason, accounts_unknown=unknown) if reason
                  else QuotaResult(label='openai-codex', accounts=rows))
        fetch = known(lambda: result, *keys.values())
        return self.sweep({'openai-codex': fetch})['providers']['openai-codex']

    def test_codex_account_takes_last_good_by_label_not_position(self):
        self.codex(('Amber', 21.0), ('Blue', 42.0))
        blue, amber = self.codex(('Blue', 'timeout'), ('Amber', 23.0))['accounts']
        self.assertEqual(used(blue), [42.0])
        self.assertNotIn('last_good', amber)
        self.assertEqual(amber['windows'][0]['used_percent'], 23.0)

    def test_codex_failure_before_listing_keeps_each_accounts_numbers(self):
        logins = ('Amber', 'Blue')
        self.codex(('Amber', 21.0), ('Blue', 42.0), logins=logins)
        for reason in ('timeout', 'http-503'):
            record = self.codex(reason=reason, unknown=True, logins=logins)
            self.assertEqual(record['unavailable_reason'], reason)
            self.assertEqual([a['label'] for a in record['accounts']], ['Amber', 'Blue'])
            self.assertEqual([used(a) for a in record['accounts']], [[21.0], [42.0]])
            self.assertEqual([a['windows'] for a in record['accounts']], [[], []])
        self.assertNotIn('accounts', self.codex(reason='no-credentials'))

    def test_codex_budget_spent_before_listing_keeps_saved_accounts(self):
        codex = importlib.import_module(qc.__package__ + '.quota_providers.codex')
        self.real_codex((token('A'), 'Amber', 21.0), (token('B'), 'Blue', 42.0))
        rows = [{'access_token': token(who), 'priority': i, 'label': label}
                for i, (who, label) in enumerate((('A', 'Amber'), ('B', 'Blue')))]
        with mock.patch.multiple(codex, _FETCH_BUDGET_S=0.0, _saved_rows=lambda: (rows, True)), \
                mock.patch.object(qc.codex_special_reset, 'refresh', side_effect=OSError):
            record = self.sweep({'openai-codex': lambda: codex.fetch_codex_quota(None)})['providers']['openai-codex']
        self.assertEqual(record['unavailable_reason'], 'timeout')
        self.assertEqual(record['windows'], [])
        self.assertEqual([(a['label'], a['unavailable_reason'], a['windows'], used(a)) for a in record['accounts']],
                         [('Amber', 'timeout', [], [21.0]), ('Blue', 'timeout', [], [42.0])])
        self.assertNotIn('accounts_unknown', json.dumps(self._cache()))

    def real_codex(self, *accounts):
        """Sweep the real fetcher; each account is (token, label, used percent or failure reason)."""
        codex = importlib.import_module(qc.__package__ + '.quota_providers.codex')
        rows = [{'access_token': t, 'priority': i, **({'label': label} if label else {})}
                for i, (t, label, _) in enumerate(accounts)]
        answers = {t: value for t, _, value in accounts}

        def fetch(credential, *_):
            value = answers[credential[0]]
            if isinstance(value, str):
                return build_unavailable('openai-codex', value)
            return QuotaResult(label='openai-codex', windows=[QuotaWindow('Weekly', value)])

        with mock.patch.multiple(codex, _saved_rows=lambda: (rows, True), _fetch_account=fetch), \
                mock.patch.object(qc.codex_special_reset, 'refresh', side_effect=OSError):
            return self.sweep({'openai-codex': lambda: codex.fetch_codex_quota(None)})['providers']['openai-codex']

    def test_codex_swapped_login_gets_no_last_good(self):
        for label in (None, 'main'):
            with self.subTest(label=label):
                self.real_codex((token('A'), label, 90.0))
                record = self.real_codex((token('B'), label, 'timeout'))
                self.assertEqual(record['unavailable_reason'], 'timeout')
                self.assertNotIn('last_good', record)

    def test_codex_renewed_token_of_the_same_login_keeps_numbers(self):
        for label in (None, 'main'):
            with self.subTest(label=label):
                self.real_codex((token('A'), label, 90.0))
                record = self.real_codex((token('A', 2), label, 'timeout'))
                self.assertIn('last_good', record)
                self.assertEqual(used(record), [90.0])

    def test_codex_unlabelled_accounts_keep_their_own_numbers_when_reordered(self):
        self.real_codex((token('A'), None, 21.0), (token('B'), None, 42.0))
        for order, values in ((('A', 'B'), [[21.0], [42.0]]), (('B', 'A'), [[42.0], [21.0]])):
            with self.subTest(order=order):
                record = self.real_codex(*((token(who, 2), None, 'timeout') for who in order))
                self.assertEqual([a['label'] for a in record['accounts']], ['Account 1', 'Account 2'])
                self.assertEqual([used(a) if 'last_good' in a else None for a in record['accounts']], values)

    def test_codex_same_label_on_another_login_gets_no_last_good(self):
        self.real_codex((token('A'), 'Amber', 21.0), (token('B'), 'Blue', 42.0))
        amber, blue = self.real_codex((token('C'), 'Amber', 'timeout'), (token('B'), 'Blue', 'timeout'))['accounts']
        self.assertNotIn('last_good', amber)
        self.assertIn('last_good', blue)
        self.assertEqual(used(blue), [42.0])

    def test_codex_cache_holds_no_token_or_identity(self):
        cases = (((token('A'), None, 21.0),), ((token('A'), None, 21.0), (token('B'), 'Blue', 42.0)))
        for accounts in cases:
            for failure in (None, 'timeout'):
                with self.subTest(accounts=len(accounts), failure=failure):
                    self.real_codex(*((t, label, failure or v) for t, label, v in accounts))
                    cache = json.dumps(self._cache())
                    for t, _, _ in accounts:
                        for secret in ('synthetic-sub-', 'synthetic-account-', t, t.split('.')[1]):
                            self.assertNotIn(secret, cache)

    def test_codex_unreadable_credentials_keep_saved_accounts(self):
        codex = importlib.import_module(qc.__package__ + '.quota_providers.codex')
        self.real_codex((token('A'), 'Amber', 21.0), (token('B'), 'Blue', 42.0))
        with mock.patch.object(codex, '_saved_rows', side_effect=ValueError('truncated auth.json')), \
                mock.patch.object(qc.codex_special_reset, 'refresh', side_effect=OSError):
            record = self.sweep({'openai-codex': lambda: codex.fetch_codex_quota(None)})['providers']['openai-codex']
        self.assertEqual(record['unavailable_reason'], 'fetcher-unavailable')
        self.assertEqual([(a['label'], a['unavailable_reason'], a['windows']) for a in record['accounts']],
                         [('Amber', 'fetcher-unavailable', []), ('Blue', 'fetcher-unavailable', [])])
        for row in record['accounts']:
            self.assertNotIn('last_good', row)
            self.assertNotIn('account_key', row)

    def anthropic(self, config, base):
        """Sweep two extra accounts, then the real fetcher with an unusable config."""
        builtin = importlib.import_module(qc.__package__ + '.quota_providers.builtin')
        first = self.sweep(logged(lambda: good(accounts=[keyed('a', 11.0), keyed('b', 22.0)])))
        with mock.patch.dict(sys.modules, {'hermes_cli': mock.Mock(config=config), 'hermes_cli.config': config}), \
                mock.patch.object(builtin, '_fetch_anthropic_single', logged(lambda: base)):
            return first, self.sweep(builtin._fetch_anthropic)['providers']

    def test_anthropic_unreadable_config_keeps_extra_account_rows_without_numbers(self):
        config = mock.Mock()
        config.load_config_readonly.side_effect = OSError('synthetic')
        # base fetch, expected base reason, expected reason of the carried accounts
        cases = {'timeout': (lambda: build_unavailable('anthropic', 'timeout'), 'timeout', 'timeout'),
                 'current': (lambda: good(10.0), None, 'fetch-error'),
                 'no-credentials': (lambda: build_unavailable('anthropic', 'no-credentials'),
                                    'fetch-error', 'fetch-error')}
        for name, (base, base_reason, reason) in cases.items():
            with self.subTest(name):
                _, rows = self.anthropic(config, base())
                self.assertEqual(rows['anthropic']['unavailable_reason'], base_reason)
                if base_reason:
                    self.assertIn('last_good', rows['anthropic'])
                    self.assertEqual(used(rows['anthropic']), [42.0])
                else:
                    self.assertNotIn('last_good', rows['anthropic'])
                    self.assertEqual([w['used_percent'] for w in rows['anthropic']['windows']], [10.0])
                self.assertEqual(sorted(k for k in rows if ':' in k), ['anthropic:a', 'anthropic:b'])
                for key in ('anthropic:a', 'anthropic:b'):
                    self.assertEqual(rows[key]['unavailable_reason'], reason)
                    self.assertEqual(rows[key]['windows'], [])
                    self.assertNotIn('last_good', rows[key])

    def test_anthropic_without_hermes_cli_stays_single_account(self):
        # A None module entry makes the import raise ImportError.
        _, rows = self.anthropic(None, build_unavailable('anthropic', 'no-credentials'))
        self.assertEqual(rows['anthropic']['unavailable_reason'], 'no-credentials')
        self.assertNotIn('last_good', rows['anthropic'])
        self.assertEqual([k for k in rows if ':' in k], [])
        self.assertNotIn('accounts_unknown', json.dumps(self._cache()))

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

        cases = {'no label': (row('__invalid-1', '', 11.0), row('__invalid-1', ''),
                                                'proxy-claude:__invalid-1'),
                 'same id, other label': (row('a', 'work', 11.0), row('a', 'home'), 'proxy-claude:a')}
        for name, (before, after, key) in cases.items():
            with self.subTest(name):
                self.sweep({'proxy-claude': lambda: good(accounts=[before])})
                rows = self.sweep({'proxy-claude': lambda: good(accounts=[after])})['providers']
                self.assertEqual(rows[key]['unavailable_reason'], 'timeout')
                self.assertNotIn('last_good', rows[key])
        with self.subTest('no label, failure before listing'):
            self.sweep({'proxy-claude': lambda: good(accounts=[row('__invalid-1', '', 11.0)])})
            rows = self.sweep({'proxy-claude': boom})['providers']
            self.assertNotIn('last_good', rows['proxy-claude:__invalid-1'])

    def test_unswept_provider_gets_last_good(self):
        first = self.sweep(good)
        for _ in range(2):
            record = self.sweep({'zai': good})['providers']['anthropic']
            self.assert_kept(record, 'not-refreshed', first['fetched_at'])
            self.assertEqual(record['account_balances'], [])


    def primary(self, label, used_percent=None):
        """Sweep a base row that names its account; no percent means it timed out."""
        return self.sweep(logged(lambda: QuotaResult(
            label='anthropic', account_label=label, accounts=[account('x', 5.0)],
            unavailable_reason=None if used_percent else 'timeout',
            windows=[QuotaWindow('Weekly', used_percent)] if used_percent else []),
            f'login-{label}'))['providers']['anthropic']

    def test_general_failure_does_not_lend_numbers_to_another_account(self):
        for before, after in (('work', 'home'), (None, 'home'), ('work', None)):
            with self.subTest(before=before, after=after):
                self.primary(before, 90.0)
                self.assertNotIn('last_good', self.sweep(logged(boom, f'login-{after}'))['providers']['anthropic'])
                self.assertNotIn('last_good', self.primary(after))

    def test_general_failure_keeps_the_same_accounts_numbers(self):
        self.primary('work', 90.0)
        failed = self.sweep(logged(boom, 'login-work'))['providers']['anthropic']
        self.assertEqual(used(failed), [90.0])
        self.assertEqual(failed['account_label'], 'work')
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
                self.sweep(lambda: good(accounts=[keyed('a', 11.0), keyed('b', 22.0)]))
                for _ in range(2):
                    rows = self.sweep(listed(fetcher, *(k.split(':')[1] for k in keys)))['providers']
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

    def broker(self, *entries, down=False, names=None):
        """Sweep the real cli_proxy fetcher over a simulated broker answer."""
        cp = importlib.import_module(qc.__package__ + '.quota_providers.cli_proxy')
        config = {'plugins': {'entries': {'quota': {'settings': {'accountNames': names or {}}}}}}
        answer = (None, 'proxy-unreachable') if down else (
            {'providers': {'claude': {'accounts': list(entries)}}}, None)
        with mock.patch.multiple(cp, _config=lambda: config, _usage_url=lambda *a: 'http://synthetic/usage',
                                 _read_usage=lambda *a: answer):
            rows = self.sweep({'proxy-claude': lambda: cp.fetch_cli_proxy('proxy-claude')})['providers']
        return rows['proxy-claude:abc123']

    @staticmethod
    def entry(email, value=None):
        """A broker account with a fixed id and name; no value means it is unavailable."""
        entry = {'id': 'abc123', 'label': 'P', 'state': 'unavailable' if value is None else 'active'}
        if email:
            entry['email'] = email
        if value is not None:
            entry['windows'] = [{'label': 'Weekly', 'used_percent': value}]
        return entry

    def test_proxy_email_change_drops_numbers_despite_same_id_and_name(self):
        for names in ({}, {'abc123': 'Personal'}):
            with self.subTest(names=names):
                self.broker(self.entry('a@example.test', 33.0), names=names)
                row = self.broker(self.entry('b@example.test'), names=names)
                self.assertEqual(row['unavailable_reason'], 'proxy-unavailable')
                self.assertNotIn('last_good', row)

    def test_proxy_same_name_keeps_numbers_unless_both_emails_differ(self):
        for before, after in (('a@example.test', 'a@example.test'), ('a@example.test', None),
                              (None, 'a@example.test')):
            with self.subTest(before=before, after=after):
                self.broker(self.entry(before, 33.0))
                self.assertEqual(used(self.broker(self.entry(after))), [33.0])

    def test_proxy_broker_down_twice_keeps_numbers(self):
        self.broker(self.entry('a@example.test', 33.0))
        for attempt in (1, 2):
            with self.subTest(attempt=attempt):
                row = self.broker(down=True)
                self.assertEqual(row['unavailable_reason'], 'proxy-unreachable')
                self.assertEqual(used(row), [33.0])

    def test_proxy_numbers_take_the_first_email_their_row_shows(self):
        def mail(who):
            return who and f'{who}@example.test'

        path = Path(self._tmp.name) / 'quota_cache.json'
        for name, read_by, failures, kept in (
            ('no email, A, B', None, ('a', 'b'), None),
            ('no email, A, A', None, ('a', 'a'), [33.0]),
            ('cache without the field, B', 'a', ('a', '|', 'b'), None),
            ('cache without the field, A', 'a', ('a', '|', 'a'), [33.0]),
            ('A, no email, B', 'a', (None, 'b'), None),
        ):
            with self.subTest(name):
                self.broker(self.entry(mail(read_by), 33.0))
                for who in failures:
                    if who == '|':
                        # the previous version wrote last_good without the field
                        cache = json.loads(path.read_text())
                        del cache['providers']['proxy-claude:abc123']['last_good']['email']
                        path.write_text(json.dumps(cache))
                        continue
                    row = self.broker(self.entry(mail(who)))
                self.assertEqual(row['unavailable_reason'], 'proxy-unavailable')
                if kept:
                    self.assertEqual(used(row), kept)
                else:
                    self.assertNotIn('last_good', row)

    def rejected(self, pid, fetcher, module, boundary, expected, secrets):
        """Sweep good numbers, then the real fetcher with its boundary patched."""
        self.sweep({pid: logged(lambda: QuotaResult(label=pid, windows=[QuotaWindow('Weekly', 42.0)]), *secrets)})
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
                }, expected, ('k1', 'k2'))

    def test_opencode_go_final_http_errors(self):
        oc = importlib.import_module(qc.__package__ + '.quota_providers.opencode_go')
        cases = (('http-404', 'http-404', 'http-404'), ('auth-failed', 'http-404', 'auth-failed'),
                 ('http-404', 'auth-failed', 'auth-failed'), ('http-404', 'timeout', 'no-data'),
                 ('http-404', 'http-429', 'no-data'), ('http-404', 'http-408', 'no-data'))
        for one, two, expected in cases:
            with self.subTest(keys=(one, two)):
                answers = {'k1': one, 'k2': two}
                self.rejected('opencode-go', oc.fetch_opencode_go_quota, oc, {
                    '_pool_entries': lambda: [('k1', 'key1'), ('k2', 'key2')],
                    'fetch_usage': lambda token, **_: build_unavailable('opencode-go', answers[token]),
                }, expected, ('k1', 'k2'))

    def test_openrouter_forbidden_keys(self):
        router = importlib.import_module(qc.__package__ + '.quota_providers.openrouter')
        # answers of /key with key one, /key with key two, /credits; an int is an HTTP status
        cases = (((403, 403, 403), 'auth-failed'), (('timeout', 'timeout', 403), 'no-data'),
                 ((403, 'timeout', 403), 'no-data'), (('timeout', 403, 403), 'no-data'))
        for answers, expected in cases:
            def urlopen(request, *args, **kwargs):
                one, two, wallet = answers
                if request.full_url.endswith('/credits'):
                    answer = wallet
                else:
                    answer = two if 'fake-two' in request.get_header('Authorization') else one
                if answer == 'timeout':
                    raise TimeoutError('synthetic')
                raise urllib.error.HTTPError(request.full_url, answer, 'no', {}, None)

            with self.subTest(answers=answers):
                self.rejected('openrouter', router.fetch_openrouter_quota, router, {
                    '_resolve_credentials': lambda: [('key1', 'fake-one'), ('key2', 'fake-two')],
                    '_urlopen': urlopen,
                }, expected, ('fake-one', 'fake-two'))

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
                }, expected, ('fake-one', 'fake-two'))


class LoginIdentityTest(_SweepTest):
    sweep = LastGoodTest.sweep

    def rows(self, fetchers, **kwargs):
        return self.sweep(fetchers, **kwargs)['providers']

    def row(self, fetcher, **kwargs):
        return self.rows({'anthropic': fetcher}, **kwargs)['anthropic']

    def hanging(self, *secrets):
        release = threading.Event()
        self.addCleanup(release.set)
        return logged(lambda: release.wait(5) and None, *secrets)

    def test_numbers_are_kept_only_for_the_same_login(self):
        cases = (('same', 'login-one', 'login-one', [42.0]), ('other', 'login-one', 'login-two', None),
                 ('gained', None, 'login-one', None), ('gone', 'login-one', None, None),
                 ('none', None, None, None))
        for name, before, after, kept in cases:
            for reason in ('timeout', 'http-503'):
                with self.subTest(name, reason=reason):
                    self.row(logged(good, before) if before else good)
                    record = self.row(logged(failing(reason), after) if after else failing(reason))
                    self.assertEqual(record['unavailable_reason'], reason)
                    self.assertEqual(used(record) if 'last_good' in record else None, kept)

    def test_fetcher_hung_after_reporting_its_login(self):
        for login, kept in (('login-one', [42.0]), ('login-two', None)):
            with self.subTest(login=login):
                first = self.row(logged(good, 'login-one'))
                record = self.row(self.hanging(login), budget=0.2)
                self.assertEqual(record['unavailable_reason'], 'timeout')
                self.assertEqual(used(record) if 'last_good' in record else None, kept)
                self.assertEqual(record['account_key'] == first['account_key'], kept is not None)

    def test_providers_of_one_sweep_keep_their_own_login(self):
        alone = {pid: self.rows({pid: logged(good, f'login-{pid}')})[pid]['account_key']
                 for pid in ('anthropic', 'zai')}
        self.assertNotEqual(alone['anthropic'], alone['zai'])
        both_reported = threading.Barrier(2, timeout=3)

        def reports(pid):
            def fetch():
                note_login(f'login-{pid}')
                both_reported.wait()
                return good()
            return fetch

        rows = self.rows({pid: reports(pid) for pid in alone})
        self.assertEqual({pid: rows[pid]['account_key'] for pid in alone}, alone)

    def test_crash_before_reporting_a_login_drops_numbers_and_previous_key(self):
        self.row(logged(good, 'login-one'))
        for attempt in (1, 2):
            with self.subTest(attempt=attempt):
                record = self.row(boom)
                self.assertEqual(record['unavailable_reason'], 'fetch-error')
                self.assertNotIn('last_good', record)
                self.assertNotIn('account_key', record)

    def test_hang_before_reporting_a_login_drops_numbers_and_previous_key(self):
        self.row(logged(good, 'login-one'))
        release = threading.Event()
        self.addCleanup(release.set)
        record = self.row(lambda: release.wait(5) and None, budget=0.2)
        self.assertEqual(record['unavailable_reason'], 'timeout')
        self.assertNotIn('last_good', record)
        self.assertNotIn('account_key', record)

    def test_proxy_account_rows_keep_numbers_without_a_login(self):
        def proxy(a, b):
            return {'proxy-claude': lambda: QuotaResult(
                label='proxy-claude', unavailable_reason='no-credentials', accounts=[a, b])}

        self.rows(proxy(account('a', 11.0), account('b', 22.0)))
        rows = self.rows(proxy(account('a', reason='proxy-unavailable'), account('b', reason='no-data')))
        for key, value in (('proxy-claude:a', 11.0), ('proxy-claude:b', 22.0)):
            with self.subTest(key=key):
                self.assertNotIn('account_key', rows[key])
                self.assertEqual(used(rows[key]), [value])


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

        healthy = sweep(logged(lambda: good(accounts=[keyed('a', 11.0)])))
        self.assertEqual(len(quotas.readings(quotas.items_from_cache(healthy))), 2)
        failed = sweep(listed(logged(boom), 'a'))
        self.assertIn('last_good', failed['providers']['anthropic'])
        self.assertIn('last_good', failed['providers']['anthropic:a'])
        self.assertEqual(quotas.readings(quotas.items_from_cache(failed)), [])


if __name__ == '__main__':
    unittest.main()
