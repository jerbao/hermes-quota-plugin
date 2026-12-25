"""Without a chat owner the widget shows the last read, labelled with its profile."""
import json
import unittest
from datetime import datetime

from widget_harness import nodes, render, text

OWNER = {'connectionId': '', 'profile': 'work'}
OTHER = {'connectionId': 'remote-b', 'profile': 'other'}
KEY = 'lastPayload::work'
LAST = 'lastPayloadScope'
PAYLOAD = {'age_s': 3, 'fetched_at': '2026-01-15T12:34:56Z', 'providers': {
    'deepseek': {'label': 'DeepSeek', 'windows': [{'label': 'Session', 'used_percent': 37}]}}}
STORED = {KEY: json.dumps(PAYLOAD), LAST: json.dumps(OWNER)}
EMPTY_HINT = 'Quota data is being initialized'
OWNER_STALE = 'Chat owner not identified — showing the last data from profile work.'


NOW = '2026-01-15T12:37:01Z'  # 125 s after PAYLOAD['fetched_at']
NEVER_FETCHED = {'fetched_at': None, 'age_s': None, 'providers': {}}
NEWER = {'age_s': 1, 'fetched_at': '2026-01-15T12:36:00Z', 'providers': {
    'deepseek': {'label': 'DeepSeek', 'windows': [{'label': 'Session', 'used_percent': 81}]}}}
OLD_BUILD = '0.0.0-old'


def epoch_ms(iso):
    return int(datetime.fromisoformat(iso.replace('Z', '+00:00')).timestamp() * 1000)


def pane(**options):
    return text(render(component='pane', **options))


