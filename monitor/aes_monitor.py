#!/usr/bin/env python3
"""
AES Sync Monitor — production version
=======================================
Connects to AES Scheduler on port 17471, receives real-time tournament
updates, parses them via AESBridge.exe, and POSTs JSON to your dashboard.

Config: aes_config.ini (in the same folder as this script), or a
dashboard-downloaded connector-config-<eventId>.ini if aes_config.ini
isn't present.
Usage:  python aes_monitor.py
"""

import os, sys, socket, struct, hashlib, base64, gzip, zlib, glob
import subprocess, json, datetime, threading, time, re, queue
import configparser, urllib.request, urllib.error, urllib.parse
import shutil, getpass, copy
import xml.etree.ElementTree as ET

try:
    from Crypto.PublicKey import RSA
    from Crypto.Cipher import PKCS1_v1_5
except ImportError:
    print("ERROR: pip install pycryptodome"); sys.exit(1)

# When frozen by PyInstaller, __file__ points into the temp extraction folder.
# Use sys.executable instead so config/data files are found next to the .exe.
if getattr(sys, 'frozen', False):
    _BASE_DIR = os.path.dirname(sys.executable)
else:
    _BASE_DIR = os.path.dirname(os.path.abspath(__file__))

# ── Build label ────────────────────────────────────────────────────────────────
# Shown in the startup banner so it's clear which build is running. A built exe
# carries monitor/_build_info.py, written by build.bat (local builds) or the
# Release workflow (build-<run>-<sha>, the same name as its GitHub release) just
# before PyInstaller runs. Running from source asks git instead, so a leftover
# _build_info.py from an earlier build can't mislabel it.

def _build_label():
    if getattr(sys, 'frozen', False):
        try:
            from _build_info import BUILD
            return BUILD
        except ImportError:
            return 'unknown build (built without build info)'
    def git(*args):
        r = subprocess.run(['git', *args], cwd=_BASE_DIR, capture_output=True, text=True, timeout=5)
        return r.stdout.strip() if r.returncode == 0 else ''
    try:
        sha = git('rev-parse', '--short', 'HEAD')
        if not sha:
            return 'source (not a git checkout)'
        branch = git('rev-parse', '--abbrev-ref', 'HEAD')
        dirty = git('status', '--porcelain', '--', '../bridge/AESBridge.cs', 'aes_monitor.py')
        return f"source {sha} ({branch}{', uncommitted changes' if dirty else ''})"
    except Exception:
        return 'source (git not available)'

BUILD_LABEL = _build_label()

# ── Config ─────────────────────────────────────────────────────────────────────

def find_config_path():
    """Look for aes_config.ini first, then fall back to a dashboard-downloaded
    connector-config-<eventId>.ini dropped in the same folder unrenamed."""
    default_path = os.path.join(_BASE_DIR, 'aes_config.ini')
    if os.path.exists(default_path):
        return default_path
    matches = glob.glob(os.path.join(_BASE_DIR, 'connector-config-*.ini'))
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        print(f"ERROR: Multiple connector-config-*.ini files found in {_BASE_DIR} — keep only one.")
        sys.exit(1)
    return default_path


CONFIG_PATH = None  # set by load_config(), shown in the startup banner

def load_config():
    cfg = configparser.ConfigParser()
    cfg_path = find_config_path()
    if not os.path.exists(cfg_path):
        print(f"ERROR: Config file not found: {cfg_path}")
        print(f"       Place aes_config.ini (or a downloaded connector-config-*.ini) in this folder.")
        sys.exit(1)
    cfg.read(cfg_path)
    global CONFIG_PATH
    CONFIG_PATH = cfg_path
    return cfg

def exe_name():
    """'Relay Sync.exe' when frozen, else the script's own name."""
    return os.path.basename(sys.executable if getattr(sys, 'frozen', False) else __file__)


def resolve_bridge(configured):
    """Find AESBridge.exe. Order: the configured [bridge] exe (relative to the exe
    folder), app/AESBridge.exe (new layout), AESBridge.exe next to the exe (old flat
    folder), then the dev build path. Returns (path or None, how-it-was-found)."""
    candidates = []
    if configured:
        candidates.append((os.path.join(_BASE_DIR, configured), f"configured [bridge] exe = {configured}"))
    candidates += [
        (os.path.join(_BASE_DIR, 'app', 'AESBridge.exe'), r"app\AESBridge.exe"),
        (os.path.join(_BASE_DIR, 'AESBridge.exe'), "AESBridge.exe next to the exe (old flat folder)"),
        (os.path.join(_BASE_DIR, '..', 'bridge', 'bin', 'Release', 'net48', 'AESBridge.exe'), "dev build path"),
    ]
    for path, how in candidates:
        if os.path.isfile(path):
            return os.path.normpath(path), how
    return None, None

# ── Constants ──────────────────────────────────────────────────────────────────

NCC_PUBLIC_KEY       = 0x11
NCC_SYMMETRIC_KEY    = 0x12
NCC_REQUEST_PASSWORD = 0x13
NCC_SUBMIT_PASSWORD  = 0x14
NCC_PASSWORD_VALID   = 0x15
NCC_PASSWORD_INVALID = 0x16
NCC_NO_DATA          = 0x21
NCC_BINARY           = 0x22
NCC_OBJECT           = 0x23
NCC_BEGIN_V1         = 0xA0
NCC_CONN_INIT        = 0xFE
DATA_COMPRESSED      = 1

CMD_EVENT_UPDATE         = 16400
CMD_REMOTE_ENTRY_UPDATE  = 16640
CMD_FINISHED_PLAYS       = 16896
CMD_PRINTABLE_MATCHES    = 16897
CMD_PRINTABLE_PLAYS      = 16898
CMD_AUTO_PRINT_MATCHES   = 17153

# RemoteEntryUpdateAttached payload slot [1] — AES's RemoteEntryUpdateType
REMOTE_MATCH_DATA        = '33281'   # score entry
REMOTE_FINISH_DATA       = '33282'   # pool finish ranks set/cleared

# Outbox command forms this build supports beyond the original ones, sent as
# `capabilities` on every /snapshot so the dashboard only queues what we can apply.
#   finish_ranks_clear: finish_ranks entries with "rank": null clear that team's rank.
#   match_move: court moves, applied while hosting a .vsf (Relay hosting phase 4; AES has no live message for one).
#   score_clear: score_correction with "clear": true (the result removed), applied while hosting a .vsf only.
#   reseed: one tier of a round's reseed, applied whole while hosting a .vsf (Relay hosting phase 4b; AES has no live
#           message for one either).
CAPABILITIES = ('finish_ranks_clear', 'match_move', 'score_clear', 'reseed', 'vs_results', 'sync_data')

OUTCOMES = {
    '0': 'Undecided', '1': 'FirstTeamWon', '2': 'SecondTeamWon',
    '3': 'Tie', '4': 'FirstTeamForfeit', '5': 'SecondTeamForfeit',
}
OUTCOME_CODES = {v: k for k, v in OUTCOMES.items()}

# Match.WorkTeamType enum order (index == the int AES expects) — see
# WRITE_BACK_EDITOR_SCOPING.md / CLAUDE.md "Score Write-Back".
WORK_TEAM_TYPES = ['None', 'NextHigher', 'NextLower', 'PreviousWinner', 'PreviousLoser',
                    'InternalAbsolute', 'ExternalAbsolute', 'CustomText',
                    'AnotherMatchWinner', 'AnotherMatchLoser']
WORK_TEAM_TYPE_CODE = {name: i for i, name in enumerate(WORK_TEAM_TYPES)}

# ── Cipher ─────────────────────────────────────────────────────────────────────

class CS:
    def __init__(self): self.key = b''; self.iv = b''; self.pos = 0
    def gen(self): self.key = os.urandom(64); self.iv = os.urandom(32)

def xor(data, s):
    iv, pos, out = bytearray(s.iv), s.pos, bytearray(len(data))
    for i, b in enumerate(data):
        out[i] = b ^ iv[pos]; pos += 1
        if pos == len(iv):
            iv = bytearray(hashlib.sha256(bytes(iv) + s.key).digest()); pos = 0
    s.iv = bytes(iv); s.pos = pos
    return bytes(out)

def recv_n(sock, n):
    buf = b''
    while len(buf) < n:
        c = sock.recv(n - len(buf))
        if not c: raise ConnectionError("Disconnected")
        buf += c
    return buf

def decomp(d):
    for fn in [gzip.decompress, lambda x: zlib.decompress(x, -15)]:
        try: return fn(d)
        except: pass
    raise ValueError("Cannot decompress")

class Chan:
    def __init__(self, sock, state): self.s = sock; self.st = state
    def r(self, n): return xor(recv_n(self.s, n), self.st)
    def w(self, d): self.s.sendall(xor(d, self.st))
    def rcmd(self): return struct.unpack('<I', self.r(1) + b'\x00\x00\x00')[0]
    def wcmd(self, c): self.w(struct.pack('<I', c)[:1])
    def rint(self): return struct.unpack('<I', self.r(4))[0]
    def wdata(self, data=None):
        if data is None: data = b''
        f = 0
        if len(data) > 4096: data = gzip.compress(data); f = DATA_COMPRESSED
        self.w(struct.pack('<I', len(data))[:3] + struct.pack('<I', f)[:1] + data)
    def rdata(self):
        n = struct.unpack('<I', self.r(3) + b'\x00')[0]
        f = struct.unpack('<I', self.r(1) + b'\x00\x00\x00')[0]
        d = self.r(n) if n else b''
        return decomp(d) if f & DATA_COMPRESSED else d
    def send(self, nc, cc, data=None):
        self.wcmd(nc); self.w(struct.pack('<I', cc)); self.wdata(data)

# ── Raw framing ────────────────────────────────────────────────────────────────

def raw_rcmd(s): return struct.unpack('<I', recv_n(s,1) + b'\x00\x00\x00')[0]
def raw_wcmd(s, c): s.sendall(struct.pack('<I', c)[:1])
def raw_rdata(s):
    n = struct.unpack('<I', recv_n(s,3) + b'\x00')[0]
    f = struct.unpack('<I', recv_n(s,1) + b'\x00\x00\x00')[0]
    d = recv_n(s,n) if n else b''
    return decomp(d) if f & DATA_COMPRESSED else d
def raw_wdata(s, data=None):
    if data is None: data = b''
    f = 0
    if len(data) > 4096: data = gzip.compress(data); f = DATA_COMPRESSED
    s.sendall(struct.pack('<I', len(data))[:3] + struct.pack('<I', f)[:1] + data)

# ── RSA ────────────────────────────────────────────────────────────────────────

