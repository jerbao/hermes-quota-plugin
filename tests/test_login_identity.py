"""Real fetchers over a fake HTTP layer: kept numbers follow the login that read them."""
import base64
import importlib
import json
import struct
import sys
import threading
import types
import unittest
from unittest import mock

from test_refresh_sweep import _SweepTest, qc


def mod(name):
    return importlib.import_module(f'{qc.__package__}.quota_providers.{name}')


def _protobuf(used):
    inner = b'\x0d' + struct.pack('<f', used)
    msg = b'\x0a' + bytes([len(inner)]) + inner
    return b'\x00' + len(msg).to_bytes(4, 'big') + msg


# first URL fragment that matches wins
ANSWERS = (
    ('api.anthropic.com', {'five_hour': {'utilization': 42}}),
    ('copilot_internal', {'quota_snapshots': {'chat': {
        'percent_remaining': 58, 'entitlement': 100, 'has_quota': True}}}),
    ('GetCurrentPeriodUsage', {'planUsage': {'totalPercentUsed': 42}}),
    ('retrieveUserQuotaSummary', {'groups': [{'buckets': [
        {'bucketId': 'gemini-5h', 'remainingFraction': 0.58}]}]}),
    ('retrieveUserQuota', {'quota': [{'modelId': 'synthetic-model', 'remainingFraction': 0.58}]}),
    ('api.kimi.com', {'usages': {'limit_5h': {'used_ratio': 0.42}}}),
    ('www.kimi.com', {'usages': {'limit_5h': {'used_ratio': 0.42}}}),
    ('/api/monitor/usage/quota/limit', {'success': True, 'data': {'limits': [
        {'type': 'TOKENS_LIMIT', 'unit': 3, 'percentage': 42}]}}),
    ('api.deepseek.com', {'is_available': True, 'balance_infos': [{
        'currency': 'USD', 'total_balance': '12.50', 'granted_balance': '0',
        'topped_up_balance': '12.50'}]}),
    ('token_plan/remains', {'model_remains': [{
        'model_name': 'general', 'current_interval_remaining_percent': 58,
        'current_interval_status': 1}]}),
    ('/api/balance', {'included': {'session': {'remaining_percent': 58}}}),
    ('/alpha/billing/credits', {'credits': {'windowLimits': {'weekly': {'used': 42, 'cap': 100}}}}),
    ('/alpha/', {}),
    ('grok.com', _protobuf(42.0)),
    ('opencode.ai', {'rollingUsage': {'usagePercent': 42}}),
    ('/credits', {'data': {'total_credits': '20', 'total_usage': '7.5'}}),
    ('/key', {'data': {'limit': 100, 'limit_remaining': 58}}),
)


class _Response:
    def __init__(self, body):
        self.body = body

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def read(self, *_):
        return self.body


def answering(request, *args, **kwargs):
    for fragment, body in ANSWERS:
        if fragment in request.full_url:
            return _Response(body if isinstance(body, bytes) else json.dumps(body).encode())
    return _Response(b'{}')


def hanging_up(request, *args, **kwargs):
    raise TimeoutError('synthetic')


def jwt(**claims):
    body = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip('=')
    return f'h.{body}.s'


def const(value):
    return lambda *args, **kwargs: value


def anthropic(secret):
    core = types.SimpleNamespace(resolve_anthropic_token=lambda: secret)
    builtin = mod('builtin')
    return (builtin._fetch_anthropic, [
        mock.patch.dict(sys.modules, {'agent': types.SimpleNamespace(anthropic_credentials=core),
                                      'agent.anthropic_credentials': core}),
        # the shared payload cache would answer the second sweep without any request
        mock.patch.multiple(builtin, _load_shared_payload=const(None),
                            _claude_accounts_setting=const(([], False)),
                            _claude_primary_label=const(None))])


def patched(module, fetcher, **attrs):
    def build(secret):
        m = mod(module)
        return getattr(m, fetcher), [mock.patch.multiple(
            m, **{name: make(secret) for name, make in attrs.items()})]
    return build


def resolves(secret):
    return const(secret)


def nothing(_):
    return const(None)


