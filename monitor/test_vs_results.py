"""Tests for Relay hosting phase 5: VolleyStation finished results (vs_decide and VsResultsPuller.apply).

    python -m unittest monitor/test_vs_results.py        (from the repo root)

The rules are tested on hand-made parses and results. The end-to-end tests apply results through the real bridge
(--host-apply) to a copy of a .vsf, and are skipped when the bridge isn't built or no .vsf is given: set VS_TEST_VSF
to a .vsf of an AES event (a copy is used; the file itself is never written).
"""
import copy
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import aes_monitor as am  # noqa: E402


def match(mid, t1='Uno (MI)', t2='Dos (FL)', outcome='Undecided', sets=()):
    return {'matchId': mid, 'team1': t1, 'team2': t2, 'outcome': outcome, 'decided': outcome != 'Undecided',
            'sets': [{'team1': a, 'team2': b} for a, b in sets], 'divisionCode': '14U', 'shortName': f'M{abs(mid)}'}


def result(mid, sets, outcome='FirstTeamWon', updated='2026-12-11T14:00:00', rid=None, first='Uno', second='Dos',
           event=45031):
    return {'matchResultId': rid or abs(mid), 'matchId': mid, 'eventId': event, 'firstTeamName': first,
            'secondTeamName': second, 'outcome': outcome, 'sets': [list(s) for s in sets], 'updatedDate': updated}


def work(*ms):
    return {'event': {'eventId': 45031}, 'matches': list(ms)}


