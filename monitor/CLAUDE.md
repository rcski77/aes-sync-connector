# AES Monitor — Python Project Context

## What This Does
Connects to AES Scheduler on port 17471 using a custom encrypted protocol,
receives real-time tournament updates, invokes AESBridge.exe to parse them,
and POSTs structured data to the dashboard ingest API.

## Run
```
cd "C:\Git Repos\aes-connector\monitor"
python aes_monitor.py
```
Reads `aes_config.ini` automatically. If that file isn't present, falls back
to a dashboard-downloaded `connector-config-<eventId>.ini` in this folder
(via `find_config_path()`) — same `[aes]`/`[bridge]`/`[dashboard]` shape,
just a per-event filename and `ingest_key`. Errors if more than one
`connector-config-*.ini` is present. Loads `.env` from this folder first,
then falls back to the parent directory (project root).

## Scripts
| File | Purpose |
|------|---------|
| aes_monitor.py | Production monitor — run this |
| aes_test.py | One-shot connection test — verifies AES is reachable and password works |
| aes_sync_probe.py | Protocol debugger — sends raw commands, logs all responses |

## Config

**aes_config.ini:**
```ini
[aes]
host       = 127.0.0.1
port       = 17471
password   = ${AES_PASSWORD}
allow_writeback = false   # opt-in: let the dashboard send score corrections into AES

[bridge]
exe = ..\bridge\bin\Release\net48\AESBridge.exe   # relative to the exe/monitor folder; optional, falls back via resolve_bridge()

[dashboard]
endpoint   = ${DASHBOARD_ENDPOINT}   # base URL, e.g. https://host/api/ingest
ingest_key = ${INGEST_API_KEY}
timeout    = 10
outbox_poll_interval = 5   # seconds between outbox polls, only used if allow_writeback=true
```

**.env** (project root):
```
AES_PASSWORD=your_aes_password
DASHBOARD_ENDPOINT=https://your-dashboard.com/api/ingest
INGEST_API_KEY=your_shared_secret
```

---

## AES Protocol (Port 17471)

We connect TO AES (ClientInit). Full handshake detail is in the root CLAUDE.md.
Short version: RSA key exchange → XOR stream cipher → password auth → data stream.

**Dependencies:** `pycryptodome` (`pip install pycryptodome`) for RSA.

**Key classes/functions:**
| Symbol | Purpose |
|---|---|
| `CS` | Cipher state — holds key, IV, position |
| `xor(data, state)` | Applies the custom stream cipher in-place, advances state |
| `client_init(sock, password)` | Full handshake — returns `(cin, cout)`, encrypted `Chan`s for reading and writing |
| `Chan` | Wrapper over socket + cipher state; `.rcmd()`, `.rint()`, `.rdata()` for reading, `.wcmd()`, `.wdata()`, `.send(nc, cc, data)` for writing |
| `recv_n(sock, n)` | Blocking read of exactly n bytes |

`cout` (the outbound channel) is kept alive for the connection's whole
lifetime, not just the handshake — it's what write-back (below) sends over.
Only the main loop thread ever calls `cout.send()`; see "Write-Back (Outbox)".

**Message loop:** After handshake, each message is:
```
ncCommand (1 byte) + customCommand (4 bytes LE) + dataLen (3 bytes LE) + flags (1 byte) + payload
```
All bytes are decrypted via the inbound cipher state before parsing.

**Commands handled:**
| Command | Value | Action |
|---|---|---|
| `CMD_EVENT_UPDATE` | 16400 | Parse via AESBridge → throttled snapshot POST; between snapshots, POST `/pool` for each pool whose standings changed and `/bracket` for each bracket whose teams changed |
| `CMD_REMOTE_ENTRY_UPDATE` | 16640 | Decode via AESBridge --remote, route on slot [1]: `33281` MatchData → immediate delta POST + `_apply_score_to_pool()` + immediate `/pool` POST if it's a pool match; `33282` FinishData → `_apply_finish_data()` + immediate `/pool` POST, or (if the playId is a bracket) `_apply_bracket_finish_data()` + immediate `/bracket` POST; others logged and ignored |
| 16896 / 16897 / 16898 / 17153 | auto-print heartbeats | silently ignored |

---

## Relay hosting (phase 1: hosting the file)

The dashboard's `docs/plans/relay-hosting-plan.md` (ADR-023). `RelayHost` in aes_monitor.py runs on its own
daemon thread from startup (when the config has an endpoint, a key and the bridge was found):

- Every `HOSTING_CHECK_INTERVAL` (10 s) it looks for `*.vsf` directly in the exe folder (next to the config file),
  decides a state and POSTs it to `{endpoint}/hosting` (`_post_json`). The answer carries `hostInRelay` (the
  event's switch on the dashboard's Settings screen) and `aesEventIdKey` (the event the key belongs to). When
  either changes it re-evaluates at once instead of waiting 10 s.
- States: `switch_off`, `no_file`, `multiple_files`, `refused_format`, `load_failed`, `wrong_event`, `hosting`.
  Only the file name, count, format numbers, `hostingSince` and the build label are reported, never contents.
- With the switch on and exactly one file, it checks the file through `AESBridge.exe --vsf` (`load_vsf`; again
  only when the file's mtime/size change, and not while it was modified in the last 2 s), then compares
  `_event_id_key()` of the parsed file with the dashboard's `aesEventIdKey` (event id, or the name for a
  hand-built event, as for every other push).
- Hosting: sets `relay_host.hosting`, prints the event name, counts and format, and calls `push_snapshot` of the
  working copy (`RelayHost.push_latest`; `writebackEnabled: true`, false in a conflict) on start, after each batch
  and every `SNAPSHOT_INTERVAL`, so the dashboard keeps seeing a live connector (phase 3 below).
