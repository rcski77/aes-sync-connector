"""Tests for Relay hosting phase 7: Synchronize data (SyncDataRunner, sync_label and the bridge's --sync-preview /
--sync-apply).

    python -m unittest monitor/test_sync_data.py        (from the repo root)

The flow rules (request stamps, auto-apply, Apply / Discard, expiry, failures) run with the bridge calls stubbed. The
end-to-end tests run the real bridge on a copy of a real AES event file and are skipped when the bridge isn't built or
no file is given: set SYNC_TEST_VSF (or VS_TEST_VSF) to a .vsf of an AES event that has pools with teams. Their
"recorded answers" are made from the file itself (bridge --sync-answer: what AES's server would send for the file as
it is) and then edited: a jersey number, a player added and one dropped, a team in a pool dropped online, a team in a
pool moved to another division, a hand-added team. Everything is written to a temporary folder and deleted.
"""
import copy
import datetime
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import aes_monitor as am  # noqa: E402

UTC = datetime.timezone.utc


def summary(**kw):
    s = {'jerseyNumbers': [], 'playersAdded': [], 'playersRemoved': [], 'teamsChanged': [], 'teamsAdded': [],
         'teamsKept': [], 'divisions': {'added': [], 'changed': []}, 'eventChanged': [], 'teamsRemoved': [],
         'teamsMoved': [], 'divisionsKept': [], 'otherChanges': 0}
    s.update(kw)
    return s


class StubHost:
    def __init__(self, folder, event=None):
        self.write_lock = threading.RLock()
        self.conflict = None
        self.sync_data_requested = None
        self.sync_data_apply_requested = None
        self.sync_data_discard_requested = None
        self.store = am.VersionStore(os.path.join(folder, 'versions'))
        os.makedirs(self.store.folder, exist_ok=True)
        self.store.index = {'eventKey': 'K', 'fileSha': None, 'changesSinceFile': 0, 'changesSinceVersion': 0,
                            'versions': [{'number': 1, 'at': 'x', 'kind': 'file', 'changes': []}]}
        with open(self.store.latest_path(), 'wb') as f:
            f.write(b'vsf')
        self.data = {'event': event or {'eventId': 45031, 'manualAddition': False}, 'matches': []}
        self.pushed = 0
        self.latest = None
        self.is_hosting = True

    def hosted(self):
        return {'path': 'x.vsf', 'data': self.data, 'key': 'K', 'version': 1} if self.is_hosting else None

    def set_latest(self, data):
        self.latest = data

    def push_latest(self, sync=False):
        self.pushed += 1


class StubPublisher:
    signin = None

    def __init__(self):
        self.signed_in = True

    def _set(self, **kw):
        for k, v in kw.items():
            setattr(self, k, v)


def iso(dt):
    return am._utc_iso_ms(dt)