class DecideTests(unittest.TestCase):
    def test_new_result_is_applied(self):
        d = am.vs_decide([result(-1, [(25, 20), (25, 18)])], work(match(-1)), {}, 45031)
        self.assertEqual(len(d['changes']), 1)
        change, summary, mid, entry, override = d['changes'][0]
        self.assertEqual(change, {'op': 'score', 'match': -1, 'sets': [[25, 20], [25, 18]], 'outcome': 'FirstTeamWon',
                                  'scoredAt': '2026-12-11T14:00:00'})
        self.assertIsNone(override)
        self.assertIn('25-20, 25-18', summary)
        self.assertEqual(entry['updatedDate'], '2026-12-11T14:00:00')

    def test_equal_to_file_writes_nothing(self):
        m = match(-1, outcome='FirstTeamWon', sets=[(25, 20), (25, 18)])
        d = am.vs_decide([result(-1, [(25, 20), (25, 18)])], work(m), {}, 45031)
        self.assertEqual(d['changes'], [])
        self.assertIn('-1', d['seen'])  # remembered, nothing written

    def test_repeat_pull_changes_nothing(self):
        r = result(-1, [(25, 20), (25, 18)])
        m = match(-1)
        d = am.vs_decide([r], work(m), {}, 45031)
        state = {'-1': d['changes'][0][3]}
        applied = match(-1, outcome='FirstTeamWon', sets=[(25, 20), (25, 18)])
        d2 = am.vs_decide([r], work(applied), state, 45031)
        self.assertEqual(d2['changes'], [])
        self.assertEqual(d2['seen'], {})
        self.assertEqual(d2['skipped'], {'repeat': 1})

    def test_dashboard_correction_survives_repeat_pulls(self):
        r = result(-1, [(25, 20), (25, 18)])
        state = {'-1': am.vs_decide([r], work(match(-1)), {}, 45031)['changes'][0][3]}
        corrected = match(-1, outcome='FirstTeamWon', sets=[(25, 20), (25, 16)])  # staff fixed set 2
        for _ in range(3):
            d = am.vs_decide([r], work(corrected), state, 45031)
            self.assertEqual(d['changes'], [])

    def test_vs_correction_applies_once(self):
        r1 = result(-1, [(25, 20), (25, 18)])
        state = {'-1': am.vs_decide([r1], work(match(-1)), {}, 45031)['changes'][0][3]}
        applied = match(-1, outcome='FirstTeamWon', sets=[(25, 20), (25, 18)])
        r2 = result(-1, [(25, 20), (25, 23)], updated='2026-12-11T14:05:00')
        d = am.vs_decide([r2], work(applied), state, 45031)
        self.assertEqual(len(d['changes']), 1)
        change, summary, _, entry, override = d['changes'][0]
        self.assertIsNone(override)  # staff hadn't touched it: a plain VolleyStation correction
        self.assertIn('VolleyStation correction', summary)
        state['-1'] = entry
        again = match(-1, outcome='FirstTeamWon', sets=[(25, 20), (25, 23)])
        self.assertEqual(am.vs_decide([r2], work(again), state, 45031)['changes'], [])

    def test_vs_correction_over_staff_correction_is_reported(self):
        r1 = result(-1, [(25, 20), (25, 18)])
        state = {'-1': am.vs_decide([r1], work(match(-1)), {}, 45031)['changes'][0][3]}
        corrected = match(-1, outcome='FirstTeamWon', sets=[(25, 20), (25, 16)])
        r2 = result(-1, [(25, 20), (25, 23)], updated='2026-12-11T14:05:00')
        d = am.vs_decide([r2], work(corrected), state, 45031)
        override = d['changes'][0][4]
        self.assertEqual(override['kind'], 'corrected')
        self.assertEqual(override['was'], '25-20, 25-16')
        self.assertEqual(override['now'], '25-20, 25-23')

    def test_first_result_over_staff_entry_is_applied_and_reported(self):
        staff = match(-1, outcome='FirstTeamWon', sets=[(25, 20), (25, 17)])
        d = am.vs_decide([result(-1, [(25, 20), (25, 18)])], work(staff), {}, 45031)
        self.assertEqual(d['changes'][0][4]['kind'], 'entered')

    def test_older_update_is_ignored(self):
        r1 = result(-1, [(25, 20), (25, 18)], updated='2026-12-11T14:05:00')
        state = {'-1': am.vs_decide([r1], work(match(-1)), {}, 45031)['changes'][0][3]}
        r0 = result(-1, [(25, 20), (25, 10)], updated='2026-12-11T14:00:00')
        d = am.vs_decide([r0], work(match(-1, outcome='FirstTeamWon', sets=[(25, 20), (25, 18)])), state, 45031)
        self.assertEqual(d['changes'], [])
        self.assertEqual(d['skipped'], {'older': 1})

    def test_changed_result_without_dates_still_applies(self):
        r1 = result(-1, [(25, 20), (25, 18)], updated=None)
        state = {'-1': am.vs_decide([r1], work(match(-1)), {}, 45031)['changes'][0][3]}
        r2 = result(-1, [(25, 20), (25, 23)], updated=None)
        d = am.vs_decide([r2], work(match(-1, outcome='FirstTeamWon', sets=[(25, 20), (25, 18)])), state, 45031)
        self.assertEqual(len(d['changes']), 1)

    def test_date_only_change_is_remembered_not_applied(self):
        r1 = result(-1, [(25, 20), (25, 18)])
        state = {'-1': am.vs_decide([r1], work(match(-1)), {}, 45031)['changes'][0][3]}
        r2 = result(-1, [(25, 20), (25, 18)], updated='2026-12-11T15:00:00')
        d = am.vs_decide([r2], work(match(-1, outcome='FirstTeamWon', sets=[(25, 20), (25, 18)])), state, 45031)
        self.assertEqual(d['changes'], [])
        self.assertEqual(d['seen']['-1']['updatedDate'], '2026-12-11T15:00:00')

    def test_unfinished_unknown_and_other_event_are_skipped(self):
        d = am.vs_decide([result(-1, [], outcome='Undecided'), result(-9, [(25, 1)]),
                          result(-2, [(25, 1)], event=99)], work(match(-1), match(-2)), {}, 45031)
        self.assertEqual(d['changes'], [])
        self.assertEqual(d['skipped'], {'unfinished': 1, 'unknown_match': 1, 'other_event': 1})

    def test_forfeit_with_and_without_sets(self):
        d = am.vs_decide([result(-1, [], outcome='SecondTeamForfeit'),
                          result(-2, [(25, 0), (25, 0)], outcome='SecondTeamForfeit')],
                         work(match(-1), match(-2)), {}, 45031)
        c = {ch[2]: ch[0] for ch in d['changes']}
        self.assertEqual(c[-1], {'op': 'score', 'match': -1, 'sets': [], 'outcome': 'SecondTeamForfeit',
                                 'scoredAt': '2026-12-11T14:00:00'})
        self.assertEqual(c[-2]['sets'], [[25, 0], [25, 0]])

    def test_zero_zero_sets_are_dropped(self):
        d = am.vs_decide([result(-1, [(25, 20), (25, 18), (0, 0)])], work(match(-1)), {}, 45031)
        self.assertEqual(d['changes'][0][0]['sets'], [[25, 20], [25, 18]])

    def test_swapped_teams_are_turned_round(self):
        r = result(-1, [(25, 20), (25, 18)], first='Dos', second='Uno')  # VolleyStation lists Dos first
        d = am.vs_decide([r], work(match(-1)), {}, 45031)
        self.assertEqual(d['changes'][0][0], {'op': 'score', 'match': -1, 'sets': [[20, 25], [18, 25]],
                                               'outcome': 'SecondTeamWon', 'scoredAt': '2026-12-11T14:00:00'})

    def test_unknown_team_names_follow_aes(self):
        r = result(-1, [(25, 20), (25, 18)], first='Someone', second='Else')
        d = am.vs_decide([r], work(match(-1, t1='Winner of M1', t2='Winner of M2')), {}, 45031)
        self.assertEqual(d['changes'][0][0]['outcome'], 'FirstTeamWon')

    def test_duplicate_results_take_the_newest(self):
        old = result(-1, [(25, 20), (25, 18)], updated='2026-12-11T14:00:00', rid=5)
        new = result(-1, [(25, 20), (25, 23)], updated='2026-12-11T14:05:00', rid=6)
        d = am.vs_decide([new, old], work(match(-1)), {}, 45031)
        self.assertEqual(d['changes'][0][0]['sets'], [[25, 20], [25, 23]])

    def test_finish_time_only_on_first_apply(self):
        r1 = result(-1, [(25, 20), (25, 18)], updated='2026-12-11T14:00:00Z')
        first = am.vs_decide([r1], work(match(-1)), {}, 45031)['changes'][0]
        self.assertEqual(first[0]['scoredAt'], '2026-12-11T14:00:00Z')
        r2 = result(-1, [(25, 20), (25, 23)], updated='2026-12-11T14:05:00Z')
        again = am.vs_decide([r2], work(match(-1, outcome='FirstTeamWon', sets=[(25, 20), (25, 18)])),
                             {'-1': first[3]}, 45031)['changes'][0]
        self.assertNotIn('scoredAt', again[0])  # a correction keeps AES's own time
        self.assertNotIn('scoredAt', am.vs_decide([result(-1, [(25, 1)], updated=None)], work(match(-1)), {},
                                                  45031)['changes'][0][0])

    def test_dates(self):
        self.assertTrue(am._vs_newer('2026-12-11T14:05:00.1230000', '2026-12-11T14:05:00'))
        self.assertFalse(am._vs_newer('2026-12-11T14:00:00Z', '2026-12-11T14:05:00Z'))
        self.assertIsNone(am._vs_newer(None, '2026-12-11T14:05:00'))
        self.assertTrue(am._vs_newer('2026-12-11T14:05:00-05:00', '2026-12-11T14:05:00Z'))