def to_xml(k):
    p = k.publickey()
    n64 = base64.b64encode(p.n.to_bytes((p.n.bit_length()+7)//8,'big')).decode()
    e64 = base64.b64encode(p.e.to_bytes((p.e.bit_length()+7)//8,'big')).decode()
    return f'<RSAKeyValue><Modulus>{n64}</Modulus><Exponent>{e64}</Exponent></RSAKeyValue>'

def from_xml(x):
    r = ET.fromstring(x)
    n = int.from_bytes(base64.b64decode(r.find('Modulus').text), 'big')
    e = int.from_bytes(base64.b64decode(r.find('Exponent').text), 'big')
    return RSA.construct((n, e))

def renc(k, d): return PKCS1_v1_5.new(k).encrypt(d)
def rdec(k, d):
    r = PKCS1_v1_5.new(k).decrypt(d, None)
    if r is None: raise ValueError("RSA decrypt failed")
    return r

# ── Handshake ──────────────────────────────────────────────────────────────────

def client_init(sock, password):
    sock.settimeout(15)
    raw_wcmd(sock, NCC_BEGIN_V1)
    if raw_rcmd(sock) != NCC_BEGIN_V1: raise ValueError("Phase 1 failed")

    our_rsa = RSA.generate(2048)
    s1 = CS(); s1.gen()
    s2 = CS()

    if raw_rcmd(sock) != NCC_PUBLIC_KEY: raise ValueError("Phase 2 failed")
    server_rsa = from_xml(raw_rdata(sock).decode())

    raw_wcmd(sock, NCC_PUBLIC_KEY)
    raw_wdata(sock, to_xml(our_rsa).encode())
    raw_wcmd(sock, NCC_SYMMETRIC_KEY)
    raw_wdata(sock, renc(server_rsa, s1.iv))
    raw_wdata(sock, renc(server_rsa, s1.key))

    if raw_rcmd(sock) != NCC_SYMMETRIC_KEY: raise ValueError("Phase 3 failed")
    s2.iv  = rdec(our_rsa, raw_rdata(sock))
    s2.key = rdec(our_rsa, raw_rdata(sock))

    cin = Chan(sock, s1); cout = Chan(sock, s2)

    if cin.rcmd() != NCC_REQUEST_PASSWORD: raise ValueError("Phase 4 failed")
    cout.wcmd(NCC_SUBMIT_PASSWORD)
    cout.wdata(password.encode('utf-8'))

    resp = cin.rcmd()
    if resp == NCC_PASSWORD_INVALID: raise ValueError("Wrong password")
    if resp != NCC_PASSWORD_VALID:   raise ValueError(f"Unexpected: {hex(resp)}")
    if cin.rcmd() != NCC_CONN_INIT:  raise ValueError("Phase 5 failed")
    cout.wcmd(NCC_CONN_INIT)

    sock.settimeout(None)
    return cin, cout

# ── Bridge ─────────────────────────────────────────────────────────────────────

# Working files (scheduler_file.bin, tournament_data.json, ...) live in data\ next to
# the exe, so the folder the director sees stays tidy. Old flat folders may still hold
# copies of these next to the exe; they're simply ignored.
DATA_DIR = os.path.join(_BASE_DIR, 'data')
SCRIPT_DIR = DATA_DIR  # kept as the name the file helpers below use

def ensure_data_dir():
    os.makedirs(DATA_DIR, exist_ok=True)


def call_bridge(raw, bridge_exe):
    """Parse SchedulerFile binary via AESBridge.exe → returns dict or None."""
    if not bridge_exe or not os.path.exists(bridge_exe):
        return None
    try:
        bin_path  = os.path.join(SCRIPT_DIR, 'scheduler_file.bin')
        json_path = os.path.join(SCRIPT_DIR, 'tournament_data.json')
        with open(bin_path, 'wb') as f: f.write(raw)
        r = subprocess.run(
            [bridge_exe, bin_path],
            capture_output=True, text=True, timeout=15
        )
        if r.returncode != 0:
            log(f"Bridge error: {r.stderr.strip()[:120]}")
            return None
        if not os.path.exists(json_path):
            log("Bridge: tournament_data.json not found")
            return None
        with open(json_path, 'r', encoding='utf-8-sig') as f:
            return json.load(f)
    except Exception as e:
        log(f"Bridge exception: {e}")
        return None

def decode_remote_entry(raw, bridge_exe):
    """Decode RemoteEntryUpdate String[] via AESBridge.exe --remote."""
    if not bridge_exe or not os.path.exists(bridge_exe):
        return None
    try:
        tmp = os.path.join(SCRIPT_DIR, 'remote_entry.bin')
        with open(tmp, 'wb') as f: f.write(raw)
        r = subprocess.run(
            [bridge_exe, tmp, '--remote'],
            capture_output=True, text=True, timeout=10
        )
        if r.returncode == 0 and r.stdout.strip():
            return json.loads(r.stdout.strip())
    except Exception:
        pass
    return None

# ── Write-back (outbox) ─────────────────────────────────────────────────────────
# Opt-in (aes_config.ini [aes] allow_writeback=true, default false). Lets the
# dashboard push score corrections into AES over the same connection. See
# docs/DASHBOARD_OUTBOX_API.md for the endpoint contract and
# docs/WRITE_BACK_EDITOR_SCOPING.md for why this approach (a live
# RemoteEntryUpdate write, not a .vsf file editor) was chosen.
#
# Only the main loop thread (the one already running cin's blocking recv) ever
# calls cout.send() — poll_outbox only performs HTTP GETs against the dashboard
# and hands parsed commands to the main loop via a thread-safe queue.

def poll_outbox(base_url, ingest_key, timeout, poll_interval, out_q, stop_event):
    """Background thread: GET pending score-correction commands from the
    dashboard and push them onto out_q for the main loop to apply. Never
    touches the AES socket."""
    url = base_url.rstrip('/') + '/outbox'
    while not stop_event.is_set():
        try:
            req = urllib.request.Request(url, headers={
                'Authorization': f'Bearer {ingest_key}',
                'User-Agent':    'aes-sync-connector/1.0',
            })
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                body = json.loads(resp.read().decode('utf-8'))
                for cmd in body.get('commands', []):
                    out_q.put(cmd)
        except Exception as e:
            log(f"outbox poll failed: {e}")
        stop_event.wait(poll_interval)


def _merge_for_encode(cmd, tournament_data, file_id):
    """Build the --encode-remote CLI args for one outbox command, merging with
    the match's last-known full state. AES's UpdateWithRemoteEntryData
    overwrites WorkTeamNumber/TypeOfWorkTeam unconditionally and clears any
    Sets slot beyond what's supplied — so workTeamNumber/typeOfWorkTeam always
    come from our own cached match info (never the incoming command; work-team
    reassignment is out of scope), and `sets` falls back to the cached full
    set list when the command omits it (an outcome-only correction)."""
    match_id = cmd['matchId']
    match_info = {}
    for m in (tournament_data or {}).get('matches', []):
        if m.get('matchId') == match_id:
            match_info = m
            break

    outcome_name = cmd.get('outcome') or match_info.get('outcome')
    outcome_code = OUTCOME_CODES.get(outcome_name, '0')

    sets = cmd.get('sets')
    if sets is None:
        sets = match_info.get('sets', [])

    work_team_number  = match_info.get('workTeamNumber', 0)
    type_of_work_team = WORK_TEAM_TYPE_CODE.get(match_info.get('typeOfWorkTeam', 'None'), 0)

    args = [file_id, str(match_id), str(outcome_code), str(work_team_number), str(type_of_work_team)]
    for s in sets:
        args += [str(s['team1']), str(s['team2'])]
    return args


def send_score_correction(cmd, cout, tournament_data, file_id, bridge_exe):
    """Encode and send one outbox command into AES over the live connection.
    Returns (status, detail, entry_obj): 'applied' (sent, no local error),
    'rejected' (bridge validation failed — malformed input, don't retry
    as-is), or 'failed' (transient — AES not connected yet, subprocess
    timeout, fileId not yet known — safe to retry). entry_obj is only set on
    'applied' — it's the same {'values': [...]} shape decode_remote_entry
    would produce, built from the args we just sent, for the caller to feed
    straight to push_delta(). AES never echoes a write-back to the connection
    that sent it (only to *other* connected clients), so nothing will show up
    on cin for this correction — the caller must push the delta itself."""
    if not bridge_exe:
        return 'failed', 'AESBridge.exe not available', None
    if not file_id:
        return 'failed', 'fileId not yet captured — waiting for first EventUpdate', None
    if cmd.get('clear'):
        # Only Relay hosting clears a result (the dashboard offers it only then); a live AES has no tested way to take one.
        return 'rejected', 'clearing a score works only while Relay Sync hosts the event', None
    try:
        args = _merge_for_encode(cmd, tournament_data, file_id)
    except Exception as e:
        return 'rejected', f'bad outbox command: {e}', None

    out_path = os.path.join(SCRIPT_DIR, 'remote_entry_out.bin')
    try:
        r = subprocess.run(
            [bridge_exe, '--encode-remote', out_path] + args,
            capture_output=True, text=True, timeout=5
        )
        if r.returncode != 0:
            return 'rejected', r.stderr.strip()[:200], None
        with open(out_path, 'rb') as f:
            payload = f.read()
        cout.send(NCC_OBJECT, CMD_REMOTE_ENTRY_UPDATE, payload)
        # Reinsert the RemoteEntryUpdateType.MatchData discriminator (33281) at
        # index 1 — args has no slot for it (--encode-remote doesn't need it),
        # but push_delta's vals[2]/[3]/[6:] indexing assumes the full wire shape.
        vals = [args[0], '33281'] + args[1:]
        entry_obj = {'values': vals}
        return 'applied', None, entry_obj
    except Exception as e:
        return 'failed', str(e), None


class FinishRejected(Exception):
    """A finish_ranks command that would fail in AES as-is - acked 'rejected'."""


def _find_play(tournament_data, play_id):
    """The cached pool or bracket with this PlayID: ('pool'|'bracket', dict) or (None, None)."""
    for p in (tournament_data or {}).get('pools', []):
        if p.get('poolId') == play_id:
            return 'pool', p
    for b in (tournament_data or {}).get('brackets', []):
        if b.get('bracketId') == play_id:
            return 'bracket', b
    return None, None


def _merge_finish_ranks(cmd, tournament_data):
    """Merge a finish_ranks command with the play's current cached ranks (kept live
    by incoming FinishData updates), so only the targeted teams change. Returns
    (kind, play, current, final): per-slot rank lists in Play._Teams order, before
    and after. Raises FinishRejected for a command AES would throw on part-way (a
    rank another team holds) or one that changes an existing, different rank
    without `overwrite`; LookupError while the play isn't cached yet (transient)."""
    play_id = int(cmd['playId'])
    kind, play = _find_play(tournament_data, play_id)
    if not play:
        raise LookupError(f'play {play_id} not in the last full update yet')
    if kind == 'bracket' and play.get('isPlayoff'):
        raise FinishRejected("AES doesn't allow finishes on a pool's playoff bracket")
    tas = play.get('teamAssignments') or []
    if not tas:
        raise LookupError(f'play {play_id} has no team slots cached')

    current = [ta.get('finishRank') for ta in tas]
    final = list(current)
    overwrite = bool(cmd.get('overwrite'))
    changes = cmd.get('finishRanks') or []
    if not changes:
        raise FinishRejected('no finish ranks in the command')
    for ch in changes:
        # rank null = clear that team's rank (a blank FinishData slot, which AES's
        # UpdateWithRemoteEntryData turns into FinishRank = null). A clear is always
        # an explicit request, so it needs no `overwrite`.
        tn = int(ch['teamNumber'])
        rank = None if ch.get('rank') is None else int(ch['rank'])
        if tn < 0 or tn >= len(tas):
            raise FinishRejected(f'team #{tn} is not a slot in this play')
        name = ch.get('name')
        slot_name = _strip_seed(tas[tn].get('team') or '')
        if name and slot_name.lower() != _strip_seed(name).lower():
            raise FinishRejected(f'team #{tn} is {slot_name or "empty"} in AES, not {name} - refresh and try again')
        if rank is None:
            final[tn] = None
            continue
        if rank < 1 or rank > len(tas):
            raise FinishRejected(f'rank {rank} is outside 1-{len(tas)}')
        if current[tn] is not None and current[tn] != rank and not overwrite:
            raise FinishRejected(f'{slot_name} already has rank {current[tn]} in AES')
        final[tn] = rank
    seen = {}
    for i, rank in enumerate(final):
        if rank is None:
            continue
        if rank in seen:
            a = _strip_seed(tas[seen[rank]].get('team') or '') or f'team #{seen[rank]}'
            b = _strip_seed(tas[i].get('team') or '') or f'team #{i}'
            raise FinishRejected(f'rank {rank} would be held by both {a} and {b}')
        seen[rank] = i
    return kind, play, current, final


def _finish_steps(current, final):
    """The FinishData writes to send. AES assigns ranks slot by slot and throws the
    moment one slot takes a rank another slot still holds, so a reorder of ranks
    AES already has (a swap - only possible with `overwrite`) goes out as two
    writes: first clear every changed slot, then set the final ranks."""
    state = list(current)
    for i, rank in enumerate(final):
        if rank is not None and rank != state[i] and any(r == rank for j, r in enumerate(state) if j != i):
            cleared = [current[k] if final[k] == current[k] else None for k in range(len(current))]
            return [cleared, final]
        state[i] = rank
    return [final]


def _finish_vals(file_id, play_id, ranks):
    """A FinishData payload as decode_remote_entry would return its values."""
    return [file_id, REMOTE_FINISH_DATA, str(play_id)] + ['' if r is None else str(r) for r in ranks]


def send_finish_ranks(cmd, cout, tournament_data, file_id, bridge_exe):
    """Encode and send one finish_ranks outbox command into AES as FinishData
    (33282). Returns (status, detail, vals) like send_score_correction, with vals
    the final [fileId, '33282', playId, rank per slot] - the caller applies it to
    the cache and re-pushes the play, since AES won't echo it back to us."""
    if not bridge_exe:
        return 'failed', 'AESBridge.exe not available', None
    if not file_id:
        return 'failed', 'fileId not yet captured - waiting for first EventUpdate', None
    try:
        _kind, _play, current, final = _merge_finish_ranks(cmd, tournament_data)
    except FinishRejected as e:
        return 'rejected', str(e), None
    except LookupError as e:
        return 'failed', str(e), None
    except (KeyError, TypeError, ValueError) as e:
        return 'rejected', f'bad outbox command: {e}', None
    if final == current:
        # Already what AES has - nothing to send, but still re-push so the dashboard catches up.
        return 'applied', 'AES already had these finishes', _finish_vals(file_id, cmd['playId'], final)

    out_path = os.path.join(SCRIPT_DIR, 'finish_data_out.bin')
    try:
        for step in _finish_steps(current, final):
            r = subprocess.run(
                [bridge_exe, '--encode-finish', out_path, file_id, str(cmd['playId'])]
                + ['-' if rank is None else str(rank) for rank in step],
                capture_output=True, text=True, timeout=5
            )
            if r.returncode != 0:
                return 'rejected', r.stderr.strip()[:200], None
            with open(out_path, 'rb') as f:
                payload = f.read()
            cout.send(NCC_OBJECT, CMD_REMOTE_ENTRY_UPDATE, payload)
        return 'applied', None, _finish_vals(file_id, cmd['playId'], final)
    except Exception as e:
        return 'failed', str(e), None


def _ack_outbox(base_url, ingest_key, timeout, cmd_id, status, detail, cf_headers=None):
    """POST the apply result back to the dashboard. Runs in a daemon thread,
    like the delta/snapshot pushes."""
    url = base_url.rstrip('/') + f'/outbox/{cmd_id}/ack'
    _post(url, {'status': status, 'detail': detail}, ingest_key, timeout, f'outbox-ack({cmd_id})', cf_headers)

# ── Dashboard push ─────────────────────────────────────────────────────────────

SNAPSHOT_INTERVAL = 180  # seconds between full snapshot POSTs

def _post(url, payload_obj, ingest_key, timeout, label, cf_headers=None):
    """Serialize and POST a payload; log result. Runs in a daemon thread (or inline, see push_snapshot's sync).
    Returns True on a 200."""
    try:
        payload = json.dumps(payload_obj).encode('utf-8')
        headers = {
            'Content-Type':   'application/json',
            'Content-Length': str(len(payload)),
            'User-Agent':     'aes-sync-connector/1.0',
        }
        if ingest_key:
            headers['Authorization'] = f'Bearer {ingest_key}'
        if cf_headers:
            headers.update(cf_headers)
        req = urllib.request.Request(
            url,
            data    = payload,
            method  = 'POST',
            headers = headers,
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            if resp.status == 200:
                log(f"{label} OK (200)")
                return True
            log(f"{label} returned {resp.status}")
    except urllib.error.HTTPError as e:
        log(f"{label} HTTP {e.code}: {e.reason}")
    except urllib.error.URLError as e:
        log(f"{label} failed: {e.reason}")
    except Exception as e:
        log(f"{label} exception: {e}")
    return False


def _eastern_naive(iso_str):
    """A match time from the bridge as the dashboard takes it: "YYYY-MM-DDTHH:MM:SS", no offset.

    The bridge writes the schedule file's clock reading with no offset. That is the venue's local time as entered on
    AES's court grid, and what the dashboard expects in the field it calls Eastern, so it passes through unchanged:
    this computer's time zone must never matter. Only a time with "Z" or an offset is converted, to Eastern."""
    try:
        import datetime as _dt
        dt = _dt.datetime.fromisoformat(iso_str.replace('Z', '+00:00'))
        if dt.tzinfo is None:
            # astimezone() would read it as this computer's local time.
            return dt.strftime('%Y-%m-%dT%H:%M:%S')
        # Convert to Eastern — use zoneinfo (Python 3.9+) or fall back to fixed offset
        try:
            from zoneinfo import ZoneInfo
            eastern = dt.astimezone(ZoneInfo('America/New_York'))
        except ImportError:
            # Fixed -5 fallback (no DST awareness — acceptable degradation)
            eastern = dt + _dt.timedelta(hours=-5)
        return eastern.strftime('%Y-%m-%dT%H:%M:%S')
    except Exception:
        return iso_str  # pass through unchanged if parsing fails


def _match_payload(m):
    """Map a tournament_data.json match dict to the ingest API match shape."""
    return {
        'matchId':   m.get('matchId'),
        'playId':    m.get('playId'),
        'division':  m.get('divisionName', ''),
        'courtId':   m.get('courtId'),
        'courtName': m.get('courtName', ''),
        'startTime': _eastern_naive(m.get('startTime', '')),
        'endTime':   _eastern_naive(m.get('endTime', '')),
        'team1':     m.get('team1', ''),
        'team2':     m.get('team2', ''),
        # AES team code per side, null while the side is still a slot ("Winner of ...").
        'team1Code': m.get('team1Code'),
        'team2Code': m.get('team2Code'),
        'workTeam':  m.get('workTeam') or None,
        # AES's Match.CompleteShortName ("R3G1AM1"), which the bridge calls shortName.
        'completeShortName': m.get('shortName') or None,
        'hasResult': bool(m.get('decided')),
        'sets':      [{'ft': s['team1'], 'st': s['team2']} for s in m.get('sets', [])],
    }


def _strip_seed(name):
    return re.sub(r'\s+\([A-Z]{1,3}\)$', '', name or '').strip()


def _server_safe_key(event_id, manual_addition, event_name):
    """Derive AES's web API event ID string (e.g. 'PTAwMDAwNDUwMzE90') from the
    numeric eventId. Verified against gavin-aes-scripts sample data:
    eventId 45031, manual_addition=False -> 'PTAwMDAwNDUwMzE90'.
    Manually added events encode the name with every non-alphanumeric character
    replaced by '_' (not dropped): '2026 Shoreline Showdown - JV & Freshman' ->
    'MjAyNl9TaG9yZWxpbmVfU2hvd2Rvd25fX19KVl9fX0ZyZXNobWFu0', matching AES."""
    if manual_addition:
        token = ''.join(ch if ch.isalnum() else '_' for ch in (event_name or ''))
    else:
        token = f'={event_id:010d}='
    data = token.encode('utf-8')
    b64 = base64.b64encode(data).decode('ascii')
    length = len(b64)
    while length > 0 and b64[length - 1] == '=':
        length -= 1
    chars = []
    for i in range(length):
        c = b64[i]
        chars.append('-' if c == '+' else '_' if c == '/' else c)
    chars.append(chr(48 + len(b64) - length))
    return ''.join(chars)


def _event_id_key(tournament_data):
    """Compute aesEventIdKey from a tournament_data.json dict, or None if unavailable."""
    event_info = tournament_data.get('event', {}) if tournament_data else {}
    event_id = event_info.get('eventId')
    if event_id is None:
        return None
    return _server_safe_key(event_id, event_info.get('manualAddition', False), event_info.get('name', ''))


def _build_play_items(tournament_data, division_code):
    """Flatten one division's pools + brackets into a list tagged by type, each
    with a stable unique id (poolId/bracketId) — mirrors build_items() in
    aes_gold_contention.py."""
    items = []
    for p in tournament_data.get('pools', []):
        if p.get('divisionCode') == division_code:
            items.append({'type': 'pool', 'id': p.get('poolId'),
                          'roundIndex': p.get('roundIndex'),
                          'teamAssignments': p.get('teamAssignments', [])})
    for b in tournament_data.get('brackets', []):
        if b.get('divisionCode') == division_code:
            items.append({'type': 'bracket', 'id': b.get('bracketId'),
                          'roundIndex': b.get('roundIndex'),
                          'teamAssignments': b.get('teamAssignments', [])})
    return items


def _find_dest_play(items, max_round, seed, from_round):
    """Forward search: the play in the nearest later round whose teamAssignment
    has this seed as its entrySeed. Skips rounds that don't touch the seed."""
    r = from_round + 1
    while r <= max_round:
        for it in items:
            if it['roundIndex'] == r:
                for ta in it['teamAssignments']:
                    if ta.get('entrySeed') == seed:
                        return it
        r += 1
    return None


def _find_source_play(items, seed, from_round):
    """Backward search: the play in the nearest earlier round that could
    produce this seed as one of its own exits. Searches entrySeed, not
    exitSeed: a play's own exitSeed multiset is always the same set of values
    as its own entrySeed multiset (barring reseeds, out of scope here) — AES
    redistributes the same seed numbers it received among its own finishers
    once standings are known, never introduces new ones. entrySeed is
    structural (assigned when the bracket/schedule is built) and available
    before any match in that play is decided, unlike exitSeed (which requires
    finish rank, i.e. the play to have actually been played). Verified
    against real data: pool -60263's entrySeeds [14,49,76,111] and exitSeeds
    [14,76,49,111] are the same set, just permuted across physical teams.
    Skips rounds that don't touch the seed (AES's pass-through rule)."""
    r = from_round - 1
    while r >= 0:
        for it in items:
            if it['roundIndex'] == r:
                for ta in it['teamAssignments']:
                    if ta.get('entrySeed') == seed:
                        return it
        r -= 1
    return None


def _find_gold_bracket_id(tournament_data, division_code):
    """Returns the bracketId whose winner is this division's overall #1
    finisher, or None if it can't be determined (mirrors find_gold_bracket()
    in aes_gold_contention.py)."""
    division = next((dv for dv in tournament_data.get('divisions', [])
                      if dv.get('divisionCode') == division_code), None)
    if division is None:
        return None
    fp1 = next((fp for fp in division.get('finalPlaces', [])
                 if fp.get('absoluteRank') == 1), None)
    if fp1 is None or not fp1.get('team'):
        return None

    text = fp1['team']
    m = re.match(r'(Winner|Loser) of (\S+)', text)
    if m:
        match_shortname = m.group(2)
        for b in tournament_data.get('brackets', []):
            if b.get('divisionCode') == division_code:
                for root in b.get('roots', []):
                    if (root.get('match') or {}).get('shortName') == match_shortname:
                        return b.get('bracketId')
        return None

    # Tournament already finished — team is resolved to a real name. Find the
    # bracket whose root match's decided winner is that team.
    for b in tournament_data.get('brackets', []):
        if b.get('divisionCode') == division_code:
            for root in b.get('roots', []):
                match = root.get('match') or {}
                if match.get('decided'):
                    winner = match.get('team1') if match.get('firstTeamWon') else match.get('team2')
                    if winner == text:
                        return b.get('bracketId')
    return None


def _build_gold_ancestors(items, gold_item):
    """Backward BFS from Gold: a play is a gold ancestor if at least one of
    its teamAssignments' entrySeed traces back to it from a later ancestor."""
    ids_seen = {gold_item['id']}
    frontier = [gold_item]
    while frontier:
        nxt = []
        for play in frontier:
            for ta in play['teamAssignments']:
                seed = ta.get('entrySeed')
                if seed is None:
                    continue
                src = _find_source_play(items, seed, play['roundIndex'])
                if src and src['id'] not in ids_seen:
                    ids_seen.add(src['id'])
                    nxt.append(src)
        frontier = nxt
    return ids_seen


def _compute_gold_spots(tournament_data):
    """Returns {poolId: goldSpotsCount} — for each pool, how many of its
    finishers are structurally still in contention for the division's gold
    bracket (their next-round destination play is an ancestor of Gold).
    Ported from the validated aes_gold_contention.py diagnostic — see
    gold_contention_model.md in project memory. NOT a per-division constant:
    a 4-team pool can have 0-4 teams still in contention depending on round
    and how AES's own bracket structure was built.

    Uses each finisher slot's entrySeed (the seed the pool itself received),
    not exitSeed (the seed a specific physical team is assigned once
    standings are final) — a pool's own exitSeed multiset is always the same
    set of values as its own entrySeed multiset (barring reseeds), so
    entrySeed gives the identical count while also being structural: known
    as soon as the bracket/schedule is built, not only after the pool is
    played. A first version used exitSeed and returned 0 (not null) for
    every pool in a freshly-started event, because none of that event's
    exitSeeds were assigned yet — Adam caught this in production."""
    result = {}
    for div in tournament_data.get('divisions', []):
        code = div.get('divisionCode')
        items = _build_play_items(tournament_data, code)
        if not items:
            continue
        round_indexes = [it['roundIndex'] for it in items if it['roundIndex'] is not None]
        if not round_indexes:
            continue
        max_round = max(round_indexes)

        gold_id = _find_gold_bracket_id(tournament_data, code)
        if gold_id is None:
            continue
        gold_item = next((it for it in items if it['type'] == 'bracket' and it['id'] == gold_id), None)
        if gold_item is None:
            continue

        gold_ancestors = _build_gold_ancestors(items, gold_item)

        for it in items:
            if it['type'] != 'pool':
                continue
            in_contention = 0
            resolved = False  # True once at least one finisher slot has a known seed
            for ta in it['teamAssignments']:
                seed = ta.get('entrySeed')
                if seed is None:
                    continue
                resolved = True
                dest = _find_dest_play(items, max_round, seed, it['roundIndex'])
                if dest and dest['id'] in gold_ancestors:
                    in_contention += 1
            # A pool with no entrySeed at all yet (e.g. a later-round bracket slot
            # AES hasn't structurally seeded yet) stays unset -> null downstream,
            # not 0 — 0 means "confirmed nobody from this pool advances."
            if resolved:
                result[it['id']] = in_contention
    return result


def _next_match_fields(ta):
    """The finishing position a pool/bracket slot stands for (its entry-seed rank) and where that position
    plays and works next, AES's own pool-sheet "Future Matches" (bridge AppendNextMatchFields). Always
    sent, null (False) where AES has none; positionExitSeed is the position's seed into the next round."""
    return {
        'position':          ta.get('position'),
        'positionExitSeed':  ta.get('positionExitSeed'),
        'nextMatchId':       ta.get('nextMatchId'),
        'nextWorkMatchId':   ta.get('nextWorkMatchId'),
        'nextPendingReseed': bool(ta.get('nextPendingReseed')),
    }


def _pool_payload(p, gold_spots_map=None):
    """Map a tournament_data.json pool dict to the ingest API pool shape."""
    standings = p.get('standings', [])
    # teamAssignments carries AES's real exitSeed per team (null until AES has
    # officially finalized the pool's standings in Scheduler) — keyed by the
    # same raw TeamText used in standings[].team, so a direct name match joins
    # them. Not derived/guessed here; passed through only once AES reports it.
    exit_seed_by_team = {
        ta.get('team'): ta.get('exitSeed')
        for ta in p.get('teamAssignments', [])
        if ta.get('team')
    }
    # teamNumber (AES's 0-based Play._Teams index - FinishData's order) and entrySeed let the dashboard
    # write finishes back (finish_ranks outbox command, dashboard ADR-016).
    slot_by_team = {ta.get('team'): ta for ta in p.get('teamAssignments', []) if ta.get('team')}
    teams = []
    for st in standings:
        pts_against = st.get('ptsAgainst', 0)
        pts_for     = st.get('ptsFor', 0)
        ratio = round(pts_for / pts_against, 4) if pts_against else None
        raw_name = st.get('team', '')
        teams.append({
            'name':        _strip_seed(raw_name),
            'matchesWon':  st.get('wins', 0),
            'matchesLost': st.get('losses', 0),
            'setsWon':     st.get('setsWon', 0),
            'setsLost':    st.get('setsLost', 0),
            'pointRatio':  ratio,
            'finishRank':  st.get('finishRank'),
            'exitSeed':    exit_seed_by_team.get(raw_name),
            'teamNumber':  (slot_by_team.get(raw_name) or {}).get('teamNumber'),
            'entrySeed':   (slot_by_team.get(raw_name) or {}).get('entrySeed'),
            # AES team code, null for a slot ("Pending Reseed (92)") - always sent, never omitted.
            'teamCode':    (slot_by_team.get(raw_name) or {}).get('teamCode'),
            # The team's club + region abbreviation (public results clubs list), null for a slot or no club.
            'club':        (slot_by_team.get(raw_name) or {}).get('club'),
            'clubRegion':  (slot_by_team.get(raw_name) or {}).get('clubRegion'),
            **_next_match_fields(slot_by_team.get(raw_name) or {}),
        })
    courts = p.get('courts') or []
    first_court = courts[0] if courts else {}
    return {
        'playId':          p.get('poolId'),
        'division':        p.get('divisionName', ''),
        'divisionId':      p.get('divisionId'),
        'name':            p.get('name', ''),
        'shortName':       p.get('fullShortName') or p.get('shortName', ''),
        'courtId':         first_court.get('courtId'),
        'courtName':       first_court.get('name', ''),
        'courts':          courts,
        'date':            p.get('date', ''),
        'goldSpotsCount':  (gold_spots_map or {}).get(p.get('poolId')),
        'matchFormat':     p.get('matchFormat', ''),
        'typeOfMatches':   p.get('typeOfMatches'),
        'setCount':        p.get('setCount'),
        'pointsToWinNormalSet':   p.get('pointsToWinNormalSet'),
        'pointsToWinDecidingSet': p.get('pointsToWinDecidingSet'),
        'teams':           teams,
    }


def push_delta(entry_obj, tournament_data, observed_at, base_url, ingest_key, timeout, cf_headers=None):
    """POST a single score delta to /api/ingest/delta.

    observed_at: tz-aware datetime of when the connector read this change from AES (the
    update arrived off the socket, or the write-back was sent) — NOT when this POST goes
    out. Deltas post on their own threads and can land out of order; the dashboard orders
    them by this value. Required, so no delta can go out without it."""
    if not base_url or not entry_obj:
        return
    vals = entry_obj.get('values') or []
    if len(vals) < 4:
        return

    try:    match_id = int(vals[2])
    except: return

    outcome_code = str(vals[3]) if vals[3] is not None else '0'
    outcome_map  = {'1': 'FirstTeamWon', '2': 'SecondTeamWon', '3': 'Tie',
                    '4': 'FirstTeamForfeit', '5': 'SecondTeamForfeit'}

    set_scores = []
    i = 6
    while i + 1 < len(vals):
        try: set_scores.append({'ft': int(vals[i]), 'st': int(vals[i+1])})
        except: pass
        i += 2

    if not set_scores and outcome_code != '0':
        return  # winner-only delta (no scores entered yet) — wait for the complete one

    # Look up match info from the current snapshot for division/court/times/teams
    match_info = {}
    if tournament_data:
        for m in tournament_data.get('matches', []):
            if m.get('matchId') == match_id:
                match_info = m
                break
        if not match_info:
            log(f"WARNING: delta for matchId={match_id} not found in snapshot — bridge may have failed on last EventUpdate")

    event_info = tournament_data.get('event', {}) if tournament_data else {}
    event_id = str(event_info['eventId']) if event_info.get('eventId') is not None else ''

    payload = {
        'aesEventId':    event_id,
        'aesEventIdKey': _event_id_key(tournament_data),
        'observedAt':    _utc_iso_ms(observed_at),
        'match': {
            'matchId':   match_id,
            'playId':    match_info.get('playId'),
            'division':  match_info.get('divisionName', ''),
            'courtId':   match_info.get('courtId'),
            'courtName': match_info.get('courtName', ''),
            'startTime': _eastern_naive(match_info.get('startTime', '')),
            'endTime':   _eastern_naive(match_info.get('endTime', '')),
            'team1':     match_info.get('team1', ''),
            'team2':     match_info.get('team2', ''),
            'workTeam':  match_info.get('workTeam') or None,
            'completeShortName': match_info.get('shortName') or None,
            'hasResult': outcome_code in ('1', '2', '3', '4', '5'),
            'sets':      set_scores,
            'outcome':   outcome_map.get(outcome_code, 'Undecided'),
        },
    }
    if match_info:
        # Only with the match found: a null code means "slot" to the dashboard, an omitted one "unknown".
        payload['match']['team1Code'] = match_info.get('team1Code')
        payload['match']['team2Code'] = match_info.get('team2Code')
    url = base_url.rstrip('/') + '/delta'
    # print(f"\n  ── Delta payload ──\n{json.dumps(payload, indent=2)}\n")
    threading.Thread(target=_post, args=(url, payload, ingest_key, timeout, 'delta', cf_headers), daemon=True).start()


def _bracket_node_payload(node):
    """Map a tournament_data.json bracket roots[]/topSource/bottomSource node to the
    ingest API bracket match-node shape. Recurses through the full tree (not just
    final + semis) since the bracket-tree flyout UI needs every round's wiring."""
    if not node:
        return None
    m = node.get('match') or {}
    outcome = m.get('outcome', 'Undecided')
    return {
        'matchId':            m.get('matchId'),
        'matchName':          m.get('fullName', ''),
        # Position in the bracket's match list; AES's scoresheet prints it as "Match #N".
        'matchNumber':        m.get('number') or None,
        'firstTeam':          m.get('team1', ''),
        'secondTeam':         m.get('team2', ''),
        'firstTeamWon':       bool(m.get('firstTeamWon')),
        'secondTeamWon':      outcome == 'SecondTeamWon',
        'court':              m.get('courtName', ''),
        'scheduledStartTime': _eastern_naive(m.get('startTime', '')),
        'topSource':          _bracket_node_payload(node.get('topSource')),
        'bottomSource':       _bracket_node_payload(node.get('bottomSource')),
    }


def _bracket_payload(b):
    """Map a tournament_data.json bracket dict to the ingest API brackets[] shape.
    Returns None (caller skips) for pool-owned tiebreaker brackets (isPlayoff —
    see IsFromPlayoffBracket in bridge/CLAUDE.md, these aren't real divisional
    brackets) and for brackets AES hasn't seeded yet (no root match)."""
    if b.get('isPlayoff'):
        return None
    roots = b.get('roots') or []
    if not roots or not roots[0].get('match'):
        return None
    root = _bracket_node_payload(roots[0])
    return {
        'division':         b.get('divisionName', ''),
        'date':             (root.get('scheduledStartTime') or '').split('T')[0],
        'bracketFullName':  b.get('fullName') or b.get('name', ''),
        'bracketShortName': b.get('shortName') or b.get('name', ''),
        # Round-prefixed, e.g. "R1XO2" (vs bare "XO2") - what AES prints as Pool/Bracket on scoresheets.
        'bracketFullShortName': b.get('fullShortName') or '',
        'matchFormat':      b.get('matchFormat', ''),
        'typeOfMatches':    b.get('typeOfMatches'),
        'setCount':         b.get('setCount'),
        'pointsToWinNormalSet':   b.get('pointsToWinNormalSet'),
        'pointsToWinDecidingSet': b.get('pointsToWinDecidingSet'),
        'root':             root,
        # AES's other roots (Roots[1..]): 3rd-place / consolation matches. The dashboard uses them only for
        # labels ("Match 10") and scoring format, never to wire sources.
        'consolationRoots': [p for p in (_bracket_node_payload(r) for r in roots[1:] if r.get('match')) if p],
        # Every match's two bracket lines and sides, for ranking finishes the way AES does
        # (dashboard docs/reference/ingest-api.md, "Snapshot - Bracket Line Match Fields").
        'matches':          b.get('matches') or [],
        # Standings for the dashboard's finalize cards: finishRank stays null
        # until staff finalize the bracket in Scheduler (docs/BRACKET_STANDINGS_PUSH.md).
        'playId':           b.get('bracketId'),
        # teamNumber/entrySeed: for writing finishes back (finish_ranks, dashboard ADR-016).
        'teams':            [{'name': _strip_seed(ta.get('team') or ''), 'finishRank': ta.get('finishRank'),
                              'teamNumber': ta.get('teamNumber'), 'entrySeed': ta.get('entrySeed'),
                              'teamCode': ta.get('teamCode'),
                              'club': ta.get('club'), 'clubRegion': ta.get('clubRegion'),
                              **_next_match_fields(ta)}
                             for ta in (b.get('teamAssignments') or []) if ta.get('team')],
    }


def _division_payload(d):
    """Map a tournament_data.json division to the ingest API divisions[] shape: AES's
    Division.FinalPlaces, the division's final standings as designed in the scheduler.
    `division` is the same DescriptionAlias string matches[]/pools[] send."""
    return {
        'division':    d.get('divisionName', ''),
        'divisionId':  d.get('divisionId'),
        'finalPlaces': [{
            'absoluteRank': fp.get('absoluteRank'),
            'overallRank':  fp.get('overallRank'),
            'groupName':    fp.get('groupName') or '',
            'groupRank':    fp.get('groupRank'),
            'seed':         fp.get('seed'),
            'team':         fp.get('team') or '',
            'teamCode':     fp.get('teamCode'),  # null while the place is still a slot
        } for fp in sorted(d.get('finalPlaces') or [], key=lambda fp: fp.get('absoluteRank') or 0)],
    }


def _utc_iso_ms(dt):
    """UTC datetime → 'YYYY-MM-DDTHH:MM:SS.mmmZ'. Shared by snapshotTime and the
    /pool push's observedAt — the dashboard orders standings writes by these, so
    both must come from the same clock at the same precision."""
    return dt.astimezone(datetime.timezone.utc).strftime('%Y-%m-%dT%H:%M:%S.') + f'{dt.microsecond // 1000:03d}Z'


def _pool_signature(pool_payload):
    """Stable fingerprint of just the standings-relevant fields of a _pool_payload()
    dict. Deliberately excludes date/courts/format fields so cosmetic churn there
    doesn't trigger a /pool push."""
    return json.dumps({'teams': pool_payload.get('teams'),
                       'goldSpotsCount': pool_payload.get('goldSpotsCount')}, sort_keys=True)


def _bracket_signature(bracket_payload):
    """Fingerprint of a _bracket_payload() dict's team list — the only part the
    /bracket push is for, so tree/time churn doesn't trigger a push."""
    return json.dumps(bracket_payload.get('teams'), sort_keys=True)


def push_snapshot(tournament_data, base_url, ingest_key, timeout, cf_headers=None, allow_writeback=False,
                  now=None, gold_spots_map=None, sync=False):
    """POST full tournament state to /api/ingest/snapshot. Returns the (pools[],
    brackets[]) payloads it sent (so the caller can baseline per-pool/per-bracket
    change detection), or None if nothing was sent."""
    if not base_url or not tournament_data:
        return None
    event_id = str(tournament_data['event']['eventId'])
    brackets = [bp for b in tournament_data.get('brackets', [])
                if (bp := _bracket_payload(b)) is not None]
    if gold_spots_map is None:
        gold_spots_map = _compute_gold_spots(tournament_data)
    now = now or datetime.datetime.now(datetime.timezone.utc)
    pools = [_pool_payload(p, gold_spots_map) for p in tournament_data.get('pools', [])]
    payload = {
        'aesEventId':    event_id,
        'aesEventIdKey': _event_id_key(tournament_data),
        'writebackEnabled': allow_writeback,
        'capabilities':  list(CAPABILITIES),
        'snapshotTime':  _utc_iso_ms(now),
        'matches':       [_match_payload(m) for m in tournament_data.get('matches', [])],
        'pools':         pools,
        'brackets':      brackets,
        'divisions':     [_division_payload(d) for d in tournament_data.get('divisions', [])],
        # Every court in the file, with or without matches, so the dashboard shows empty courts (and the move editor
        # can target one); it otherwise only learns a court from its matches.
        'courts':        [{'courtId': c['courtId'], 'name': c['name']} for c in tournament_data.get('courts', [])
                          if isinstance(c.get('courtId'), int) and c.get('name')],
    }
    if isinstance(tournament_data.get('reseeds'), list):
        # Each round with reseeds, from AES's model (bridge ReseedFeed.cs): the dashboard's Reseeds screen. Team names,
        # clubs and regions only, as the pools already carry; no person.
        payload['reseeds'] = tournament_data['reseeds']
    url = base_url.rstrip('/') + '/snapshot'
    if sync:  # Relay hosting: the snapshot must land before the batch's commands are acked
        _post(url, payload, ingest_key, timeout, 'snapshot', cf_headers)
    else:
        threading.Thread(target=_post, args=(url, payload, ingest_key, timeout, 'snapshot', cf_headers), daemon=True).start()
    return pools, brackets


def _apply_finish_data(tournament_data, vals):
    """Apply a RemoteEntryUpdateType.FinishData payload — [fileId, '33282', playId,
    rank per team in Play.Teams order ('' = unset)] — to tournament_data's cached
    pool in place, mirroring SchedulerFile.UpdateWithRemoteEntryData. Returns the
    patched pool dict, or None if it doesn't match a known pool.

    AES sends this the moment a director sets/clears pool standings, but only
    pushes the full SchedulerFile on its fixed 2-minute timer
    (NetworkControl.UpdateThread, not on UI edits) — this is what lets /pool
    reflect a standings change immediately. exitSeed is recomputed with AES's
    own ExitSeedIgnoringReseed rule (sorted entry seeds[finishRank-1]); if the
    pool has any reseedSeed set, AES may use that instead, so exitSeed is left
    null until the next full update brings the real value."""
    if not tournament_data or len(vals) < 3:
        return None
    try:    play_id = int(vals[2])
    except: return None
    pool = next((p for p in tournament_data.get('pools', []) if p.get('poolId') == play_id), None)
    if not pool:
        return None
    tas = pool.get('teamAssignments') or []
    ranks = vals[3:]
    if len(ranks) != len(tas):
        return None  # AES ignores a length mismatch too
    parsed = []
    for r in ranks:
        try:    parsed.append(int(r))
        except: parsed.append(None)
    sorted_seeds = sorted(ta['entrySeed'] for ta in tas if ta.get('entrySeed') is not None)
    reseeded = any(ta.get('reseedSeed') is not None for ta in tas)
    rank_by_team = {}
    for ta, rank in zip(tas, parsed):
        ta['finishRank'] = rank
        if reseeded or not rank or rank > len(sorted_seeds):
            ta['exitSeed'] = None
        else:
            ta['exitSeed'] = sorted_seeds[rank - 1]
        if ta.get('team'):
            rank_by_team[ta['team']] = rank
    for st in pool.get('standings', []):
        if st.get('team') in rank_by_team:
            st['finishRank'] = rank_by_team[st['team']]
    return pool


def _apply_bracket_finish_data(tournament_data, vals):
    """FinishData counterpart of _apply_finish_data() for brackets — AES's
    UpdateWithRemoteEntryData sets FinishRank on any Play, not just pools.
    Patches the cached bracket's teamAssignments[].finishRank in place and
    returns the bracket dict, or None if it doesn't match a known bracket."""
    if not tournament_data or len(vals) < 3:
        return None
    try:    play_id = int(vals[2])
    except: return None
    bracket = next((b for b in tournament_data.get('brackets', []) if b.get('bracketId') == play_id), None)
    if not bracket:
        return None
    tas = bracket.get('teamAssignments') or []
    ranks = vals[3:]
    if len(ranks) != len(tas):
        return None  # AES ignores a length mismatch too
    for ta, r in zip(tas, ranks):
        try:    ta['finishRank'] = int(r)
        except: ta['finishRank'] = None
    return bracket


def _apply_match_data(tournament_data, vals):
    """Apply a RemoteEntryUpdateType.MatchData payload — [fileId, '33281', matchId,
    outcome, workTeamNumber, typeOfWorkTeam, t1, t2, ...] — to tournament_data's
    cached match in place (outcome/decided/firstTeamWon/sets/scoreText), mirroring
    SchedulerFile.UpdateWithRemoteEntryData. Returns the patched match or None."""
    if not tournament_data or len(vals) < 4:
        return None
    try:    match_id = int(vals[2])
    except: return None
    m = next((x for x in tournament_data.get('matches', []) if x.get('matchId') == match_id), None)
    if not m:
        return None
    sets = []
    for i in range(6, len(vals) - 1, 2):
        try:    sets.append({'team1': int(vals[i]), 'team2': int(vals[i + 1])})
        except: pass
    outcome = OUTCOMES.get(str(vals[3]), 'Undecided')
    m['outcome']      = outcome
    m['decided']      = outcome != 'Undecided'
    m['firstTeamWon'] = outcome in ('FirstTeamWon', 'SecondTeamForfeit')   # Match.FirstTeamWon
    m['sets']         = sets
    m['scoreText']    = ', '.join(f"{s['team1']}-{s['team2']}" for s in sets)
    return m


def _recompute_pool_standings(tournament_data, pool_id):
    """Recompute a cached pool's standings[] win/loss/set/point stats in place from
    tournament_data's matches — same rules as the bridge's ComputeStandings()
    (only the pool's own matches, not its tiebreaker bracket's; undecided matches
    don't count; sets need both scores). finishRank is left alone: that's AES's
    own value and only changes via FinishData / the next full update. Returns the
    pool dict or None."""
    pool = next((p for p in (tournament_data or {}).get('pools', []) if p.get('poolId') == pool_id), None)
    if not pool:
        return None
    stats = {st.get('team'): {'wins': 0, 'losses': 0, 'setsWon': 0, 'setsLost': 0, 'ptsFor': 0, 'ptsAgainst': 0}
             for st in pool.get('standings', [])}
    def inc(team, key, by=1):
        if team in stats:
            stats[team][key] += by
    for m in tournament_data.get('matches', []):
        if m.get('playId') != pool_id or m.get('playType') != 'pool' or not m.get('decided'):
            continue
        t1, t2 = m.get('team1'), m.get('team2')
        if m.get('outcome') in ('FirstTeamWon', 'SecondTeamForfeit'):
            inc(t1, 'wins'); inc(t2, 'losses')
        elif m.get('outcome') in ('SecondTeamWon', 'FirstTeamForfeit'):
            inc(t2, 'wins'); inc(t1, 'losses')
        for s in m.get('sets', []):
            s1, s2 = s.get('team1'), s.get('team2')
            if s1 is None or s2 is None:
                continue
            inc(t1, 'ptsFor', s1); inc(t1, 'ptsAgainst', s2)
            inc(t2, 'ptsFor', s2); inc(t2, 'ptsAgainst', s1)
            if s1 > s2:   inc(t1, 'setsWon'); inc(t2, 'setsLost')
            elif s2 > s1: inc(t2, 'setsWon'); inc(t1, 'setsLost')
    for st in pool.get('standings', []):
        st.update(stats.get(st.get('team'), {}))
    return pool


def _push_pool_if_changed(pool, tournament_data, last_sent_pools, observed_at,
                          base_url, ingest_key, timeout, cf_headers=None, gold_spots_map=None):
    """Build one pool's payload and push it if its standings signature differs
    from last_sent_pools (updated in place). Returns the payload if pushed."""
    if gold_spots_map is None:
        gold_spots_map = _compute_gold_spots(tournament_data)
    pp = _pool_payload(pool, gold_spots_map)
    play_id = pp.get('playId')
    if not base_url or play_id is None or not pp.get('teams'):
        return None
    sig = _pool_signature(pp)
    if last_sent_pools.get(play_id) == sig:
        return None
    push_pool(pp, tournament_data, observed_at, base_url, ingest_key, timeout, cf_headers)
    last_sent_pools[play_id] = sig
    return pp


def _push_bracket_if_changed(bracket, tournament_data, last_sent_brackets, observed_at,
                             base_url, ingest_key, timeout, cf_headers=None):
    """Build one bracket's payload and push it if its teams signature differs
    from last_sent_brackets (updated in place). Returns the payload if pushed.
    Playoff (pool tiebreaker) and unseeded brackets have no payload and are skipped."""
    bp = _bracket_payload(bracket)
    if not base_url or not bp or bp.get('playId') is None:
        return None
    sig = _bracket_signature(bp)
    if last_sent_brackets.get(bp['playId']) == sig:
        return None
    push_bracket(bp, tournament_data, observed_at, base_url, ingest_key, timeout, cf_headers)
    last_sent_brackets[bp['playId']] = sig
    return bp


def _apply_score_to_pool(entry_obj, tournament_data):
    """Patch a MatchData entry into the cached match and, if it's a regular pool
    match, recompute that pool's standings. Returns the pool dict or None."""
    m = _apply_match_data(tournament_data, (entry_obj or {}).get('values') or [])
    if not m or m.get('playType') != 'pool':
        return None
    return _recompute_pool_standings(tournament_data, m.get('playId'))


def push_pool(pool_payload, tournament_data, observed_at, base_url, ingest_key, timeout, cf_headers=None):
    """POST one pool's standings to /api/ingest/pool. pool_payload is exactly a
    _pool_payload() dict (same shape as snapshot.pools[]); observed_at is the
    same UTC datetime used for the snapshotTime of this update."""
    if not base_url or not tournament_data or not pool_payload:
        return
    event_id = str(tournament_data['event']['eventId'])
    payload = {
        'aesEventId':    event_id,
        'aesEventIdKey': _event_id_key(tournament_data),
        'observedAt':    _utc_iso_ms(observed_at),
        'pool':          pool_payload,
    }
    url = base_url.rstrip('/') + '/pool'
    label = f"pool({pool_payload.get('playId')})"
    threading.Thread(target=_post, args=(url, payload, ingest_key, timeout, label, cf_headers), daemon=True).start()


def push_bracket(bracket_payload, tournament_data, observed_at, base_url, ingest_key, timeout, cf_headers=None):
    """POST one bracket's standings to /api/ingest/bracket — mirrors push_pool().
    bracket_payload is exactly a _bracket_payload() dict (same shape as
    snapshot.brackets[]); the server only stores its playId + teams from it."""
    if not base_url or not tournament_data or not bracket_payload:
        return
    event_id = str(tournament_data['event']['eventId'])
    payload = {
        'aesEventId':    event_id,
        'aesEventIdKey': _event_id_key(tournament_data),
        'observedAt':    _utc_iso_ms(observed_at),
        'bracket':       bracket_payload,
    }
    url = base_url.rstrip('/') + '/bracket'
    label = f"bracket({bracket_payload.get('playId')})"
    threading.Thread(target=_post, args=(url, payload, ingest_key, timeout, label, cf_headers), daemon=True).start()

# ── Remote entry formatter ─────────────────────────────────────────────────────

def format_remote_entry(obj, tournament_data):
    if not obj: return None
    vals = obj.get('values')
    if not vals or len(vals) < 6:
        return f"  ENTRY  (unexpected format)"

    try: match_id = int(vals[2])
    except: match_id = None

    outcome_code = str(vals[3]) if vals[3] is not None else '0'

    set_scores = []
    i = 6
    while i + 1 < len(vals):
        try: set_scores.append((int(vals[i]), int(vals[i+1])))
        except: pass
        i += 2

    score_text = ', '.join(f"{a}-{b}" for a, b in set_scores)

    match_info = winner = ""
    if match_id and tournament_data:
        for m in tournament_data.get('matches', []):
            if m.get('matchId') == match_id:
                t1, t2   = m.get('team1','?'), m.get('team2','?')
                match_info = f"[{m.get('courtName','?')}] {m.get('shortName','?')}  {t1} vs {t2}"
                if outcome_code == '1':   winner = t1
                elif outcome_code == '2': winner = t2
                elif outcome_code == '4': winner = f"{t2} (forfeit by {t1})"
                elif outcome_code == '5': winner = f"{t1} (forfeit by {t2})"
                break

    if not match_info: match_info = f"matchId={match_id}"
    parts = [match_info]
    if score_text: parts.append(score_text)
    if winner:     parts.append(f"{winner} wins")
    return "  ENTRY  " + "  →  ".join(parts)

# ── Differ ─────────────────────────────────────────────────────────────────────

def diff(prev, curr):
    if not prev or not curr: return []
    changes = []
    pm = {m['matchId']: m for m in prev.get('matches', [])}
    cm = {m['matchId']: m for m in curr.get('matches', [])}
    for mid, m in cm.items():
        p = pm.get(mid)
        if not p: continue
        cs, ps = m.get('scoreText',''), p.get('scoreText','')
        if cs != ps:
            t1, t2 = m.get('team1','?'), m.get('team2','?')
            court  = m.get('courtName','?')
            name   = m.get('shortName','?')
            if m.get('decided'):
                w = t1 if m.get('firstTeamWon') else t2
                changes.append(f"  FINAL  [{court}] {name}  {t1} vs {t2}  →  {cs}  ({w} wins)")
            elif cs:
                changes.append(f"  SCORE  [{court}] {name}  {t1} vs {t2}  →  {cs}")
    return changes

# ── Logging ────────────────────────────────────────────────────────────────────

def ts(): return datetime.datetime.now().strftime('%H:%M:%S')

# While the AES sign-in prompt is open (AesSignIn), log lines wait here instead of printing over it.
_log_lock = threading.Lock()
_log_held = None  # a list while held, else None

def log(msg):
    line = f"  [{ts()}] {msg}"
    with _log_lock:
        if _log_held is not None:
            _log_held.append(line)
            return
    print(line)

def _hold_log(hold):
    global _log_held
    with _log_lock:
        held, _log_held = _log_held, ([] if hold else None)
    for line in (held or []) if not hold else []:
        print(line)

def show_update(data, raw_size, n, changes):
    print(f"\n{'═'*62}")
    print(f"  UPDATE #{n}  {ts()}  —  {raw_size:,} bytes")
    print(f"{'─'*62}")
    if data:
        matches = data.get('matches', [])
        decided = sum(1 for m in matches if m.get('decided'))
        print(f"  Event:   {data['event'].get('name','')}")
        print(f"  Matches: {len(matches)} total  |  {decided} decided  |  {len(matches)-decided} pending")
        if changes:
            print(f"\n  ── Changes ──")
            for c in changes: print(c)
        else:
            print(f"\n  (no score changes vs previous update)")
    print(f"{'─'*62}")


# ── Relay hosting ───────────────────────────────────────────────────
# docs/plans/relay-hosting-plan.md in the dashboard repo (phase 1), ADR-023. With the event's "Host in Relay"
# switch on (Settings screen) and exactly one .vsf in this folder (next to the config file), Relay Sync stops
# connecting to AES and feeds the dashboard from the file instead: it checks the file through the bridge
# (--vsf: format, then the file's AES event key must be this connector key's event), then posts /snapshot from
# it exactly as from AES's push, on start, whenever the file changes, and every SNAPSHOT_INTERVAL. Every
# HOSTING_CHECK_INTERVAL seconds it reports its hosting state to /hosting and reads the switch back. Publishing
# to AES's results site is phase 2 (RelayPublisher, below); there are no edits from the dashboard yet. The file
# never reaches Relay's servers: only its name, format and the state are reported. Anything short of "hosting"
# leaves the AES sync running as before.

HOSTING_CHECK_INTERVAL = 10   # seconds between folder checks / /hosting reports
HOSTING_SETTLE_SECONDS = 2    # a .vsf modified more recently than this is still being written; check next time


RELAY_LATEST_SUFFIX = ' (Relay latest).vsf'  # written next to the dropped file when hosting stops


def relay_latest_name(path):
    """'<file name> (Relay latest).vsf' for a dropped file's path."""
    return os.path.splitext(os.path.basename(path))[0] + RELAY_LATEST_SUFFIX


def find_vsf_files(folder=None):
    """The .vsf files directly in the Relay Sync folder (not data/ or app/), sorted. Skips the
    '(Relay latest).vsf' files Relay Sync writes itself when hosting stops: they are never a second file."""
    folder = folder or _BASE_DIR
    try:
        names = os.listdir(folder)
    except OSError:
        return []
    return sorted(os.path.join(folder, n) for n in names
                  if n.lower().endswith('.vsf') and not n.lower().endswith(RELAY_LATEST_SUFFIX.lower())
                  and os.path.isfile(os.path.join(folder, n)))


def load_vsf(path, bridge_exe):
    """Check and parse a .vsf via AESBridge.exe --vsf. Returns (result, tournament_data or None), where
    result is the bridge's {"ok", "reason", "format", "supported", "error"} line."""
    out_path = os.path.join(DATA_DIR, 'hosted_tournament_data.json')
    try:
        os.remove(out_path)
    except OSError:
        pass
    try:
        r = subprocess.run([bridge_exe, '--vsf', path, out_path], capture_output=True, text=True, timeout=60)
        lines = [l for l in r.stdout.splitlines() if l.strip().startswith('{')]
        result = json.loads(lines[-1]) if lines else None
    except Exception as e:
        return {'ok': False, 'reason': 'load_failed', 'error': f'bridge: {e}'}, None
    if not result:
        return {'ok': False, 'reason': 'load_failed', 'error': (r.stderr.strip() or 'no result from the bridge')[:200]}, None
    if not result.get('ok'):
        return result, None
    try:
        with open(out_path, 'r', encoding='utf-8-sig') as f:
            return result, json.load(f)
    except Exception as e:
        return {'ok': False, 'reason': 'load_failed', 'error': f'parse output: {e}'}, None


def _post_json(url, payload_obj, ingest_key, timeout, cf_headers=None):
    """POST and return the parsed JSON response. Raises on an HTTP or network error."""
    payload = json.dumps(payload_obj).encode('utf-8')
    headers = {'Content-Type': 'application/json', 'User-Agent': 'aes-sync-connector/1.0'}
    if ingest_key:
        headers['Authorization'] = f'Bearer {ingest_key}'
    if cf_headers:
        headers.update(cf_headers)
    req = urllib.request.Request(url, data=payload, method='POST', headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode('utf-8') or 'null')


def _client_label():
    """BUILD_LABEL in the characters the dashboard keeps (letters, digits, space . + - _), at most 40."""
    return re.sub(r'[^\w .+-]', '', BUILD_LABEL)[:40] or None


def _stamp(value):
    """A request stamp from the /hosting answer: a non-empty string, else None."""
    return value if isinstance(value, str) and value else None


class RelayHost:
    """Watches the folder and the Host in Relay switch on its own thread. `hosting` is set while Relay
    Sync hosts the file; the AES loop in monitor() disconnects and waits while it is set."""

    def __init__(self, base_url, ingest_key, timeout, cf_headers, bridge_exe, folder=None):
        self.base_url = base_url
        self.ingest_key = ingest_key
        self.timeout = timeout
        self.cf_headers = cf_headers
        self.bridge_exe = bridge_exe
        self.folder = folder or _BASE_DIR
        self.hosting = threading.Event()
        self.switch_on = False        # the dashboard's switch, as of the last /hosting answer
        self.event_key = None         # this connector key's event (aesEventIdKey), from the same answer
        self.loaded = None            # {'path', 'sig', 'result', 'data'} of the last file checked
        self.hosting_since = None
        self.last_snapshot = None
        self.last_line = None         # the last status line printed, so only changes are logged
        self.report_failed = False
        # Phase 2 (publishing). From the /hosting answer: the director's interval and the Publish now stamp.
        self.publish_interval = PUBLISH_INTERVAL_DEFAULT
        self.publish_now_requested = None
        self.publisher = None         # RelayPublisher, set by monitor(); adds its state to the report
        self.vs_puller = None         # VsResultsPuller (phase 5), set by monitor(); adds its state to the report
        self.sync_runner = None       # SyncDataRunner (phase 7), set by monitor(); adds its state to the report
        # Phase 7, Synchronize data: the three request stamps from the /hosting answer (ISO strings or None).
        self.sync_data_requested = None
        self.sync_data_apply_requested = None
        self.sync_data_discard_requested = None
        # The latest version, kept in data/ while hosting: a copy of the store's newest version (phase 3). It is what
        # gets published and what is written next to the dropped file as '(Relay latest).vsf' when hosting stops.
        self.latest_path = os.path.join(DATA_DIR, 'relay_latest.vsf')
        self.lock = threading.Lock()
        self.current = None           # {'path', 'data', 'key', 'version'} of the latest version, for the other threads
        # Phase 3, change batches and versions (VersionStore, RelayBatcher). write_lock serialises every change to the
        # store: a batch, a rollback, a new file, a conflict choice.
        self.store = VersionStore()
        self.write_lock = threading.RLock()
        self.conflict = None          # {'at', 'sha'}: the dropped file changed after Relay applied batches
        self.publish_version_request = None   # {'number', 'requestedAt'} from the /hosting answer
        self.conflict_choice_request = None   # {'choice', 'requestedAt'} likewise
        self.publish_version_handled = None   # the stamps acted on (an old request isn't a new one)
        self.conflict_choice_handled = None
        self.publish_requested = threading.Event()  # a rollback asks the publisher to publish at once

    def _say(self, line):
        if line != self.last_line:
            log(f"Hosting: {line}")
            self.last_line = line

    def evaluate(self, now=None):
        """Decide the hosting state from the folder and the last known switch; start or stop hosting,
        push a snapshot when due. Returns the report for /hosting (no file contents), or None to skip
        this check (the file is still being written)."""
        now = now or datetime.datetime.now(datetime.timezone.utc)
        files = find_vsf_files(self.folder)
        names = [os.path.basename(f) for f in files]
        report = {'fileCount': len(files), 'fileName': names[0] if len(names) == 1 else None,
                  'formatVersion': None, 'supportedFormat': None, 'hostingSince': None,
                  'client': _client_label()}

        if not self.switch_on or not self.event_key:
            state = 'switch_off'
            self._say("Host in Relay is off on the dashboard" + (f" ({names[0]} is ignored)" if len(names) == 1 else "")
                      + " - syncing from AES.")
        elif not files:
            state = 'no_file'
            self._say("Host in Relay is on, but there's no .vsf in this folder. Drop the event's file next to the config file.")
        elif len(files) > 1:
            state = 'multiple_files'
            self._say(f"{len(files)} .vsf files in this folder ({', '.join(names)}). Leave only this event's file.")
        else:
            path = files[0]
            try:
                st = os.stat(path)
            except OSError:
                return None
            sig = (st.st_mtime_ns, st.st_size)
            fresh = time.time() - st.st_mtime < HOSTING_SETTLE_SECONDS
            changed = not self.loaded or self.loaded['path'] != path or self.loaded['sig'] != sig
            if changed and fresh:
                return None  # still being written; look again next time
            if changed:
                result, data = load_vsf(path, self.bridge_exe)
                self.loaded = {'path': path, 'sig': sig, 'result': result, 'data': data}
            result, data = self.loaded['result'], self.loaded['data']
            report['formatVersion'] = result.get('format') or None
            report['supportedFormat'] = result.get('supported') or None
            if not result.get('ok'):
                state = 'refused_format' if result.get('reason') == 'refused_format' else 'load_failed'
                if state == 'refused_format':
                    self._say(f"refusing {names[0]}: format {result.get('format')} is newer than this Relay Sync's "
                              f"AES engine opens ({result.get('supported')}). Update Relay Sync.")
                else:
                    self._say(f"can't read {names[0]}: {result.get('error') or 'unknown error'}")
            elif _event_id_key(data) != self.event_key:
                state = 'wrong_event'
                self._say(f"refusing {names[0]}: it's a different event ({data.get('event', {}).get('name', '?')}) "
                          f"from this config's.")
            else:
                state = 'hosting'
                started = not self.hosting.is_set()
                if started or changed:
                    if started:
                        self.hosting_since = now
                        # Requests already on the dashboard when hosting starts are old, not new.
                        self.publish_version_handled = (self.publish_version_request or {}).get('requestedAt')
                        self.conflict_choice_handled = (self.conflict_choice_request or {}).get('requestedAt')
                    ev = data.get('event', {})
                    matches = data.get('matches', [])
                    self.last_line = None
                    self._say(f"HOSTING {names[0]} (format {result.get('format')}): {ev.get('name', '?')}, "
                              f"{len(matches)} matches ({sum(1 for m in matches if m.get('decided'))} decided), "
                              f"{len(data.get('pools', []))} pools, {len(data.get('brackets', []))} brackets, "
                              f"{len(data.get('courts', []))} courts. AES sync paused.")
                    if not self._adopt_file(path, data, started, now):
                        return None  # couldn't read Relay's own latest version; try again next check
                    self.hosting.set()
                    self.last_snapshot = None  # push now
                report['hostingSince'] = _utc_iso_ms(self.hosting_since)
                self._handle_conflict_choice(now)
                if self.last_snapshot is None or (now - self.last_snapshot).total_seconds() >= SNAPSHOT_INTERVAL:
                    self.push_latest(now)

        if state != 'hosting' and self.hosting.is_set():
            self.stop_hosting()
            log("Hosting: stopped - going back to syncing from AES.")
        report['state'] = state
        report.update(self.publisher.report_fields() if self.publisher and state == 'hosting'
                      else RelayPublisher.empty_fields())
        report.update(self.version_fields() if state == 'hosting' else VersionStore.empty_fields())
        report.update(self.vs_puller.report_fields() if self.vs_puller and state == 'hosting'
                      else VsResultsPuller.empty_fields())
        report.update(self.sync_runner.report_fields() if self.sync_runner and state == 'hosting'
                      else SyncDataRunner.empty_fields())
        return report

    # ── versions (phase 3) ──

    def _adopt_file(self, path, data, started, now):
        """The dropped file was loaded (hosting started, or it changed while hosting). Decide what it means for the
        versions: resume Relay's own latest version, take the file as a new version, or report a conflict. Returns
        False if Relay's latest version couldn't be read."""
        sha = file_sha256(path)
        with self.write_lock:
            outcome = self.store.adopt(path, sha, self.event_key, data)
            if outcome == 'unchanged' and not started:
                return True  # touched, same content
            if outcome == 'new':
                self.conflict = None
                log(f"Hosting: version {self.store.latest_number()} is the file as dropped.")
                self.set_latest(data)
                return True
            if outcome == 'conflict':
                if not self.conflict or self.conflict['sha'] != sha:
                    self.conflict = {'at': now, 'sha': sha}
                    log("Hosting: the dropped file changed, but Relay has applied changes since it was loaded. "
                        "Relay stopped applying changes and publishing. Choose on the dashboard: keep Relay's "
                        "versions, or start over from the file.")
            elif outcome == 'unchanged':
                self.conflict = None
            if started or not self.current:
                # Resume from (or, in a conflict, keep showing) Relay's latest version.
                result, latest = load_vsf(self.store.latest_path(), self.bridge_exe)
                if not result.get('ok') or latest is None:
                    log(f"Hosting: can't read Relay's version {self.store.latest_number()}: "
                        f"{result.get('error') or result.get('reason')}")
                    return False
                if outcome == 'unchanged':
                    log(f"Hosting: carrying on from Relay's version {self.store.latest_number()}.")
                self.set_latest(latest)
            return True

    def _handle_conflict_choice(self, now):
        """Act on a new conflict choice from the dashboard: 'keep' Relay's versions (the file is ignored until it
        changes again) or start over from the 'file' (a new version that is the dropped file)."""
        req = self.conflict_choice_request
        if not req or req.get('requestedAt') == self.conflict_choice_handled:
            return
        self.conflict_choice_handled = req.get('requestedAt')
        if not self.conflict or not self.loaded:
            return
        with self.write_lock:
            sha = file_sha256(self.loaded['path'])
            if req.get('choice') == 'keep':
                self.store.acknowledge(sha)
                log("Hosting: keeping Relay's versions; the dropped file is ignored until it changes again.")
            elif req.get('choice') == 'file':
                self.store.add(self.loaded['path'], 'file', ['Started over from the file'], file_sha=sha,
                               data=self.loaded['data'])
                self.set_latest(self.loaded['data'])
                log(f"Hosting: started over from the file as version {self.store.latest_number()}.")
            else:
                return
            self.conflict = None
            self.last_snapshot = None  # push the (possibly new) latest version, with write-back on again

    def set_latest(self, data):
        """The store's newest version becomes the latest: copied to data/relay_latest.vsf and remembered with its
        parse, for snapshots, publishing and the '(Relay latest)' file."""
        ensure_data_dir()
        with self.lock:
            tmp = self.latest_path + '.tmp'
            shutil.copyfile(self.store.latest_path(), tmp)
            os.replace(tmp, self.latest_path)
            self.current = {'path': self.loaded['path'] if self.loaded else None, 'data': data,
                            'key': self.event_key, 'version': self.store.latest_number()}

    def latest_data(self):
        with self.lock:
            return self.current['data'] if self.current else None

    def push_latest(self, now=None, sync=False):
        """A snapshot of the latest version. Write-back is on while hosting (changes come through the outbox and are
        applied to Relay's own copy), and off in a conflict, so the dashboard holds new changes back."""
        now = now or datetime.datetime.now(datetime.timezone.utc)
        data = self.latest_data()
        if data is None:
            return
        push_snapshot(data, self.base_url, self.ingest_key, self.timeout, self.cf_headers,
                      allow_writeback=self.conflict is None, now=now, sync=sync)
        self.last_snapshot = now

    def version_fields(self):
        """The versions and the conflict for the /hosting report: numbers, times and what changed, never names."""
        with self.write_lock:
            fields = self.store.report_fields()
        fields['conflictAt'] = _utc_iso_ms(self.conflict['at']) if self.conflict else None
        fields['conflictChoiceHandled'] = self.conflict_choice_handled
        fields['publishVersionHandled'] = self.publish_version_handled
        return fields

    def hosted(self):
        """{'path', 'data', 'key', 'version'} of the latest version being hosted, or None."""
        with self.lock:
            return dict(self.current) if self.current and self.hosting.is_set() else None

    def stop_hosting(self):
        """Stop hosting (switch off, file gone, Relay Sync closing): write the latest version next to the
        dropped file as '<file name> (Relay latest).vsf' (the folder check skips it), then clear."""
        if not self.hosting.is_set():
            return
        with self.write_lock:  # a batch being applied finishes first, so the latest version is whole
            self._stop_hosting()

    def _stop_hosting(self):
        with self.lock:
            current, self.current = self.current, None
        self.hosting.clear()
        self.hosting_since = None
        self.last_snapshot = None
        self.conflict = None
        self.publish_requested.clear()
        if current and os.path.exists(self.latest_path):
            dest = os.path.join(os.path.dirname(current['path']), relay_latest_name(current['path']))
            try:
                tmp = dest + '.tmp'
                shutil.copyfile(self.latest_path, tmp)
                os.replace(tmp, dest)
                log(f"Hosting: wrote the latest version as \"{os.path.basename(dest)}\". Open it in AES to carry on there.")
            except OSError as e:
                log(f"Hosting: couldn't write \"{os.path.basename(dest)}\": {e}")

    def report(self, report):
        """POST the report; adopt the switch and event key from the answer. Returns True if either changed."""
        try:
            answer = _post_json(self.base_url.rstrip('/') + '/hosting', report, self.ingest_key, self.timeout,
                                self.cf_headers) or {}
        except urllib.error.HTTPError as e:
            if not self.report_failed:
                log(f"hosting report HTTP {e.code}: {e.reason}" +
                    (" (this dashboard may not support Relay hosting yet)" if e.code == 404 else ""))
            self.report_failed = True
            return False
        except Exception as e:
            if not self.report_failed:
                log(f"hosting report failed: {e}")
            self.report_failed = True
            return False
        self.report_failed = False
        switch_on = answer.get('hostInRelay') is True
        event_key = answer.get('aesEventIdKey') or None
        self.publish_interval = clamp_publish_interval(answer.get('publishIntervalMinutes'))
        stamp = answer.get('publishNowRequestedAt')
        self.publish_now_requested = stamp if isinstance(stamp, str) and stamp else None
        # Phase 3: "Publish this version" and the director's choice in a conflict, each with its request stamp.
        pv = answer.get('publishVersion')
        self.publish_version_request = (
            {'number': pv['number'], 'requestedAt': pv['requestedAt']}
            if isinstance(pv, dict) and isinstance(pv.get('number'), int) and not isinstance(pv.get('number'), bool)
            and isinstance(pv.get('requestedAt'), str) else None)
        cc = answer.get('conflictChoice')
        self.conflict_choice_request = (
            {'choice': cc['choice'], 'requestedAt': cc['requestedAt']}
            if isinstance(cc, dict) and cc.get('choice') in ('keep', 'file') and isinstance(cc.get('requestedAt'), str)
            else None)
        # Phase 7: Synchronize data, Apply and Discard, each a stamp (a new stamp is a new request).
        self.sync_data_requested = _stamp(answer.get('syncDataRequestedAt'))
        self.sync_data_apply_requested = _stamp(answer.get('syncDataApplyRequestedAt'))
        self.sync_data_discard_requested = _stamp(answer.get('syncDataDiscardRequestedAt'))
        changed = switch_on != self.switch_on or event_key != self.event_key
        self.switch_on, self.event_key = switch_on, event_key
        return changed

    def tick(self):
        report = self.evaluate()
        if report is not None and self.report(report):
            report = self.evaluate()  # the switch changed: act on it now, not in 10 seconds
            if report is not None:
                self.report(report)

    def run(self, stop_event):
        while not stop_event.is_set():
            try:
                self.tick()
            except Exception as e:
                log(f"Hosting check error: {e}")
            stop_event.wait(HOSTING_CHECK_INTERVAL)


# ── Relay hosting: change batches and versions (phase 3) ──────────────────────
# While hosting, the dashboard's changes (score corrections, finish ranks) come through the outbox as they do with
# AES connected. RelayBatcher polls it, turns the commands of one poll into one change batch and applies it to the
# working copy, data/versions/current.vsf, with AESBridge.exe --host-apply (AES's own model; saved, then checked by
# reload; whole or not at all). The dropped file is never written. The working copy feeds the dashboard (a snapshot
# after each batch), is what gets published, and is written as '(Relay latest).vsf' when hosting stops.
#
# A version is a real change, kept as a copy of the file (vNNNN.vsf plus vNNNN.json): the dropped file (at the start,
# or when the director starts over from it), a batch that does more than scores and finishes (moves and reseeds, from
# phase 4's editors), "Publish this version", and an hourly backup (only when scores or finishes changed since the
# newest version, so quiet hours make none). Score and finish batches change the working copy without making a
# version (an event day has hundreds); each is logged in batches.jsonl (time, the version it built on, what changed,
# the command ids), and the dashboard keeps its own score audit. Versions stay on this laptop: the dashboard gets
# only the list (number, time, kind, what changed in words, never a name) and how many score and finish batches came
# since the newest. "Publish this version" makes a new version that is a copy of the chosen one, so it becomes the
# working copy (its scores and finishes too), and publishes it: a rollback. If the dropped file changes after Relay
# has applied anything since it was loaded (someone edited in AES and saved it), Relay stops applying and publishing
# and reports a conflict; the director chooses on the dashboard: keep Relay's copy, or start over from the file.

VERSIONS_DIR = os.path.join(DATA_DIR, 'versions')
VERSIONS_REPORTED = 20      # the newest versions listed in the /hosting report
VERSION_CHANGES_REPORTED = 6
BATCH_RETRY_SECONDS = 30    # after a batch fails (not refused): wait before polling again
BACKUP_INTERVAL = 3600      # an hourly backup version, when scores or finishes changed since the newest version
AUTO_REQUESTED_BY = ('Auto-set', 'Auto-unset')  # the dashboard's own automatic commands (no person's name)


def file_sha256(path):
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        for chunk in iter(lambda: f.read(1 << 20), b''):
            h.update(chunk)
    return h.hexdigest()


class VersionStore:
    """data/versions/: current.vsf (the working copy), one .vsf per version, batches.jsonl and index.json (the list).
    Version 1 is the dropped file. The index remembers the event, the dropped file's content (fileSha), how many of
    Relay's own changes came after it (which decides what a changed dropped file means, adopt) and how many score and
    finish batches came after the newest version."""

    def __init__(self, folder=None):
        self.folder = folder or VERSIONS_DIR
        self.index = None

    def _index_path(self):
        return os.path.join(self.folder, 'index.json')

    def path(self, number):
        return os.path.join(self.folder, f'v{number:04d}.vsf')

    def _load(self):
        try:
            with open(self._index_path(), 'r', encoding='utf-8') as f:
                index = json.load(f)
            return index if isinstance(index.get('versions'), list) and index['versions'] else None
        except (OSError, ValueError, AttributeError):
            return None

    def _save(self):
        tmp = self._index_path() + '.tmp'
        with open(tmp, 'w', encoding='utf-8') as f:
            json.dump(self.index, f, indent=1)
        os.replace(tmp, self._index_path())

    def latest(self):
        return self.index['versions'][-1] if self.index and self.index['versions'] else None

    def latest_number(self):
        v = self.latest()
        return v['number'] if v else None

    def latest_path(self):
        """The working copy: the newest version plus the score and finish batches applied since."""
        return os.path.join(self.folder, 'current.vsf')

    def _put(self, src, dest, move=False):
        tmp = dest + '.tmp'
        if move:
            os.replace(src, tmp)
        else:
            shutil.copyfile(src, tmp)
        os.replace(tmp, dest)

    def has(self, number):
        return bool(self.index) and any(v['number'] == number for v in self.index['versions']) \
            and os.path.exists(self.path(number))

    def adopt(self, path, sha, event_key, data=None):
        """The dropped file (content `sha`) for event `event_key`. Returns:
        'unchanged' - Relay's versions belong to this file: carry on from the latest;
        'new'       - the file is the newest version (no versions for this event, or none of Relay's own since the
                      file was last taken);
        'conflict'  - the file differs, and Relay has applied changes since it was taken."""
        if self.index is None:
            self.index = self._load()
        if self.index and self.index.get('eventKey') == event_key and os.path.exists(self.latest_path()):
            if self.index.get('fileSha') == sha:
                return 'unchanged'
            if not self.index.get('changesSinceFile'):
                self.add(path, 'file', ['From the dropped file'], file_sha=sha, data=data)
                return 'new'
            return 'conflict'
        # Another event's versions (or none, or damaged): put them aside, start a new list.
        if os.path.isdir(self.folder) and os.listdir(self.folder):
            aside = self.folder + '-' + datetime.datetime.now().strftime('%Y%m%d-%H%M%S')
            os.replace(self.folder, aside)
            log(f"Hosting: earlier versions moved to data/{os.path.basename(aside)}.")
        os.makedirs(self.folder, exist_ok=True)
        self.index = {'eventKey': event_key, 'fileSha': None, 'changesSinceFile': 0, 'changesSinceVersion': 0,
                      'versions': []}
        self.add(path, 'file', ['From the dropped file'], file_sha=sha, data=data)
        return 'new'

    def add(self, src, kind, changes, commands=None, source=None, file_sha=None, move=False, data=None):
        """A new version from `src` (copied, or moved for a bridge output), which also becomes the working copy.
        kind: 'file' (the dropped file), 'batch' (dashboard changes beyond scores and finishes) or 'rollback' (a copy
        of version `source`)."""
        number = (self.latest_number() or 0) + 1
        self._put(src, self.path(number), move)
        self._put(self.path(number), self.latest_path())
        matches = (data or {}).get('matches')
        entry = {'number': number, 'at': _utc_iso_ms(datetime.datetime.now(datetime.timezone.utc)), 'kind': kind,
                 'from': source, 'changes': list(changes),
                 # How far the event was: matches with a result, of all matches in the file.
                 'decided': sum(1 for m in matches if m.get('decided')) if matches is not None else None,
                 'matches': len(matches) if matches is not None else None}
        with open(os.path.join(self.folder, f'v{number:04d}.json'), 'w', encoding='utf-8') as f:
            json.dump(dict(entry, commands=commands or []), f, indent=1)
        self.index['versions'].append(entry)
        if kind == 'file':
            self.index['fileSha'] = file_sha
            self.index['changesSinceFile'] = 0
            # Phase 5: a new start from the file forgets which VolleyStation results were taken; the next pull
            # compares each with the file again (equal ones write nothing).
            VsResultsStore(self.folder).clear()
        else:
            self.index['changesSinceFile'] = (self.index.get('changesSinceFile') or 0) + 1
        self.index['changesSinceVersion'] = 0
        self._save()
        return entry

    def apply_batch(self, src, changes, commands, keep_version, data=None):
        """An applied batch's file (`src`, moved) becomes the working copy. With `keep_version` (the batch does more
        than scores and finishes) it is also a new version; otherwise it is only logged. Returns the version entry,
        or None."""
        at = _utc_iso_ms(datetime.datetime.now(datetime.timezone.utc))
        with open(os.path.join(self.folder, 'batches.jsonl'), 'a', encoding='utf-8') as f:
            f.write(json.dumps({'at': at, 'after': self.latest_number(), 'changes': list(changes),
                                'commands': list(commands)}) + '\n')
        if keep_version:
            return self.add(src, 'batch', changes, commands=commands, move=True, data=data)
        self._put(src, self.latest_path(), move=True)
        self.index['changesSinceFile'] = (self.index.get('changesSinceFile') or 0) + 1
        self.index['changesSinceVersion'] = (self.index.get('changesSinceVersion') or 0) + 1
        self._save()
        return None

    def backup_if_due(self, now=None, data=None):
        """The hourly backup: a version of the working copy once the newest version is BACKUP_INTERVAL old, only if
        score or finish changes came since (so a night with no matches makes none). Returns the entry, or None."""
        n = (self.index or {}).get('changesSinceVersion') or 0
        latest = self.latest()
        if not n or not latest:
            return None
        now = now or datetime.datetime.now(datetime.timezone.utc)
        if (now - datetime.datetime.fromisoformat(latest['at'].replace('Z', '+00:00'))).total_seconds() < BACKUP_INTERVAL:
            return None
        changes = 'score or finish change' if n == 1 else 'score and finish changes'
        return self.add(self.latest_path(), 'backup', [f'Hourly backup: {n} {changes}'], data=data)

    def acknowledge(self, sha):
        """Keep Relay's versions in a conflict: this content of the dropped file is now known, and ignored."""
        self.index['fileSha'] = sha
        self._save()

    @staticmethod
    def empty_fields():
        return {'latestVersion': None, 'versionCount': None, 'versions': None, 'changesSinceVersion': None,
                'conflictAt': None, 'conflictChoiceHandled': None, 'publishVersionHandled': None}

    def report_fields(self):
        versions = (self.index or {}).get('versions') or []
        listed = []
        for v in reversed(versions[-VERSIONS_REPORTED:]):
            changes = v.get('changes') or []
            listed.append({'number': v['number'], 'at': v['at'], 'kind': v['kind'], 'from': v.get('from'),
                           'decided': v.get('decided'), 'matches': v.get('matches'),
                           'changes': changes[:VERSION_CHANGES_REPORTED],
                           'more': max(0, len(changes) - VERSION_CHANGES_REPORTED)})
        return {'latestVersion': self.latest_number(), 'versionCount': len(versions), 'versions': listed,
                'changesSinceVersion': (self.index or {}).get('changesSinceVersion') or 0}


def _fetch_outbox(base_url, ingest_key, timeout, cf_headers=None):
    """GET the pending outbox commands (oldest first)."""
    headers = {'Authorization': f'Bearer {ingest_key}', 'User-Agent': 'aes-sync-connector/1.0'}
    if cf_headers:
        headers.update(cf_headers)
    req = urllib.request.Request(base_url.rstrip('/') + '/outbox', headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return (json.loads(resp.read().decode('utf-8') or 'null') or {}).get('commands') or []


def _play_label(kind, play):
    """'Test R1A' / 'Test R2Gold': division code and AES's short name, never a team."""
    name = play.get('fullShortName') or play.get('shortName') or str(play.get('poolId') or play.get('bracketId'))
    return f"{play.get('divisionCode') or ''} {name}".strip()


def _file_clock(wall):
    """The dashboard's wall-clock time ('yyyy-mm-ddTHH:mm') as the bridge's move takes it: the same text, since the
    hosted file keeps the venue's clock reading (the inverse of _eastern_naive). Raises ValueError for anything else."""
    import datetime as _dt
    return _dt.datetime.strptime(wall, '%Y-%m-%dT%H:%M').strftime('%Y-%m-%dT%H:%M')


def _move_change(cmd, work):
    """A match_move command (Relay hosting phase 4) as a --host-apply 'move'. Updates `work` in place, so a later move
    in the same batch sees this one. The bridge refuses a slot another match holds (AES's own drag would bump it)."""
    match_id = int(cmd['matchId'])
    m = next((x for x in work.get('matches', []) if x.get('matchId') == match_id), None)
    if m is None:
        raise LookupError(f'match {abs(match_id)} is not in the hosted file')
    court = next((c for c in work.get('courts', []) if c.get('courtId') == int(cmd['courtId'])), None)
    if court is None:
        raise LookupError(f"court {cmd.get('courtName') or cmd['courtId']} is not in the hosted file")
    start = _file_clock(str(cmd['start']))
    if m.get('decided'):
        raise LookupError(f'match {abs(match_id)} has been played')
    m['courtId'], m['courtName'] = court['courtId'], court['name']
    label = f"{m.get('divisionCode') or ''} {m.get('shortName') or abs(match_id)}".strip()
    return ({'op': 'move', 'match': match_id, 'court': court['name'], 'start': start},
            f"{label}: moved to {court['name']} at {_clock_label(start)}")


def _reseed_change(cmd, work):
    """A reseed command (Relay hosting phase 4b) as a --host-apply 'reseed-tier': one tier of one round, whole. The
    bridge clears the tier's seeds, then sets each, and refuses a team that isn't reseeding or a seed that isn't one of
    the teams' own. Updates `work` in place, so a later command in the same batch sees it."""
    round_id = int(cmd['roundId'])
    rnd = next((r for r in work.get('reseeds') or [] if r.get('roundId') == round_id), None)
    if rnd is None:
        raise LookupError(f'round {abs(round_id)} has no reseeds in the hosted file')
    teams = cmd.get('teams') or []
    if not teams:
        raise ValueError('no teams')
    reseeding = {(t.get('playId'), t.get('teamNumber')): t for t in rnd.get('teams') or [] if t.get('reseeding')}
    out = []
    for t in teams:
        key = (int(t['playId']), int(t['teamNumber']))
        if key not in reseeding:
            raise LookupError(f'play {abs(key[0])} slot {key[1]} is not reseeding now (did a finish change?)')
        seed = t.get('seed')
        out.append({'play': key[0], 'team': key[1], 'seed': None if seed is None else int(seed)})
    for x in out:
        reseeding[(x['play'], x['team'])]['reseedSeed'] = x['seed']
    seeds = sorted(x['seed'] for x in out if x['seed'] is not None)
    label = str(cmd.get('label') or f'Round {abs(round_id)}')[:80]
    what = 'reseed cleared' if not seeds else f'reseeded, seeds {seeds[0]}-{seeds[-1]}'
    return {'op': 'reseed-tier', 'round': round_id, 'teams': out}, f'{label}: {what}'


def _clock_label(file_clock):
    """'2026-11-21T15:00' as '3:00 PM', the way the dashboard shows times."""
    hour, minute = int(file_clock[11:13]), file_clock[14:16]
    return f"{hour % 12 or 12}:{minute} {'AM' if hour < 12 else 'PM'}"


def command_change(cmd, work):
    """One outbox command as a --host-apply change, merged with `work` (the latest version's parse, updated in place
    as finishes are merged, so a second command for the same play builds on the first). Returns (change, summary);
    change None means nothing to change. Raises FinishRejected (or KeyError/TypeError/ValueError/LookupError) for a
    command to ack 'rejected': the hosted file is the whole truth, so a match or play it doesn't have never will."""
    auto = ' (auto)' if cmd.get('requestedBy') in AUTO_REQUESTED_BY else ''
    if cmd.get('type') == 'finish_ranks':
        kind, play, current, final = _merge_finish_ranks(cmd, work)
        label = _play_label(kind, play)
        if final == current:
            return None, f"{label}: finishes already set"
        for ta, rank in zip(play.get('teamAssignments') or [], final):
            ta['finishRank'] = rank
        ranks = sorted(int(ch['rank']) for ch in cmd.get('finishRanks') or [] if ch.get('rank') is not None)
        what = 'finishes cleared' if not ranks else \
            f"finish {ranks[0]} set" if len(ranks) == 1 else f"finishes {ranks[0]}-{ranks[-1]} set"
        return {'op': 'finish', 'play': int(cmd['playId']), 'ranks': final}, f"{label}: {what}{auto}"
    if cmd.get('type') == 'match_move':
        return _move_change(cmd, work)
    if cmd.get('type') == 'reseed':
        return _reseed_change(cmd, work)
    if cmd.get('type', 'score_correction') == 'score_correction':
        match_id = int(cmd['matchId'])
        m = next((x for x in work.get('matches', []) if x.get('matchId') == match_id), None)
        if m is None:
            raise LookupError(f'match {abs(match_id)} is not in the hosted file')
        if cmd.get('clear'):
            # Clear the result (Score Entry's "Clear scores"): AES's score entry with outcome Undecided and no sets.
            label = f"{m.get('divisionCode') or ''} {m.get('shortName') or abs(match_id)}".strip()
            return {'op': 'score', 'match': match_id, 'clear': True}, f"{label}: score cleared{auto}"
        sets = cmd.get('sets')
        if sets is None:
            sets = m.get('sets') or []
        pairs = [[int(s['team1']), int(s['team2'])] for s in sets]
        if not pairs:
            raise ValueError('no set scores')
        change = {'op': 'score', 'match': match_id, 'sets': pairs}
        if cmd.get('outcome'):
            change['outcome'] = cmd['outcome']
        label = f"{m.get('divisionCode') or ''} {m.get('shortName') or abs(match_id)}".strip()
        return change, f"{label}: score {', '.join(f'{a}-{b}' for a, b in pairs)}{auto}"
    raise ValueError(f"unknown command type {cmd.get('type')!r}")


def host_apply(bridge_exe, in_path, changes, out_vsf, out_json):
    """Run AESBridge.exe --host-apply. Returns its result line."""
    ensure_data_dir()
    changes_path = os.path.join(DATA_DIR, 'batch_changes.json')
    with open(changes_path, 'w', encoding='utf-8') as f:
        json.dump({'changes': changes}, f)
    try:
        r = subprocess.run([bridge_exe, '--host-apply', in_path, out_vsf, changes_path, out_json],
                           capture_output=True, text=True, timeout=300)
        lines = [l for l in r.stdout.splitlines() if l.strip().startswith('{')]
        if lines:
            return json.loads(lines[-1])
        return {'ok': False, 'reason': 'error', 'error': (r.stderr.strip() or f'no result (exit {r.returncode})')[:200]}
    except subprocess.TimeoutExpired:
        return {'ok': False, 'reason': 'error', 'error': 'the bridge timed out'}
    except Exception as e:
        return {'ok': False, 'reason': 'error', 'error': f'bridge: {type(e).__name__}: {e}'}


class RelayBatcher:
    """Polls the outbox while hosting, applies each poll's commands as one batch, and acts on "Publish this version".
    Its own thread: a batch never holds up the 10-second report or a publish."""

    def __init__(self, host, bridge_exe, poll_interval=5):
        self.host = host
        self.bridge_exe = bridge_exe
        self.poll_interval = max(2, poll_interval)
        self.retry_after = 0.0
        self.poll_failed = False

    def run(self, stop_event):
        while not stop_event.is_set():
            try:
                self.step()
            except Exception as e:
                log(f"Batch error: {type(e).__name__}: {e}")
            stop_event.wait(self.poll_interval)

    def _ack(self, cmd, status, detail=None):
        log(f"{cmd.get('type', 'score_correction')} {cmd.get('id')} -> {status}{f' ({detail})' if detail else ''}")
        _ack_outbox(self.host.base_url, self.host.ingest_key, self.host.timeout, cmd['id'], status, detail,
                    self.host.cf_headers)

    def step(self):
        if not self.host.hosted():
            return
        self.rollback_if_requested()
        if not self.host.conflict:
            with self.host.write_lock:
                entry = self.host.store.backup_if_due(data=self.host.latest_data())
            if entry:
                log(f"Version {entry['number']}: {entry['changes'][0]}.")
        if self.host.conflict or time.time() < self.retry_after:
            return  # in a conflict the commands wait in the outbox; the dashboard holds new ones back
        try:
            cmds = _fetch_outbox(self.host.base_url, self.host.ingest_key, self.host.timeout, self.host.cf_headers)
            self.poll_failed = False
        except Exception as e:
            if not self.poll_failed:
                log(f"outbox poll failed: {e}")
            self.poll_failed = True
            return
        if cmds:
            self.apply(cmds)

    def apply(self, cmds):
        """One batch from `cmds`: refused commands are acked 'rejected' and left out; the rest are applied whole or
        not at all. A change AES refuses is acked 'rejected' and the batch is tried again without it."""
        host = self.host
        with host.write_lock:
            if not host.hosted() or host.conflict:
                return
            remaining = list(cmds)
            while remaining:
                work = copy.deepcopy(host.latest_data())
                batch = []  # (cmd, change, summary)
                for cmd in remaining:
                    try:
                        change, summary = command_change(cmd, work)
                    except FinishRejected as e:
                        self._ack(cmd, 'rejected', str(e))
                        continue
                    except (KeyError, TypeError, ValueError, LookupError) as e:
                        self._ack(cmd, 'rejected', f'bad command: {e}' if not isinstance(e, LookupError) else str(e))
                        continue
                    if change is None:
                        self._ack(cmd, 'applied', summary)
                        continue
                    batch.append((cmd, change, summary))
                if not batch:
                    return
                out_vsf = os.path.join(DATA_DIR, 'batch_out.vsf')
                out_json = os.path.join(DATA_DIR, 'batch_out.json')
                result = host_apply(self.bridge_exe, host.store.latest_path(), [c for _, c, _ in batch], out_vsf, out_json)
                if result.get('ok'):
                    try:
                        with open(out_json, 'r', encoding='utf-8-sig') as f:
                            data = json.load(f)
                    except Exception as e:
                        result = {'ok': False, 'reason': 'error', 'error': f'parse output: {e}'}
                    else:
                        # Scores and finishes only change the working copy; anything more is a version.
                        keep = any(c['op'] not in ('score', 'finish') for _, c, _ in batch)
                        entry = host.store.apply_batch(out_vsf, [s for _, _, s in batch],
                                                       [c.get('id') for c, _, _ in batch], keep, data=data)
                        host.set_latest(data)
                        log(f"Batch{f' (version {entry['number']})' if entry else ''}: " + '; '.join(s for _, _, s in batch))
                        host.push_latest(sync=True)  # the dashboard sees it before the acks
                        for cmd, _, _ in batch:
                            self._ack(cmd, 'applied')
                        return
                index = result.get('index')
                if result.get('reason') == 'rejected' and isinstance(index, int) and 0 <= index < len(batch):
                    cmd = batch[index][0]
                    self._ack(cmd, 'rejected', f"AES refused it: {result.get('error')}")
                    # Try the others again (the ones acked above are done and left out).
                    remaining = [c for i, (c, _, _) in enumerate(batch) if i != index]
                    continue
                # Not applied, nothing written: the commands stay pending and come back.
                log(f"Batch: not applied ({result.get('reason')}: {result.get('error')}). Nothing changed; "
                    f"trying again in {BATCH_RETRY_SECONDS} s.")
                for cmd, _, _ in batch:
                    self._ack(cmd, 'failed', f"{result.get('reason')}: {result.get('error')}"[:200])
                self.retry_after = time.time() + BATCH_RETRY_SECONDS
                return

    def rollback_if_requested(self):
        """'Publish this version': a new latest version that is a copy of the chosen one, then publish it."""
        host = self.host
        req = host.publish_version_request
        if not req or req['requestedAt'] == host.publish_version_handled:
            return
        with host.write_lock:
            host.publish_version_handled = req['requestedAt']
            number = req['number']
            if host.conflict:
                log(f"Publish version {number}: not while the dropped file is in conflict; choose on the dashboard first.")
                return
            if not host.store.has(number):
                log(f"Publish version {number}: there's no such version on this laptop.")
                return
            result, data = load_vsf(host.store.path(number), self.bridge_exe)
            if not result.get('ok') or data is None:
                log(f"Publish version {number}: can't read it ({result.get('error') or result.get('reason')}).")
                return
            entry = host.store.add(host.store.path(number), 'rollback', [f'Copy of version {number}'], source=number,
                                   data=data)
            host.set_latest(data)
            log(f"Publish version {number}: version {entry['number']} is a copy of it; publishing.")
            host.push_latest(sync=True)
            host.publish_requested.set()


# ── Relay hosting: VolleyStation finished results (phase 5) ───────────────────
# With the AES Scheduler closed, nothing pulls VolleyStation's finished results from AES's server into the file, and
# the .vsf is the only source of what AES's results site shows. So while hosting, signed in, for an event whose
# VolleyStation integration is on (asked once per hosting start, as the Scheduler asks on every file open), Relay
# Sync pulls GetVolleyStationMatchResults every VS_PULL_INTERVAL over the publisher's sign-in (AESBridge.exe
# --vs-results-json, login on stdin) and applies what's new through --host-apply as score changes, like the
# dashboard's score entry: finishes, auto-set finishes and the next publish follow as usual.
#
# Unlike the Scheduler, which rewrites every returned match (and its LastScoreDateTimeEntered) on every pull, Relay
# applies a result only when its outcome or sets differ from the working copy. It remembers, per match, the last
# VolleyStation result it took (MatchResultId, UpdatedDate, outcome, sets) in data/versions/vs_results.json:
#   - the same result again: nothing (so a staff correction made on the dashboard afterwards is kept);
#   - VolleyStation's result changed (a correction there; its UpdatedDate is newer): applied once. If staff had
#     changed that match since, it is reported (the dashboard shows a feed card), never silent;
#   - a first result that differs from a score staff entered before it came: applied (VolleyStation is the score
#     sheet) and reported likewise;
#   - an older UpdatedDate than the one taken: ignored.
# Nothing is ever cleared from VolleyStation, and an Undecided result is skipped.

VS_PULL_INTERVAL = 180          # seconds, as the Scheduler's Auto Sync Scores (3 minutes)
VS_RETRY_INTERVAL = 60          # after a failed pull
VS_DENIED_RETRY_INTERVAL = 600  # after AES refused to say whether the integration is on (integration_denied)
VS_STATE_FILE = 'vs_results.json'
VS_OVERRIDES_REPORTED = 20
VS_FLIP_OUTCOME = {'FirstTeamWon': 'SecondTeamWon', 'SecondTeamWon': 'FirstTeamWon',
                   'FirstTeamForfeit': 'SecondTeamForfeit', 'SecondTeamForfeit': 'FirstTeamForfeit'}
VS_OUTCOMES = ('FirstTeamWon', 'SecondTeamWon', 'Tie', 'FirstTeamForfeit', 'SecondTeamForfeit')


def _vs_team_key(name):
    """A team name to compare VolleyStation's with the file's: no '(seed)' suffix, letters and digits only."""
    base = re.sub(r'\s*\([^)]*\)\s*$', '', name or '')
    return ''.join(ch for ch in base.casefold() if ch.isalnum())


def _vs_orientation(result, match):
    """'same' when VolleyStation's first team is the file's first team, 'swapped' when it's clearly the second,
    'unknown' when the names don't settle it (a slot like "Winner of ..." still in the file)."""
    f, s = _vs_team_key(result.get('firstTeamName')), _vs_team_key(result.get('secondTeamName'))
    t1, t2 = _vs_team_key(match.get('team1')), _vs_team_key(match.get('team2'))
    if f and f == t1 or s and s == t2:
        return 'same'
    if f and f == t2 or s and s == t1:
        return 'swapped'
    return 'unknown'


def vs_normalize(result, match):
    """VolleyStation's result as the file would hold it: (outcome, ((ft, st), ...)) on the file's team order, or None
    for a result that isn't finished. Sets of 0-0 (unplayed) are dropped."""
    outcome = result.get('outcome')
    if outcome not in VS_OUTCOMES:
        return None
    sets = tuple((int(a), int(b)) for a, b in (result.get('sets') or []) if not (int(a) == 0 and int(b) == 0))
    if _vs_orientation(result, match) == 'swapped':
        outcome = VS_FLIP_OUTCOME.get(outcome, outcome)
        sets = tuple((b, a) for a, b in sets)
    return outcome, sets


def vs_current(match):
    """The working copy's result for a match, in the same shape: (outcome, ((ft, st), ...))."""
    return (match.get('outcome') or 'Undecided',
            tuple((int(s['team1']), int(s['team2'])) for s in match.get('sets') or []))


def _vs_date(value):
    """VolleyStation's UpdatedDate as a comparable UTC datetime, or None. A time without a zone is taken as UTC:
    only its order against the same server's other times matters."""
    if not isinstance(value, str) or not value:
        return None
    try:
        text = value.replace('Z', '+00:00')
        m = re.match(r'^(.*T\d\d:\d\d:\d\d)(\.\d+)?(.*)$', text)  # Python 3.10 reads at most 6 fraction digits
        if m:
            text = m.group(1) + ((m.group(2) or '')[:7]) + m.group(3)
        d = datetime.datetime.fromisoformat(text)
    except ValueError:
        return None
    return d if d.tzinfo else d.replace(tzinfo=datetime.timezone.utc)


def _vs_newer(new, old):
    """True / False when both dates are known, None when either isn't."""
    a, b = _vs_date(new), _vs_date(old)
    if a is None or b is None:
        return None
    return a > b


def _vs_text(result):
    outcome, sets = result
    if outcome in ('FirstTeamForfeit', 'SecondTeamForfeit'):
        who = 'first' if outcome == 'FirstTeamForfeit' else 'second'
        return f"{who} team forfeit" + (f" ({', '.join(f'{a}-{b}' for a, b in sets)})" if sets else '')
    if not sets:
        return 'no score' if outcome == 'Undecided' else outcome
    return ', '.join(f'{a}-{b}' for a, b in sets)


def vs_decide(results, work, state, event_id=None):
    """Decide what VolleyStation's `results` (the bridge's list) change in the working copy `work` (its parse), given
    `state` ({matchId str: {'resultId', 'updatedDate', 'outcome', 'sets'}}, the last result taken per match).
    Pure. Returns a dict:
      changes:   [(change, summary, match_id, entry, override)] to apply with --host-apply (score changes);
                 `entry` is the state to keep once it's applied, `override` a report item or None
      seen:      {matchId str: entry} for results equal to the working copy (state to keep, nothing to write)
      skipped:   counts by reason: 'unknown_match', 'other_event', 'unfinished', 'repeat', 'older'
    """
    matches = {m.get('matchId'): m for m in work.get('matches', [])}
    out = {'changes': [], 'seen': {}, 'skipped': {}}

    def skip(reason):
        out['skipped'][reason] = out['skipped'].get(reason, 0) + 1

    latest = {}
    for r in results or []:
        mid = r.get('matchId')
        if not isinstance(mid, int):
            skip('unknown_match')
            continue
        if event_id is not None and r.get('eventId') not in (None, 0, event_id):
            skip('other_event')
            continue
        # The server could list a match twice (an old result and its correction): take the newest.
        old = latest.get(mid)
        if old is None or _vs_newer(r.get('updatedDate'), old.get('updatedDate')) or \
                (_vs_newer(r.get('updatedDate'), old.get('updatedDate')) is None and
                 (r.get('matchResultId') or 0) > (old.get('matchResultId') or 0)):
            latest[mid] = r

    for mid, r in latest.items():
        m = matches.get(mid)
        if m is None:
            skip('unknown_match')
            continue
        vs = vs_normalize(r, m)
        if vs is None:
            skip('unfinished')
            continue
        key = str(mid)
        prev = state.get(key)
        entry = {'resultId': r.get('matchResultId'), 'updatedDate': r.get('updatedDate'),
                 'outcome': vs[0], 'sets': [list(p) for p in vs[1]]}
        prev_vs = (prev['outcome'], tuple(tuple(p) for p in prev.get('sets') or [])) if prev else None
        if prev_vs == vs:
            skip('repeat')  # staff may have corrected it since: kept
            if prev.get('resultId') != entry['resultId'] or prev.get('updatedDate') != entry['updatedDate']:
                out['seen'][key] = entry
            continue
        if prev is not None and _vs_newer(r.get('updatedDate'), prev.get('updatedDate')) is False:
            skip('older')
            continue
        cur = vs_current(m)
        if cur == vs:
            out['seen'][key] = entry
            continue
        override = None
        if cur[0] != 'Undecided' and (prev_vs is None or cur != prev_vs):
            # Staff had a different score in: entered before VolleyStation's came, or corrected after it.
            override = {'matchId': mid, 'kind': 'entered' if prev_vs is None else 'corrected',
                        'was': _vs_text(cur), 'now': _vs_text(vs), 'updatedDate': r.get('updatedDate')}
        change = {'op': 'score', 'match': mid, 'sets': [list(p) for p in vs[1]], 'outcome': vs[0]}
        if prev_vs is None and r.get('updatedDate'):
            # The match's finish time in the file (LastScoreDateTimeEntered) from VolleyStation, not the pull: the
            # bridge takes it only with an explicit zone, else keeps AES's own "now".
            change['scoredAt'] = r['updatedDate']
        label = f"{m.get('divisionCode') or ''} {m.get('shortName') or abs(mid)}".strip()
        what = 'VolleyStation correction' if prev_vs is not None else 'VolleyStation'
        out['changes'].append((change, f"{label}: {_vs_text(vs)} ({what})", mid, entry, override))
    return out


def bridge_vs_results(bridge_exe, request):
    """Run AESBridge.exe --vs-results-json with `request` (holding the login) on stdin. Returns its result line.
    Never logs the request. Holds AES_SESSION_LOCK while it runs, so it never overlaps a publish (bridge_aes)."""
    with AES_SESSION_LOCK:
        return _bridge_vs_results(bridge_exe, request)


def _bridge_vs_results(bridge_exe, request):
    try:
        ensure_data_dir()
        r = subprocess.run([bridge_exe, '--vs-results-json'], input=json.dumps(request).encode('utf-8'),
                           capture_output=True, timeout=180, cwd=DATA_DIR)
        lines = [l for l in r.stdout.decode('utf-8', 'replace').splitlines() if l.strip().startswith('{')]
        if lines:
            return json.loads(lines[-1])
        return {'ok': False, 'result': 'error', 'detail': f'no answer from the bridge (exit {r.returncode})'}
    except subprocess.TimeoutExpired:
        return {'ok': False, 'result': 'no_answer', 'detail': 'the bridge timed out'}
    except Exception as e:
        return {'ok': False, 'result': 'error', 'detail': type(e).__name__}


class VsResultsStore:
    """data/versions/vs_results.json: the last VolleyStation result taken per match. In the versions folder, so
    another event's state is put aside with its versions (VersionStore.adopt)."""

    def __init__(self, folder=None):
        self.folder = folder or VERSIONS_DIR

    def _path(self):
        return os.path.join(self.folder, VS_STATE_FILE)

    def load(self, event_key):
        try:
            with open(self._path(), 'r', encoding='utf-8') as f:
                data = json.load(f)
            if data.get('eventKey') == event_key and isinstance(data.get('matches'), dict):
                return data['matches']
        except (OSError, ValueError, AttributeError):
            pass
        return {}

    def save(self, event_key, matches):
        os.makedirs(self.folder, exist_ok=True)
        tmp = self._path() + '.tmp'
        with open(tmp, 'w', encoding='utf-8') as f:
            json.dump({'eventKey': event_key, 'matches': matches}, f, indent=1)
        os.replace(tmp, self._path())

    def clear(self):
        try:
            os.remove(self._path())
        except FileNotFoundError:
            pass


class VsResultsPuller:
    """Pulls VolleyStation's finished results while hosting and applies the new ones. Its own thread: a pull takes
    a few seconds and must not hold up the report, a batch or a publish."""

    def __init__(self, host, publisher, bridge_exe, store=None):
        self.host = host
        self.publisher = publisher
        self.bridge_exe = bridge_exe
        self.store = store or VsResultsStore()
        self.lock = threading.Lock()
        self.reset()

    def reset(self):
        with self.lock:
            self.hosting_key = None
            self.integration = None     # 'on' | 'off' | 'not_aes_event' | None (not asked yet, the ask failed or was denied)
            self.next_pull = 0.0        # time.time() of the next pull
            self.last_pull_at = None
            self.last_result = None     # the bridge's word
            self.last_count = None      # results the last pull returned
            self.applied = 0            # results applied since hosting started
            self.last_applied_at = None
            self.last_error = None
            self.overrides = []         # newest last; reported newest first

    @staticmethod
    def empty_fields():
        return {'vsResults': None}

    def report_fields(self):
        with self.lock:
            if self.hosting_key is None:
                return {'vsResults': None}
            return {'vsResults': {
                'integration': self.integration,
                'lastPullAt': _utc_iso_ms(self.last_pull_at) if self.last_pull_at else None,
                'lastPullResult': self.last_result,
                'lastPullCount': self.last_count,
                'applied': self.applied,
                'lastAppliedAt': _utc_iso_ms(self.last_applied_at) if self.last_applied_at else None,
                'lastError': self.last_error,
                'overrides': list(reversed(self.overrides[-VS_OVERRIDES_REPORTED:])),
            }}

    def _set(self, **kw):
        with self.lock:
            for k, v in kw.items():
                setattr(self, k, v)

    def run(self, stop_event):
        while not stop_event.is_set():
            try:
                self.step()
            except Exception as e:
                log(f"VolleyStation pull error: {type(e).__name__}: {e}")
                self._set(last_error=f'{type(e).__name__}', next_pull=time.time() + VS_RETRY_INTERVAL)
            stop_event.wait(2)

    def step(self):
        hosted = self.host.hosted()
        if not hosted:
            if self.hosting_key is not None:
                self.reset()
            return
        if self.hosting_key != hosted['path']:
            self.reset()
            ev = (hosted['data'] or {}).get('event', {})
            event_id = ev.get('eventId')
            self._set(hosting_key=hosted['path'])
            if not isinstance(event_id, int) or event_id <= 0 or ev.get('manualAddition'):
                # A hand-built event has no AES event id to ask about (the Scheduler doesn't ask either).
                self._set(integration='not_aes_event')
                log("VolleyStation: a hand-built event, so no VolleyStation results to pull.")
        if self.integration in ('off', 'not_aes_event'):
            return
        if not self.publisher.signed_in or self.host.conflict or time.time() < self.next_pull:
            return
        self.pull(hosted)

    def pull(self, hosted):
        event_id = hosted['data']['event']['eventId']
        login = load_aes_login()
        if not login:
            self.publisher._set(signed_in=False)
            return
        ask = self.integration is None
        result = bridge_vs_results(self.bridge_exe, {'email': login[0], 'password': login[1], 'eventId': event_id,
                                                     'checkIntegration': ask, 'pull': True})
        login = None
        word = result.get('result') or 'error'
        now = datetime.datetime.now(datetime.timezone.utc)
        self._set(last_pull_at=now, last_result=word)
        if word == 'sign_in_invalid':
            forget_aes_login()
            self.publisher._set(signed_in=False)
            if self.publisher.signin:
                self.publisher.signin.skipped = False
            self._set(next_pull=time.time() + VS_RETRY_INTERVAL)
            log("VolleyStation: AES didn't accept the saved login. Sign in again at this window.")
            return
        if word == 'integration_off':
            self._set(integration='off', last_error=None)
            log("VolleyStation: the integration is off for this event in AES, so there are no results to pull.")
            return
        if word == 'integration_denied':
            # This AES account can't see the event's setting: not the same as off. Ask again later (the director may
            # sign in with the event's own account).
            self._set(last_error="this AES account can't see the event's VolleyStation setting",
                      next_pull=time.time() + VS_DENIED_RETRY_INTERVAL)
            log("VolleyStation: AES won't tell this account whether the event's VolleyStation integration is on. "
                "Sign in with the event's AES account (F, then S). Asking again in "
                f"{VS_DENIED_RETRY_INTERVAL // 60} minutes.")
            return
        if word != 'results':
            detail = result.get('detail')
            self._set(last_error=f"{word}{': ' + detail if detail else ''}"[:200],
                      next_pull=time.time() + VS_RETRY_INTERVAL)
            log(f"VolleyStation: pull failed ({word}{': ' + detail if detail else ''}); trying again in "
                f"{VS_RETRY_INTERVAL} s.")
            return
        if ask:
            self._set(integration='on')
            log("VolleyStation: the integration is on for this event; pulling finished results every 3 minutes.")
        results = result.get('results') or []
        self._set(last_count=len(results), next_pull=time.time() + VS_PULL_INTERVAL)
        self.apply(results, event_id)

    def apply(self, results, event_id):
        """Decide against the working copy and apply the new results as one batch, under the host's write lock."""
        host = self.host
        with host.write_lock:
            if not host.hosted() or host.conflict:
                return
            key = host.event_key
            state = self.store.load(key)
            decision = vs_decide(results, host.latest_data() or {}, state, event_id)
            changes = list(decision['changes'])
            dirty = bool(decision['seen'])
            state.update(decision['seen'])
            errors = []
            while changes:
                out_vsf = os.path.join(DATA_DIR, 'vs_out.vsf')
                out_json = os.path.join(DATA_DIR, 'vs_out.json')
                res = host_apply(self.bridge_exe, host.store.latest_path(), [c for c, *_ in changes], out_vsf, out_json)
                if res.get('ok'):
                    try:
                        with open(out_json, 'r', encoding='utf-8-sig') as f:
                            data = json.load(f)
                    except Exception as e:
                        res = {'ok': False, 'reason': 'error', 'error': f'parse output: {e}'}
                    else:
                        host.store.apply_batch(out_vsf, [s for _, s, *_ in changes], [], False, data=data)
                        host.set_latest(data)
                        at = datetime.datetime.now(datetime.timezone.utc)
                        for _, _, mid, entry, override in changes:
                            state[str(mid)] = entry
                            if override:
                                self.overrides.append(dict(override, at=_utc_iso_ms(at)))
                        dirty = True
                        with self.lock:
                            self.applied += len(changes)
                            self.last_applied_at = at
                            self.overrides = self.overrides[-VS_OVERRIDES_REPORTED:]
                        log("VolleyStation: " + '; '.join(s for _, s, *_ in changes))
                        for _, _, mid, _, override in changes:
                            if override:
                                log(f"VolleyStation: match {abs(mid)} had a different score from staff "
                                    f"({override['was']}); VolleyStation's {override['now']} replaced it.")
                        host.push_latest(sync=True)
                        break
                index = res.get('index')
                if res.get('reason') == 'rejected' and isinstance(index, int) and 0 <= index < len(changes):
                    _, summary, mid, entry, _ = changes.pop(index)
                    # Remember it, so the same refused result isn't tried every pull; a new one from VolleyStation is.
                    state[str(mid)] = dict(entry, refused=str(res.get('error'))[:120])
                    dirty = True
                    errors.append(f"match {abs(mid)}: AES refused it ({res.get('error')})")
                    log(f"VolleyStation: AES refused {summary}: {res.get('error')}")
                    continue
                errors.append(f"not applied ({res.get('reason')}: {res.get('error')})")
                log(f"VolleyStation: results not applied ({res.get('reason')}: {res.get('error')}). Nothing "
                    f"changed; trying again at the next pull.")
                break
            if dirty:
                self.store.save(key, state)
            self._set(last_error='; '.join(errors)[:200] if errors else None)


# ── Relay hosting: Synchronize data (phase 7) ─────────────────────────────────
# AES desktop's Network screen has a Synchronize Data button: it pulls the event's registration data from AES (rosters
# and jersey numbers, team names, clubs, divisions; RequestEventSync) and merges it into the open file
# (SchedulerFile.UpdateWithSyncData). While Relay hosts, the dashboard's Synchronize data button does the same: it
# stamps syncDataRequestedAt, which comes back on the /hosting answer. SyncDataRunner (own thread) then:
#   1. pulls the answer with the saved AES login (AESBridge.exe --sync-data-json, login on stdin, AES_SESSION_LOCK)
#      into data/sync_answer.json (personal data, as the .vsf has: it never leaves this laptop);
#   2. previews AES's merge on the working copy (--sync-preview, nothing written). The bridge puts back every team
#      already in a pool or bracket that the answer drops or moves, so the merge keeps it where it plays;
#   3. nothing changed: "up_to_date", no version (teams or divisions kept with nothing else changed included: the
#      file already has them; the summary names them). Only rosters, names and clubs changed: applied at once. Teams
#      added, kept, removed or moved, divisions or event details changed along with a change (needsConfirm): it waits
#      for Apply or Discard on the dashboard (syncDataApplyRequestedAt / syncDataDiscardRequestedAt; only a stamp
#      later than the syncDataRequestedAt that started this preview counts: both are the dashboard's clock, so the
#      laptop's clock doesn't matter), at most SYNC_PREVIEW_MINUTES, then the answer expires;
#   4. Apply re-runs the merge on the working copy as it is then (--sync-apply: saved, verified by reload), under the
#      host's write_lock like a change batch, and keeps it as a version ("Synchronized with AES: 3 jersey numbers, 1
#      player added"). The next publish puts it online.
# The answer file is deleted after an apply, a discard, an expiry, a failure or "up to date". The report (syncData)
# carries counts and team and division names only, never a player's name.

SYNC_PREVIEW_MINUTES = 15
SYNC_ANSWER_FILE = 'sync_answer.json'


def bridge_sync_data(bridge_exe, request):
    """Run AESBridge.exe --sync-data-json with `request` (holding the login) on stdin. Returns its result line.
    Never logs the request. Holds AES_SESSION_LOCK, so it never overlaps a publish or a VolleyStation pull."""
    with AES_SESSION_LOCK:
        return _bridge_sync_data(bridge_exe, request)


def _bridge_sync_data(bridge_exe, request):
    try:
        ensure_data_dir()
        r = subprocess.run([bridge_exe, '--sync-data-json'], input=json.dumps(request).encode('utf-8'),
                           capture_output=True, timeout=240, cwd=DATA_DIR)
        lines = [l for l in r.stdout.decode('utf-8', 'replace').splitlines() if l.strip().startswith('{')]
        if lines:
            return json.loads(lines[-1])
        return {'ok': False, 'result': 'error', 'detail': f'no answer from the bridge (exit {r.returncode})'}
    except subprocess.TimeoutExpired:
        return {'ok': False, 'result': 'no_answer', 'detail': 'the bridge timed out'}
    except Exception as e:
        return {'ok': False, 'result': 'error', 'detail': type(e).__name__}


def sync_merge(bridge_exe, vsf, answer, out_vsf=None, out_json=None):
    """AESBridge.exe --sync-preview (no outputs) or --sync-apply. Returns its result line."""
    args = [bridge_exe, '--sync-preview', vsf, answer] if out_vsf is None else \
        [bridge_exe, '--sync-apply', vsf, answer, out_vsf] + ([out_json] if out_json else [])
    try:
        r = subprocess.run(args, capture_output=True, timeout=600)
        lines = [l for l in r.stdout.decode('utf-8', 'replace').splitlines() if l.strip().startswith('{')]
        if lines:
            return json.loads(lines[-1])
        return {'ok': False, 'reason': 'error', 'error': (r.stderr.decode('utf-8', 'replace').strip()
                                                          or f'no result (exit {r.returncode})')[:200]}
    except subprocess.TimeoutExpired:
        return {'ok': False, 'reason': 'error', 'error': 'the bridge timed out'}
    except Exception as e:
        return {'ok': False, 'reason': 'error', 'error': f'bridge: {type(e).__name__}: {e}'}


def _plural(n, one, many=None):
    return f"{n} {one if n == 1 else (many or one + 's')}"


def sync_label(summary):
    """'Synchronized with AES: 3 jersey numbers, 1 player added': counts only, never a name."""
    s = summary or {}
    total = lambda key: sum(int(x.get('count') or 0) for x in s.get(key) or [])
    parts = []
    if total('jerseyNumbers'):
        parts.append(_plural(total('jerseyNumbers'), 'jersey number'))
    if total('playersAdded'):
        parts.append(_plural(total('playersAdded'), 'player') + ' added')
    if total('playersRemoved'):
        parts.append(_plural(total('playersRemoved'), 'player') + ' removed')
    for key, word in (('teamsChanged', 'changed'), ('teamsAdded', 'added'), ('teamsKept', 'kept'),
                      ('teamsRemoved', 'removed'), ('teamsMoved', 'moved to another division')):
        if s.get(key):
            parts.append(_plural(len(s[key]), 'team') + ' ' + word)
    div = s.get('divisions') or {}
    if div.get('added'):
        parts.append(_plural(len(div['added']), 'division') + ' added')
    if div.get('changed'):
        parts.append(_plural(len(div['changed']), 'division') + ' changed')
    event = s.get('eventChanged') or []
    if event:
        parts.append('event ' + ' and '.join('details' if e == 'other' else e for e in event) + ' changed')
    if s.get('otherChanges'):
        parts.append(_plural(int(s['otherChanges']), 'other change'))
    return 'Synchronized with AES' + (': ' + ', '.join(parts) if parts else '')


def _parse_iso(value):
    try:
        return datetime.datetime.fromisoformat(str(value).replace('Z', '+00:00'))
    except (TypeError, ValueError):
        return None


def _stamp_after(stamp, request):
    """True when dashboard stamp `stamp` is later than dashboard stamp `request` (both ISO, the dashboard's clock, so
    the laptop's clock never enters into it). Either unreadable: False."""
    def utc(value):
        t = _parse_iso(value)
        if t is not None and t.tzinfo is None:
            t = t.replace(tzinfo=datetime.timezone.utc)
        return t
    t, r = utc(stamp), utc(request)
    return t is not None and r is not None and t > r


SYNC_FAILURES = ('not_signed_in', 'sign_in_invalid', 'sign_in_failed', 'sync_denied', 'sync_failed', 'no_answer',
                 'connect_failed', 'version_refused')


class SyncDataRunner:
    """Synchronize data while hosting: the three request stamps, the pull, the preview and the apply. Its own thread:
    a pull of a big event takes a while and must not hold up the report, a batch or a publish."""

    def __init__(self, host, publisher, bridge_exe):
        self.host = host
        self.publisher = publisher
        self.bridge_exe = bridge_exe
        self.lock = threading.Lock()
        self.hosting_key = None
        self.reset()

    def answer_path(self):
        return os.path.join(DATA_DIR, SYNC_ANSWER_FILE)

    def _drop_answer(self):
        try:
            os.remove(self.answer_path())
        except FileNotFoundError:
            pass

    def reset(self):
        """Per-hosting state; stamps already on the dashboard when hosting starts are old, not new."""
        self._drop_answer()
        with self.lock:
            self.hosting_key = None
            self.state = 'idle'
            self.request_handled = self.host.sync_data_requested
            self.apply_handled = self.host.sync_data_apply_requested
            self.discard_handled = self.host.sync_data_discard_requested
            self.at = None
            self.result = None
            self.detail = None
            self.version = None
            self.needs_confirm = False
            self.expires_at = None
            self.summary = None
            self.preview_request = None  # the syncDataRequestedAt that started the preview waiting

    @staticmethod
    def empty_fields():
        return {'syncData': None}

    def report_fields(self):
        with self.lock:
            if self.hosting_key is None:
                return {'syncData': None}
            return {'syncData': {
                'state': self.state,
                'requestHandled': self.request_handled,
                'applyHandled': self.apply_handled,
                'discardHandled': self.discard_handled,
                'at': _utc_iso_ms(self.at) if self.at else None,
                'result': self.result,
                'detail': self.detail,
                'version': self.version,
                'needsConfirm': self.needs_confirm,
                'expiresAt': _utc_iso_ms(self.expires_at) if self.expires_at else None,
                'summary': self.summary,
            }}

    def _set(self, **kw):
        kw.setdefault('at', datetime.datetime.now(datetime.timezone.utc))
        with self.lock:
            for k, v in kw.items():
                setattr(self, k, v)

    def _finish(self, state, result, detail=None, **kw):
        """A pull, preview or apply ended: the answer goes, no preview waits."""
        self._drop_answer()
        self._set(state=state, result=result, detail=detail, needs_confirm=False, expires_at=None, **kw)

    def run(self, stop_event):
        while not stop_event.is_set():
            try:
                self.step()
            except Exception as e:
                log(f"Synchronize data error: {type(e).__name__}: {e}")
                self._finish('failed', 'error', type(e).__name__)
            stop_event.wait(1)

    def step(self, now=None):
        now = now or datetime.datetime.now(datetime.timezone.utc)
        hosted = self.host.hosted()
        if not hosted:
            if self.hosting_key is not None:
                self.reset()
            return
        if self.hosting_key != hosted['path']:
            self.reset()
            self._set(hosting_key=hosted['path'], at=None)
        host = self.host
        # Apply and Discard act only on the preview that is waiting.
        if host.sync_data_discard_requested and host.sync_data_discard_requested != self.discard_handled:
            stamp = host.sync_data_discard_requested
            self._set(discard_handled=stamp, at=self.at)
            if self.state == 'preview' and _stamp_after(stamp, self.preview_request):
                log("Synchronize data: discarded on the dashboard; nothing changed.")
                self._finish('done', 'discarded', summary=self.summary)
        if host.sync_data_apply_requested and host.sync_data_apply_requested != self.apply_handled:
            stamp = host.sync_data_apply_requested
            self._set(apply_handled=stamp, at=self.at)
            if self.state == 'preview' and _stamp_after(stamp, self.preview_request):
                self.apply(hosted)
            else:
                log("Synchronize data: an Apply with no preview waiting (or older than it) was ignored.")
        if self.state == 'preview' and self.expires_at and now >= self.expires_at:
            log(f"Synchronize data: the preview expired after {SYNC_PREVIEW_MINUTES} minutes; press Synchronize data "
                "again.")
            self._finish('done', 'expired', summary=self.summary)
        if host.sync_data_requested and host.sync_data_requested != self.request_handled:
            self._set(request_handled=host.sync_data_requested, at=self.at)
            self.sync(hosted)

    def sync(self, hosted):
        """Pull, preview, and apply at once when nothing needs the director's OK."""
        ev = (hosted.get('data') or {}).get('event', {})
        event_id = ev.get('eventId')
        if not isinstance(event_id, int) or isinstance(event_id, bool) or event_id <= 0 or ev.get('manualAddition'):
            log("Synchronize data: a hand-built event has no AES registration to pull.")
            self._finish('failed', 'no_event_id', summary=None, version=None)
            return
        if self.host.conflict:
            self._finish('failed', 'error', 'the dropped file is in conflict; choose on the dashboard first',
                         summary=None, version=None)
            return
        login = load_aes_login()
        if not login:
            self.publisher._set(signed_in=False)
            self._finish('failed', 'not_signed_in', summary=None, version=None)
            log("Synchronize data: not signed in to AES. Sign in at this window (S).")
            return
        self._drop_answer()
        self._set(state='pulling', result=None, detail=None, summary=None, version=None, needs_confirm=False,
                  expires_at=None)
        log("Synchronize data: pulling the event's registration data from AES ...")
        result = bridge_sync_data(self.bridge_exe, {'email': login[0], 'password': login[1], 'eventId': event_id,
                                                    'answerFile': self.answer_path()})
        login = None
        word = result.get('result') or 'error'
        if word != 'answer':
            detail = result.get('detail')
            if word == 'sign_in_invalid':
                forget_aes_login()
                self.publisher._set(signed_in=False)
                if self.publisher.signin:
                    self.publisher.signin.skipped = False
            if word not in SYNC_FAILURES:
                detail, word = (word + (': ' + detail if detail else '')), 'error'
            log(f"Synchronize data: pull failed ({word}{': ' + detail if detail else ''}).")
            self._finish('failed', word, (detail or '')[:200] or None)
            return
        counts = result.get('counts') or {}
        log(f"Synchronize data: AES answered in {result.get('seconds')} s ({counts.get('teams', '?')} teams, "
            f"{counts.get('rosterEntries', '?')} roster entries); previewing ...")
        preview = sync_merge(self.bridge_exe, self.host.store.latest_path(), self.answer_path())
        if not preview.get('ok'):
            self._merge_failed('preview', preview)
            return
        summary = preview.get('summary')
        if preview.get('result') == 'up_to_date':
            log("Synchronize data: already up to date; nothing changed." + self._kept_note(summary))
            self._finish('done', 'up_to_date', summary=summary)
            return
        if not preview.get('needsConfirm'):
            self.apply(hosted)
            return
        now = datetime.datetime.now(datetime.timezone.utc)
        self._set(state='preview', result='preview', detail=None, summary=summary, needs_confirm=True,
                  expires_at=now + datetime.timedelta(minutes=SYNC_PREVIEW_MINUTES), at=now,
                  preview_request=self.request_handled)
        log(f"Synchronize data: {sync_label(summary)[len('Synchronized with AES: '):]} - waiting for Apply or Discard "
            f"on the dashboard ({SYNC_PREVIEW_MINUTES} minutes)." + self._kept_note(summary))

    @staticmethod
    def _kept_note(summary):
        kept = (summary or {}).get('teamsKept') or []
        return ''.join(f" {k.get('team')}: {'dropped' if k.get('reason') == 'dropped' else 'moved to another division'} "
                       f"online, kept because it's in {k.get('play')}." for k in kept)

    def _merge_failed(self, what, res):
        reason = res.get('reason') or 'error'
        word = reason if reason in ('rejected',) else 'error'
        detail = f"{reason}: {res.get('error')}" if word == 'error' else res.get('error')
        log(f"Synchronize data: the {what} failed ({reason}: {res.get('error')}). Nothing changed.")
        self._finish('failed', word, (detail or '')[:200] or None)

    def apply(self, hosted):
        """Re-run the merge on the working copy as it is now, under the write lock (never racing a batch), save it as
        a version and feed the dashboard."""
        host = self.host
        self._set(state='applying', detail=None)
        with host.write_lock:
            if not host.hosted() or host.conflict:
                self._finish('failed', 'error', 'not hosting, or the dropped file is in conflict')
                return
            out_vsf = os.path.join(DATA_DIR, 'sync_out.vsf')
            out_json = os.path.join(DATA_DIR, 'sync_out.json')
            res = sync_merge(self.bridge_exe, host.store.latest_path(), self.answer_path(), out_vsf, out_json)
            if not res.get('ok'):
                self._merge_failed('apply', res)
                return
            summary = res.get('summary')
            if res.get('result') == 'up_to_date':
                log("Synchronize data: already up to date; nothing changed." + self._kept_note(summary))
                self._finish('done', 'up_to_date', summary=summary)
                return
            try:
                with open(out_json, 'r', encoding='utf-8-sig') as f:
                    data = json.load(f)
            except Exception as e:
                self._finish('failed', 'error', f'parse output: {type(e).__name__}')
                return
            label = sync_label(summary)
            entry = host.store.apply_batch(out_vsf, [label], [], True, data=data)
            host.set_latest(data)
            log(f"Synchronize data: version {entry['number']}: {label}." + self._kept_note(summary))
            self._finish('done', 'applied', summary=summary, version=entry['number'])
        host.push_latest(sync=True)


# ── Relay hosting: AES sign-in and publishing (phase 2) ────────────────────────
# While hosting, Relay Sync publishes the hosted file to AES's results site the way AES desktop's "Auto Update"
# does: every N minutes (the director's setting on the dashboard, 3-60, default 3) whether or not anything changed,
# the first time right after hosting starts and the sign-in is good, then on the timer only. "Publish now" on the
# dashboard comes back on the /hosting answer (publishNowRequestedAt), which Relay Sync reads every 10 seconds
# while hosting; the outbox isn't polled while hosting (no AES connection, write-back off).
#
# The AES email and password are typed at this console, checked with AES, and saved encrypted for this Windows
# user (DPAPI) in data/aes_login.dat. They go to the bridge on stdin only (AESBridge.exe --publish-json), never on a
# command line, in the environment, in a log line or in a report.
#
# After each publish Relay Sync reads the event back from AES's public results API (/courts/{date}/240, once per
# event date) and checks the matches' courts, teams and outcomes against what it published. Before each timed
# publish it reads it again: if the online event no longer matches Relay's last (confirmed) publish, someone else
# published it (AES desktop's Auto Update, usually). It stops auto-publishing and reports it; Publish now resumes.

PUBLISH_INTERVAL_DEFAULT = 3   # minutes, as AES desktop's Auto Update
PUBLISH_INTERVAL_MIN = 3
PUBLISH_INTERVAL_MAX = 60
READBACK_DELAY = 30            # seconds after a publish before reading the event back
READBACK_RETRY_DELAY = 60      # once more, this much later, if the first read-back didn't match yet
AES_RESULTS_API = 'https://results.advancedeventsystems.com/api/event/'
AES_LOGIN_FILE = os.path.join(DATA_DIR, 'aes_login.dat')
_DPAPI_ENTROPY = b'Relay Sync AES login v1'


def clamp_publish_interval(value):
    """The dashboard's interval in whole minutes, clamped to 3-60; the default for anything else."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return PUBLISH_INTERVAL_DEFAULT
    return max(PUBLISH_INTERVAL_MIN, min(PUBLISH_INTERVAL_MAX, int(value)))


# DPAPI (CryptProtectData for the current Windows user), through ctypes so no extra package is needed.
def _dpapi(data, protect):
    import ctypes
    from ctypes import wintypes

    class BLOB(ctypes.Structure):
        _fields_ = [('cbData', wintypes.DWORD), ('pbData', ctypes.POINTER(ctypes.c_char))]

    def blob(b):
        buf = ctypes.create_string_buffer(b, len(b))
        return BLOB(len(b), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char))), buf

    crypt32, kernel32 = ctypes.windll.crypt32, ctypes.windll.kernel32
    src, _keep1 = blob(data)
    ent, _keep2 = blob(_DPAPI_ENTROPY)
    out = BLOB()
    CRYPTPROTECT_UI_FORBIDDEN = 0x1
    fn = crypt32.CryptProtectData if protect else crypt32.CryptUnprotectData
    if protect:
        ok = fn(ctypes.byref(src), 'Relay Sync AES login', ctypes.byref(ent), None, None,
                CRYPTPROTECT_UI_FORBIDDEN, ctypes.byref(out))
    else:
        ok = fn(ctypes.byref(src), None, ctypes.byref(ent), None, None, CRYPTPROTECT_UI_FORBIDDEN, ctypes.byref(out))
    if not ok:
        raise OSError(f"DPAPI failed ({ctypes.GetLastError()})")
    try:
        return ctypes.string_at(out.pbData, out.cbData)
    finally:
        kernel32.LocalFree(out.pbData)


def load_aes_login():
    """(email, password) from data/aes_login.dat, or None (none saved, or another Windows user's file)."""
    try:
        with open(AES_LOGIN_FILE, 'rb') as f:
            raw = f.read()
        login = json.loads(_dpapi(raw, protect=False).decode('utf-8'))
        if login.get('email') and login.get('password'):
            return login['email'], login['password']
    except FileNotFoundError:
        return None
    except Exception as e:
        log(f"Saved AES login can't be read ({type(e).__name__}); you'll be asked to sign in again.")
    return None


def save_aes_login(email, password):
    ensure_data_dir()
    raw = _dpapi(json.dumps({'email': email, 'password': password}).encode('utf-8'), protect=True)
    tmp = AES_LOGIN_FILE + '.tmp'
    with open(tmp, 'wb') as f:
        f.write(raw)
    os.replace(tmp, AES_LOGIN_FILE)


def forget_aes_login():
    """Delete the saved login. Returns True if there was one."""
    try:
        os.remove(AES_LOGIN_FILE)
        return True
    except FileNotFoundError:
        return False


# One AES sync-service session at a time from this laptop: a publish, a sign-in check and a VolleyStation pull use the
# same login, and are never signed in together (phase 5). Not the host's write_lock, so a pull or a publish never holds
# up a batch.
AES_SESSION_LOCK = threading.Lock()


def bridge_aes(bridge_exe, request):
    """Run AESBridge.exe --publish-json with `request` (holding the login) on stdin. Returns its result line
    ({'ok', 'result', 'bytes', 'detail'}). Never logs the request. Holds AES_SESSION_LOCK while it runs."""
    with AES_SESSION_LOCK:
        return _bridge_aes(bridge_exe, request)


def _bridge_aes(bridge_exe, request):
    try:
        ensure_data_dir()
        # cwd data/: AES's connection class writes its own errors.log into the working folder.
        r = subprocess.run([bridge_exe, '--publish-json'], input=json.dumps(request).encode('utf-8'),
                           capture_output=True, timeout=150, cwd=DATA_DIR)
        lines = [l for l in r.stdout.decode('utf-8', 'replace').splitlines() if l.strip().startswith('{')]
        if lines:
            return json.loads(lines[-1])
        return {'ok': False, 'result': 'error', 'detail': f'no answer from the bridge (exit {r.returncode})'}
    except subprocess.TimeoutExpired:
        return {'ok': False, 'result': 'no_answer', 'detail': 'the bridge timed out'}
    except Exception as e:
        return {'ok': False, 'result': 'error', 'detail': type(e).__name__}


# ── Read-back ──
# A "view" is what AES's public site shows for the event, per match: {matchId: (court, hasOutcome, team1, team2)}.
# The expected view comes from the hosted file's parse; the online one from /courts/{date}/240. AES shows a team as
# "<name> (<seed or region>)", so a team matches when the online text is ours, or ours plus a " (...)" suffix.

def event_dates(tournament_data):
    """The dates (yyyy-mm-dd) that have matches on a court."""
    return sorted({m['startTime'][:10] for m in (tournament_data or {}).get('matches', [])
                   if m.get('courtName') and isinstance(m.get('startTime'), str) and len(m['startTime']) >= 10})


def expected_view(tournament_data):
    return {m['matchId']: (m.get('courtName') or '', bool(m.get('decided')), m.get('team1') or '', m.get('team2') or '')
            for m in (tournament_data or {}).get('matches', [])
            if m.get('courtName') and isinstance(m.get('startTime'), str)}


def fetch_online_view(key, dates, timeout=20):
    """The online view across `dates` (one GET per date), or None if AES's API can't be read."""
    view = {}
    for d in dates:
        url = f"{AES_RESULTS_API}{urllib.parse.quote(key, safe='')}/courts/{d}/240"
        req = urllib.request.Request(url, headers={'User-Agent': 'Relay Sync', 'Accept': 'application/json'})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                body = json.loads(resp.read().decode('utf-8') or 'null') or {}
        except Exception:
            return None
        for court in body.get('CourtSchedules') or []:
            for m in court.get('CourtMatches') or []:
                if isinstance(m.get('MatchId'), int):
                    view[m['MatchId']] = (court.get('Name') or '', bool(m.get('HasOutcome')),
                                          m.get('FirstTeamText') or '', m.get('SecondTeamText') or '')
    return view


def _team_matches(online, ours):
    if not ours:
        return True  # an unresolved slot: AES shows its own placeholder text
    return online == ours or (online.startswith(ours + ' (') and online.endswith(')'))


def view_differences(online, expected):
    """How many matches differ between the online view and the expected one (missing, extra or changed)."""
    n = len(set(online) ^ set(expected))
    for mid in set(online) & set(expected):
        oc, oo, o1, o2 = online[mid]
        ec, eo, e1, e2 = expected[mid]
        if oc != ec or oo != eo or not _team_matches(o1, e1) or not _team_matches(o2, e2):
            n += 1
    return n


class RelayPublisher:
    """Publishes the hosted file on its own thread (a publish can take a minute; the 10-second report must go on)."""

    def __init__(self, host, bridge_exe):
        self.host = host
        self.bridge_exe = bridge_exe
        self.signin = None              # AesSignIn, set by monitor()
        self.lock = threading.Lock()
        self.signed_in = load_aes_login() is not None
        self.reset()

    def reset(self):
        """Per-hosting state; called when hosting starts or stops."""
        with self.lock:
            self.hosting_key = None       # the hosted path this state belongs to
            self.last_publish_at = None
            self.last_result = None       # the bridge's result word
            self.next_publish_at = None
            self.published_view = None    # the expected view of the last successful publish
            self.read_back = None         # 'match' | 'differs' | 'unavailable'
            self.confirmed = False        # the read-back after the last publish matched
            self.other_publisher_at = None
            self.publishing = False
            self.publish_now_handled = self.host.publish_now_requested  # an old request isn't a new one

    @staticmethod
    def empty_fields():
        return {'signedIn': None, 'publishing': None, 'publishIntervalMinutes': None, 'lastPublishAt': None,
                'lastPublishResult': None, 'nextPublishAt': None, 'readBack': None, 'otherPublisherAt': None,
                'publishNowHandled': None}

    def report_fields(self):
        """The publish state for the /hosting report (never the email)."""
        with self.lock:
            return {
                'signedIn': self.signed_in,
                'publishing': self.publishing,
                'publishIntervalMinutes': self.host.publish_interval,
                'lastPublishAt': _utc_iso_ms(self.last_publish_at) if self.last_publish_at else None,
                'lastPublishResult': self.last_result,
                'nextPublishAt': _utc_iso_ms(self.next_publish_at) if self.next_publish_at else None,
                'readBack': self.read_back,
                'otherPublisherAt': _utc_iso_ms(self.other_publisher_at) if self.other_publisher_at else None,
                'publishNowHandled': self.publish_now_handled,
            }

    def _set(self, **kw):
        with self.lock:
            for k, v in kw.items():
                setattr(self, k, v)

    def run(self, stop_event):
        while not stop_event.is_set():
            try:
                self.step(stop_event)
            except Exception as e:
                log(f"Publish error: {type(e).__name__}: {e}")
                self._set(publishing=False)
            stop_event.wait(1)

    def step(self, stop_event):
        hosted = self.host.hosted()
        if not hosted:
            if self.hosting_key is not None:
                self.reset()
            return
        if self.hosting_key != hosted['path']:
            self.reset()
            self._set(hosting_key=hosted['path'])
        if not self.signed_in:
            if self.signin:
                self.signin.request()
            return
        if self.host.conflict:
            return  # the dropped file changed under Relay's versions: nothing is published until the director chooses

        now = datetime.datetime.now(datetime.timezone.utc)
        requested = self.host.publish_now_requested
        publish_now = requested is not None and requested != self.publish_now_handled
        if self.host.publish_requested.is_set():  # "Publish this version" made a new latest version
            self.host.publish_requested.clear()
            publish_now = True
        # The next timed publish: the last attempt plus the interval (which the director may have changed since);
        # none while paused for another publisher.
        if self.last_publish_at:
            due = None if self.other_publisher_at else \
                self.last_publish_at + datetime.timedelta(minutes=self.host.publish_interval)
            if due != self.next_publish_at:
                self._set(next_publish_at=due)
        if publish_now:
            kind = 'now'
        elif self.last_result is None:
            kind = 'first'
        elif self.other_publisher_at is None and self.next_publish_at and now >= self.next_publish_at:
            kind = 'timed'
        else:
            return
        self.cycle(hosted, kind, requested, stop_event)

    def cycle(self, hosted, kind, requested, stop_event):
        key = hosted['key']
        # Publish a copy of the latest version taken now, so a batch saved meanwhile can't change the file mid-publish
        # and the read-back compares with exactly what was sent.
        publish_path = os.path.join(DATA_DIR, 'relay_publish.vsf')
        with self.host.lock:
            hosted = dict(self.host.current) if self.host.current else hosted
            shutil.copyfile(self.host.latest_path, publish_path)
        dates = event_dates(hosted['data'])
        if kind == 'timed' and self.confirmed and self.published_view is not None:
            online = fetch_online_view(key, dates)
            if online is not None and view_differences(online, self.published_view):
                at = datetime.datetime.now(datetime.timezone.utc)
                self._set(other_publisher_at=at, next_publish_at=None)  # read_back stays about Relay's own publish
                log("Publish: the event online has changed since Relay's last publish - someone else published it "
                    "(AES desktop's Auto Update?). Auto-publish is paused; turn that off, then Publish now on the dashboard.")
                return

        login = load_aes_login()
        if not login:
            self._set(signed_in=False)
            return
        started = datetime.datetime.now(datetime.timezone.utc)
        self._set(publishing=True, publish_now_handled=requested)
        log(f"Publish: {'publishing now (dashboard)' if kind == 'now' else 'publishing'} to AES ...")
        result = bridge_aes(self.bridge_exe, {'action': 'publish', 'email': login[0], 'password': login[1],
                                              'file': publish_path, 'key': key, 'forceResultsImport': False})
        login = None
        word = result.get('result') or 'error'
        interval = datetime.timedelta(minutes=self.host.publish_interval)
        self._set(publishing=False, last_publish_at=started, last_result=word, next_publish_at=started + interval)
        if word == 'published':
            log(f"Publish: AES accepted it ({result.get('bytes', 0):,} bytes). Next at "
                f"{(started + interval).astimezone().strftime('%H:%M')}.")
            self._set(other_publisher_at=None, published_view=expected_view(hosted['data']), confirmed=False,
                      read_back=None)
            self.read_back_after(key, dates, stop_event)
            return
        if word == 'sign_in_invalid':
            forget_aes_login()
            self._set(signed_in=False)
            if self.signin:
                self.signin.skipped = False
            log("Publish: AES didn't accept the saved login. Sign in again at this window.")
            return
        log(f"Publish: failed ({word}{': ' + result['detail'] if result.get('detail') else ''}). "
            f"Trying again at {(started + interval).astimezone().strftime('%H:%M')}.")

    def read_back_after(self, key, dates, stop_event):
        """Read the event back from AES and check it against what was just published."""
        for delay in (READBACK_DELAY, READBACK_RETRY_DELAY):
            if stop_event.wait(delay) or not self.host.hosted():
                return
            online = fetch_online_view(key, dates)
            if online is None:
                self._set(read_back='unavailable')
                continue
            n = view_differences(online, self.published_view or {})
            if n == 0:
                self._set(read_back='match', confirmed=True)
                log(f"Publish: read back from AES's results site; {len(online)} matches match.")
                return
            self._set(read_back='differs')
        if self.read_back == 'differs':
            log("Publish: AES's results site doesn't show what was published yet.")
        elif self.read_back == 'unavailable':
            log("Publish: couldn't read the event back from AES's results site.")


class AesSignIn:
    """The console side: asks for the AES login when the publisher needs one, and watches for the F key (forget the
    saved login). Runs on its own thread; the prompt holds log lines back so they don't print over it."""

    def __init__(self, publisher, bridge_exe):
        self.publisher = publisher
        self.bridge_exe = bridge_exe
        self.wanted = threading.Event()
        self.skipped = False   # Enter with no email: don't ask again until S is pressed or hosting restarts
        self.console = _has_console_input()
        self.warned = False

    def request(self):
        if not self.skipped:
            self.wanted.set()
        if not self.console and not self.warned:
            log("Publish: not signed in to AES, and there's no console window to sign in from.")
            self.warned = True

    def run(self, stop_event):
        if not self.console:
            return
        import msvcrt
        _enable_vt()
        while not stop_event.is_set():
            if self.wanted.is_set() and not self.publisher.signed_in:
                self.wanted.clear()
                self.prompt()
                continue
            self.wanted.clear()
            if msvcrt.kbhit():
                ch = msvcrt.getwch().lower()
                if ch == 'f':
                    self.forget()
                elif ch == 's' and not self.publisher.signed_in:
                    self.skipped = False
                    self.prompt()
            stop_event.wait(0.2)

    def forget(self):
        self.skipped = True  # first, so the publisher doesn't ask for a sign-in in between
        had = forget_aes_login()
        self.publisher._set(signed_in=False)
        log("Publish: forgot the saved AES login." if had else "Publish: no AES login was saved.")
        log("Publish: press S to sign in.")

    def prompt(self):
        """Ask until AES accepts the login or the director skips. Every line the prompt printed (the typed email
        among them) is cleared from the window afterwards; one outcome line is left."""
        _hold_log(True)
        lines = 0
        outcome = None
        try:
            print("\n  AES sign-in, to publish this event to AES's results site.")
            print("  Saved encrypted for this Windows user on this computer only. Enter with no email skips.")
            lines = 3
            while True:
                email = input("  AES email: ").strip()
                lines += 1
                if not email:
                    self.skipped = True
                    outcome = "Publish: AES sign-in skipped. Press S to sign in."
                    return
                password = getpass.getpass("  AES password: ")
                print("  Checking with AES ...")
                lines += 2
                result = bridge_aes(self.bridge_exe, {'action': 'signin', 'email': email, 'password': password})
                word = result.get('result')
                if word == 'signed_in':
                    save_aes_login(email, password)
                    email = password = None
                    self.skipped = False
                    self.publisher._set(signed_in=True)
                    outcome = "Publish: signed in to AES. Press F to forget the saved login."
                    return
                email = password = None
                if word == 'sign_in_invalid':
                    print("  AES didn't accept that email and password. Try again.")
                else:
                    print(f"  Couldn't check the sign-in with AES ({word}). Try again, or Enter to skip.")
                lines += 1
        except (EOFError, KeyboardInterrupt):
            self.skipped = True
            outcome = "Publish: AES sign-in cancelled. Press S to sign in."
        finally:
            _erase_lines(lines)
            _hold_log(False)
            if outcome:
                log(outcome)


def _has_console_input():
    """True when stdin is a real Windows console (isatty() is also true for NUL, so ask the console itself)."""
    if os.name != 'nt' or sys.stdin is None:
        return False
    try:
        import ctypes, msvcrt
        mode = ctypes.c_uint32()
        return bool(ctypes.windll.kernel32.GetConsoleMode(msvcrt.get_osfhandle(sys.stdin.fileno()), ctypes.byref(mode)))
    except Exception:
        return False


ENABLE_QUICK_EDIT_MODE = 0x0040
ENABLE_EXTENDED_FLAGS = 0x0080  # must be set for a change to the QuickEdit bit to take


def quick_edit_off(mode):
    """The console input mode with QuickEdit off (and everything else kept)."""
    return (mode & ~ENABLE_QUICK_EDIT_MODE) | ENABLE_EXTENDED_FLAGS


def _disable_quick_edit():
    """Turn off the console's QuickEdit mode. With it on, a click or selection in the Relay Sync window pauses the
    program at its next log line until Esc or a right-click: while hosting that stops scores, finishes and publishing
    (a 35 s stall in the 2026-12-08 rehearsal). Copying text still works from the window menu (Edit > Mark)."""
    if os.name != 'nt':
        return
    try:
        import ctypes
        k = ctypes.windll.kernel32
        h = k.GetStdHandle(-10)  # STD_INPUT_HANDLE
        mode = ctypes.c_uint32()
        if k.GetConsoleMode(h, ctypes.byref(mode)):
            k.SetConsoleMode(h, quick_edit_off(mode.value))
    except Exception:
        pass


def _enable_vt():
    """Let the console take the escape codes _erase_lines uses (Windows 10+)."""
    try:
        import ctypes
        k = ctypes.windll.kernel32
        h = k.GetStdHandle(-11)
        mode = ctypes.c_uint32()
        if k.GetConsoleMode(h, ctypes.byref(mode)):
            k.SetConsoleMode(h, mode.value | 0x0004)
    except Exception:
        pass


def _erase_lines(n):
    """Clear the last n lines of the console, so the typed email doesn't stay on screen."""
    if n <= 0:
        return
    sys.stdout.write(f"\x1b[{n}F\x1b[J")
    sys.stdout.flush()


def _on_console_close(relay_host):
    """Write the '(Relay latest)' file when the console window is closed (Windows gives a few seconds)."""
    if os.name != 'nt':
        return
    import ctypes
    from ctypes import wintypes
    HANDLER = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.DWORD)

    def handler(event):
        if event in (2, 5, 6):  # CTRL_CLOSE_EVENT, CTRL_LOGOFF_EVENT, CTRL_SHUTDOWN_EVENT
            try:
                relay_host.stop_hosting()
            except Exception:
                pass
        return False

    _on_console_close.handler = HANDLER(handler)  # keep a reference
    ctypes.windll.kernel32.SetConsoleCtrlHandler(_on_console_close.handler, True)


class _HostingStarted(Exception):
    """Raised inside the AES loop when Relay Sync starts hosting, to drop the AES connection."""

# ── Main loop ──────────────────────────────────────────────────────────────────

def monitor(cfg):
    host        = cfg.get('aes', 'host',     fallback='127.0.0.1')
    port        = cfg.getint('aes', 'port',  fallback=17471)
    password    = cfg.get('aes', 'password', fallback='')
    base_url    = cfg.get('dashboard', 'endpoint',        fallback='').strip()
    ingest_key  = cfg.get('dashboard', 'ingest_key',      fallback='').strip()
    timeout     = cfg.getint('dashboard', 'timeout',      fallback=10)
    cf_id       = cfg.get('dashboard', 'cf_client_id',    fallback='').strip()
    cf_secret   = cfg.get('dashboard', 'cf_client_secret',fallback='').strip()
    cf_headers  = {'CF-Access-Client-Id': cf_id, 'CF-Access-Client-Secret': cf_secret} if cf_id else None
    allow_writeback       = cfg.getboolean('aes', 'allow_writeback', fallback=False)
    outbox_poll_interval  = cfg.getint('dashboard', 'outbox_poll_interval', fallback=5)

    ensure_data_dir()
    bridge_rel = cfg.get('bridge', 'exe', fallback='').strip()
    bridge_exe, bridge_how = resolve_bridge(bridge_rel)
    if bridge_exe:
        log(f"Bridge: using {bridge_exe} ({bridge_how})")
    else:
        log(f"WARNING: AESBridge.exe not found (looked for [bridge] exe, app/AESBridge.exe, "
            f"AESBridge.exe next to {exe_name()}, dev path)")
        log(f"         Raw binary will be saved but scores won't be parsed or pushed")

    print(f"\n{'═'*62}")
    print(f"  Relay Sync  ({exe_name()})")
    print(f"  Version:   {BUILD_LABEL}")
    print(f"  Supports:  {', '.join(CAPABILITIES)}")
    print(f"{'═'*62}")
    print(f"  AES:       {host}:{port}")
    print(f"  Config:    {CONFIG_PATH}")
    print(f"  Data:      {DATA_DIR}")
    print(f"  Bridge:    {bridge_exe or 'NOT FOUND'}")
    print(f"  Ingest:    {base_url or '(not configured — set in aes_config.ini)'}")
    print(f"  Write-back: {'ENABLED — dashboard corrections will be sent into AES' if allow_writeback else 'disabled (read-only)'}")
    print(f"  Hosting:   drop the event's .vsf here and turn on Host in Relay (event Settings) to run without AES;")
    print(f"             dashboard changes are then applied to Relay's own copy (data/versions), whatever Write-back says")
    print(f"  Press Ctrl+C to stop")
    print(f"{'─'*62}\n")

    prev_data  = None
    update_num = 0

    relay_host = None
    if base_url and ingest_key and bridge_exe:
        relay_host = RelayHost(base_url, ingest_key, timeout, cf_headers, bridge_exe)
        publisher = RelayPublisher(relay_host, bridge_exe)
        publisher.signin = AesSignIn(publisher, bridge_exe)
        relay_host.publisher = publisher
        batcher = RelayBatcher(relay_host, bridge_exe, outbox_poll_interval)
        vs_puller = VsResultsPuller(relay_host, publisher, bridge_exe)
        relay_host.vs_puller = vs_puller
        sync_runner = SyncDataRunner(relay_host, publisher, bridge_exe)
        relay_host.sync_runner = sync_runner
        stop_hosting_threads = threading.Event()
        threading.Thread(target=sync_runner.run, args=(stop_hosting_threads,), daemon=True).start()
        threading.Thread(target=vs_puller.run, args=(stop_hosting_threads,), daemon=True).start()
        threading.Thread(target=batcher.run, args=(stop_hosting_threads,), daemon=True).start()
        threading.Thread(target=relay_host.run, args=(stop_hosting_threads,), daemon=True).start()
        threading.Thread(target=publisher.run, args=(stop_hosting_threads,), daemon=True).start()
        threading.Thread(target=publisher.signin.run, args=(stop_hosting_threads,), daemon=True).start()
        _on_console_close(relay_host)

    while True:
        if relay_host and relay_host.hosting.is_set():
            # Hosting the dropped .vsf: no AES connection until it stops (switch off, file removed).
            try:
                while relay_host.hosting.is_set():
                    time.sleep(1)
            except KeyboardInterrupt:
                relay_host.stop_hosting()
                log("Shutting down."); break
            continue
        last_snapshot = None  # reset on each new connection → always push snapshot on connect
        last_sent_pools = {}  # {playId: _pool_signature()} — re-baselined by that first snapshot
        last_sent_brackets = {}  # {playId: _bracket_signature()} — likewise
        log(f"Connecting to {host}:{port}...")
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
            sock.connect((host, port))
            log("Connected — completing handshake...")
            cin, cout = client_init(sock, password)
            sock.settimeout(1.0)   # lets Ctrl+C interrupt blocking recv on Windows
            log("Handshake complete ✓  —  waiting for data...\n")

            current_file_id = None
            outbox_q  = queue.Queue()
            stop_poll = threading.Event()
            if allow_writeback and base_url:
                threading.Thread(
                    target=poll_outbox,
                    args=(base_url, ingest_key, timeout, outbox_poll_interval, outbox_q, stop_poll),
                    daemon=True,
                ).start()

            while True:
                try:
                    nc   = cin.rcmd()
                    cc   = cin.rint()
                    data = cin.rdata()
                    # Taken the moment the frame is read, before any bridge subprocess / decode work.
                    received_at = datetime.datetime.now(datetime.timezone.utc)
                except socket.timeout:
                    if relay_host and relay_host.hosting.is_set():
                        raise _HostingStarted()
                    while allow_writeback and not outbox_q.empty():
                        cmd = outbox_q.get_nowait()
                        if cmd.get('type') == 'finish_ranks':
                            status, detail, vals = send_finish_ranks(cmd, cout, prev_data, current_file_id, bridge_exe)
                            log(f"finish_ranks playId={cmd.get('playId')} -> {status}{f' ({detail})' if detail else ''}")
                            if status == 'applied' and vals:
                                # AES won't echo this FinishData back to us - patch the cached
                                # play (so the next command merges with it) and push the play now
                                # instead of waiting for the next full update. Then ack.
                                now_utc = datetime.datetime.now(datetime.timezone.utc)
                                pool = _apply_finish_data(prev_data, vals)
                                bracket = None if pool else _apply_bracket_finish_data(prev_data, vals)
                                if pool and base_url:
                                    _push_pool_if_changed(pool, prev_data, last_sent_pools, now_utc,
                                                          base_url, ingest_key, timeout, cf_headers)
                                elif bracket and base_url:
                                    _push_bracket_if_changed(bracket, prev_data, last_sent_brackets, now_utc,
                                                             base_url, ingest_key, timeout, cf_headers)
                            threading.Thread(
                                target=_ack_outbox,
                                args=(base_url, ingest_key, timeout, cmd.get('id'), status, detail, cf_headers),
                                daemon=True,
                            ).start()
                            continue
                        status, detail, entry_obj = send_score_correction(cmd, cout, prev_data, current_file_id, bridge_exe)
                        if status == 'applied' and entry_obj and base_url:
                            # AES won't echo this write-back to us, so push_delta
                            # never fires from the CMD_REMOTE_ENTRY_UPDATE branch
                            # below for a self-originated correction — push it now
                            # instead of waiting up to 3 min for the next snapshot.
                            # Observed = when we sent the correction into AES (no AES read exists).
                            observed_at = datetime.datetime.now(datetime.timezone.utc)
                            push_delta(entry_obj, prev_data, observed_at, base_url, ingest_key, timeout, cf_headers)
                            pool = _apply_score_to_pool(entry_obj, prev_data)
                            if pool:
                                _push_pool_if_changed(pool, prev_data, last_sent_pools, observed_at,
                                                      base_url, ingest_key, timeout, cf_headers)
                        threading.Thread(
                            target=_ack_outbox,
                            args=(base_url, ingest_key, timeout, cmd.get('id'), status, detail, cf_headers),
                            daemon=True,
                        ).start()
                    continue

                if cc == CMD_EVENT_UPDATE and data:
                    update_num += 1
                    curr    = call_bridge(data, bridge_exe)
                    changes = diff(prev_data, curr)
                    show_update(curr, len(data), update_num, changes)

                    if curr and curr.get('event', {}).get('fileId'):
                        current_file_id = curr['event']['fileId']

                    # Push snapshot on first connect or after interval has elapsed;
                    # otherwise push just the pools/brackets whose standings changed.
                    # One `now` for both snapshotTime and every observedAt.
                    if curr and base_url:
                        now = datetime.datetime.now(datetime.timezone.utc)
                        gold_spots_map = _compute_gold_spots(curr)
                        if last_snapshot is None or (now - last_snapshot).total_seconds() >= SNAPSHOT_INTERVAL:
                            sent = push_snapshot(curr, base_url, ingest_key, timeout, cf_headers, allow_writeback,
                                                 now=now, gold_spots_map=gold_spots_map)
                            last_snapshot = now
                            sent_pools, sent_brackets = sent or ([], [])
                            last_sent_pools = {pp['playId']: _pool_signature(pp)
                                               for pp in sent_pools if pp.get('playId') is not None}
                            last_sent_brackets = {bp['playId']: _bracket_signature(bp)
                                                  for bp in sent_brackets if bp.get('playId') is not None}
                        else:
                            pushed = []
                            for p in curr.get('pools', []):
                                pp = _push_pool_if_changed(p, curr, last_sent_pools, now, base_url, ingest_key,
                                                           timeout, cf_headers, gold_spots_map)
                                if pp:
                                    pushed.append(pp.get('shortName') or str(pp.get('playId')))
                            if pushed:
                                log(f"pushed standings for {len(pushed)} pool(s): {', '.join(pushed)}")
                            pushed = []
                            for b in curr.get('brackets', []):
                                bp = _push_bracket_if_changed(b, curr, last_sent_brackets, now, base_url,
                                                              ingest_key, timeout, cf_headers)
                                if bp:
                                    pushed.append(bp.get('bracketFullShortName') or str(bp.get('playId')))
                            if pushed:
                                log(f"pushed standings for {len(pushed)} bracket(s): {', '.join(pushed)}")

                    if curr is not None:
                        prev_data = curr

                elif cc == CMD_REMOTE_ENTRY_UPDATE and data:
                    obj  = decode_remote_entry(data, bridge_exe)
                    vals = (obj or {}).get('values') or []
                    kind = str(vals[1]) if len(vals) > 1 else None

                    if kind == REMOTE_FINISH_DATA:
                        # Pool/bracket standings set/cleared in Scheduler. AES
                        # won't send the full file until its 2-min timer, so apply
                        # the ranks to our cached copy and push the play now.
                        pool = _apply_finish_data(prev_data, vals)
                        bracket = None if pool else _apply_bracket_finish_data(prev_data, vals)
                        if bracket:
                            bp = _bracket_payload(bracket) or {}
                            label  = f"{bracket.get('fullShortName') or bracket.get('name') or '?'} (bracketId={bracket.get('bracketId')})"
                            ranked = sorted((t for t in bp.get('teams', []) if t['finishRank']), key=lambda t: t['finishRank'])
                            detail = '  '.join(f"{t['finishRank']}. {t['name']}" for t in ranked) or 'cleared'
                            print(f"  [{ts()}]  STANDINGS  {label}  →  {detail}")
                            _push_bracket_if_changed(bracket, prev_data, last_sent_brackets,
                                                     datetime.datetime.now(datetime.timezone.utc),
                                                     base_url, ingest_key, timeout, cf_headers)
                        elif not pool:
                            log(f"STANDINGS  playId={vals[2] if len(vals) > 2 else '?'}  (play not in last update — will arrive with next full update)")
                        else:
                            pp = _pool_payload(pool, _compute_gold_spots(prev_data))
                            label  = f"{pp.get('shortName') or pp.get('name') or '?'} (poolId={pp.get('playId')})"
                            ranked = sorted((t for t in pp['teams'] if t['finishRank']), key=lambda t: t['finishRank'])
                            detail = '  '.join(f"{t['finishRank']}. {t['name']}" for t in ranked) or 'cleared'
                            print(f"  [{ts()}]  STANDINGS  {label}  →  {detail}")
                            _push_pool_if_changed(pool, prev_data, last_sent_pools,
                                                  datetime.datetime.now(datetime.timezone.utc),
                                                  base_url, ingest_key, timeout, cf_headers)

                    elif kind in (None, REMOTE_MATCH_DATA):
                        change = format_remote_entry(obj, prev_data)
                        if change:
                            print(f"  [{ts()}]{change}")
                        else:
                            log(f"RemoteEntryUpdate ({len(data)} bytes)")

                        # Push delta immediately
                        if obj and base_url:
                            push_delta(obj, prev_data, received_at, base_url, ingest_key, timeout, cf_headers)

                        # AES won't send the full file until its 2-min timer, so
                        # patch the score into our cached copy and push the
                        # pool's recomputed standings now.
                        pool = _apply_score_to_pool(obj, prev_data)
                        if pool:
                            _push_pool_if_changed(pool, prev_data, last_sent_pools, received_at,
                                                  base_url, ingest_key, timeout, cf_headers)

                    else:
                        # PlayoffData (pool tiebreaker seeds) / OfficialScheduleData —
                        # not score entries; picked up by the next full update.
                        log(f"RemoteEntryUpdate type={kind} ({len(data)} bytes) — ignored")

                elif cc in (CMD_FINISHED_PLAYS, CMD_PRINTABLE_MATCHES,
                            CMD_PRINTABLE_PLAYS, CMD_AUTO_PRINT_MATCHES):
                    pass  # auto-print heartbeat — ignore

                else:
                    log(f"← cmd={cc} ({len(data)} bytes)")

        except KeyboardInterrupt:
            log("Shutting down.")
            try: stop_poll.set()
            except NameError: pass
            try: sock.close()
            except: pass
            break
        except _HostingStarted:
            log("Disconnecting from AES: hosting the dropped .vsf instead.")
        except ConnectionError as e:
            log(f"Disconnected: {e}")
        except Exception as e:
            log(f"Error: {e}")
        finally:
            try: stop_poll.set()
            except NameError: pass
            try: sock.close()
            except: pass

        if relay_host and relay_host.hosting.is_set():
            continue
        log("Reconnecting in 5 seconds...")
        try:
            for _ in range(5):
                if relay_host and relay_host.hosting.is_set():
                    break
                time.sleep(1)
        except KeyboardInterrupt:
            log("Shutting down."); break

def vs_probe(argv):
    """Read-only check of VolleyStation results for a real event (relay-hosting-plan.md phase 5, "To confirm"):
        python aes_monitor.py --vs-probe <event.vsf> [--pulls N] [--every SECONDS]
    Reads a copy of the .vsf (never the file itself), asks for the AES login at this console (kept in memory only,
    never saved), pulls the event's VolleyStation results N times, and writes each server answer and a comparison
    with the file to data/vs_probe/. Publishes nothing and writes no .vsf."""
    global DATA_DIR
    args = list(argv)
    pulls, every, path = 1, VS_PULL_INTERVAL, None
    while args:
        a = args.pop(0)
        if a == '--pulls' and args:
            pulls = max(1, int(args.pop(0)))
        elif a == '--every' and args:
            every = max(30, int(args.pop(0)))
        elif path is None:
            path = a
    if not path or not os.path.isfile(path):
        print("Usage: --vs-probe <event.vsf> [--pulls N] [--every SECONDS]")
        return 2
    bridge_exe, how = resolve_bridge('')
    if not bridge_exe:
        print("AESBridge.exe not found.")
        return 1
    probe_dir = os.path.join(DATA_DIR, 'vs_probe')
    os.makedirs(probe_dir, exist_ok=True)
    DATA_DIR = probe_dir  # the bridge's outputs and AES's errors.log go here, apart from any hosting
    copy_path = os.path.join(probe_dir, 'event_copy.vsf')
    shutil.copyfile(path, copy_path)
    result, data = load_vsf(copy_path, bridge_exe)
    if not result.get('ok') or not data:
        print(f"Can't read the file: {result.get('reason')} {result.get('error') or ''}")
        return 1
    ev = data.get('event', {})
    event_id = ev.get('eventId')
    matches = {m['matchId']: m for m in data.get('matches', [])}
    print(f"Event: {ev.get('name')} (AES event {event_id}), {len(matches)} matches, "
          f"{sum(1 for m in matches.values() if m.get('decided'))} with a result in the file.")
    if not isinstance(event_id, int) or event_id <= 0 or ev.get('manualAddition'):
        print("A hand-built event has no VolleyStation integration to ask about.")
        return 1
    print("AES sign-in for this check only: kept in memory while it runs, never saved. Nothing is published.")
    _enable_vt()
    email = input("  AES email: ").strip()
    password = getpass.getpass("  AES password: ")
    _erase_lines(2)
    if not email or not password:
        return 1

    summary_path = os.path.join(probe_dir, 'summary.txt')
    out = open(summary_path, 'a', encoding='utf-8')

    def say(line=''):
        print(line)
        out.write(line + '\n')
        out.flush()

    say(f"\n=== {datetime.datetime.now():%Y-%m-%d %H:%M:%S}  {ev.get('name')} (AES event {event_id}), "
        f"file {os.path.basename(path)}")
    previous = None
    state = {}
    try:
        for n in range(1, pulls + 1):
            stamp = datetime.datetime.now().strftime('%Y%m%d-%H%M%S')
            raw = os.path.join(probe_dir, f'pull-{stamp}.raw.json')
            res = bridge_vs_results(bridge_exe, {'email': email, 'password': password, 'eventId': event_id,
                                                 'checkIntegration': n == 1, 'pull': True, 'rawFile': raw})
            with open(os.path.join(probe_dir, f'pull-{stamp}.json'), 'w', encoding='utf-8') as f:
                json.dump(res, f, indent=1)
            say(f"\n-- pull {n} at {datetime.datetime.now():%H:%M:%S}: {res.get('result')}"
                f"{' (integration ' + ('on' if res.get('integration') else 'off') + ')' if res.get('integration') is not None else ''}"
                f"{': ' + res['detail'] if res.get('detail') else ''}")
            if res.get('result') != 'results':
                if res.get('result') in ('sign_in_invalid', 'integration_off', 'integration_denied'):
                    break
            else:
                rs = res.get('results') or []
                by_match = {}
                for r in rs:
                    by_match.setdefault(r.get('matchId'), []).append(r)
                known = [m for m in by_match if m in matches]
                outcomes = {}
                orient = {}
                for r in rs:
                    outcomes[r.get('outcome')] = outcomes.get(r.get('outcome'), 0) + 1
                    if r.get('matchId') in matches:
                        o = _vs_orientation(r, matches[r['matchId']])
                        orient[o] = orient.get(o, 0) + 1
                dates = sorted(d for d in (r.get('updatedDate') for r in rs) if d)
                say(f"   {len(rs)} results for {len(by_match)} matches ({sum(1 for v in by_match.values() if len(v) > 1)} "
                    f"listed more than once); {len(known)} are matches in the file, {len(by_match) - len(known)} aren't.")
                say(f"   outcomes: {json.dumps(outcomes)}; teams vs the file: {json.dumps(orient)}")
                say(f"   UpdatedDate: {dates[0] + ' .. ' + dates[-1] if dates else 'none'}"
                    f"{' (' + str(len(rs) - len(dates)) + ' without)' if len(dates) < len(rs) else ''}")
                forfeits = [r for r in rs if r.get('outcome') in ('FirstTeamForfeit', 'SecondTeamForfeit')]
                for r in forfeits[:10]:
                    say(f"   forfeit: match {abs(r['matchId'])} {r['outcome']} sets {r.get('sets')}")
                odd = [r for r in rs if r.get('outcome') in VS_OUTCOMES and
                       vs_normalize(r, matches.get(r['matchId'], {})) is not None and r.get('orders') and
                       r['orders'] != list(range(len(r['orders'])))]
                if odd:
                    say(f"   {len(odd)} results whose set OrderIndex isn't 0, 1, 2...: e.g. {odd[0].get('orders')}")
                decided_in_file = {mid for mid, m in matches.items() if m.get('decided')}
                d = vs_decide(rs, {'matches': list(matches.values())}, state, event_id)
                say(f"   against the file: {len(d['changes'])} would be applied "
                    f"({sum(1 for c in d['changes'] if c[4])} over a different score already in the file), "
                    f"{len(d['seen'])} already equal; skipped {json.dumps(d['skipped'])}")
                not_in_vs = decided_in_file - set(by_match)
                say(f"   {len(not_in_vs)} matches with a result in the file have no VolleyStation result "
                    f"(scored elsewhere, or not every finished match comes back)")
                for c in d['changes'][:15]:
                    say(f"     would apply: {c[1]}{'  [file had ' + c[4]['was'] + ']' if c[4] else ''}")
                # Remember as if applied, so the next pull shows only what changed in VolleyStation.
                state.update(d['seen'])
                for c in d['changes']:
                    state[str(c[2])] = c[3]
                if previous is not None:
                    prev = {r['matchId']: r for r in previous}
                    cur = {r['matchId']: r for r in rs}
                    gone = set(prev) - set(cur)
                    new = set(cur) - set(prev)
                    changed = [m for m in set(prev) & set(cur)
                               if (prev[m].get('outcome'), prev[m].get('sets')) != (cur[m].get('outcome'), cur[m].get('sets'))]
                    date_only = [m for m in set(prev) & set(cur) if m not in changed
                                 and prev[m].get('updatedDate') != cur[m].get('updatedDate')]
                    say(f"   since the last pull: {len(new)} new, {len(gone)} no longer listed, {len(changed)} with "
                        f"different sets or outcome, {len(date_only)} with only a new UpdatedDate")
                    for m in changed[:10]:
                        say(f"     changed: match {abs(m)} {prev[m].get('sets')} -> {cur[m].get('sets')}; UpdatedDate "
                            f"{prev[m].get('updatedDate')} -> {cur[m].get('updatedDate')}; MatchResultId "
                            f"{prev[m].get('matchResultId')} -> {cur[m].get('matchResultId')}")
                previous = rs
            if n < pulls:
                say(f"   next pull in {every} s (Ctrl+C stops)")
                time.sleep(every)
    except KeyboardInterrupt:
        say("   stopped.")
    finally:
        email = password = None
        out.close()
    print(f"\nWritten to {probe_dir}")
    return 0


def sync_probe(argv):
    """Read-only check of Synchronize data on a real event (relay-hosting-plan.md phase 7, "To confirm"):
        python aes_monitor.py --sync-probe <event.vsf> [--keep]
    Copies the .vsf to a temporary folder (the file itself is never opened for writing), asks for the AES login at this
    console (kept in memory only, never saved or logged), pulls the event's registration data from AES
    (RequestEventSync), runs the merge preview on the copy and prints the summary and the timings. Publishes nothing
    and applies nothing. The temporary folder (with the pulled answer: players' names and officials' addresses) is
    deleted at the end unless --keep is given."""
    global DATA_DIR
    import tempfile
    args = list(argv)
    keep = '--keep' in args
    args = [a for a in args if a != '--keep']
    if len(args) != 1 or not os.path.isfile(args[0]):
        print("Usage: --sync-probe <event.vsf> [--keep]")
        return 2
    path = args[0]
    bridge_exe, _ = resolve_bridge('')
    if not bridge_exe:
        print("AESBridge.exe not found.")
        return 1
    folder = tempfile.mkdtemp(prefix='relay_sync_probe_')
    DATA_DIR = folder  # the bridge's outputs and AES's errors.log go here, apart from any hosting
    try:
        copy_path = os.path.join(folder, 'event_copy.vsf')
        shutil.copyfile(path, copy_path)
        result, data = load_vsf(copy_path, bridge_exe)
        if not result.get('ok') or not data:
            print(f"Can't read the file: {result.get('reason')} {result.get('error') or ''}")
            return 1
        ev = data.get('event', {})
        event_id = ev.get('eventId')
        print(f"Event: {ev.get('name')} (AES event {event_id}), {len(data.get('matches', []))} matches, "
              f"{len(data.get('pools', []))} pools, {len(data.get('brackets', []))} brackets.")
        if not isinstance(event_id, int) or event_id <= 0 or ev.get('manualAddition'):
            print("A hand-built event has no AES registration to pull (no_event_id).")
            return 1
        print("AES sign-in for this check only: kept in memory while it runs, never saved. Nothing is published or "
              "applied.")
        _enable_vt()
        email = input("  AES email: ").strip()
        password = getpass.getpass("  AES password: ")
        _erase_lines(2)
        if not email or not password:
            return 1
        answer = os.path.join(folder, SYNC_ANSWER_FILE)
        started = time.time()
        res = bridge_sync_data(bridge_exe, {'email': email, 'password': password, 'eventId': event_id,
                                            'answerFile': answer})
        email = password = None
        print(f"\nPull: {res.get('result')}{': ' + res['detail'] if res.get('detail') else ''} "
              f"in {time.time() - started:.1f} s (AES answered in {res.get('seconds')} s), "
              f"{res.get('bytes', 0):,} bytes of JSON")
        if res.get('result') != 'answer':
            return 1
        print("  sections: " + ', '.join(f"{k} {v}" for k, v in (res.get('counts') or {}).items()))
        try:
            with open(answer, 'r', encoding='utf-8') as f:
                raw = json.load(f)
            names = ['event', 'divisions', 'clubs', 'teams', 'users', 'teamEntries', 'eventUsers', 'rosterEntries',
                     'conflicts', 'images']
            expected = [10, 5, 8, 7, 15, 3, 3, 5, 5, 5]
            widths = [{len(raw[0])}] + [sorted({len(r) for r in sec}) for sec in raw[1:]]
            print(f"  answer: {len(raw)} sections; fields per row (AES's UpdateWithSyncData reads at least): " +
                  ', '.join(f"{n} {sorted(w) if w else '-'} ({e})" for n, w, e in zip(names, widths, expected)))
        except Exception as e:
            print(f"  answer: can't read it back ({type(e).__name__})")
        started = time.time()
        preview = sync_merge(bridge_exe, copy_path, answer)
        print(f"\nPreview: {preview.get('result') or preview.get('reason')}"
              f"{': ' + str(preview.get('error')) if preview.get('error') else ''} in {time.time() - started:.1f} s"
              f"{', needs the director: Apply or Discard' if preview.get('needsConfirm') else ''}")
        summary = preview.get('summary')
        if summary:
            print(f"  {sync_label(summary)}")
            print(json.dumps(summary, indent=1))
        return 0 if preview.get('ok') else 1
    finally:
        if keep:
            print(f"\nKept {folder} (the pulled answer has personal data: delete it when done).")
        else:
            shutil.rmtree(folder, ignore_errors=True)


if __name__ == '__main__':
    if len(sys.argv) > 1 and sys.argv[1] == '--vs-probe':
        sys.exit(vs_probe(sys.argv[2:]))
    if len(sys.argv) > 1 and sys.argv[1] == '--sync-probe':
        sys.exit(sync_probe(sys.argv[2:]))
    cfg = load_config()
    _disable_quick_edit()
    monitor(cfg)