# name -> secret -> (fetcher, patches)
CASES = {
    'anthropic': anthropic,
    'copilot': patched('copilot', 'fetch_copilot_quota', resolve_github_token=resolves),
    'cursor': patched('cursor', 'fetch_cursor_quota', resolve_access_token=resolves),
    'gemini': patched('gemini', 'fetch_gemini_quota', _load_creds=lambda s: const(
        {'refresh_token': s, 'access_token': 'synthetic-gemini-access'})),
    'gemini access only': patched('gemini', 'fetch_gemini_quota',
                                  _load_creds=lambda s: const({'access_token': s})),
    'antigravity': patched('antigravity', 'fetch_antigravity_quota', _load_credential=lambda s: const(
        {'token': {'refresh_token': s, 'access_token': 'synthetic-ag-access'}})),
    'antigravity access only': patched('antigravity', 'fetch_antigravity_quota',
                                       _load_credential=lambda s: const({'token': {'access_token': s}})),
    'kimi core key': patched('kimi', 'fetch_kimi_quota',
                             _load_hermes_creds=lambda s: const((s, 'https://api.kimi.com/coding'))),
    'kimi file key': patched('kimi', 'fetch_kimi_quota', _load_hermes_creds=lambda s: const((None, None)),
                             _load_creds=lambda s: const((s, None))),
    'kimi web token': patched('kimi', 'fetch_kimi_quota', _load_hermes_creds=lambda s: const((None, None)),
                              _load_creds=lambda s: const((None, s))),
    'zai': patched('zai', 'fetch_zai_quota', resolve_api_key=resolves),
    'deepseek': patched('deepseek', 'fetch_deepseek_quota', resolve_api_key=resolves),
    'experientiallabs': patched('experientiallabs', 'fetch_experientiallabs_quota', resolve_api_key=resolves),
    'minimax': patched('minimax', 'fetch_minimax_quota', resolve_bearer=resolves),
    'ollama': patched('ollama', 'fetch_ollama_quota', _resolve_key=resolves),
    'commandcode': patched('commandcode', 'fetch_commandcode_quota', _load_api_key=resolves,
                           _credential_rows=lambda s: const([])),
    'commandcode two rows': patched(
        'commandcode', 'fetch_commandcode_quota', _load_api_key=nothing,
        _credential_rows=lambda s: const([('a', 'Amber', s), ('b', 'Blue', 'synthetic-second-row')])),
    'grok oauth': patched('grok', 'fetch_grok_quota', _hermes_xai_access_token=resolves,
                          _load_cookies=nothing),
    'grok cookies': patched('grok', 'fetch_grok_quota', _hermes_xai_access_token=nothing,
                            _load_cookies=resolves),
    'openrouter': patched('openrouter', 'fetch_openrouter_quota',
                          _resolve_credentials=lambda s: const([('Key 1', s)])),
    'opencode-go': patched('opencode_go', 'fetch_opencode_go_quota',
                           _pool_entries=lambda s: const([(s, 'key1')])),
}

HTTP_SEAMS = (
    ('builtin', 'urlopen_no_redirect'), ('copilot', 'urlopen_no_redirect'),
    ('cursor', 'urlopen_no_redirect'), ('gemini', 'urlopen_no_redirect'),
    ('antigravity', 'urlopen_no_redirect'), ('kimi', 'urlopen_no_redirect'),
    ('zai', 'urlopen_no_redirect'), ('grok', 'urlopen_no_redirect'),
    ('commandcode', 'urlopen_no_redirect'), ('opencode_go', 'urlopen_no_redirect'),
    ('ollama', 'urlopen_no_redirect'), ('api_keys', 'urlopen'),
    ('minimax', '_urlopen'), ('openrouter', '_urlopen'),
)