class SessionLockTests(unittest.TestCase):
    """A publish and a VolleyStation pull use the same AES login: never two sessions at once."""

    def test_publish_and_pull_never_overlap(self):
        active, peak, lock = [0], [0], threading.Lock()

        class Done:
            returncode = 0
            stdout = b'{"ok": true, "result": "results"}'
            stderr = b''

        def fake_run(*args, **kwargs):
            with lock:
                active[0] += 1
                peak[0] = max(peak[0], active[0])
            time.sleep(0.05)
            with lock:
                active[0] -= 1
            return Done()

        old = am.subprocess.run
        am.subprocess.run = fake_run
        try:
            threads = [threading.Thread(target=am.bridge_aes, args=('x.exe', {'action': 'publish'})) for _ in range(3)] + \
                      [threading.Thread(target=am.bridge_vs_results, args=('x.exe', {'eventId': 1})) for _ in range(3)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
        finally:
            am.subprocess.run = old
        self.assertEqual(peak[0], 1)

    def test_bridge_vs_results_holds_the_lock(self):
        seen = []
        old = am._bridge_vs_results
        am._bridge_vs_results = lambda exe, req: seen.append(am.AES_SESSION_LOCK.locked()) or {'result': 'results'}
        try:
            am.bridge_vs_results('x.exe', {})
        finally:
            am._bridge_vs_results = old
        self.assertEqual(seen, [True])


class PullTests(unittest.TestCase):
    """VsResultsPuller.pull's handling of the bridge's words (no bridge run)."""

    def setUp(self):
        self.old = (am.bridge_vs_results, am.load_aes_login, am.log)
        am.load_aes_login = lambda: ('e', 'p')
        am.log = lambda msg: None
        self.puller = am.VsResultsPuller(None, FakePublisher(), 'x.exe', store=None)
        self.hosted = {'path': 'x.vsf', 'data': {'event': {'eventId': 45031}, 'matches': []}}

    def tearDown(self):
        am.bridge_vs_results, am.load_aes_login, am.log = self.old

    def answer(self, line):
        am.bridge_vs_results = lambda exe, req: dict(line)

    def test_denied_is_not_off_and_asks_again(self):
        self.answer({'ok': False, 'result': 'integration_denied', 'integration': False})
        before = time.time()
        self.puller.pull(self.hosted)
        self.assertIsNone(self.puller.integration)  # not "off": asked again later
        self.assertEqual(self.puller.last_result, 'integration_denied')
        self.assertIn("can't see", self.puller.last_error)
        self.assertGreaterEqual(self.puller.next_pull, before + am.VS_DENIED_RETRY_INTERVAL - 1)
        fields = self.puller.report_fields()
        self.assertIsNone(fields['vsResults'])  # no hosting key set in this bare test

    def test_off_stops_pulling(self):
        self.answer({'ok': True, 'result': 'integration_off', 'integration': False})
        self.puller.pull(self.hosted)
        self.assertEqual(self.puller.integration, 'off')


# ── end to end through the bridge ────────────────────────────────────────────

BRIDGE = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'bridge', 'bin', 'Release', 'net48',
                      'AESBridge.exe')