- `monitor()`'s AES loop checks `relay_host.hosting` every second (the `socket.timeout` branch raises
  `_HostingStarted`), drops the AES connection and waits while hosting. Anything short of `hosting` (switch
  off, file removed, a refused file) clears it and the AES loop reconnects as before.
- A dashboard without `/hosting` answers 404: logged once, the switch stays off and the AES sync runs as before.
- The folder check skips `* (Relay latest).vsf`. When hosting stops (`RelayHost.stop_hosting`: switch off, file
  gone or refused, Ctrl+C, or the console window closed, through a `SetConsoleCtrlHandler` handler) it copies
  `data/relay_latest.vsf` (a copy of the working copy, `data/versions/current.vsf`) to
  `<file name> (Relay latest).vsf` next to the dropped file, for AES desktop. It takes `write_lock` first, so a
  batch being applied finishes before the copy.

## Relay hosting: AES sign-in and publishing (phase 2)

- **Sign-in** (`AesSignIn`, its own thread, console only): when hosting with no saved login it prompts for the AES
  email (`input`) and password (`getpass`), holding log lines back meanwhile (`_hold_log`), checks them with
  `AESBridge.exe --publish-json` `signin`, and on `signed_in` saves them with DPAPI (`CryptProtectData`, current
  user, ctypes) to `data/aes_login.dat`. The prompt's lines are erased afterwards (VT codes) so the email doesn't
  stay on screen. Enter with no email skips. Keys: **F** forgets the saved login, **S** signs in. The login goes
  to the bridge on stdin only (`bridge_aes`), never on a command line, in the environment, a log line or a report.
  Not a real console (`_has_console_input`: `isatty()` is also true for NUL): no prompt, logged once.
- **Publishing** (`RelayPublisher`, its own thread, so a publish never holds up the 10-second report): the first
  publish right after hosting starts and the sign-in is good, then every `publishIntervalMinutes` (from the
  `/hosting` answer, clamped 3–60, default 3) after the last attempt, whether or not anything changed (AES desktop's
  Auto Update). Never right after a file change. It publishes a copy of `data/relay_latest.vsf` taken under the
  host's lock (`data/relay_publish.vsf`, so a batch saved meanwhile can't change it mid-publish) with `key` = the dashboard's
  `aesEventIdKey`; the bridge refuses a file whose `ServerSafeKey` differs. `sign_in_invalid` deletes the saved
  login and asks again.
- **Publish now** comes on the `/hosting` answer as `publishNowRequestedAt`; a stamp different from the last one
  handled publishes once (and resumes after another publisher), and it is reported back as `publishNowHandled`. Not
  the outbox: it steers the hosting itself and must work in a conflict, when the outbox isn't polled; `/hosting`
  runs every 10 s. A stamp already there when hosting starts counts as handled. Nothing is published in a conflict.
- **Read-back** (`fetch_online_view`): `GET https://results.advancedeventsystems.com/api/event/{key}/courts/{date}/240`
  once per event date (`event_dates`), compared per match on court name, `HasOutcome` and both team texts with the
  hosted parse (`expected_view`, `view_differences`; AES shows a team as "name (seed)", so a " (...)" suffix is
  allowed). 30 s after a publish, once more 60 s later if it doesn't match yet; `readBack` = `match` / `differs` /
  `unavailable`.