class _Real(_SweepTest):
    def setUp(self):
        super().setUp()
        guard = mock.patch('socket.socket.connect', side_effect=AssertionError('network used'))
        guard.start()
        self.addCleanup(guard.stop)
        # the anthropic locks and cooldown default to the plugin dir
        state = mock.patch.object(mod('builtin'), '_shared_state_home', const(self._tmp.name))
        state.start()
        self.addCleanup(state.stop)

    def read(self, name, build, secret, urlopen, budget=None, release=None):
        pid = name.split()[0]
        fetcher, patches = build(secret)
        patches += [mock.patch.object(mod(m), attr, urlopen) for m, attr in HTTP_SEAMS]
        patches.append(mock.patch.object(qc.codex_special_reset, 'refresh', side_effect=OSError))
        for patch in patches:
            patch.start()
        try:
            cache, _ = self._run({pid: fetcher}, budget=budget)
        finally:
            if release:
                # a hung worker must finish while the fakes are still in place
                release.set()
                for thread in threading.enumerate():
                    if thread.name == f'quota-fetch-{pid}':
                        thread.join(5)
                        self.assertFalse(thread.is_alive())
            for patch in reversed(patches):
                patch.stop()
        on_disk = (qc.Path(self._tmp.name) / 'quota_cache.json').read_text(encoding='utf-8')
        self.assertNotIn(secret, on_disk)
        self.assertNotIn('synthetic-', on_disk.replace('synthetic-model', ''))
        return cache['providers'][pid]

    def assert_failed_transiently(self, record):
        self.assertTrue(qc._is_transient(record['unavailable_reason']), record)
        self.assertEqual(record['windows'], [])

    def assert_kept(self, first, second):
        self.assert_failed_transiently(second)
        self.assertIn('last_good', second)
        self.assertEqual(second['last_good']['windows'], first['windows'])
        self.assertEqual(second['last_good']['account_balances'], first['account_balances'])
        self.assertEqual(second['account_key'], first['account_key'])

    def good(self, name, build, secret):
        record = self.read(name, build, secret, answering)
        self.assertIsNone(record['unavailable_reason'], record)
        self.assertTrue(record['windows'] or record['account_balances'], record)
        return record