class OwnerSnapshotTests(unittest.TestCase):
    def test_no_owner_shows_the_last_read_and_names_its_profile(self):
        got = render(script='readSnapshot(null) ?? null', storage=STORED)['result'] or {}
        self.assertEqual('work', got.get('snapshot_profile'))
        self.assertEqual(PAYLOAD['providers'], got['providers'])
        body = pane(storage=STORED)
        self.assertIn('63%', body)
        self.assertIn(OWNER_STALE, body)
        self.assertNotIn(EMPTY_HINT, body)

    def test_no_owner_and_no_previous_read_stays_empty(self):
        body = pane(storage={})
        self.assertIn(EMPTY_HINT, body)
        self.assertNotIn('Chat owner not identified', body)

    def test_known_scope_never_borrows_another_profile(self):
        got = render(script='readSnapshot(%s) ?? null' % json.dumps(OTHER), storage=STORED)
        self.assertIsNone(got['result'])
        body = pane(storage=STORED, owner=OTHER)
        self.assertIn(EMPTY_HINT, body)
        self.assertNotIn('63%', body)

    def test_known_scope_gets_its_snapshot_untagged_with_the_age_of_fetched_at(self):
        got = render(script='readSnapshot(%s)' % json.dumps(OWNER), storage=STORED, now=NOW)['result']
        self.assertEqual({**PAYLOAD, 'age_s': 125}, got)

    def test_snapshot_fetched_in_the_future_has_age_zero(self):
        got = render(script='readSnapshot(%s)' % json.dumps(OWNER), storage=STORED,
                     now='2026-01-15T12:00:00Z')['result']
        self.assertEqual(0, got['age_s'])

    def test_snapshot_without_a_valid_fetched_at_has_no_age(self):
        for fetched in (None, '', 'not a date'):
            with self.subTest(fetched_at=fetched):
                stored = {KEY: json.dumps({**PAYLOAD, 'fetched_at': fetched})}
                got = render(script='readSnapshot(%s)' % json.dumps(OWNER), storage=stored, now=NOW)['result']
                self.assertEqual(PAYLOAD['providers'], got['providers'])
                self.assertNotIn('age_s', got)

    def test_homonymous_profiles_on_two_connections_are_told_apart(self):
        for connection in ('remote-a', 'remote-b'):
            with self.subTest(connection=connection):
                scope = {'connectionId': connection, 'profile': 'work'}
                stored = {'lastPayload:%s:work' % connection: json.dumps(PAYLOAD), LAST: json.dumps(scope)}
                got = render(script='readSnapshot(null)', storage=stored)['result']
                self.assertEqual('work (%s)' % connection, got['snapshot_profile'])
                self.assertIn('from profile work (%s).' % connection, pane(storage=stored))

    def test_owner_banner_appears_once_in_the_list_and_in_settings(self):
        data = {**PAYLOAD, 'snapshot_profile': 'work'}
        for view in ('list', 'settings'):
            with self.subTest(view=view):
                body = pane(data=data, view=view)
                # The provider card is only drawn by the list.
                self.assertEqual(view == 'list', '63%' in body)
                self.assertEqual(1, body.count(OWNER_STALE))

    def poll(self, payload, storage):
        return render(
            script='useQuota(), QUERY.queryFn().then(data => ({data}), e => ({rejected: e.message}))',
            storage=storage, owner=OWNER, cliOutput=json.dumps(payload))

    def test_a_never_fetched_read_keeps_the_last_snapshot_and_refreshes(self):
        out = self.poll(NEVER_FETCHED, STORED)
        self.assertEqual({'rejected': 'quota cache missing'}, out['result'])
        self.assertEqual(STORED, out['storage'])
        self.assertIn(['--profile', 'work', 'quota', 'refresh'], out['cliCalls'])

    def test_a_never_fetched_read_without_snapshot_stays_empty(self):
        out = self.poll(NEVER_FETCHED, {})
        self.assertEqual({'data': NEVER_FETCHED}, out['result'])
        self.assertEqual({}, out['storage'])
        self.assertIn(['--profile', 'work', 'quota', 'refresh'], out['cliCalls'])
        self.assertIn(EMPTY_HINT, pane(data=out['result']['data']))

    def test_a_fetched_empty_read_replaces_the_snapshot(self):
        empty = {'age_s': 1, 'fetched_at': '2026-01-15T12:36:00Z', 'providers': {}}
        out = self.poll(empty, STORED)
        self.assertEqual({'data': empty}, out['result'])
        self.assertEqual(empty, json.loads(out['storage'][KEY]))
        body = pane(storage=out['storage'], owner=OWNER)
        self.assertIn(EMPTY_HINT, body)
        self.assertNotIn('63%', body)

    def test_worst_chip_marks_an_untrusted_read_as_stale(self):
        for flags in ({'isError': True}, {'isPlaceholderData': True}, {}):
            with self.subTest(**flags):
                drawn = list(nodes(render(component='worst', data=PAYLOAD, **flags)))
                props = [n.get('props', {}) for n in drawn]
                button = next(n['props'] for n in drawn if n.get('type') == 'button')
                value = next(p for p in props if p.get('children') == 'DeepSeek 63%')
                tone = next(p['data-ring'] for p in props if 'data-ring' in p)
                self.assertEqual(bool(flags), 'stale' in button['aria-label'])
                self.assertEqual({'textDecoration': 'line-through'} if flags else None, value.get('style'))
                self.assertEqual('muted' if flags else 'good', tone)

    def test_card_dates_an_untrusted_read_instead_of_its_age(self):
        for flags in ({'isError': True}, {'isPlaceholderData': True}, {}):
            with self.subTest(**flags):
                body = text(render(component='card', data={**PAYLOAD, 'age_s': 125}, **flags))
                if flags:
                    self.assertRegex(body, r'Checked Jan 15, 2026.*12:34:56.*UTC · stale')
                    self.assertNotIn('checked 2m ago', body)
                else:
                    self.assertIn('checked 2m ago', body)
                    self.assertNotIn('stale', body)
                    self.assertNotIn('Checked Jan', body)

    def test_pane_age_counts_from_the_query_read_not_from_the_mount(self):
        read_at = epoch_ms(NOW) - 25_000
        for age_s, shown in ((0, '25s old'), (10, '35s old')):
            with self.subTest(age_s=age_s):
                body = pane(data={**PAYLOAD, 'age_s': age_s}, isError=True, dataUpdatedAt=read_at, now=NOW)
                self.assertIn(shown, body)

    def test_pane_age_of_a_snapshot_never_read_by_the_query_is_its_own_age(self):
        body = pane(storage=STORED, owner=OWNER, isError=True, dataUpdatedAt=0, now=NOW)
        self.assertIn('2m old', body)

    def test_failed_query_reuses_one_snapshot_object_per_scope(self):
        base = {'connectionId': 'remote-a', 'profile': 'work'}
        scopes = [base, {**base, 'connectionId': 'remote-b'}, {**base, 'profile': 'other'}]
        stored = {'lastPayload:%(connectionId)s:%(profile)s' % s: json.dumps(PAYLOAD) for s in scopes}
        script = '''(() => {
            const read = owner => (RERENDER(owner), useQuota().data);
            const [base, conn, prof] = %s;
            const a = read(base), b = read({...base}), c = read(conn), d = read(conn),
                e = read(base), f = read(prof), g = read(prof);
            return {found: [a, c, e, f].every(Boolean), same: [a === b, c === d, f === g],
                    fresh: [c !== a, e !== c, f !== e]};
        })()''' % json.dumps(scopes)
        got = render(script=script, storage=stored, owner=base, isError=True, persistMemo=True)['result']
        self.assertEqual({'found': True, 'same': [True] * 3, 'fresh': [True] * 3}, got)

    def test_a_read_landing_after_the_owner_is_gone_reaches_the_next_render(self):
        script = '''(async () => {
            useQuota();
            const inFlight = QUERY.queryFn;
            RERENDER(null);
            const before = useQuota().data ?? null;
            await inFlight();
            RERENDER(null);
            return {before, after: useQuota().data ?? null};
        })()'''
        for name, storage, shown in (('no snapshot', {}, None), ('older snapshot', STORED, PAYLOAD['fetched_at'])):
            with self.subTest(name):
                got = render(script=script, storage=storage, owner=OWNER, now=NOW, persistMemo=True,
                             cliOutput=json.dumps(NEWER))['result']
                self.assertEqual(shown, (got['before'] or {}).get('fetched_at'))
                self.assertEqual({**NEWER, 'age_s': 61, 'snapshot_profile': 'work'}, got['after'])

    def test_renders_without_a_new_write_reuse_the_same_object(self):
        for owner in (OWNER, None):
            with self.subTest(owner=owner):
                script = '''(() => {
                    const read = () => (RERENDER(%s), useQuota().data);
                    const a = read(), b = read(), c = read();
                    return {found: Boolean(a), same: a === b && b === c};
                })()''' % json.dumps(owner)
                got = render(script=script, storage=STORED, owner=owner, persistMemo=True)['result']
                self.assertEqual({'found': True, 'same': True}, got)

    def test_snapshot_drops_the_plugin_version_and_raises_no_version_warning(self):
        stored = {**STORED, KEY: json.dumps({**PAYLOAD, 'plugin_version': OLD_BUILD})}
        for owner in (OWNER, None):
            with self.subTest(owner=owner):
                got = render(script='readSnapshot(%s)' % json.dumps(owner), storage=stored)['result']
                self.assertEqual(PAYLOAD['providers'], got['providers'])
                self.assertNotIn('plugin_version', got)
                body = pane(storage=stored, owner=owner)
                self.assertIn('63%', body)
                self.assertNotIn(OLD_BUILD, body)

    def test_a_current_read_from_another_version_still_warns(self):
        self.assertIn(OLD_BUILD, pane(data={**PAYLOAD, 'plugin_version': OLD_BUILD}))

    def test_owner_banner_stays_out_of_the_other_monitor_tabs(self):
        for tab in ('quota', 'live', 'health', 'usage', 'kanban', 'accounts'):
            for view in ('list', 'settings'):
                with self.subTest(tab=tab, view=view):
                    script = ('monitorEnabledAtom.set(true), accountsTabAtom.set(true), '
                              'paneViewAtom.set(%s), QuotaPane()' % json.dumps(tab))
                    body = text(render(script=script, storage=STORED, view=view)['result'])
                    self.assertEqual(int(view == 'settings' or tab == 'quota'), body.count(OWNER_STALE))

    def test_an_empty_read_keeps_the_last_remembered_scope(self):
        out = render(
            script='writeSnapshot(%s, {providers: {}}), readSnapshot(null) ?? null' % json.dumps(OTHER),
            storage=STORED)
        self.assertEqual(OWNER, json.loads(out['storage'][LAST]))
        self.assertEqual('work', (out['result'] or {}).get('snapshot_profile'))

    def test_unreadable_cli_output_rejects_keeps_the_snapshot_and_refreshes(self):
        out = render(
            script="useQuota(), QUERY.queryFn().then(data => ({data}), () => 'rejected')",
            storage=STORED, owner=OWNER, cliOutput='gateway: not json')
        self.assertEqual('rejected', out['result'])
        self.assertEqual(STORED[KEY], out['storage'][KEY])
        self.assertIn(['--profile', 'work', 'quota', 'refresh'], out['cliCalls'])

    def test_failed_query_without_data_falls_back_to_the_scope_snapshot(self):
        got = render(script='useQuota()', storage=STORED, owner=OWNER, isError=True)['result']
        self.assertTrue(got['isError'])
        self.assertEqual(PAYLOAD['providers'], (got.get('data') or {}).get('providers'))

    def test_statusbar_shows_only_a_neutral_dot_for_borrowed_data(self):
        for mode in ('all', 'worst'):
            with self.subTest(mode=mode):
                tree = render(component='status', statusMode=mode,
                              data={**PAYLOAD, 'snapshot_profile': 'work'})
                drawn = [n for n in nodes(tree) if 'type' in n]
                self.assertEqual([('span', 'muted')],
                                 [(n['type'], n['props'].get('data-tone')) for n in drawn])
                self.assertEqual('', text(tree).strip())


if __name__ == '__main__':
    unittest.main()