- **Another publisher**: before each timed publish, if the last publish was confirmed (`match`) and the online view
  now differs from it, someone else published. It stops timed publishing (`otherPublisherAt`, no `nextPublishAt`)
  and waits for Publish now. (AES's server never changes the online event by itself, VolleyStation results included:
  settled 2026-12-07. The .vsf is the only source of what's posted, which is why phase 5 below exists.)
- Report fields (only while `hosting`): `signedIn`, `publishing`, `publishIntervalMinutes`, `lastPublishAt`,
  `lastPublishResult` (the bridge's word), `nextPublishAt`, `readBack`, `otherPublisherAt`, `publishNowHandled`.
  Never the email. Contract: the dashboard's `docs/reference/ingest-api.md`, "Relay hosting".

## Relay hosting: change batches and versions (phase 3)

- **Outbox while hosting** (`RelayBatcher`, its own thread): polls `{endpoint}/outbox` every `outbox_poll_interval`
  (default 5 s) while hosting and not in a conflict, whatever `allow_writeback` says (that setting is about writing
  into a live AES; hosting writes only Relay's own copy). Each poll's commands are one batch: `command_change` maps a
  `score_correction` to a `score` change (sets as given, `outcome` passed through; cached sets if the command has
  none) and a `finish_ranks` to a `finish` change (merged with the working copy's ranks by `_merge_finish_ranks`, as
  on the live path, a second command for the same play building on the first). A match or play the file doesn't
  have, a rank clash or a bad command is acked `rejected` and left out; ranks already set are acked `applied`.
- **Apply**: `AESBridge.exe --host-apply current.vsf batch_out.vsf batch_changes.json batch_out.json`
  (`host_apply`). On `ok`: the output becomes the working copy, the parse becomes the latest data
  (`RelayHost.set_latest`), a snapshot is posted synchronously, then every command is acked `applied`. On `rejected`
  with an `index`: that command is acked `rejected` ("AES refused it: ...") and the rest are tried again. Anything
  else (`verify_failed`, `error`, ...): nothing was written, every command is acked `failed` (redelivered) and the
  poller waits `BATCH_RETRY_SECONDS` (30).
- **Versions** (`VersionStore`, `data/versions/`): `current.vsf` is the working copy; a version is a real change,
  kept as `vNNNN.vsf` + `vNNNN.json`: kind `file` (the dropped file), `batch` (a batch with more than `score`/`finish`
  changes: moves and reseeds, phase 4), `rollback` (a copy of version `from`) and `backup` (`backup_if_due`: hourly,
  only when score or finish batches came since the newest version, so quiet hours make none). Score and finish
  batches only replace `current.vsf` and are logged in `batches.jsonl` (time, the version they built on, what changed,
  command ids). `index.json` holds the event key, the dropped file's sha256 (`fileSha`), `changesSinceFile`,
  `changesSinceVersion` and the list (each with `decided`/`matches` counts). The dropped file is never written.
- **The dropped file** (`VersionStore.adopt`, on hosting start and on every file change): versions of another event
  are moved aside to `data/versions-<time>`; same content as `fileSha` = carry on from `current.vsf` (also after a
  restart); different content with nothing applied since it was taken = a new `file` version; otherwise a
  **conflict**: no outbox polling, no publishing, snapshots with `writebackEnabled: false`, `conflictAt` reported.
  The director's `conflictChoice` on the `/hosting` answer: `keep` (`acknowledge`: this content is now known and
  ignored) or `file` (a new `file` version from it).
- **Publish this version** (`publishVersion` on the answer, `rollback_if_requested`): a new `rollback` version copied
  from that one becomes the working copy, a snapshot is posted, and `publish_requested` makes the publisher publish
  at once. Ignored in a conflict or for a version not on disk.
- Report fields (only while `hosting`): `latestVersion`, `versionCount`, `changesSinceVersion`, `versions` (the
  newest 20, each with at most 6 change lines: match and pool short names and scores, never a team's or person's
  name), `conflictAt`, `conflictChoiceHandled`, `publishVersionHandled`. Stamps already on the answer when hosting
  starts count as handled.

## Relay hosting: court moves (phase 4)

- `match_move` commands (dashboard: `{matchId, courtId, courtName, start}`, `start` a venue wall-clock time
  `yyyy-mm-ddTHH:mm`, which the dashboard calls Eastern) come only while hosting: AES's live protocol has no move
  message. The snapshot's `capabilities` list `match_move`, so the dashboard offers its editor only to this build.
- `_move_change` (called from `command_change`) maps one to a `--host-apply` `move` (court by `courtId` in the parse,
  start through `_file_clock`, which passes it unchanged: the file keeps the venue's clock), updating the batch's
  working parse so a later move in the same batch sees it. A match or court the file doesn't have, or a played match,
  is acked `rejected`. AES's model
  refuses a slot another match holds (the bridge never bumps one, unlike AES's own drag); that comes back as
  `rejected` with AES's reason, the rest of the batch applied.
- Moves of a group arrive created in the order they must be applied (the dashboard's `orderMoves`: each after the one
  leaving its slot), and the batcher keeps that order.
- `score_clear` capability: a `score_correction` with `"clear": true` becomes a `score` change with `clear` (bridge: AES's
  MatchData with outcome Undecided and no sets), summary "score cleared". Only while hosting; the live path
  (`send_score_correction`) acks it `rejected`.
- A batch with a move is a new version (`keep` in `RelayBatcher.apply`), its change line "<division> <match>: moved
  to <court> at HH:MM". No other behaviour changed.


## Relay hosting: reseeds (phase 4b)

- The parse carries `reseeds[]` (bridge `ReseedFeed.cs`, AES's own model): per round with flagged reseed ranks, the
  plays (flagged ranks, the seed each rank exits with, bracket matches), the reseeding teams (natural seed
  `ExitSeedIgnoringReseed`, `ReseedSeed`, record and AES's match %, set %, point ratio, club, region, team code; plus
  any team still holding a seed it no longer reseeds with), `divisionRounds` (the age group's rounds in AES's order,
  as names can repeat), `played` (pairs with a decided match in the age group's rounds up to and including this one:
  the dashboard's replays), `seedsOnOffer` (`ActualReseedingSeeds`),
  `suggestedOrder` (`SuggestedReseedOrder`) and `next` (the plays the seeds enter, slots and matches). `push_snapshot`
  sends it as `reseeds`; the dashboard stores it per round and builds its Reseeds screen from it.
- `reseed` commands (`{roundId, label, teams: [{playId, teamNumber, seed}]}`) come only while hosting. `_reseed_change`
  maps one to a `--host-apply` `reseed-tier` (one tier, whole: clear, then set each); a team that isn't reseeding in
  the parse is acked `rejected`. The bridge refuses seeds that aren't exactly the named teams' own natural seeds, so a
  tier never takes another tier's seed. Summary: "18 & Under R1 2nds: reseeded, seeds 34-51" (no team names). A batch
  with a reseed is a new version. Capability `reseed`.
## Relay hosting: VolleyStation finished results (phase 5)

With the Scheduler closed nothing pulls VolleyStation's finished results into the file, and AES's results site shows
only what the file holds. `VsResultsPuller` (own thread, started with the other hosting threads):
- Skips a hand-built event (no AES event id; the Scheduler doesn't ask either). Otherwise, while hosting, signed in
  (the publisher's saved login) and not in a conflict: the first pull asks whether the event's VolleyStation
  integration is on (`checkIntegration`, once per hosting start; off = no pulls until hosting restarts; a failed ask
  is asked again; `integration_denied`, AES won't tell this account, is not off: `integration` stays null and it is
  asked again every `VS_DENIED_RETRY_INTERVAL`, 10 min), then `GetVolleyStationMatchResults` every `VS_PULL_INTERVAL`
  (180 s; 60 s after a failure) through `AESBridge.exe --vs-results-json` (login on stdin, `bridge_vs_results`).
- `AES_SESSION_LOCK`: `bridge_aes` (publish, sign-in check) and `bridge_vs_results` each hold it for the whole bridge
  run, so this laptop never has two AES sessions with the same login at once. Not `write_lock`: a pull never holds up
  a batch.
- `vs_decide` (pure) against the working copy's parse, with the last result taken per match from
  `data/versions/vs_results.json` (`VsResultsStore`; another event's is put aside with its versions, and a new `file`
  version forgets it): skips `Undecided`, unknown matches and other events; drops 0-0 sets; takes the newest of a
  match listed twice; turns sets and outcome round when VolleyStation's team names clearly list the file's second
  team first (`_vs_orientation`; otherwise AES's order); the same result as last taken = nothing (a dashboard
  correction is kept); a changed result with an `UpdatedDate` not older than the last = applied once; older = ignored;
  equal to the working copy = remembered, nothing written.
- Applied as `score` changes (with `outcome`, forfeits included) in one `--host-apply` batch under `write_lock`, like
  a score batch (no version; `batches.jsonl`; `set_latest`; a snapshot). A change AES refuses is remembered with
  `refused` (not retried until VolleyStation's result changes) and the rest applied. Applied over a score staff had
  changed = an override (`corrected` / `entered`), reported so the dashboard posts a feed card.
- A first result's change carries `scoredAt` (VolleyStation's `UpdatedDate`): the bridge writes it as the match's
  `LastScoreDateTimeEntered` after AES's MatchData handler (in AES's own `DateTime.ToString()` form, laptop clock), only
  for a time with an explicit zone within a day of now; otherwise AES's "now" stays. Corrections keep AES's "now".
- Report: `vsResults` (`integration`, `lastPullAt`, `lastPullResult`, `lastPullCount`, `applied`, `lastAppliedAt`,
  `lastError`, `overrides` newest first, at most 20; scores as text, never a name). Capability `vs_results`.
- `python aes_monitor.py --vs-probe <file.vsf> [--pulls N] [--every S]`: read-only check against a real event: a copy
  of the file in `data/vs_probe/`, the AES login typed and kept in memory only, each server answer saved there
  (`pull-*.raw.json`) with a comparison against the file and the previous pull in `summary.txt`. Publishes nothing.
- Tests: `python -m unittest monitor/test_vs_results.py` (set `VS_TEST_VSF` to an AES event's .vsf for the two end
  to end tests through the bridge).

## Relay hosting: Synchronize data (phase 7)

AES desktop's Network screen button **Synchronize Data** (`NetworkControl.btnSynchronizeData_Click`) pulls the event's
registration data from AES (`RequestEventSync` 8704 -> `EventSyncAttached` 8720 / `EventSyncFailed` 8736 /
`EventSyncDenied` 8737) and merges it into the open file with `SchedulerFile.UpdateWithSyncData`. `SyncDataRunner` (own
thread) does it while hosting, on the dashboard's request. Contract: the dashboard's
`docs/plans/relay-hosting-plan.md`, "Synchronize data".
- **Stamps** on the `/hosting` answer: `syncDataRequestedAt`, `syncDataApplyRequestedAt`, `syncDataDiscardRequestedAt`
  (`RelayHost.sync_data_*`). A stamp not yet handled is a new request; the ones there when hosting starts count as
  handled (`SyncDataRunner.reset`). Apply and Discard act only on the preview that is waiting, and only a stamp later
  than the `syncDataRequestedAt` that started it (`preview_request`; both the dashboard's clock, so a laptop clock that
  is off doesn't matter) counts; an older one is ignored, though reported as handled. `at` and `expiresAt` are the
  laptop's clock, for display and the 15-minute expiry only.
- **Pull**: `bridge_sync_data` runs `AESBridge.exe --sync-data-json` (login on stdin, `AES_SESSION_LOCK` like a publish
  or a VolleyStation pull) and the answer goes to `data/sync_answer.json` (players' names, officials' addresses: the
  same personal data the .vsf holds; it never leaves the laptop). A hand-built event: `no_event_id`. No saved login:
  `not_signed_in`. `sign_in_invalid` forgets the saved login, as the publisher does.
- **Preview**: `--sync-preview current.vsf sync_answer.json` (nothing written). `up_to_date`: done, no version, never
  asked (kept teams or divisions with nothing else changed included: the file already has them; the summary names
  them). Changes with no `needsConfirm` (rosters, jersey numbers, team names, codes, clubs, other details): applied at
  once. `needsConfirm` (the file changes and teams are added, kept, removed or moved, or divisions or event details
  change): state `preview` until Apply, Discard or `SYNC_PREVIEW_MINUTES` (15) pass (`expired`).
- **Apply**: under the host's `write_lock` (never racing a batch or a VolleyStation apply), `--sync-apply` re-runs the
  merge on the working copy as it is then (saved, verified by reload, parse written), `VersionStore.apply_batch(...,
  keep_version=True)` makes it a version (kind `batch`, change line `sync_label`: "Synchronized with AES: 3 jersey
  numbers, 1 player added", counts only), `set_latest`, a snapshot. The answer file is deleted after an apply, a
  discard, an expiry, a failure or an up-to-date result, and when hosting stops.
- **Report**: `syncData` (`state` idle/pulling/preview/applying/done/failed, the three `*Handled` stamps, `at`,
  `result`, `detail`, `version`, `needsConfirm`, `expiresAt`, `summary` as the bridge printed it: team and division
  names and counts, never a player's name). Capability `sync_data`.
- `python aes_monitor.py --sync-probe <file.vsf> [--keep]`: read-only check against a real event: a copy of the file
  in a temporary folder, the AES login typed and kept in memory, pull, preview on the copy, the answer's section
  counts and fields per row, the summary and timings. Nothing written to the file, nothing published or applied; the
  temporary folder (with the answer) is deleted unless `--keep`.
- Tests: `python -m unittest monitor/test_sync_data.py` (set `SYNC_TEST_VSF` to an AES event's .vsf with pools for the
  end to end tests through the bridge; their answers are made from the file with bridge `--sync-answer`, then edited).

## AESBridge Invocation

```python
call_bridge(raw_bytes, bridge_exe)
# Writes raw bytes to data/scheduler_file.bin (DATA_DIR, next to the exe / monitor/data/ from source)
# Runs AESBridge.exe <path>
# Reads data/tournament_data.json → returns dict or None
```

```python
decode_remote_entry(raw_bytes, bridge_exe)
# Writes raw bytes to data/remote_entry.bin
# Runs AESBridge.exe <path> --remote
# Returns parsed dict with "values": [...] or None
```

Runtime artifacts written to `data/` (created at startup; see root CLAUDE.md "Release layout"):
- `scheduler_file.bin` — last SchedulerFile binary received
- `remote_entry.bin` — last RemoteEntryUpdate binary received
- `remote_entry_out.bin` — last write-back payload built for sending (see below)
- `tournament_data.json` — last parsed tournament state

---

## Write-Back (Outbox)

Opt-in (`allow_writeback = true`). Lets the dashboard push score corrections
into AES over the same connection. Full endpoint contract (`GET .../outbox`,
`POST .../outbox/{id}/ack`) is in the root CLAUDE.md's "Dashboard Outbox API"
section — this is the connector-side implementation of that contract.

```python
poll_outbox(base_url, ingest_key, timeout, poll_interval, out_q, stop_event)
# Background daemon thread, one per AES connection. GETs {base_url}/outbox,
# pushes each returned command onto out_q. Only touches the dashboard HTTP
# connection — never the AES socket. Stopped via stop_event when the
# connection drops, so reconnects don't accumulate duplicate pollers.
```

The main loop drains `out_q` in the existing `except socket.timeout: continue`
branch (fires ≥1/sec even when AES is idle) and does the actual send there —
this keeps `cout`/the cipher state single-thread-owned, so no lock is needed.

```python
_merge_for_encode(cmd, tournament_data, file_id)
# Builds the --encode-remote CLI args for one outbox command. `sets` comes
# from the command if present, else falls back to tournament_data's cached
# sets for that match (outcome-only correction). workTeamNumber/typeOfWorkTeam
# ALWAYS come from tournament_data, never the command — AES's apply logic
# overwrites both unconditionally, so this is what prevents a score-only
# correction from silently clearing an assigned work team.
```

```python
send_score_correction(cmd, cout, tournament_data, file_id, bridge_exe)
# Calls AESBridge.exe --encode-remote, reads the resulting payload, sends it
# via cout.send(NCC_OBJECT, CMD_REMOTE_ENTRY_UPDATE, payload).
# Returns (status, detail, entry_obj):
#   'applied'  — sent, no local error (does not confirm AES's UI updated —
#                see root CLAUDE.md, AES never echoes writes back to sender).
#                entry_obj is the same {'values': [...]} shape
#                decode_remote_entry() produces (built from the args we just
#                sent, with the 33281 discriminator reinserted at index 1) —
#                the main loop feeds it straight to push_delta() since AES
#                won't echo this write-back back to us for the normal
#                CMD_REMOTE_ENTRY_UPDATE branch to pick up.
#   'rejected' — bridge validation failed (malformed input) — don't retry as-is
#                (entry_obj is None)
#   'failed'   — transient (AES not connected, fileId not yet known, subprocess
#                timeout) — safe to retry (entry_obj is None)
```

```python
_ack_outbox(base_url, ingest_key, timeout, cmd_id, status, detail)
# POSTs the result to {base_url}/outbox/{id}/ack. Reuses _post(), runs in a
# daemon thread like the delta/snapshot pushes.
```

`current_file_id` (the tournament's `SchedulerFile.FileID`, required as
payload slot `[0]`) is captured from `tournament_data.json`'s `event.fileId`
on every `CMD_EVENT_UPDATE` decode — write-back is a no-op (`'failed'`, safe
to retry) until the first snapshot has been decoded after connecting.

`OUTCOME_CODES` (reverse of `OUTCOMES`) and `WORK_TEAM_TYPE_CODE` (name → int,
mirroring `Match.WorkTeamType`'s enum order) are the lookup tables
`_merge_for_encode` uses to turn the bridge's string fields back into the
integer codes AES's wire format expects.

---

## Dashboard Ingest

Two endpoints, both authenticated with `Authorization: Bearer <INGEST_API_KEY>`.
Base URL comes from `aes_config.ini [dashboard] endpoint`.

### Delta — POST {base_url}/delta
Fired on every `CMD_REMOTE_ENTRY_UPDATE` **that has set scores**. Two cases are suppressed/allowed:
- **Winner-only** (outcome set, sets empty) → suppressed; wait for the follow-up with scores
- **Undecided + sets empty** → passes through; signals a score was cleared in AES

Builds payload from:
1. The decoded remote entry (match ID, outcome code, set scores)
2. Match metadata looked up from `prev_data` (team names, courtId, court, times, division)

```python
push_delta(entry_obj, tournament_data, observed_at, base_url, ingest_key, timeout)
# observed_at (required): datetime taken as soon as the frame is read off the AES socket
# (received_at in the main loop), before decode/bridge work. Sent as top-level "observedAt"
# via _utc_iso_ms; the same value stamps the /pool push from that update. Write-back deltas
# use the time the correction was sent. Needed because deltas post on their own threads.
```

### Snapshot — POST {base_url}/snapshot
Fired on first connect and then every `SNAPSHOT_INTERVAL = 180` seconds.
`last_snapshot` resets to `None` on each new TCP connection, guaranteeing a
snapshot is always sent on connect.

```python
push_snapshot(tournament_data, base_url, ingest_key, timeout, cf_headers, allow_writeback)
```
Includes a top-level `writebackEnabled` field mirroring `allow_writeback` —
lets the dashboard tell whether *this* connector will actually poll/apply
outbox commands before it lets a director queue a correction. See
`docs/DASHBOARD_OUTBOX_API.md`.

Also includes `capabilities` (the `CAPABILITIES` tuple, currently
`finish_ranks_clear`, `match_move`, `score_clear`, `reseed`, `vs_results`, `sync_data`): outbox command forms (and hosting features such as
`vs_results`, `sync_data`) this build supports beyond the originals, which the dashboard checks before offering them. Add to it when a new
command form lands; the startup banner prints it under `Supports:`.

`push_snapshot` also takes optional `now` / `gold_spots_map` (so the main loop
computes each once per update) and returns the `(pools[], brackets[])` payloads it sent.

### Pool standings — POST {base_url}/pool
Snapshots are throttled to 3 min, deltas carry matches only, so without this a
pool's standings/tiebreaker state lag its last result by up to 3 min. Contract:
`docs/POOL_STANDINGS_PUSH.md`.

```python
push_pool(pool_payload, tournament_data, observed_at, base_url, ingest_key, timeout, cf_headers)
# body: {aesEventId, aesEventIdKey, observedAt, pool: <exactly one _pool_payload() dict>}
```
On every `CMD_EVENT_UPDATE`:
- One `now` is taken and used for both `snapshotTime` and every pool's
  `observedAt` (both formatted by `_utc_iso_ms()`, millisecond precision). The
  dashboard ignores a standings write observed earlier than what it has stored,
  so the two must share a clock.
- If a snapshot is due, it's sent and `last_sent_pools` is re-baselined to every
  pool in it (no separate `/pool` pushes).
- Otherwise each pool's `_pool_signature()` (a sorted-keys JSON of `teams` +
  `goldSpotsCount` only, not date/courts/format) is compared to
  `last_sent_pools[playId]`; only pools that differ are pushed. Pools with no
  `playId` or empty `teams` are skipped.
- `last_sent_pools` resets alongside `last_snapshot` on reconnect.

**Standings set/cleared in Scheduler (FinishData).** AES sends the full file
only on its 2-minute timer, never on a main-UI edit, so a standings change
would otherwise wait up to 2 min. AES *does* immediately send a
`RemoteEntryUpdateAttached` of type `33282` (FinishData):
`[fileId, 33282, playId, rank per team in Play.Teams order ('' = unset)]`.
`_apply_finish_data()` patches that into `prev_data`'s pool in place (the
`teamAssignments` order the bridge emits is `pool.Teams` order, so ranks line
up by index). `finishRank` goes onto both `teamAssignments[]` and `standings[]`.
`exitSeed` is recomputed with AES's `ExitSeedIgnoringReseed` rule
(`sorted(entrySeeds)[finishRank-1]`), or left null if any `reseedSeed` is set.
The pool is then pushed through the same signature check. The next full update
overwrites the patch with AES's real values, and it has a later `observedAt`.
**Score entered in Scheduler (MatchData).** Same problem, same fix. After
`push_delta`, `_apply_score_to_pool()` patches the entry into `prev_data`'s
match (`_apply_match_data()`: outcome, decided, firstTeamWon, sets, scoreText).
If the match is a regular pool match (`playType == 'pool'`, so not a tiebreaker),
`_recompute_pool_standings()` rebuilds that pool's wins/losses/sets/points with
the bridge's `ComputeStandings()` rules. It leaves `finishRank` alone, because
that's AES's own value. The pool is then pushed through `_push_pool_if_changed()`.
The write-back path does the same after an applied outbox correction. Checked
against real bridge output (2026-09-27): recomputing every pool from its cached
matches reproduced the bridge's `standings[]` exactly.

### Bracket standings — POST {base_url}/bracket
Same idea for crossovers/brackets, so the dashboard can tell when staff have
finalized one (every team has a `finishRank`). Contract: `docs/BRACKET_STANDINGS_PUSH.md`.

```python
push_bracket(bracket_payload, tournament_data, observed_at, base_url, ingest_key, timeout, cf_headers)
# body: {aesEventId, aesEventIdKey, observedAt, bracket: <exactly one _bracket_payload() dict>}
```
- `last_sent_brackets` (`{playId: _bracket_signature()}`, a sorted-keys JSON of
  `teams` only) mirrors `last_sent_pools`: re-baselined from every bracket in a
  due snapshot, otherwise `_push_bracket_if_changed()` pushes each bracket whose
  signature differs, using the same `now` as `observedAt`. Brackets with no
  `_bracket_payload()` (playoff tiebreakers, no root match yet) are never pushed.
  In practice this fires when staff finalize a bracket or AES fills a slot.
- FinishData (`33282`) applies to any Play, not just pools
  (`SchedulerFile.UpdateWithRemoteEntryData`). If the playId isn't a pool,
  `_apply_bracket_finish_data()` patches the cached bracket's
  `teamAssignments[].finishRank` by index (length mismatch → ignored, like AES)
  and the bracket is pushed through `_push_bracket_if_changed()`.

This routing also stops FinishData payloads for 5+ team pools being misread as
a score delta (with the playId as the matchId), which happened before because
ranks landed in the set-score slots.

All push functions spawn a daemon thread so they don't block the receive loop.

---

## Payload Builders

### `_match_payload(m)` → ingest match shape
Maps a `tournament_data.json` match dict:
- `playId`: pool/bracket PlayID, passed through from bridge output
- `courtId`: passed through from bridge output
- `sets`: `{"team1": x, "team2": y}` → `{"ft": x, "st": y}`
- `startTime`/`endTime`: the bridge's venue-clock time, unchanged (via `_eastern_naive`)
- `completeShortName`: the bridge's `shortName` (AES's `Match.CompleteShortName`, e.g. `R3G1AM1`); empty → `None`. `push_delta` sends
  it too
- `workTeam`: empty string → `None`
- `hasResult`: from `decided` bool

### `_strip_seed(name)` → bare team name
Strips trailing region/seed suffix ` (XX)` (1–3 uppercase letters) from team names.
Applied to pool standings. e.g. `"Sky High 17 Elite (GL)"` → `"Sky High 17 Elite"`.

### `_server_safe_key(event_id, manual_addition, event_name)` → AES web API event ID string
Derives AES's web-facing event ID string (e.g. `"PTAwMDAwNDUwMjk90"`) from the numeric
`eventId` — this string isn't stored anywhere in the local SchedulerFile binary, it's a
deterministic encoding: zero-pad the ID into `"=0000033281="` (or, for manually-added events,
use the alphanumeric event name instead), base64-encode, strip `=` padding, substitute
`+`→`-`/`/`→`_` for URL-safety, append one length-checksum character. Ported from an
independent reverse-engineering of the same protocol (`gavin-aes-scripts/aes_vsf.py`) and
verified against both his sample data and this project's real event data. `_event_id_key()`
wraps it, pulling `eventId`/`manualAddition`/`name` out of a `tournament_data.json` dict and
returning `None` if `eventId` is missing. Used to populate `aesEventIdKey` in both the delta
and snapshot payloads, alongside the existing numeric `aesEventId`.

### `_pool_payload(p)` → ingest pool shape
Maps a pool dict; computes per-team fields not in `tournament_data.json`:
- `shortName`: sends `fullShortName` (Pool.CompleteShortName, e.g. `"R2G1P5"`) in preference
  to the bare `shortName` (e.g. `"P5"`) — the dashboard displays round/group context
- `divisionId`: passed through from bridge output (`Division.EventDivisionAssignmentID`) —
  required, alongside `courtId`, for the dashboard to create a brand-new Pool row
- `courtId`: first court from `courts` array (required scalar by dashboard schema, and for pool creation)
- `courtName`: first court name
- `courts`: full array passed through (pools can span multiple courts)
- `teams` array order: passed through as-is from the bridge's `standings` array, which is
  now (as of 2026-07) AES's own stable `pool.Teams` roster order, not a rank sort — see
  "Standings Computation" in bridge/CLAUDE.md. The monitor does not reorder it.
- `finishRank`: read directly from each `standings` entry's own `finishRank` field (AES's
  real, nullable `FinishRank`) — no longer derived positionally from array index, since the
  array itself is no longer rank-ordered
- `pointRatio`: `ptsFor / ptsAgainst`, or `None` if ptsAgainst == 0
- `goldSpotsCount`: looked up from `gold_spots_map` (second, optional arg — a `{poolId: count}`
  dict built once per snapshot by `_compute_gold_spots()`, see below), NOT read from the
  bridge (which always emits `null` for this field)
- `matchFormat`/`typeOfMatches`/`setCount`/`pointsToWinNormalSet`/`pointsToWinDecidingSet`:
  passed through as-is from the bridge (`Play.MatchDescription` etc., see bridge/CLAUDE.md's
  "Known Play Properties") — one format per pool, not sent per-match
- team `name`: seed suffix stripped via `_strip_seed()`
- team `exitSeed`: joined from the bridge's `teamAssignments[]` array (already emitted per pool
  for gold-spot computation — see `_compute_gold_spots()` below) by matching each entry's raw
  `team` (TeamText) against `standings[].team`. `exitSeed` is null there until AES has actually
  finalized the pool (a human confirms final standings in Scheduler) — passed through as-is,
  never backfilled/guessed. The dashboard uses a pool having a non-null `exitSeed` on every
  team as its signal that the pool is officially finalized, separate from "all matches played."

### `_compute_gold_spots(tournament_data)` → `{poolId: goldSpotsCount}`
Computes, for every pool in the file, how many of its finishers are structurally still in
contention for their division's gold bracket — ported from the validated diagnostic script
`aes_gold_contention.py` (see `gold_contention_model.md` in project memory, confirmed correct
against Adam's real data 2026-07-05). This is a **per-pool** count, not a division-wide
constant — a 4-team pool's count varies by round (e.g. Round 1 might keep 3-of-4, Round 2
cuts to 2-of-4), and a first implementation attempt wrongly applied a single division-wide
"total gold bracket size" number to every pool in that division, which Adam caught immediately
(a 4-team pool showing `goldSpotsCount: 16` makes no sense).

Model, per division:
1. Find the Gold bracket via `divisions[].finalPlaces`' `absoluteRank == 1` entry — its logic
   name (`"Winner of R4GoldM15"`) or, once decided, its resolved winner team name — identifies
   which bracket root match produces the division's #1 finisher (`_find_gold_bracket_id()`).
2. Backward BFS from that bracket (`_build_gold_ancestors()`): for every `entrySeed` of every
   play in the frontier, find the play in the nearest earlier round that could have produced
   that value as one of its own exits (`_find_source_play()`, skipping rounds that don't touch
   the seed — AES's own pass-through behavior). Every play reached this way is a "gold
   ancestor."
3. For each pool, each finisher slot's next-round destination (`_find_dest_play()`, forward
   search by `entrySeed == entrySeed`) is checked against the gold-ancestor set
   (`_compute_gold_spots()`); the count of slots landing in that set is the pool's
   `goldSpotsCount`.

**Uses `entrySeed`, not `exitSeed`, on both sides of the search** — this was a second bug fix
(2026-07-07) after a freshly-started live event showed `goldSpotsCount: 0` for every single
pool. A pool's own `exitSeed` values require its standings to be final (AES only assigns which
*physical team* gets which exit seed once the pool's matches are decided), so on a Round 1 pool
with nothing played yet, every `exitSeed` is `null` — the original exitSeed-based version
treated "no data yet" the same as "confirmed zero," silently emitting `0` instead of `null`.
The fix: a play's own exitSeed *multiset* is always the same set of values as its own entrySeed
multiset (barring reseeds, out of scope here) — AES only ever redistributes the seed numbers a
play already received among its own finishers, never introduces new ones. `entrySeed` is
structural (assigned when the bracket/schedule is built), so both `_find_source_play()` (backward)
and the per-pool loop in `_compute_gold_spots()` (forward) now key off `entrySeed` throughout,
making the whole computation available before a single match is played. Verified against real
data both ways: pool `-60263`'s `entrySeed`s `[14,49,76,111]` and `exitSeed`s `[14,76,49,111]`
are the same set just permuted, and re-running the computation with `exitSeed`/`finishRank`
manually blanked out (simulating an unplayed pool) still produced the same correct count.
Only a pool with **no** `entrySeed` at all yet (e.g. a bracket slot AES hasn't structurally
seeded) stays unset in the result map, which `_pool_payload()` then sends as `null`.

Uses `roundIndex`, `groupShortName` (not currently used but kept from the diagnostic script
for parity), and `teamAssignments` (`entrySeed`/`finishRank`) already emitted by
`PoolJson()`/`BracketJson()` in the bridge — no bridge changes were needed. Called once per
snapshot in `push_snapshot()`, passed into every `_pool_payload()` call as `gold_spots_map`.

### `_bracket_payload(b)` / `_bracket_node_payload(node)` → ingest brackets[] shape
Maps a `tournament_data.json` bracket dict (already walked via `Bracket.PlotMatchPositions()`
in the bridge) to the dashboard's `docs/bracket-ingest-spec.md` shape:
- Returns `None` (caller skips the entry) for pool-owned tiebreaker brackets (`b['isPlayoff']`
  — see `IsFromPlayoffBracket` in bridge/CLAUDE.md) and for brackets with no root match yet
  (AES hasn't seeded that round)
- `bracketFullName`: `fullName` (Bracket.CompleteFullName, e.g. `"Round 4 Championship Division"`)
- `bracketShortName`: `shortName` (Bracket.ShortName, bare, e.g. `"Gold"`) — this required a
  bridge fix (see bridge/CLAUDE.md's Bracket properties table): `BracketJson()` used to reflect
  a nonexistent `"Name"` property and bind `bracket.CompleteShortName` to the `shortName` key,
  so both `name` and `shortName` always emitted the round-prefixed `"R4Gold"` instead of the
  bare `"Gold"` — confirmed by diffing against a real web-API response for the same bracket.
  Fixed by reflecting `FullName`/`ShortName` for `name`/`shortName` and adding a new
  `fullShortName` field for the round-prefixed `CompleteShortName` value.
- `date`: date (via `_eastern_naive`, date portion only) of the **root** (final) match's
  `startTime` — not the earliest match in the tree
- `matchFormat`/`typeOfMatches`/`setCount`/`pointsToWinNormalSet`/`pointsToWinDecidingSet`:
  same shape/meaning as `_pool_payload()`'s, passed through as-is from the bridge
- `root`: recursively built via `_bracket_node_payload()`, which walks `topSource`/`bottomSource`
  all the way to leaf (first-round) matches, not just final + semis
- `secondTeamWon`: not a field the bridge emits for bracket match nodes — derived here as
  `outcome == 'SecondTeamWon'`
- `playId`: the bridge's `bracketId` (the bracket's PlayID, same value its matches carry)
- `teams`: one `{name, finishRank}` per `teamAssignments[]` entry in AES's order, blank
  names skipped, `name` seed-stripped via `_strip_seed()`; `finishRank` is null until staff
  finalize the bracket. Drives the dashboard's bracket finalize cards and the `/bracket` push.

### `_eastern_naive(iso_str)` → "YYYY-MM-DDTHH:MM:SS"
A time without an offset (what the bridge writes: the venue's clock reading) is returned as written, to the second.
`astimezone()` would read it as the PC's local time, so a PC outside Eastern would shift every match. A time with `Z`
or an offset is converted to Eastern with `zoneinfo.ZoneInfo('America/New_York')`, falling back to a fixed -5h offset
if zoneinfo is unavailable (no DST awareness in fallback).

---

## Reconnect Behavior
The main loop wraps the connection in a `while True` with a 5-second retry delay.
On each new connection:
- `last_snapshot` resets → snapshot fires on first `CMD_EVENT_UPDATE`
- `last_sent_pools` / `last_sent_brackets` reset → that snapshot re-baselines per-pool and per-bracket change detection
- `prev_data` persists across reconnects so the diff still works after a brief disconnect

---

## Console Output
```
══════════════════════════════════════════════════════════════
  UPDATE #3  14:23:07  —  1,510,603 bytes
──────────────────────────────────────────────────────────────
  Event:   2025 Midwest Qualifier
  Matches: 184 total  |  47 decided  |  137 pending

  ── Changes ──
  FINAL  [North 14] R1P1M3  Sky High vs COLAVOL  →  25-10, 25-12  (Sky High wins)
──────────────────────────────────────────────────────────────
  [14:23:07]  ENTRY  [North 14] R1P1M3  Sky High vs COLAVOL  →  25-10, 25-12  →  Sky High wins
```

---

## Outstanding / Known Gaps
- ~~**goldSpotsCount**~~ — **Resolved.** Computed per-pool by `_compute_gold_spots()`, ported
  from `monitor/aes_gold_contention.py` — see that function's note above.
- ~~**aesEventId**~~ — **Resolved.** The connector now also sends `aesEventIdKey` (the derived
  AES web API string ID) alongside the numeric `aesEventId` — see `_server_safe_key()` above.
