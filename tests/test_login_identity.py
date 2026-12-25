"""Real fetchers over a fake HTTP layer: kept numbers follow the login that read them."""
import base64
import importlib
import io
import json
import os
import struct
import sys
import threading
import time
import types
import unittest
import urllib.error
from unittest import mock

from test_codex_accounts import mock_http
from test_refresh_sweep import _SweepTest, qc
from quota_plugin_under_test.quota_providers.base import QuotaResult, QuotaWindow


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
        # the login noted for anthropic reads these: the machine's own must not decide a test
        environ = mock.patch.dict(os.environ)
        environ.start()
        self.addCleanup(environ.stop)
        for name in ('ANTHROPIC_TOKEN', 'CLAUDE_CODE_OAUTH_TOKEN', 'ANTHROPIC_API_KEY'):
            os.environ.pop(name, None)
        # nor may a Hermes installed on the machine supply a pool row
        no_auth = mock.patch.dict(sys.modules, {'hermes_cli.auth': None})
        no_auth.start()
        self.addCleanup(no_auth.stop)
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
        self.assert_no_login_map(json.loads(on_disk))
        return cache['providers'][pid]

    def assert_no_login_map(self, node):
        """The sink's ``{account id: fingerprint}`` never reaches the disk."""
        if isinstance(node, dict):
            self.assertFalse({'logins', 'account_logins'} & set(node), node)
            self.assertIsInstance(node.get('accounts', []), list)
            node = list(node.values())
        if isinstance(node, list):
            for child in node:
                self.assert_no_login_map(child)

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

    def nous(self, token, portal, pool=False, budget=None, anon=None, state_token=None):
        """One sweep. ``token`` is the saved login, in the auth state or only in the pool.

        ``anon`` is ``guest_without_free_tier``'s answer, None on a core without guests;
        ``state_token`` is a guest token in the auth state beside the pool login.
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

        state = {'access_token': state_token} if state_token else {} if pool else {'access_token': token}
        # a None module makes the import raise ImportError
        guests = None if anon is None else types.SimpleNamespace(guest_without_free_tier=const(anon))
        auth = types.SimpleNamespace(get_provider_auth_state=const(state))
        account = types.SimpleNamespace(
            get_nous_portal_account_info=account_info,
            _select_nous_pool_entry=const(types.SimpleNamespace(access_token=token) if pool else None))
        builtin = mod('builtin')
        with mock.patch.dict(sys.modules, {
                'hermes_cli': types.SimpleNamespace(auth=auth, nous_account=account),
                'hermes_cli.auth': auth, 'hermes_cli.nous_account': account,
                'hermes_cli.anon_auth': guests}):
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

    def test_nous_guest_without_free_tier_follows_the_pool_login(self):
        guest = dict(pool=True, anon=True, state_token='synthetic-guest')
        for portal in ('error', 'hung'):
            for later, kept in (('a', True), ('b', False)):
                with self.subTest(portal=portal, kept=kept):
                    first = self.nous('synthetic-pool-a', 'api', **guest)
                    self.assertTrue(first['windows'], first)
                    second = self.nous(f'synthetic-pool-{later}', portal,
                                       budget=0.3 if portal == 'hung' else None, **guest)
                    if kept:
                        self.assert_kept(first, second)
                    else:
                        self.assert_failed_transiently(second)
                        self.assertNotIn('last_good', second)

    def test_nous_state_login_wins_when_the_guest_rule_does_not_apply(self):
        # a signed-in user or a guest with the free tier; then a core without guests
        for anon in (False, None):
            for later, kept in (('one', True), ('two', False)):
                with self.subTest(anon=anon, kept=kept):
                    first = self.nous('synthetic-state-one', 'api', anon=anon)
                    second = self.nous(f'synthetic-state-{later}', 'error', anon=anon)
                    if kept:
                        self.assert_kept(first, second)
                    else:
                        self.assert_failed_transiently(second)
                        self.assertNotIn('last_good', second)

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
        for claim in ('exp', 'iat', 'nbf', 'jti', 'auth_time', 'sid', 'nonce', 'time', 'randomness'):
            with self.subTest(claim=claim):
                self.assertEqual(self.key(jwt(sub='synthetic-sub', account='a', **{claim: 1})), old)
                self.assertEqual(self.key(jwt(sub='synthetic-sub', account='a', **{claim: 2})), old)

    def test_another_subject_or_account_is_another_login(self):
        old = self.key(jwt(sub='synthetic-sub', account='a'))
        self.assertNotEqual(self.key(jwt(sub='synthetic-other', account='a')), old)
        self.assertNotEqual(self.key(jwt(sub='synthetic-sub', account='b')), old)
        for claim in ('org_id', 'organization_id', 'team_id'):
            with self.subTest(claim=claim):
                self.assertNotEqual(
                    self.key(jwt(sub='synthetic-sub', account='a', **{claim: 'one'})),
                    self.key(jwt(sub='synthetic-sub', account='a', **{claim: 'two'})))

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

    def claude(self, source, expires_at_ms=None, try_refresh_matching=None,
               slow=False, unreadable=False, hung=None, login='synthetic-primary', locked=None):
        """One extra account, read from a config dir or from the credential pool.

        ``slow`` lists another account before it; ``hung`` blocks the base login's renewal;
        ``locked`` blocks ``load_pool``. ``login`` is the base Claude Code login.
        """
        def build(secret):
            builtin = mod('builtin')
            accounts, rows = [], []
            listed = [('slow', 'row0', 'synthetic-slow')] if slow else []
            for name, row_id, saved in listed + [('work', 'row1', secret)]:
                account = {'id': name, 'label': name.title()}
                if source == 'pool':
                    account['poolId'] = row_id
                else:
                    directory = qc.Path(self._tmp.name) / f'claude-{name}'
                    directory.mkdir(exist_ok=True)
                    text = json.dumps({'claudeAiOauth': {'accessToken': saved}})
                    if unreadable and name == 'work':
                        text = '{truncated'
                    (directory / '.credentials.json').write_text(text, encoding='utf-8')
                    account['configDir'] = str(directory)
                accounts.append(account)
                rows.append(types.SimpleNamespace(
                    id=row_id, label=f'pool {name}', auth_type='oauth', access_token=saved,
                    last_status=None, expires_at_ms=expires_at_ms))
            config = types.SimpleNamespace(load_config_readonly=const(
                {'plugins': {'entries': {'quota': {'settings': {'claudeAccounts': accounts}}}}}))

            def load_pool(*_):
                if locked:
                    locked.wait(10)
                if unreadable and not slow:
                    raise OSError('synthetic')
                # with another account listed, only this account's row is unreadable
                return types.SimpleNamespace(
                    entries=const(rows[:-1] if unreadable else rows),
                    try_refresh_matching=try_refresh_matching)

            pool = types.SimpleNamespace(load_pool=load_pool)
            core = types.SimpleNamespace(
                read_claude_code_credentials=const({'accessToken': login}),
                resolve_anthropic_token=(lambda: hung.wait(10) and None) if hung else const(login))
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

    def claude_hung(self, source, secret, stalls, unreadable=False):
        """A sweep that ends before the extra accounts are listed."""
        release, reached = threading.Event(), threading.Event()
        build = self.claude(source, slow=stalls, unreadable=unreadable,
                            hung=None if stalls else release)

        def urlopen(request, *args, **kwargs):
            if stalls and request.get_header('Authorization') == 'Bearer synthetic-slow':
                reached.set()
                release.wait(10)
                raise TimeoutError('synthetic')
            return answering(request)

        self.read('anthropic', build, secret, urlopen, budget=0.5, release=release)
        self.assertEqual(reached.is_set(), stalls)
        return self._cache()['providers']

    def claude_changes_under_a_hang(self, stalls):
        old = 'synthetic-extra-old'
        for source in ('dir', 'pool'):
            for now, secret, unreadable, kept in (
                    ('same', old, False, True),
                    ('swapped', 'synthetic-extra-new', False, False),
                    ('unreadable', old, True, False)):
                with self.subTest(source=source, now=now):
                    first = self.sweep('anthropic', self.claude(source, slow=stalls), old, answering)
                    # the next failure starts from a record that already carries last_good
                    again = self.claude_hung(source, old, stalls)
                    self.check('anthropic:work', first, again, True)
                    second = self.claude_hung(source, secret, stalls, unreadable)
                    self.assertEqual(second['anthropic:work']['unavailable_reason'], 'timeout')
                    self.check('anthropic:work', first, second, kept)
                    if unreadable:
                        self.assertNotIn('account_key', second['anthropic:work'])
                    if stalls:
                        self.assert_kept(first['anthropic:slow'], second['anthropic:slow'])

    def test_claude_extra_account_when_the_base_renewal_hangs(self):
        self.claude_changes_under_a_hang(stalls=False)

    def test_claude_extra_account_when_an_earlier_account_stalls(self):
        self.claude_changes_under_a_hang(stalls=True)

    def test_claude_base_account_when_the_pool_lock_outlasts_the_sweep(self):
        old = 'synthetic-extra-old'
        for login, kept in (('synthetic-primary', True), ('synthetic-primary-new', False)):
            with self.subTest(kept=kept):
                first = self.sweep('anthropic', self.claude('pool'), old, answering)
                fetched_at = self._cache()['fetched_at']
                # twice: the second starts from a record that already carries last_good
                for _ in range(2):
                    release = threading.Event()
                    self.read('anthropic', self.claude('pool', login=login, locked=release),
                              old, hanging_up, budget=0.3, release=release)
                    second = self._cache()['providers']
                    self.assertEqual(second['anthropic']['unavailable_reason'], 'timeout')
                    self.check('anthropic', first, second, kept)
                    if kept:
                        self.assertEqual(second['anthropic']['last_good']['fetched_at'], fetched_at)
                    # the pool never answered, so nobody knows the extra account's login
                    self.assertNotIn('account_key', second['anthropic:work'])
                    self.assertNotIn('last_good', second['anthropic:work'])

    def test_commandcode_rows_hung_past_the_sweep(self):
        def build(rows):
            def make(_):
                m = mod('commandcode')
                return m.fetch_commandcode_quota, [mock.patch.multiple(
                    m, _load_api_key=const('synthetic-primary'), _credential_rows=const(
                        [('a', 'Amber', rows[0]), ('b', 'Blue', rows[1])]))]
            return make

        old = ('synthetic-row-a', 'synthetic-row-b')
        for now, kept in ((old, (True, True)), ((old[0], 'synthetic-row-b-new'), (True, False)),
                          (('synthetic-row-a-new', old[1]), (False, True))):
            with self.subTest(kept=kept):
                first = self.sweep('commandcode', build(old), old[0], answering)
                release = threading.Event()

                def urlopen(request, *args, **kwargs):
                    release.wait(10)
                    raise TimeoutError('synthetic')

                self.read('commandcode', build(now), now[1], urlopen, budget=0.5, release=release)
                second = self._cache()['providers']
                for row, keep in zip(('commandcode:a', 'commandcode:b'), kept):
                    self.assertEqual(second[row]['unavailable_reason'], 'timeout')
                    self.check(row, first, second, keep)

    def codex(self, whos, hung=False, serial=0):
        """One sweep of the real Codex fetcher; each account in ``whos`` has its own usage."""
        release = threading.Event()

        def token(who):
            return jwt(sub=f'synthetic-sub-{who}', exp=4102444800 + serial,
                       **{'https://api.openai.com/auth': {'chatgpt_account_id': f'synthetic-account-{who}'}})

        saved = [{'access_token': token(who), 'priority': i, 'label': f'Label {who}'}
                 for i, who in enumerate(whos)]
        used = {token(who): {'A': 11.0, 'B': 22.0, 'C': 33.0}[who] for who in whos}

        def fetch_account(credential, *_):
            if hung:
                release.wait(10)
            return QuotaResult(label='openai-codex', windows=[QuotaWindow('Weekly', used[credential[0]])])

        def build(_):
            m = mod('codex')
            return (lambda: m.fetch_codex_quota(None)), [mock.patch.multiple(
                m, _saved_rows=const((saved, True)), _fetch_account=fetch_account)]

        return self.read('openai-codex', build, token(whos[0]), answering,
                         budget=0.5 if hung else None, release=release)

    def test_codex_single_account_hung_past_the_sweep(self):
        for now, who, serial, kept in (('same', 'A', 0, True), ('renewed', 'A', 1, True),
                                       ('swapped', 'B', 0, False)):
            with self.subTest(now=now):
                first = self.codex('A')
                second = self.codex(who, hung=True, serial=serial)
                self.assertEqual(second['unavailable_reason'], 'timeout')
                if kept:
                    self.assert_kept(first, second)
                else:
                    self.assert_failed_transiently(second)
                    self.assertNotIn('last_good', second)
                    self.assertNotEqual(second['account_key'], first['account_key'])

    def test_codex_one_to_two_accounts_under_a_hang(self):
        for now in (('A', 'B'), ('B', 'A'), ('B', 'C')):
            with self.subTest(now=now):
                self.codex('A')
                second = self.codex(now, hung=True)
                self.assert_failed_transiently(second)
                # two logins: the provider row belongs to neither
                self.assertNotIn('account_key', second)
                self.assertNotIn('accounts', second)
                self.assertNotIn('last_good', second)

    def test_codex_two_to_one_account_under_a_hang(self):
        for now, kept in (('A', (True, False)), ('B', (False, True)), ('C', (False, False))):
            with self.subTest(now=now):
                first = self.codex(('A', 'B'))['accounts']
                second = self.codex(now, hung=True)
                self.assert_failed_transiently(second)
                self.assertNotIn('last_good', second)
                self.assertEqual([a['label'] for a in second['accounts']], ['Label A', 'Label B'])
                for before, after, keep in zip(first, second['accounts'], kept):
                    if keep:
                        self.assert_kept(before, after)
                    else:
                        self.assert_failed_transiently(after)
                        self.assertNotIn('last_good', after)
                        self.assertNotIn('account_key', after)

    def test_codex_accounts_hung_after_reading_the_credentials(self):
        def sweep(whos, hung):
            return self.codex(whos, hung=hung)

        for now, kept in ((('A', 'B'), (True, True)), (('C', 'B'), (False, True)),
                          (('A', 'C'), (True, False))):
            with self.subTest(now=now):
                first = sweep(('A', 'B'), False)['accounts']
                second = sweep(now, True)
                self.assertEqual(second['unavailable_reason'], 'timeout')
                self.assertEqual([a['label'] for a in second['accounts']], ['Label A', 'Label B'])
                for before, after, keep in zip(first, second['accounts'], kept):
                    if keep:
                        self.assert_kept(before, after)
                    else:
                        self.assert_failed_transiently(after)
                        self.assertNotIn('last_good', after)
                        self.assertNotEqual(after.get('account_key'), before['account_key'])

class CodexShapeChangeTest(_Real):
    """One saved account is the provider row, several are ``accounts[]``; HTTP 503 after a change."""

    USED = {'A': 11.0, 'B': 22.0, 'C': 33.0}

    def codex(self, whos, down=False, labels=None):
        def token(who):
            return jwt(sub=f'synthetic-sub-{who}', exp=4102444800,
                       **{'https://api.openai.com/auth': {'chatgpt_account_id': f'synthetic-account-{who}'}})

        saved = [{'access_token': token(who), 'priority': i, 'base_url': 'https://codex.invalid',
                  'label': (labels or {}).get(who, f'Label {who}')} for i, who in enumerate(whos)]
        used = {f'Bearer {token(who)}': self.USED[who] for who in whos}

        def usage_api(request, **_):
            if down:
                raise urllib.error.HTTPError(request.url, 503, 'synthetic', None, io.BytesIO())
            return _Response(json.dumps({'rate_limit': {'primary_window': {
                'used_percent': used[request.headers['Authorization']],
                'limit_window_seconds': 604800}}}).encode())

        usage = types.SimpleNamespace(_codex_backend_urls=lambda base: (f'{base}/usage',))

        def build(_):
            return mod('builtin')._fetch_codex_with_models, [
                mock.patch.object(mod('codex'), '_saved_rows', const((saved, True))),
                mock.patch.dict(sys.modules, {
                    'agent': types.SimpleNamespace(account_usage=usage),
                    'agent.account_usage': usage})]

        with mock_http(side_effect=usage_api):
            record = self.read('openai-codex', build, token(whos[0]), answering)
        rows = record.get('accounts') or [record]
        self.assertEqual(len(rows), len(whos), record)
        for row in rows:
            if down:
                self.assertEqual(row['unavailable_reason'], 'http-503', row)
                self.assertEqual(row['windows'], [], row)
            else:
                self.assertIsNone(row['unavailable_reason'], row)
        return dict(zip(whos, rows))

    def first_reading(self, whos, **kwargs):
        (qc.Path(self._tmp.name) / 'quota_cache.json').unlink(missing_ok=True)
        self.codex(whos, **kwargs)
        return self._cache()['fetched_at']

    def assert_only(self, rows, numbers, fetched_at):
        """Exactly the accounts in ``numbers`` carry figures: their own, from ``fetched_at``."""
        for who, row in rows.items():
            if who not in numbers:
                self.assertNotIn('last_good', row, who)
                continue
            self.assertIn('last_good', row, who)
            kept = row['last_good']
            self.assertEqual([w['used_percent'] for w in kept['windows']], [self.USED[who]], who)
            self.assertEqual(kept['account_key'], row['account_key'])
            self.assertEqual(kept['fetched_at'], fetched_at)

    def change(self, before, after, numbers, failures_before):
        fetched_at = self.first_reading(before)
        for _ in range(failures_before):
            self.assert_only(self.codex(before, down=True), before, fetched_at)
        # twice: the new shape must also be a good source for the next failure
        for _ in range(2):
            self.assert_only(self.codex(after, down=True), numbers, fetched_at)

    def test_two_accounts_to_one(self):
        for after, numbers in (('A', 'A'), ('B', 'B'), ('C', '')):
            for failures in (0, 1):
                with self.subTest(after=after, failures_before=failures):
                    self.change('AB', after, numbers, failures)

    def test_one_account_to_two(self):
        for after, numbers in (('AB', 'A'), ('BA', 'A'), ('BC', '')):
            for failures in (0, 1):
                with self.subTest(after=after, failures_before=failures):
                    self.change('A', after, numbers, failures)

    def test_kept_numbers_survive_a_round_trip_between_shapes(self):
        for start, other in (('AB', 'A'), ('A', 'AB')):
            with self.subTest(start=start):
                fetched_at = self.first_reading(start)
                # B leaves with the one-account shape, so its numbers cannot come back
                for whos, numbers in ((start, start), (other, 'A'), (start, 'A'), (other, 'A')):
                    self.assert_only(self.codex(whos, down=True), numbers, fetched_at)

    def test_same_label_on_another_login_crosses_no_shape(self):
        same = dict.fromkeys('ABC', 'Work')
        for before, after in (('AB', 'C'), ('A', 'BC')):
            with self.subTest(before=before, after=after):
                self.first_reading(before, labels=same)
                self.assert_only(self.codex(after, down=True, labels=same), '', None)

    def test_cache_without_account_key_crosses_no_shape(self):
        """A cache written before logins were recorded: the label alone proves nothing."""
        def strip(node):
            if isinstance(node, dict):
                return {k: strip(v) for k, v in node.items() if k != 'account_key'}
            return [strip(v) for v in node] if isinstance(node, list) else node

        for before, after, labels in (('AB', 'A', None), ('A', 'AB', None),
                                      ('A', 'AB', {'A': 'openai-codex'})):
            with self.subTest(before=before, after=after, labels=labels):
                self.first_reading(before, labels=labels)
                path = qc.Path(self._tmp.name) / 'quota_cache.json'
                path.write_text(json.dumps(strip(self._cache())), encoding='utf-8')
                self.assert_only(self.codex(after, down=True, labels=labels), '', None)

class AnthropicResolvedLoginTest(_Real):
    """The pool lock outlasts the sweep: only the noted login says whose numbers may stay."""

    SAVED = 'synthetic-saved-c'
    EXTRA = 'synthetic-extra'

    def sweep_base(self, resolved, env=(), creds=None, locked=None, core_env=None, rows=None,
                   oauth_file='no reader'):
        """``resolved`` is what the core answers; ``creds`` the saved Claude Code login.

        ``rows`` is what ``read_credential_pool`` answers (an exception is raised);
        None is a core without ``hermes_cli.auth``. ``oauth_file`` is what
        ``read_hermes_oauth_credentials`` answers, the same way; 'no reader' is a core without it.
        """
        def read_credential_pool(provider):
            assert provider == 'anthropic', provider
            if isinstance(rows, Exception):
                raise rows
            return rows

        auth = None if rows is None else types.SimpleNamespace(read_credential_pool=read_credential_pool)
        creds = {'accessToken': self.SAVED} if creds is None else creds
        config = types.SimpleNamespace(load_config_readonly=const({'plugins': {'entries': {'quota': {
            'settings': {'claudeAccounts': [{'id': 'work', 'label': 'Work', 'poolId': 'row1'}]}}}}}))

        def load_pool(*_):
            if locked:
                locked.wait(10)
            return types.SimpleNamespace(entries=const([types.SimpleNamespace(
                id='row1', label='pool work', auth_type='oauth', access_token=self.EXTRA,
                last_status=None, expires_at_ms=None)]), try_refresh_matching=None)

        pool = types.SimpleNamespace(load_pool=load_pool)
        def is_claude_code_token_valid(creds):
            expires_at = creds.get('expiresAt', 0)
            return time.time() * 1000 < expires_at - 60_000 if expires_at else bool(creds.get('accessToken'))

        core = types.SimpleNamespace(read_claude_code_credentials=const(creds),
                                     is_claude_code_token_valid=is_claude_code_token_valid,
                                     resolve_anthropic_token=const(resolved))
        if oauth_file != 'no reader':
            def read_hermes_oauth_credentials():
                if isinstance(oauth_file, Exception):
                    raise oauth_file
                return oauth_file

            core.read_hermes_oauth_credentials = read_hermes_oauth_credentials
        if core_env is not None:
            core._first_env = lambda *names: next((core_env[n] for n in names if core_env.get(n)), '')

        def build(_):
            builtin = mod('builtin')
            return builtin._fetch_anthropic, [
                mock.patch.dict(os.environ, dict(env)),
                mock.patch.dict(sys.modules, {
                    'hermes_cli': types.SimpleNamespace(config=config, auth=auth),
                    'hermes_cli.config': config, 'hermes_cli.auth': auth,
                    'agent': types.SimpleNamespace(anthropic_credentials=core, credential_pool=pool),
                    'agent.anthropic_credentials': core, 'agent.credential_pool': pool}),
                mock.patch.multiple(builtin, _load_shared_payload=const(None),
                                    _core_anthropic_is_oauth=lambda t: not t.startswith('synthetic-key'))]

        self.read('anthropic', build, self.EXTRA, hanging_up if locked else answering,
                  budget=0.3 if locked else None, release=locked)
        return self._cache()['providers']['anthropic']

    def assert_after_lock(self, kept, read_with, **now):
        """``read_with`` reads the base numbers; ``now`` is the setup found under the lock."""
        (qc.Path(self._tmp.name) / 'quota_cache.json').unlink(missing_ok=True)
        first = self.sweep_base(**read_with)
        self.assertTrue(first['windows'], first)
        second = self.sweep_base(**{'resolved': None, **now}, locked=threading.Event())
        self.assertEqual(second['unavailable_reason'], 'timeout', second)
        if kept:
            self.assert_kept(first, second)
        else:
            self.assert_failed_transiently(second)
            self.assertNotIn('last_good', second)

    def test_api_key_replaces_the_saved_login(self):
        for refresh in ({}, {'refreshToken': 'synthetic-refresh'}):
            with self.subTest(refresh=bool(refresh)):
                self.assert_after_lock(False, {'resolved': self.SAVED},
                                       env={'ANTHROPIC_API_KEY': 'synthetic-key-one'},
                                       creds={'accessToken': self.SAVED, **refresh})

    def test_env_oauth_token_replaces_only_a_login_that_cannot_refresh(self):
        for name in ('ANTHROPIC_TOKEN', 'CLAUDE_CODE_OAUTH_TOKEN'):
            for refresh, kept in (({}, False), ({'refreshToken': ''}, False),
                                  ({'refreshToken': 'synthetic-refresh'}, True)):
                with self.subTest(name=name, refresh=refresh):
                    self.assert_after_lock(kept, {'resolved': self.SAVED},
                                           env={name: 'synthetic-oauth-env'},
                                           creds={'accessToken': self.SAVED, **refresh})

    def test_non_oauth_env_token_beats_a_refreshable_login(self):
        self.assert_after_lock(
            False, {'resolved': self.SAVED}, env={'ANTHROPIC_TOKEN': 'synthetic-key-in-token'},
            creds={'accessToken': self.SAVED, 'refreshToken': 'synthetic-refresh'})

    def test_env_oauth_token_without_a_refreshable_login(self):
        read_with = {'resolved': 'synthetic-oauth-one', 'env': {'ANTHROPIC_TOKEN': 'synthetic-oauth-one'}}
        for creds in ({}, {'accessToken': self.SAVED}):
            for token, kept in (('synthetic-oauth-one', True), ('synthetic-oauth-two', False)):
                with self.subTest(creds=creds, token=token):
                    self.assert_after_lock(kept, read_with, env={'ANTHROPIC_TOKEN': token}, creds=creds)

    def test_variable_order(self):
        one, two, key = 'synthetic-oauth-one', 'synthetic-oauth-two', 'synthetic-key-one'
        for env, kept in (
                ({'ANTHROPIC_TOKEN': one, 'CLAUDE_CODE_OAUTH_TOKEN': two, 'ANTHROPIC_API_KEY': key}, True),
                ({'ANTHROPIC_TOKEN': two, 'CLAUDE_CODE_OAUTH_TOKEN': one}, False),
                ({'CLAUDE_CODE_OAUTH_TOKEN': one, 'ANTHROPIC_API_KEY': key}, True),
                ({'ANTHROPIC_TOKEN': '  ', 'CLAUDE_CODE_OAUTH_TOKEN': f' {one} '}, True)):
            # a core without _first_env reads the process environment; with it, only the core's view
            for core_env in (False, True):
                if core_env and env.get('ANTHROPIC_TOKEN') == '  ':
                    continue  # stripping is then the core's job
                with self.subTest(env=env, core_first_env=core_env):
                    now = {'core_env': env} if core_env else {'env': env}
                    self.assert_after_lock(kept, {'resolved': one, **now}, **now)

    P = 'synthetic-pool-p'

    @staticmethod
    def row(secret, source='manual', priority=0, auth_type='oauth', status=None):
        row = {'access_token': secret, 'priority': priority, 'auth_type': auth_type, 'last_status': status}
        return row if source is None else {**row, 'source': source}

    def assert_pool_row_read(self, rows, chosen, **setup):
        """Numbers read with ``chosen`` stay; numbers of the saved login do not."""
        setup['rows'] = rows
        self.assert_after_lock(True, {'resolved': chosen, **setup}, **setup)
        if chosen != self.SAVED:
            self.assert_after_lock(False, {'resolved': self.SAVED}, **setup)

    def test_pool_row_replaces_the_saved_login(self):
        for row, setup in (
                (self.row(self.P), {}), (self.row(f' {self.P} '), {}),
                (self.row(self.P, source='hermes_pkce'), {'oauth_file': {'accessToken': self.P}}),
                (self.row('sk-ant-oat-synthetic', auth_type='api_key'), {})):
            with self.subTest(row=row):
                self.assert_pool_row_read([row], row['access_token'].strip(), **setup)
        self.assert_after_lock(False, {'resolved': self.P, 'rows': [self.row(self.P)]},
                               rows=[self.row('synthetic-pool-renewed')])

    def test_pool_rows_the_core_does_not_use_leave_the_saved_login(self):
        for rows in ([], [self.row(self.P, source='claude_code')], [self.row(self.P, status='dead')],
                     [self.row('synthetic-key-row', auth_type='api_key')],
                     [self.row('')], [self.row('  ')], [self.row(None)]):
            with self.subTest(rows=rows):
                self.assert_after_lock(True, {'resolved': self.SAVED}, rows=rows)

    def test_unusable_row_does_not_hide_the_next_one(self):
        for skipped in (self.row('synthetic-pool-q', source='claude_code'),
                        self.row('synthetic-pool-q', status='dead')):
            with self.subTest(skipped=skipped):
                self.assert_pool_row_read([skipped, self.row(self.P, priority=1)], self.P)

    def test_exhausted_first_row_shows_nothing(self):
        spent = self.row(self.P, status='exhausted')
        for read_with, rows in (
                (self.SAVED, [spent]),
                (self.P, [spent]),
                ('synthetic-pool-q', [spent, self.row('synthetic-pool-q', priority=1)])):
            with self.subTest(read_with=read_with, rows=len(rows)):
                self.assert_after_lock(False, {'resolved': read_with}, rows=rows)

    def test_pool_order(self):
        q = 'synthetic-pool-q'
        for name, first, second in (
                *((f'source {source}', self.row(self.P, source=source, priority=9),
                   self.row(q, source='hermes_pkce')) for source in ('manual', 'manual:x', ' Manual:x', None)),
                ('priority among manual', self.row(self.P, priority=1), self.row(q, priority=2)),
                ('priority among seeded', self.row(self.P, source='hermes_pkce', priority=1),
                 self.row(q, source='env:ANTHROPIC_TOKEN', priority=2))):
            oauth_file = next(({'accessToken': r['access_token']} for r in (first, second)
                               if r.get('source') == 'hermes_pkce'), None)
            # the winner is the same in either stored order
            for rows in ([first, second], [second, first]):
                with self.subTest(name, stored_first=rows[0]['access_token']):
                    self.assert_pool_row_read(rows, self.P, oauth_file=oauth_file)

    def test_variable_or_api_key_ignores_the_pool(self):
        rows = [self.row(self.P)]
        refreshable = {'accessToken': self.SAVED, 'refreshToken': 'synthetic-refresh'}
        for name, secret, creds, login in (
                # an OAuth value: a real API key reads no numbers to begin with
                ('ANTHROPIC_API_KEY', 'synthetic-oauth-key', None, 'synthetic-oauth-key'),
                ('ANTHROPIC_TOKEN', 'synthetic-oauth-one', None, 'synthetic-oauth-one'),
                ('CLAUDE_CODE_OAUTH_TOKEN', 'synthetic-oauth-one', refreshable, self.SAVED)):
            with self.subTest(name):
                setup = {'env': {name: secret}, 'creds': creds, 'rows': rows}
                self.assert_after_lock(True, {'resolved': login, **setup}, **setup)

    def test_unreadable_pool_shows_nothing(self):
        for read_with in (self.SAVED, self.P):
            with self.subTest(read_with=read_with):
                self.assert_after_lock(False, {'resolved': read_with}, rows=OSError('synthetic'))

    F = {'accessToken': 'synthetic-file-f'}

    def test_oauth_file_login_missing_from_the_pool_shows_nothing(self):
        pkce = self.row(self.P, source='hermes_pkce')
        same_elsewhere = self.row(self.F['accessToken'])
        for name, read_with, rows in (
                ('no row, saved numbers', self.SAVED, []),
                ('other pkce row, its numbers', self.P, [pkce]),
                ('same value in a manual row', self.F['accessToken'], [same_elsewhere]),
                ('same value in a manual row beside pkce', self.F['accessToken'], [same_elsewhere, pkce])):
            with self.subTest(name):
                self.assert_after_lock(False, {'resolved': read_with}, rows=rows, oauth_file=self.F)

    def test_oauth_file_equal_to_the_pkce_row_keeps_its_numbers(self):
        rows = [self.row(self.F['accessToken'], source='hermes_pkce')]
        setup = {'rows': rows, 'oauth_file': self.F}
        self.assert_after_lock(True, {'resolved': self.F['accessToken'], **setup}, **setup)

    def test_without_an_oauth_file_the_pool_and_saved_login_decide(self):
        for oauth_file in (None, {}, 'no reader'):
            for rows, login in (([], self.SAVED), ([self.row(self.P)], self.P)):
                with self.subTest(oauth_file=oauth_file, login=login):
                    setup = {'rows': rows, 'oauth_file': oauth_file}
                    self.assert_after_lock(True, {'resolved': login, **setup}, **setup)

    def test_unreadable_oauth_file_shows_nothing(self):
        for read_with, rows in ((self.SAVED, []), (self.P, [self.row(self.P, source='hermes_pkce')])):
            with self.subTest(read_with=read_with):
                self.assert_after_lock(False, {'resolved': read_with}, rows=rows,
                                       oauth_file=OSError('synthetic'))

    def test_variable_or_api_key_ignores_the_oauth_file(self):
        refreshable = {'accessToken': self.SAVED, 'refreshToken': 'synthetic-refresh'}
        for oauth_file in (self.F, OSError('synthetic')):
            for name, secret, creds, login in (
                    ('ANTHROPIC_API_KEY', 'synthetic-oauth-key', None, 'synthetic-oauth-key'),
                    ('ANTHROPIC_TOKEN', 'synthetic-oauth-one', None, 'synthetic-oauth-one'),
                    ('CLAUDE_CODE_OAUTH_TOKEN', 'synthetic-oauth-one', refreshable, self.SAVED)):
                with self.subTest(name, oauth_file=oauth_file):
                    setup = {'env': {name: secret}, 'creds': creds, 'rows': [], 'oauth_file': oauth_file}
                    self.assert_after_lock(True, {'resolved': login, **setup}, **setup)

    def test_chosen_row_with_a_model_cooldown_shows_nothing(self):
        q = 'synthetic-pool-q'
        for until in (4102444800, 1000):
            cooled = {**self.row(self.P), 'model_cooldowns': {'synthetic-model': until}}
            for read_with, rows in ((self.P, [cooled]), (q, [cooled, self.row(q, priority=1)])):
                with self.subTest(until=until, read_with=read_with):
                    self.assert_after_lock(False, {'resolved': read_with}, rows=rows)

    def test_no_cooldown_on_the_chosen_row_keeps_its_numbers(self):
        other = {**self.row('synthetic-pool-q', priority=1), 'model_cooldowns': {'synthetic-model': 1000}}
        for rows in ([{**self.row(self.P), 'model_cooldowns': {}}],
                     [{**self.row(self.P), 'model_cooldowns': None}], [self.row(self.P), other]):
            with self.subTest(rows=rows):
                self.assert_after_lock(True, {'resolved': self.P, 'rows': rows}, rows=rows)

    def test_pkce_row_without_its_file_shows_nothing(self):
        rows = [self.row(self.P, source='hermes_pkce')]
        for oauth_file in (None, {}, 'no reader'):
            with self.subTest(oauth_file=oauth_file):
                self.assert_after_lock(False, {'resolved': self.P}, rows=rows, oauth_file=oauth_file)
        setup = {'rows': rows, 'oauth_file': {'accessToken': self.P}}
        self.assert_after_lock(True, {'resolved': self.P, **setup}, **setup)

    def test_manual_pkce_row_needs_no_file(self):
        rows = [self.row(self.P, source='manual:hermes_pkce')]
        self.assert_after_lock(True, {'resolved': self.P, 'rows': rows}, rows=rows)

    def saved(self, expires_at, refresh=True):
        creds = {'accessToken': self.SAVED, 'expiresAt': expires_at}
        return {**creds, 'refreshToken': 'synthetic-refresh'} if refresh else creds

    def test_env_token_over_an_expired_refreshable_login_shows_nothing(self):
        for name in ('ANTHROPIC_TOKEN', 'CLAUDE_CODE_OAUTH_TOKEN'):
            env = {name: 'synthetic-oauth-env'}
            for read_with in (self.SAVED, 'synthetic-oauth-env'):
                with self.subTest(name, read_with=read_with):
                    self.assert_after_lock(False, {'resolved': read_with}, env=env, creds=self.saved(1000))
            with self.subTest(name, valid=True):
                self.assert_after_lock(True, {'resolved': self.SAVED}, env=env,
                                       creds=self.saved(4102444800000))

    def test_env_token_over_an_expired_login_that_cannot_refresh_keeps_its_numbers(self):
        env = {'ANTHROPIC_TOKEN': 'synthetic-oauth-env'}
        setup = {'env': env, 'creds': self.saved(1000, refresh=False)}
        self.assert_after_lock(True, {'resolved': 'synthetic-oauth-env', **setup}, **setup)

    def test_expired_saved_login_without_a_variable_keeps_its_numbers(self):
        for refresh in (True, False):
            with self.subTest(refresh=refresh):
                setup = {'creds': self.saved(1000, refresh), 'rows': []}
                self.assert_after_lock(True, {'resolved': self.SAVED, **setup}, **setup)

    def test_note_survives_a_missing_or_broken_core(self):
        def broken():
            raise OSError('synthetic')

        for core in (None, types.SimpleNamespace(read_claude_code_credentials=broken)):
            # a None module makes the import raise ImportError
            with self.subTest(core=core), mock.patch.dict(sys.modules, {
                    'agent': core and types.SimpleNamespace(anthropic_credentials=core),
                    'agent.anthropic_credentials': core}), \
                    mock.patch.object(mod('builtin'), 'note_login') as note:
                mod('builtin')._note_core_anthropic_login()
                note.assert_not_called()


if __name__ == '__main__':
    unittest.main()