class FlowTests(unittest.TestCase):
    """SyncDataRunner's rules, with the bridge stubbed."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix='sync_flow_')
        self.old = (am.DATA_DIR, am.bridge_sync_data, am.sync_merge, am.load_aes_login, am.forget_aes_login, am.log)
        am.DATA_DIR = self.tmp
        am.log = lambda msg: None
        am.load_aes_login = lambda: ('director@example.com', 'secret')
        self.forgot = []
        am.forget_aes_login = lambda: self.forgot.append(1) or True
        self.pulls = []
        self.pull_result = {'ok': True, 'result': 'answer', 'counts': {'teams': 2}, 'seconds': 1.0}
        self.merges = []
        self.preview = {'ok': True, 'result': 'changes', 'needsConfirm': False,
                        'summary': summary(jerseyNumbers=[{'team': 'Uno', 'count': 3}])}
        self.apply_result = None

        def pull(exe, req):
            self.pulls.append(dict(req))
            if self.pull_result.get('result') == 'answer':
                with open(req['answerFile'], 'w') as f:
                    f.write('[]')
            return dict(self.pull_result)

        def merge(exe, vsf, answer, out_vsf=None, out_json=None):
            self.merges.append('apply' if out_vsf else 'preview')
            if out_vsf is None:
                return copy.deepcopy(self.preview)
            res = copy.deepcopy(self.apply_result or self.preview)
            if res.get('ok') and res.get('result') == 'changes':
                with open(out_vsf, 'wb') as f:
                    f.write(b'synced')
                with open(out_json, 'w') as f:
                    json.dump({'event': {}, 'matches': []}, f)
            return res

        am.bridge_sync_data, am.sync_merge = pull, merge
        self.host = StubHost(self.tmp)
        self.publisher = StubPublisher()
        self.runner = am.SyncDataRunner(self.host, self.publisher, 'bridge.exe')

    def tearDown(self):
        am.DATA_DIR, am.bridge_sync_data, am.sync_merge, am.load_aes_login, am.forget_aes_login, am.log = self.old
        shutil.rmtree(self.tmp, ignore_errors=True)

    def fields(self):
        return self.runner.report_fields()['syncData']

    def answer_exists(self):
        return os.path.exists(os.path.join(self.tmp, am.SYNC_ANSWER_FILE))

    def request(self, stamp='2026-12-11T14:00:00.000Z'):
        self.host.sync_data_requested = stamp
        self.runner.step()

    def test_report_has_the_contract_fields(self):
        self.runner.step()
        self.assertEqual(set(self.fields()), {'state', 'requestHandled', 'applyHandled', 'discardHandled', 'at',
                                              'result', 'detail', 'version', 'needsConfirm', 'expiresAt', 'summary'})
        self.assertEqual(self.fields()['state'], 'idle')
        self.assertEqual(am.SyncDataRunner.empty_fields(), {'syncData': None})
        self.assertIn('sync_data', am.CAPABILITIES)

    def test_stamps_there_when_hosting_starts_are_old(self):
        self.host.sync_data_requested = '2026-12-10T09:00:00.000Z'
        self.host.sync_data_apply_requested = '2026-12-10T09:01:00.000Z'
        self.runner.step()
        self.assertEqual(self.pulls, [])
        self.assertEqual(self.fields()['requestHandled'], '2026-12-10T09:00:00.000Z')
        self.assertEqual(self.fields()['applyHandled'], '2026-12-10T09:01:00.000Z')

    def test_roster_only_change_applies_at_once_as_a_version(self):
        self.runner.step()
        self.request()
        self.assertEqual(len(self.pulls), 1)
        self.assertEqual(self.pulls[0]['eventId'], 45031)
        self.assertEqual(self.merges, ['preview', 'apply'])
        f = self.fields()
        self.assertEqual((f['state'], f['result'], f['version'], f['needsConfirm']), ('done', 'applied', 2, False))
        self.assertEqual(f['requestHandled'], '2026-12-11T14:00:00.000Z')
        self.assertEqual(self.host.store.latest()['changes'], ['Synchronized with AES: 3 jersey numbers'])
        self.assertEqual(self.host.pushed, 1)
        self.assertFalse(self.answer_exists())
        # The same stamp again is not a new request.
        self.runner.step()
        self.assertEqual(len(self.pulls), 1)

    def test_nothing_changed_makes_no_version(self):
        self.preview = {'ok': True, 'result': 'up_to_date', 'needsConfirm': False, 'summary': summary()}
        self.runner.step()
        self.request()
        f = self.fields()
        self.assertEqual((f['state'], f['result'], f['version']), ('done', 'up_to_date', None))
        self.assertEqual(self.host.store.latest_number(), 1)
        self.assertEqual(self.merges, ['preview'])
        self.assertFalse(self.answer_exists())

    def needs_confirm(self):
        self.preview = {'ok': True, 'result': 'changes', 'needsConfirm': True, 'summary': summary(
            teamsKept=[{'team': 'Uno', 'division': '15 Open', 'reason': 'dropped', 'play': 'Round 1 Pool 3'}],
            jerseyNumbers=[{'team': 'Dos', 'count': 1}])}
        self.runner.step()
        self.request()

    def test_needs_confirm_waits_for_apply(self):
        self.needs_confirm()
        f = self.fields()
        self.assertEqual((f['state'], f['result'], f['needsConfirm']), ('preview', 'preview', True))
        self.assertEqual(self.merges, ['preview'])
        self.assertTrue(self.answer_exists())
        at = am._parse_iso(f['at'])
        self.assertAlmostEqual((am._parse_iso(f['expiresAt']) - at).total_seconds(), 900, delta=1)
        req = am._parse_iso(f['requestHandled'])
        # An Apply made before this preview's request (an old click) is ignored, and handled.
        self.host.sync_data_apply_requested = iso(req - datetime.timedelta(minutes=5))
        self.runner.step()
        self.assertEqual(self.fields()['state'], 'preview')
        self.assertEqual(self.fields()['applyHandled'], self.host.sync_data_apply_requested)
        # A new Apply applies it.
        self.host.sync_data_apply_requested = iso(req + datetime.timedelta(seconds=20))
        self.runner.step()
        f = self.fields()
        self.assertEqual((f['state'], f['result'], f['version']), ('done', 'applied', 2))
        self.assertEqual(self.merges, ['preview', 'apply'])
        self.assertEqual(self.host.store.latest()['changes'],
                         ['Synchronized with AES: 1 jersey number, 1 team kept'])
        self.assertFalse(self.answer_exists())

    def test_kept_team_alone_is_up_to_date_without_asking(self):
        kept = summary(teamsKept=[{'team': 'Uno', 'division': '15 Open', 'reason': 'dropped', 'play': 'Round 1 Pool 3'}])
        self.preview = {'ok': True, 'result': 'up_to_date', 'needsConfirm': False, 'summary': kept}
        self.runner.step()
        self.request()
        f = self.fields()
        self.assertEqual((f['state'], f['result'], f['version'], f['needsConfirm']), ('done', 'up_to_date', None, False))
        self.assertEqual(f['summary']['teamsKept'][0]['team'], 'Uno')
        self.assertEqual(self.merges, ['preview'])
        self.assertEqual(self.host.store.latest_number(), 1)
        self.assertFalse(self.answer_exists())

    def skewed(self, minutes):
        """A preview whose request stamp is the dashboard's clock, `minutes` ahead of the laptop's (negative: the
        laptop is ahead)."""
        self.needs_confirm_at(iso(datetime.datetime.now(UTC) + datetime.timedelta(minutes=minutes)))
        self.assertEqual(self.fields()['state'], 'preview')
        return am._parse_iso(self.host.sync_data_requested)

    def needs_confirm_at(self, stamp):
        self.preview = {'ok': True, 'result': 'changes', 'needsConfirm': True, 'summary': summary(
            teamsAdded=[{'team': 'Tres', 'division': '15 Open'}])}
        self.runner.step()
        self.request(stamp)

    def test_apply_with_the_laptop_clock_ahead(self):
        req = self.skewed(-10)
        self.host.sync_data_apply_requested = iso(req + datetime.timedelta(seconds=3))
        self.runner.step()
        self.assertEqual((self.fields()['state'], self.fields()['result']), ('done', 'applied'))

    def test_apply_with_the_laptop_clock_behind(self):
        req = self.skewed(10)
        self.host.sync_data_apply_requested = iso(req - datetime.timedelta(seconds=1))  # an older click: ignored
        self.runner.step()
        self.assertEqual(self.fields()['state'], 'preview')
        self.host.sync_data_apply_requested = iso(req + datetime.timedelta(seconds=3))
        self.runner.step()
        self.assertEqual((self.fields()['state'], self.fields()['result']), ('done', 'applied'))

    def test_discard_with_the_laptop_clock_ahead_or_behind(self):
        for minutes in (-10, 10):
            req = self.skewed(minutes)
            self.host.sync_data_discard_requested = iso(req + datetime.timedelta(seconds=3))
            self.runner.step()
            self.assertEqual((self.fields()['state'], self.fields()['result']), ('done', 'discarded'), minutes)

    def test_discard(self):
        self.needs_confirm()
        at = am._parse_iso(self.fields()['requestHandled'])
        self.host.sync_data_discard_requested = iso(at + datetime.timedelta(seconds=5))
        self.runner.step()
        f = self.fields()
        self.assertEqual((f['state'], f['result'], f['needsConfirm']), ('done', 'discarded', False))
        self.assertEqual(self.host.store.latest_number(), 1)
        self.assertFalse(self.answer_exists())
        # Apply after a discard: nothing is waiting, so nothing happens.
        self.host.sync_data_apply_requested = iso(at + datetime.timedelta(seconds=9))
        self.runner.step()
        self.assertEqual(self.merges, ['preview'])
        self.assertEqual(self.fields()['result'], 'discarded')

    def test_preview_expires(self):
        self.needs_confirm()
        expires = am._parse_iso(self.fields()['expiresAt'])
        self.runner.step(now=expires - datetime.timedelta(seconds=5))
        self.assertEqual(self.fields()['state'], 'preview')
        self.runner.step(now=expires + datetime.timedelta(seconds=1))
        f = self.fields()
        self.assertEqual((f['state'], f['result']), ('done', 'expired'))
        self.assertFalse(self.answer_exists())
        self.host.sync_data_apply_requested = iso(am._parse_iso(self.fields()['requestHandled']) +
                                                  datetime.timedelta(minutes=16))
        self.runner.step()
        self.assertEqual(self.merges, ['preview'])

    def test_a_new_request_replaces_a_waiting_preview(self):
        self.needs_confirm()
        self.preview = {'ok': True, 'result': 'up_to_date', 'needsConfirm': False, 'summary': summary()}
        self.request('2026-12-11T14:05:00.000Z')
        self.assertEqual(len(self.pulls), 2)
        self.assertEqual(self.fields()['result'], 'up_to_date')

    def test_hand_built_event(self):
        self.host.data['event'] = {'eventId': 0, 'manualAddition': True}
        self.runner.step()
        self.request()
        self.assertEqual(self.pulls, [])
        self.assertEqual((self.fields()['state'], self.fields()['result']), ('failed', 'no_event_id'))

    def test_not_signed_in(self):
        am.load_aes_login = lambda: None
        self.runner.step()
        self.request()
        self.assertEqual(self.pulls, [])
        self.assertEqual(self.fields()['result'], 'not_signed_in')
        self.assertFalse(self.publisher.signed_in)

    def test_pull_failures(self):
        self.runner.step()
        for n, word in enumerate(('sync_denied', 'sync_failed', 'no_answer', 'connect_failed', 'bad_command')):
            self.pull_result = {'ok': False, 'result': word, 'detail': 'x' if word == 'bad_command' else None}
            self.request(f'2026-12-11T14:0{n}:00.000Z')
            f = self.fields()
            self.assertEqual(f['state'], 'failed')
            self.assertEqual(f['result'], 'error' if word == 'bad_command' else word)
            self.assertFalse(self.answer_exists())
        self.assertEqual(self.merges, [])
        self.assertEqual(self.forgot, [])

    def test_sign_in_invalid_forgets_the_login(self):
        self.pull_result = {'ok': False, 'result': 'sign_in_invalid'}
        self.runner.step()
        self.request()
        self.assertEqual(self.fields()['result'], 'sign_in_invalid')
        self.assertEqual(self.forgot, [1])
        self.assertFalse(self.publisher.signed_in)

    def test_merge_refused(self):
        self.preview = {'ok': False, 'reason': 'rejected', 'error': 'AES threw'}
        self.runner.step()
        self.request()
        self.assertEqual((self.fields()['state'], self.fields()['result']), ('failed', 'rejected'))
        self.assertEqual(self.host.store.latest_number(), 1)

    def test_conflict_at_apply(self):
        self.needs_confirm()
        self.host.conflict = {'at': 0, 'sha': 'x'}
        self.host.sync_data_apply_requested = '2026-12-11T14:00:03.000Z'
        self.runner.step()
        self.assertEqual((self.fields()['state'], self.fields()['result']), ('failed', 'error'))
        self.assertEqual(self.merges, ['preview'])

    def test_apply_waits_for_a_batch(self):
        """Apply takes the host's write lock, so it never runs while a batch is being applied."""
        self.needs_confirm()
        self.host.sync_data_apply_requested = '2026-12-11T14:00:03.000Z'
        order = []
        self.host.write_lock.acquire()
        t = threading.Thread(target=lambda: (self.runner.step(), order.append('sync')))
        t.start()
        t.join(0.5)
        order.append('batch done')
        self.host.write_lock.release()
        t.join(5)
        self.assertEqual(order, ['batch done', 'sync'])
        self.assertEqual(self.fields()['result'], 'applied')

    def test_hosting_stops(self):
        self.needs_confirm()
        self.host.is_hosting = False
        self.runner.step()
        self.assertIsNone(self.runner.report_fields()['syncData'])
        self.assertFalse(self.answer_exists())

    def test_label(self):
        s = summary(jerseyNumbers=[{'team': 'A', 'count': 2}, {'team': 'B', 'count': 1}],
                    playersAdded=[{'team': 'A', 'count': 1}], playersRemoved=[{'team': 'C', 'count': 2}],
                    teamsChanged=[{'team': 'A', 'was': None, 'changes': ['club']}],
                    divisions={'added': ['18 Open'], 'changed': []}, eventChanged=['dates', 'other'], otherChanges=4)
        self.assertEqual(am.sync_label(s), 'Synchronized with AES: 3 jersey numbers, 1 player added, '
                         '2 players removed, 1 team changed, 1 division added, event dates and details changed, '
                         '4 other changes')
        self.assertEqual(am.sync_label(summary()), 'Synchronized with AES')