class RealFetcherLoginTest(_Real):
    def test_same_credential_keeps_numbers(self):
        for name, build in CASES.items():
            with self.subTest(name):
                first = self.good(name, build, 'synthetic-credential-one')
                self.assert_kept(first, self.read(name, build, 'synthetic-credential-one', hanging_up))

    def test_swapped_credential_inherits_nothing(self):
        for name, build in CASES.items():
            with self.subTest(name):
                self.good(name, build, 'synthetic-credential-one')
                second = self.read(name, build, 'synthetic-credential-two', hanging_up)
                self.assert_failed_transiently(second)
                self.assertNotIn('last_good', second)

    def test_renewed_access_token_of_the_same_refresh_token_keeps_numbers(self):
        for name, module, loader, shape in (
                ('gemini', 'gemini', '_load_creds', lambda token: token),
                ('antigravity', 'antigravity', '_load_credential', lambda token: {'token': token})):
            def build(access, module=module, loader=loader, shape=shape, name=name):
                stored = shape({'refresh_token': 'synthetic-refresh', 'access_token': access})
                return patched(module, f'fetch_{name}_quota', **{loader: lambda _: const(stored)})(access)

            with self.subTest(name):
                first = self.good(name, build, 'synthetic-access-old')
                self.assert_kept(first, self.read(name, build, 'synthetic-access-new', hanging_up))

    def anthropic_hung_renewal(self, login):
        """``resolve_anthropic_token`` hangs; the saved Claude Code login is ``login``."""
        release = threading.Event()

        def build(secret):
            fetcher, patches = anthropic(secret)
            core = types.SimpleNamespace(
                read_claude_code_credentials=const({'accessToken': login}),
                resolve_anthropic_token=lambda: release.wait(10) and None)
            return fetcher, patches + [mock.patch.dict(sys.modules, {
                'agent': types.SimpleNamespace(anthropic_credentials=core),
                'agent.anthropic_credentials': core})]

        record = self.read('anthropic', build, login, hanging_up, budget=0.3, release=release)
        self.assertEqual(record['unavailable_reason'], 'timeout')
        return record

    def test_anthropic_renewal_hung_past_the_sweep(self):
        for login, kept in (('synthetic-credential-one', True), ('synthetic-credential-two', False)):
            with self.subTest(kept=kept):
                first = self.good('anthropic', anthropic, 'synthetic-credential-one')
                second = self.anthropic_hung_renewal(login)
                if kept:
                    self.assert_kept(first, second)
                else:
                    self.assert_failed_transiently(second)
                    self.assertNotIn('last_good', second)

    def test_renewed_jwt_of_a_single_token_provider(self):
        for sub, kept in (('one', True), ('two', False)):
            with self.subTest(kept=kept):
                first = self.good('cursor', CASES['cursor'], jwt(sub='synthetic-one', exp=1))
                second = self.read('cursor', CASES['cursor'],
                                   jwt(sub=f'synthetic-{sub}', exp=2), hanging_up)
                if kept:
                    self.assert_kept(first, second)
                else:
                    self.assert_failed_transiently(second)
                    self.assertNotIn('last_good', second)

    def nous(self, token, portal, pool=False, budget=None):
        """One sweep. ``token`` is the saved login, in the auth state or only in the pool.

        ``portal`` mirrors what ``get_nous_portal_account_info`` returns: ``api`` names the
        org only, ``error`` names nobody, ``jwt`` carries the claims and no figures.
        """
        release = threading.Event()
        claims = mod('base').jwt_claims(token)

        def account_info():
            if portal == 'hung':
                release.wait(10)
            info = dict(logged_in=True, source='error', user_id=None, org_id=None, subscription=None,
                        paid_service_access=None, paid_service_access_info=None, raw_claims=None)
            if portal == 'api':
                info.update(source='account_api', org_id='synthetic-org', paid_service_access=True,
                            subscription=types.SimpleNamespace(
                                monthly_credits=100.0, credits_remaining=58.0, plan='Pro'))
            elif portal == 'jwt':
                info.update(source='jwt', user_id=claims.get('sub'), org_id=claims.get('org_id'),
                            paid_service_access=True, raw_claims=claims)
            return types.SimpleNamespace(**info)

        state = {} if pool else {'access_token': token}
        auth = types.SimpleNamespace(get_provider_auth_state=const(state))
        account = types.SimpleNamespace(
            get_nous_portal_account_info=account_info,
            _select_nous_pool_entry=const(types.SimpleNamespace(access_token=token) if pool else None))
        builtin = mod('builtin')
        with mock.patch.dict(sys.modules, {
                'hermes_cli': types.SimpleNamespace(auth=auth, nous_account=account),
                'hermes_cli.auth': auth, 'hermes_cli.nous_account': account}):
            try:
                cache, _ = self._run({'nous': builtin._fetch_nous_portal}, budget=budget)
            finally:
                release.set()
                for thread in threading.enumerate():
                    if thread.name == 'quota-fetch-nous':
                        thread.join(5)
                        self.assertFalse(thread.is_alive())
        on_disk = json.dumps(self._cache())
        self.assertNotIn(token, on_disk)
        self.assertNotIn('synthetic-', on_disk)
        return cache['providers']['nous']

    def nous_after_a_good_reading(self, saved, later, kept, pool=False):
        for portal, reason in (('error', 'no-data'), ('hung', 'timeout'), ('jwt', 'no-data')):
            if portal == 'jwt' and not mod('base').jwt_claims(later):
                continue
            with self.subTest(portal=portal, kept=kept, pool=pool):
                first = self.nous(saved, 'api', pool)
                self.assertTrue(first['windows'], first)
                second = self.nous(later, portal, pool, budget=0.3 if portal == 'hung' else None)
                self.assertEqual(second['unavailable_reason'], reason)
                if kept:
                    self.assert_kept(first, second)
                else:
                    self.assertNotIn('last_good', second)

    def test_nous_keeps_numbers_only_for_the_same_user(self):
        def login(sub='synthetic-user-one', org='synthetic-org', **claims):
            return jwt(sub=sub, org_id=org, **claims)

        saved = login(exp=1, scope='old')
        for pool in (False, True):
            self.nous_after_a_good_reading(saved, saved, True, pool)
            # only sub and org_id name a Nous login
            self.nous_after_a_good_reading(saved, login(exp=2, scope='new'), True, pool)
            self.nous_after_a_good_reading(saved, login(sub='synthetic-user-two', exp=1), False, pool)
            self.nous_after_a_good_reading(saved, login(org='synthetic-org-two', exp=1), False, pool)
            self.nous_after_a_good_reading('synthetic-opaque-one', 'synthetic-opaque-one', True, pool)
            self.nous_after_a_good_reading('synthetic-opaque-one', 'synthetic-opaque-two', False, pool)

    def hung_refresh(self, secret):
        release, reached = threading.Event(), threading.Event()

        def urlopen(request, *args, **kwargs):
            if request.full_url == mod('antigravity')._TOKEN_URL:
                reached.set()
                release.wait(10)
            raise TimeoutError('synthetic')

        record = self.read('antigravity', CASES['antigravity'], secret, urlopen,
                           budget=0.3, release=release)
        self.assertTrue(reached.is_set())
        self.assertEqual(record['unavailable_reason'], 'timeout')
        return record

    def test_antigravity_refresh_hung_past_the_sweep(self):
        for secret, kept in (('synthetic-credential-one', True), ('synthetic-credential-two', False)):
            with self.subTest(kept=kept):
                first = self.good('antigravity', CASES['antigravity'], 'synthetic-credential-one')
                second = self.hung_refresh(secret)
                if kept:
                    self.assert_kept(first, second)
                else:
                    self.assert_failed_transiently(second)
                    self.assertNotIn('last_good', second)