VSF = os.environ.get('VS_TEST_VSF')


class FakeHost:
    """The parts of RelayHost the puller uses, on a VersionStore in a temporary folder."""

    def __init__(self, folder, vsf):
        self.write_lock = threading.RLock()
        self.conflict = None
        self.event_key = 'KEY'
        self.store = am.VersionStore(os.path.join(folder, 'versions'))
        result, data = am.load_vsf(vsf, BRIDGE)
        assert result.get('ok'), result
        self.store.adopt(vsf, am.file_sha256(vsf), self.event_key, data)
        self.data = data
        self.snapshots = 0

    def hosted(self):
        return {'path': 'x.vsf', 'data': self.data, 'key': self.event_key, 'version': self.store.latest_number()}

    def latest_data(self):
        return self.data

    def set_latest(self, data):
        self.data = data

    def push_latest(self, sync=False):
        self.snapshots += 1


class FakePublisher:
    signed_in = True
    signin = None

    def _set(self, **kw):
        pass


@unittest.skipUnless(os.path.exists(BRIDGE) and VSF and os.path.exists(VSF), 'needs the built bridge and VS_TEST_VSF')
class ApplyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix='vs_test_')
        self.vsf = os.path.join(self.tmp, 'event.vsf')
        shutil.copyfile(VSF, self.vsf)
        self.old_data_dir = am.DATA_DIR
        am.DATA_DIR = self.tmp
        am.log = lambda msg: None
        self.host = FakeHost(self.tmp, self.vsf)
        self.puller = am.VsResultsPuller(self.host, FakePublisher(), BRIDGE,
                                         am.VsResultsStore(self.host.store.folder))
        self.puller.reset()
        self.puller.hosting_key = 'x.vsf'
        self.event_id = self.host.data['event']['eventId']
        # Three undecided matches with both teams known.
        ms = [m for m in self.host.data['matches'] if not m['decided'] and m.get('team1Code') and m.get('team2Code')]
        self.m = ms[:3]

    def tearDown(self):
        am.DATA_DIR = self.old_data_dir
        shutil.rmtree(self.tmp, ignore_errors=True)

    def res(self, m, sets, outcome='FirstTeamWon', updated='2026-12-11T14:00:00'):
        return {'matchResultId': abs(m['matchId']), 'matchId': m['matchId'], 'eventId': self.event_id,
                'firstTeamName': m['team1'], 'secondTeamName': m['team2'], 'outcome': outcome,
                'sets': [list(s) for s in sets], 'updatedDate': updated}

    def match_now(self, mid):
        return next(x for x in self.host.data['matches'] if x['matchId'] == mid)

    def test_arrive_once_repeat_correct_and_keep_staff(self):
        a, b, c = self.m
        pull1 = [self.res(a, [(25, 20), (25, 18)]), self.res(b, [], 'SecondTeamForfeit'),
                 self.res(c, [(20, 25), (25, 22), (15, 13)])]
        self.puller.apply(pull1, self.event_id)
        self.assertEqual(self.puller.applied, 3, self.puller.last_error)
        self.assertEqual(self.match_now(a['matchId'])['outcome'], 'FirstTeamWon')
        self.assertEqual(self.match_now(b['matchId'])['outcome'], 'SecondTeamForfeit')
        self.assertEqual(len(self.match_now(c['matchId'])['sets']), 3)
        self.assertEqual(self.host.store.latest_number(), 1)  # score changes make no version
        self.assertEqual(self.host.store.index['changesSinceVersion'], 1)
        current = am.file_sha256(self.host.store.latest_path())

        # A repeat pull writes nothing at all: the working copy's bytes stay the same.
        self.puller.apply(pull1, self.event_id)
        self.assertEqual(self.puller.applied, 3)
        self.assertEqual(am.file_sha256(self.host.store.latest_path()), current)
        self.assertEqual(self.host.store.index['changesSinceVersion'], 1)

        # Staff correct match a on the dashboard (simulated with the same --host-apply a batch makes).
        out = am.host_apply(BRIDGE, self.host.store.latest_path(),
                            [{'op': 'score', 'match': a['matchId'], 'sets': [[25, 20], [25, 16]]}],
                            os.path.join(self.tmp, 'o.vsf'), os.path.join(self.tmp, 'o.json'))
        self.assertTrue(out.get('ok'), out)
        with open(os.path.join(self.tmp, 'o.json'), encoding='utf-8-sig') as f:
            data = json.load(f)
        self.host.store.apply_batch(os.path.join(self.tmp, 'o.vsf'), ['staff'], [], False, data=data)
        self.host.data = data
        corrected = am.file_sha256(self.host.store.latest_path())
        self.puller.apply(pull1, self.event_id)
        self.assertEqual(am.file_sha256(self.host.store.latest_path()), corrected)  # kept
        self.assertEqual(self.match_now(a['matchId'])['sets'][1], {'team1': 25, 'team2': 16})

        # VolleyStation then corrects match a: applied once, and reported over the staff correction.
        pull2 = [self.res(a, [(25, 20), (25, 23)], updated='2026-12-11T14:10:00')] + pull1[1:]
        self.puller.apply(pull2, self.event_id)
        self.assertEqual(self.match_now(a['matchId'])['sets'][1], {'team1': 25, 'team2': 23})
        self.assertEqual(self.puller.applied, 4)
        self.assertEqual(self.puller.overrides[-1]['kind'], 'corrected')
        self.puller.apply(pull2, self.event_id)
        self.assertEqual(self.puller.applied, 4)
        fields = self.puller.report_fields()['vsResults']
        self.assertEqual(fields['applied'], 4)
        self.assertEqual(len(fields['overrides']), 1)

    def score_times(self):
        import subprocess
        out = subprocess.run([BRIDGE, '--score-times', self.host.store.latest_path()], capture_output=True, text=True)
        return {r['matchId']: r['lastScoreDateTimeEntered'] for r in map(json.loads, out.stdout.splitlines())}

    def test_finish_time_from_volleystation(self):
        import datetime as dt
        a, b, c = self.m
        when = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=17)).replace(microsecond=0)
        zoned = when.strftime('%Y-%m-%dT%H:%M:%S.0000000Z')
        unzoned = when.strftime('%Y-%m-%dT%H:%M:%S.0000000')
        old = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=3)).strftime('%Y-%m-%dT%H:%M:%SZ')
        self.puller.apply([self.res(a, [(25, 20), (25, 18)], updated=zoned),
                           self.res(b, [(25, 20), (25, 18)], updated=unzoned),
                           self.res(c, [(25, 20), (25, 18)], updated=old)], self.event_id)
        self.assertEqual(self.puller.applied, 3, self.puller.last_error)
        times = self.score_times()
        # AES's own form (DateTime.ToString() on this laptop's clock), from VolleyStation's time
        expected = when.astimezone().replace(tzinfo=None)
        got = dt.datetime.strptime(times[a['matchId']], '%m/%d/%Y %I:%M:%S %p')
        self.assertEqual(got, expected)
        # no zone, or more than a day away: AES's "now" stays
        for m in (b, c):
            t = dt.datetime.strptime(times[m['matchId']], '%m/%d/%Y %I:%M:%S %p')
            self.assertLess(abs((t - dt.datetime.now()).total_seconds()), 120)

    def test_refused_result_is_not_retried(self):
        a = self.m[0]
        bad = [self.res(a, [(25, 20), (18, 25)], 'FirstTeamWon')]  # 1-1 in sets: AES's check refuses FirstTeamWon
        self.puller.apply(bad, self.event_id)
        self.assertEqual(self.puller.applied, 0)
        self.assertIn('refused', self.puller.last_error)
        before = am.file_sha256(self.host.store.latest_path())
        self.puller.apply(bad, self.event_id)
        self.assertEqual(am.file_sha256(self.host.store.latest_path()), before)
        self.assertIsNone(self.puller.last_error)


if __name__ == '__main__':
    unittest.main()