# ── end to end through the bridge ────────────────────────────────────────────

BRIDGE = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'bridge', 'bin', 'Release', 'net48',
                      'AESBridge.exe')
VSF = os.environ.get('SYNC_TEST_VSF') or os.environ.get('VS_TEST_VSF')


def run_bridge(*args):
    r = subprocess.run([BRIDGE] + list(args), capture_output=True, timeout=600)
    lines = [l for l in r.stdout.decode('utf-8', 'replace').splitlines() if l.strip().startswith('{')]
    assert lines, r.stderr.decode('utf-8', 'replace')
    return json.loads(lines[-1])


@unittest.skipUnless(os.path.exists(BRIDGE) and VSF and os.path.exists(VSF), 'needs the built bridge and SYNC_TEST_VSF')
class BridgeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix='sync_bridge_')
        cls.vsf = os.path.join(cls.tmp, 'event.vsf')
        shutil.copyfile(VSF, cls.vsf)
        cls.hand = os.path.join(cls.tmp, 'hand.vsf')
        out = run_bridge('--sync-answer', cls.vsf, os.path.join(cls.tmp, 'base.json'), '--hand-team', cls.hand)
        assert out['ok'], out
        with open(os.path.join(cls.tmp, 'base.json'), encoding='utf-8') as f:
            cls.base = json.load(f)
        old, am.DATA_DIR = am.DATA_DIR, cls.tmp
        try:
            result, cls.data = am.load_vsf(cls.vsf, BRIDGE)
        finally:
            am.DATA_DIR = old
        assert result.get('ok'), result
        # Teams in a pool, by AES team code -> (team entry row, team row, pool)
        teams = {t[2]: t for t in cls.base[3]}
        entries = {e[2]: e for e in cls.base[5]}
        cls.pooled = []
        for p in cls.data['pools']:
            for ta in p.get('teamAssignments') or []:
                t = teams.get(ta.get('teamCode'))
                if t and t[0] in entries:
                    cls.pooled.append((entries[t[0]], t, p))
        assert len(cls.pooled) >= 4, 'the test file needs teams in pools'
        cls.divisions = [d[0] for d in cls.base[1]]

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def answer(self, edit=None, name='answer.json'):
        a = copy.deepcopy(self.base)
        if edit:
            edit(a)
        path = os.path.join(self.tmp, name)
        with open(path, 'w', encoding='utf-8') as f:
            json.dump(a, f)
        return path

    def preview(self, edit=None, vsf=None):
        out = run_bridge('--sync-preview', vsf or self.vsf, self.answer(edit))
        self.assertTrue(out['ok'], out)
        return out

    def players_of(self, a, entry_id, with_jersey=True):
        return [r for r in a[7] if r[1] == entry_id and r[4] and (r[3] or not with_jersey)]

    def player_row(self, a):
        """A roster entry with a jersey number on a team in a pool."""
        for entry, team, _ in self.pooled:
            rows = self.players_of(a, entry[0])
            if rows:
                return entry, team, rows[0]
        self.skipTest('no player with a jersey number on a team in a pool')

    def test_same_answer_changes_nothing(self):
        out = self.preview()
        self.assertEqual(out['result'], 'up_to_date')
        self.assertFalse(out['needsConfirm'])
        self.assertEqual(out['summary']['otherChanges'], 0)

    def test_jersey_change(self):
        def edit(a):
            entry, team, row = self.player_row(a)
            row[3] = str((int(row[3]) + 50) % 100)
            self.team = team
        out = self.preview(edit)
        self.assertEqual(out['result'], 'changes')
        self.assertFalse(out['needsConfirm'])
        self.assertEqual(out['summary']['jerseyNumbers'], [{'team': self.team[1], 'count': 1}])
        self.assertEqual(out['summary']['otherChanges'], 0)

    def test_player_added_and_dropped(self):
        def edit(a):
            entry, team, row = self.player_row(a)
            a[7].remove(row)
            user = next(u for u in a[4] if u[0] == row[2])
            a[4].append(['999999901', 'Test', 'Player'] + user[3:])
            a[7].append(['999999902', entry[0], '999999901', '77', row[4]])
            self.team = team
        out = self.preview(edit)
        s = out['summary']
        self.assertEqual(s['playersAdded'], [{'team': self.team[1], 'count': 1}])
        self.assertEqual(s['playersRemoved'], [{'team': self.team[1], 'count': 1}])
        self.assertFalse(out['needsConfirm'])
        self.assertNotIn('Test', json.dumps(s))  # no player's name in the summary

    def apply(self, edit, vsf=None):
        out_vsf = os.path.join(self.tmp, 'out.vsf')
        out_json = os.path.join(self.tmp, 'out.json')
        answer = self.answer(edit)
        out = run_bridge('--sync-apply', vsf or self.vsf, answer, out_vsf, out_json)
        self.assertTrue(out['ok'], out)
        return out, out_vsf, out_json, answer

    def test_team_in_a_pool_dropped_online_is_kept(self):
        entry, team, pool = self.pooled[0]
        roster = len(self.players_of(self.base, entry[0], with_jersey=False))

        def drop(a):
            a[5] = [e for e in a[5] if e[0] != entry[0]]
            a[7] = [r for r in a[7] if r[1] != entry[0]]
            a[3] = [t for t in a[3] if t[0] != team[0]]
        # Alone it changes nothing: up to date, nothing to ask, the summary still names it.
        out = self.preview(drop)
        self.assertEqual(out['result'], 'up_to_date')
        self.assertFalse(out['needsConfirm'])
        self.assertEqual([(k['team'], k['reason']) for k in out['summary']['teamsKept']], [(team[1], 'dropped')])

        _, _, other = next((e, t, r) for e, t, _ in self.pooled[2:] for r in self.players_of(self.base, e[0]))

        def edit(a):  # dropped, and a jersey number changed on another team
            drop(a)
            for r in a[7]:
                if r[0] == other[0]:
                    r[3] = str((int(r[3]) + 50) % 100)
        out, out_vsf, out_json, answer = self.apply(edit)
        s = out['summary']
        self.assertEqual(out['result'], 'changes')
        self.assertTrue(out['needsConfirm'])
        self.assertEqual(sum(j['count'] for j in s['jerseyNumbers']), 1)
        self.assertEqual(len(s['teamsKept']), 1)
        kept = s['teamsKept'][0]
        self.assertEqual((kept['team'], kept['reason']), (team[1], 'dropped'))
        self.assertTrue(kept['play'])
        self.assertEqual(s['playersRemoved'], [])  # its roster stays too
        # The saved file still has the team, its entry and its roster, in its division.
        check = os.path.join(self.tmp, 'check.json')
        run_bridge('--sync-answer', out_vsf, check)
        with open(check, encoding='utf-8') as f:
            after = json.load(f)
        self.assertIn(entry, after[5])
        self.assertEqual(len(self.players_of(after, entry[0], with_jersey=False)), roster)
        with open(out_json, encoding='utf-8-sig') as f:
            parsed = json.load(f)
        codes = [ta.get('teamCode') for p in parsed['pools'] if p['poolId'] == pool['poolId']
                 for ta in p['teamAssignments']]
        self.assertIn(team[2], codes)
        # A repeat sync with the same answer changes nothing.
        again = run_bridge('--sync-preview', out_vsf, answer)
        self.assertEqual(again['result'], 'up_to_date', again)

    def test_team_in_a_pool_moved_division_is_kept(self):
        if len(self.divisions) < 2:
            self.skipTest('needs two divisions')
        entry, team, pool = self.pooled[1]
        other = next(d for d in self.divisions if d != entry[1])

        def edit(a):
            for e in a[5]:
                if e[0] == entry[0]:
                    e[1] = other
        out = self.preview(edit)
        kept = out['summary']['teamsKept']
        self.assertEqual([(k['team'], k['reason']) for k in kept], [(team[1], 'moved')])
        self.assertEqual(out['result'], 'up_to_date')  # kept where it is: nothing else changes
        self.assertFalse(out['needsConfirm'])
        self.assertEqual(out['summary']['teamsMoved'], [])

    def test_team_re_entered_under_a_new_entry_is_kept_under_its_old_one(self):
        if len(self.divisions) < 2:
            self.skipTest('needs two divisions')
        entry, team, pool = self.pooled[2]
        other = next(d for d in self.divisions if d != entry[1])

        def edit(a):
            a[5] = [e for e in a[5] if e[0] != entry[0]] + [['999999903', other, entry[2]]]
            for r in a[7]:
                if r[1] == entry[0]:
                    r[1] = '999999903'
        out = self.preview(edit)
        self.assertEqual([(k['team'], k['reason']) for k in out['summary']['teamsKept']], [(team[1], 'moved')])
        self.assertEqual(out['result'], 'up_to_date', out)  # same entry, same roster: nothing else changes
        self.assertFalse(out['needsConfirm'])
        self.assertEqual(out['summary']['teamsAdded'], [])

    def test_unscheduled_team_dropped_is_removed_and_asked(self):
        """A team in no pool or bracket is removed (teamsRemoved); one AES's model finds in a play is kept. Either way
        the director is asked. (The parse's pools can miss a team the bridge's own check finds: a team without a
        usable code. Then the dropped team is kept, and with nothing else changed there's nothing to ask.)"""
        pooled = {e[0] for e, _, _ in self.pooled}
        loose = [e for e in self.base[5] if e[0] not in pooled]
        if not loose:
            self.skipTest('every team in the test file is in a pool or bracket')
        out = self.preview(lambda a: a.__setitem__(5, [e for e in a[5] if e[0] != loose[0][0]]))
        self.assertEqual(len(out['summary']['teamsRemoved']) + len(out['summary']['teamsKept']), 1, out)
        self.assertEqual(out['needsConfirm'], bool(out['summary']['teamsRemoved']))
        self.assertEqual(out['result'], 'changes' if out['summary']['teamsRemoved'] else 'up_to_date')

    def test_rename_and_repeat(self):
        entry, team, row = self.player_row(self.base)

        def edit(a):
            for t in a[3]:
                if t[0] == team[0]:
                    t[1] = team[1] + ' Renamed'
            for r in a[7]:
                if r[0] == row[0]:
                    r[3] = str((int(r[3]) + 50) % 100)
        out, out_vsf, _, answer = self.apply(edit)
        s = out['summary']
        self.assertFalse(out['needsConfirm'])
        self.assertEqual(s['teamsChanged'], [{'team': team[1] + ' Renamed', 'was': team[1], 'changes': ['name']}])
        self.assertEqual(s['jerseyNumbers'], [{'team': team[1] + ' Renamed', 'count': 1}])
        again = run_bridge('--sync-preview', out_vsf, answer)
        self.assertEqual(again['result'], 'up_to_date', again)
        # --sync-apply writes nothing when nothing changes.
        out_vsf2 = os.path.join(self.tmp, 'out2.vsf')
        res = run_bridge('--sync-apply', out_vsf, answer, out_vsf2)
        self.assertEqual(res['result'], 'up_to_date')
        self.assertFalse(os.path.exists(out_vsf2))

    def test_hand_added_team_is_kept(self):
        # The answer (from the file before the team was added by hand) doesn't list it; AES's merge keeps it.
        out = self.preview(vsf=self.hand)
        self.assertEqual(out['result'], 'up_to_date', out)
        self.assertEqual(out['summary']['teamsRemoved'], [])

    def test_event_dates_need_confirm(self):
        def edit(a):
            a[0][2] = str(int(a[0][2]) + 864000000000)  # a day later (DateTime.ToBinary ticks)
        out = self.preview(edit)
        self.assertEqual(out['summary']['eventChanged'], ['dates'])
        self.assertTrue(out['needsConfirm'])

    def test_runner_end_to_end(self):
        """SyncDataRunner with the real bridge on a VersionStore: one version per sync that changes something."""
        entry, team, row = self.player_row(self.base)
        answer = self.answer(lambda a: [r.__setitem__(3, str((int(r[3]) + 50) % 100)) for r in a[7] if r[0] == row[0]],
                             name='recorded.json')
        folder = os.path.join(self.tmp, 'runner')
        os.makedirs(folder)
        old = (am.DATA_DIR, am.bridge_sync_data, am.load_aes_login, am.log)
        try:
            am.DATA_DIR = folder
            am.log = lambda msg: None
            am.load_aes_login = lambda: ('director@example.com', 'secret')

            def pull(exe, req):
                shutil.copyfile(answer, req['answerFile'])
                return {'ok': True, 'result': 'answer', 'counts': {}, 'seconds': 0.1}
            am.bridge_sync_data = pull

            class Host(StubHost):
                pass
            host = Host(folder)
            store = am.VersionStore(os.path.join(folder, 'versions'))
            shutil.rmtree(store.folder)
            store.adopt(self.vsf, am.file_sha256(self.vsf), 'K', self.data)
            host.store = store
            host.data = self.data
            runner = am.SyncDataRunner(host, StubPublisher(), BRIDGE)
            runner.step()
            host.sync_data_requested = '2026-12-11T14:00:00.000Z'
            runner.step()
            f = runner.report_fields()['syncData']
            self.assertEqual((f['result'], f['version']), ('applied', 2), f)
            self.assertEqual(store.latest()['changes'], ['Synchronized with AES: 1 jersey number'])
            self.assertTrue(host.latest and host.latest.get('matches'))
            self.assertFalse(os.path.exists(os.path.join(folder, am.SYNC_ANSWER_FILE)))
            sha = am.file_sha256(store.latest_path())
            host.sync_data_requested = '2026-12-11T14:10:00.000Z'
            runner.step()
            f = runner.report_fields()['syncData']
            self.assertEqual((f['result'], f['version']), ('up_to_date', None))
            self.assertEqual(store.latest_number(), 2)
            self.assertEqual(am.file_sha256(store.latest_path()), sha)
        finally:
            am.DATA_DIR, am.bridge_sync_data, am.load_aes_login, am.log = old


if __name__ == '__main__':
    unittest.main()