def timing_out(secret):
    """Only the requests bearing ``secret`` time out."""
    def urlopen(request, *args, **kwargs):
        if request.get_header('Authorization') == f'Bearer {secret}':
            raise TimeoutError('synthetic')
        return answering(request)
    return urlopen


def empty_for(secret):
    """Requests bearing ``secret`` get a 200 without figures."""
    def urlopen(request, *args, **kwargs):
        if request.get_header('Authorization') == f'Bearer {secret}':
            return _Response(b'{}')
        return answering(request)
    return urlopen


class LoginKeyTest(unittest.TestCase):
    def key(self, *secrets):
        return mod('base').login_key(*secrets)

    def test_renewal_claims_do_not_change_the_login(self):
        old = self.key(jwt(sub='synthetic-sub', account='a'))
        for claim in ('exp', 'iat', 'nbf', 'jti', 'auth_time'):
            with self.subTest(claim=claim):
                self.assertEqual(self.key(jwt(sub='synthetic-sub', account='a', **{claim: 1})), old)
                self.assertEqual(self.key(jwt(sub='synthetic-sub', account='a', **{claim: 2})), old)

    def test_another_subject_or_account_is_another_login(self):
        old = self.key(jwt(sub='synthetic-sub', account='a'))
        self.assertNotEqual(self.key(jwt(sub='synthetic-other', account='a')), old)
        self.assertNotEqual(self.key(jwt(sub='synthetic-sub', account='b')), old)

    def test_without_a_subject_the_whole_secret_names_the_login(self):
        for one, two in ((jwt(account='a', exp=1), jwt(account='a', exp=2)),
                         (jwt(sub='', exp=1), jwt(sub='', exp=2)),
                         ('synthetic.not-base64.one', 'synthetic.not-base64.two'),
                         ('synthetic-opaque-one', 'synthetic-opaque-two')):
            with self.subTest(one=one):
                self.assertNotEqual(self.key(one), self.key(two))
                self.assertEqual(self.key(one), self.key(one))


