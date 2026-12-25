"""Without a chat owner the widget shows the last read, labelled with its profile."""
import json
import unittest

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

    def test_known_scope_gets_its_snapshot_untagged_and_without_age(self):
        got = render(script='readSnapshot(%s)' % json.dumps(OWNER), storage=STORED)['result']
        self.assertEqual({k: v for k, v in PAYLOAD.items() if k != 'age_s'}, got)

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