class AccountRowLoginTest(_Real):
    """Per-account rows: same id and label, the login behind them may change."""

    def sweep(self, pid, build, secret, urlopen):
        self.read(pid, build, secret, urlopen)
        rows = self._cache()['providers']
        for record in rows.values():
            if 'account_key' in record:
                self.assertRegex(record['account_key'], r'\A[0-9a-f]{16}\Z')
        return rows

    def check(self, row, first, second, kept):
        self.assertTrue(first[row]['windows'], first[row])
        self.assertIn('account_key', first[row])
        if kept:
            self.assert_kept(first[row], second[row])
        else:
            self.assert_failed_transiently(second[row])
            self.assertNotIn('last_good', second[row])
            self.assertNotEqual(second[row].get('account_key'), first[row]['account_key'])

    def test_commandcode_second_saved_row(self):
        def build(secret):
            m = mod('commandcode')
            return m.fetch_commandcode_quota, [mock.patch.multiple(
                m, _load_api_key=const(None), _credential_rows=const(
                    [('a', 'Amber', 'synthetic-row-a'), ('b', 'Blue', secret)]))]

        old = 'synthetic-row-b-old'
        for secret, kept in ((old, True), ('synthetic-row-b-new', False)):
            with self.subTest(kept=kept):
                first = self.sweep('commandcode', build, old, answering)
                second = self.sweep('commandcode', build, secret, timing_out(secret))
                self.check('commandcode:b', first, second, kept)
                base = second['commandcode']
                self.assertIsNone(base['unavailable_reason'], base)
                self.assertEqual(base['windows'], first['commandcode']['windows'])
                self.assertEqual(base['account_key'], first['commandcode']['account_key'])
                self.assertNotIn('last_good', base)

    def claude(self, source, expires_at_ms=None, try_refresh_matching=None):
        """One extra account, read from a config dir or from the credential pool."""
        def build(secret):
            builtin = mod('builtin')
            account = {'id': 'work', 'label': 'Work'}
            if source == 'pool':
                account['poolId'] = 'row1'
            else:
                directory = qc.Path(self._tmp.name) / 'claude-work'
                directory.mkdir(exist_ok=True)
                (directory / '.credentials.json').write_text(
                    json.dumps({'claudeAiOauth': {'accessToken': secret}}), encoding='utf-8')
                account['configDir'] = str(directory)
            config = types.SimpleNamespace(load_config_readonly=const(
                {'plugins': {'entries': {'quota': {'settings': {'claudeAccounts': [account]}}}}}))
            row = types.SimpleNamespace(id='row1', label='pool row', auth_type='oauth',
                                        access_token=secret, last_status=None,
                                        expires_at_ms=expires_at_ms)
            pool = types.SimpleNamespace(load_pool=const(types.SimpleNamespace(
                entries=const([row]), try_refresh_matching=try_refresh_matching)))
            core = types.SimpleNamespace(resolve_anthropic_token=const('synthetic-primary'))
            return builtin._fetch_anthropic, [
                mock.patch.dict(sys.modules, {
                    'hermes_cli': types.SimpleNamespace(config=config), 'hermes_cli.config': config,
                    'agent': types.SimpleNamespace(anthropic_credentials=core, credential_pool=pool),
                    'agent.anthropic_credentials': core, 'agent.credential_pool': pool}),
                mock.patch.multiple(builtin, _load_shared_payload=const(None),
                                    _core_anthropic_is_oauth=const(True))]
        return build

    def test_claude_extra_account(self):
        old = 'synthetic-extra-old'
        for source in ('dir', 'pool'):
            for failure, reason in ((timing_out, 'fetch-error:TimeoutError'), (empty_for, 'no-data')):
                for secret, kept in ((old, True), ('synthetic-extra-new', False)):
                    with self.subTest(source=source, reason=reason, kept=kept):
                        build = self.claude(source)
                        first = self.sweep('anthropic', build, old, answering)
                        second = self.sweep('anthropic', build, secret, failure(secret))
                        self.assertEqual(second['anthropic:work']['unavailable_reason'], reason)
                        self.check('anthropic:work', first, second, kept)
                        self.assertIsNone(second['anthropic']['unavailable_reason'])

    def out_of_time(self, build):
        """The sweep budget is already spent when the extra account comes up."""
        def spent(secret):
            fetcher, patches = build(secret)
            return fetcher, patches + [
                mock.patch.object(mod('builtin'), '_ANTHROPIC_MULTI_BUDGET_S', 0)]
        return spent

    def assert_skipped_by_deadline(self, row):
        self.assertEqual(row['unavailable_reason'], 'timeout', row)
        # a request that timed out has the same reason but not this detail
        self.assertEqual(row['details'], [mod('builtin')._ACCOUNT_TIMEOUT_DETAIL])

    def test_claude_extra_account_skipped_by_the_deadline(self):
        old = 'synthetic-extra-old'
        for source in ('dir', 'pool'):
            for secret, kept in ((old, True), ('synthetic-extra-new', False)):
                with self.subTest(source=source, kept=kept):
                    build = self.claude(source)
                    first = self.sweep('anthropic', build, old, answering)
                    skipped = self.sweep('anthropic', self.out_of_time(build), secret, answering)
                    self.assert_skipped_by_deadline(skipped['anthropic:work'])
                    self.check('anthropic:work', first, skipped, kept)
                    later = self.sweep('anthropic', build, secret, timing_out(secret))
                    self.assertEqual(later['anthropic:work']['unavailable_reason'],
                                     'fetch-error:TimeoutError')
                    self.check('anthropic:work', first, later, kept)

    def test_claude_pool_row_is_not_renewed_past_the_deadline(self):
        refresh = mock.Mock(return_value=None)
        # expires_at_ms=0: already inside the renewal window
        build = self.claude('pool', expires_at_ms=0, try_refresh_matching=refresh)
        self.sweep('anthropic', build, 'synthetic-extra-old', answering)
        refresh.assert_called_once_with(credential_id='row1')
        refresh.reset_mock()
        rows = self.sweep('anthropic', self.out_of_time(build), 'synthetic-extra-old', answering)
        self.assert_skipped_by_deadline(rows['anthropic:work'])
        refresh.assert_not_called()


if __name__ == '__main__':
    unittest.main()
