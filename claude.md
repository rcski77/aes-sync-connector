# AES Connector — Project Context
# Read this file at the start of any Claude Code session on this project.

## What This Project Does
Reverse-engineered the AES Scheduler (EventScheduler.exe v1.1.0.5090) sync
protocol to give Adam's director dashboard real-time tournament data, replacing
a 3-minute polling interval with ~2-second live updates.

## Repo Location
C:\Git Repos\aes-connector

## Reference Material
`C:\Git Repos\aes-decompiled\` — full decompiled EventScheduler.exe source,
used to verify assembly properties before wiring them into AESBridge.cs. See
`aes-decompiled/CLAUDE.md` (navigation + gotchas) and
`aes-decompiled/MODEL_REFERENCE.md` (exhaustive class/enum reference,
including properties not yet extracted by this connector). Check there before
assuming a property doesn't exist or reflecting blindly.

`C:\Git Repos\gavin-aes-scripts\` — an independent reverse-engineering of the
same protocol/binary format by someone else, targeting AES's cloud sync
service. Useful as a cross-check; its `_server_safe_key()`-equivalent logic
is where `aesEventIdKey` derivation (see below) originally came from.

## Folder Structure
```
aes-connector/
├── bridge/               ← C# project (AESBridge)
│   ├── AESBridge.cs
│   ├── AESBridge.csproj
│   ├── EventScheduler.exe    ← AES dependency (required for build)
│   ├── bin/
│   └── obj/
├── monitor/              ← Python scripts + config
│   ├── aes_monitor.py        ← production monitor (frozen as "Relay Sync.exe")
│   ├── README.txt            ← director-facing setup steps, shipped in the zip
│   ├── aes_test.py           ← one-shot connection test
│   ├── aes_sync_probe.py     ← protocol debugger
│   └── aes_config.ini        ← config (passwords/endpoints via .env)
├── .env                  ← secrets (not committed)
└── CLAUDE.md
```

## Files
| File | Purpose |
|------|---------|
| monitor/aes_monitor.py | Production monitor (built as `Relay Sync.exe`) — connects to AES, calls AESBridge, POSTs to dashboard ingest API |
| monitor/aes_test.py | One-shot connection test — run first to verify AES is reachable |
| monitor/aes_sync_probe.py | Protocol debugger — try commands, log everything |
| monitor/aes_config.ini | Config: AES host/port/password, bridge path, dashboard endpoint/key |
| bridge/AESBridge.cs | C# bridge — deserializes SchedulerFile binary, outputs tournament_data.json |
| bridge/AESBridge.csproj | .NET project (net48, x86) — build with: dotnet build -c Release |

## Build
```
cd "C:\Git Repos\aes-connector\bridge"
dotnet build AESBridge.csproj -c Release
# Output: bridge\bin\Release\net48\AESBridge.exe
# Requires: EventScheduler.exe in bridge\ folder
```

**NOTE:** `dotnet` is not on the PowerShell PATH. Use Git Bash or prefix with the full path:
`"C:\Program Files\dotnet\dotnet.exe" build AESBridge.csproj -c Release`

**NOTE:** After any edit to AESBridge.cs, always run dotnet build immediately to catch
C# string escaping bugs — escaped quotes inside interpolated strings corrupt silently.

## Run
```
cd "C:\Git Repos\aes-connector\monitor"
python aes_monitor.py
# Reads aes_config.ini + ../.env automatically
```

## Release layout (what directors download)

The release zip (`aes-sync-connector.zip`, built by `.github/workflows/release.yml`; `build.bat` makes
the same thing in `dist\Relay Sync\`) unzips to one top-level folder:
```
Relay Sync/
  Relay Sync.exe     <- the monitor (PyInstaller --name "Relay Sync"; was aes_monitor.exe)
  README.txt         <- monitor/README.txt
  (connector-config-*.ini from the dashboard goes here)
  app/   AESBridge.exe, EventScheduler_Release.exe, aes_config.ini.example
  data/  created at first run: scheduler_file.bin, tournament_data.json, remote_entry*.bin, finish_data_out.bin
```
- Config is looked up next to the exe (unchanged). Working files go to `data/` (`DATA_DIR`), never beside the exe;
  stale ones from an old flat folder are ignored. From source, `data/` is `monitor/data/` (gitignored).
- Bridge lookup (`resolve_bridge()`), first hit wins, and the startup log says which: the configured
  `[bridge] exe` (relative to the exe folder) -> `app/AESBridge.exe` -> `AESBridge.exe` next to the exe (old flat
  folder) -> the dev path `../bridge/bin/Release/net48/AESBridge.exe`. So old flat folders and old dashboard
  inis (`exe = AESBridge.exe`) keep working. The dev path is also the default when `[bridge] exe` is absent.
- Don't rename the zip: the dashboard CI downloads `aes-sync-connector.zip` by name.
- The brand rule: the product is "Relay" ("Relay Sync" / "Sync client"), no "AES" in our product name.

## Config

The monitor reads `aes_config.ini` if present; otherwise it falls back to a
dashboard-downloaded `connector-config-<eventId>.ini` in the same folder
(same `[aes]`/`[bridge]`/`[dashboard]` shape — the dashboard now generates
this directly with a per-event `ingest_key`, so no format translation is
needed). See `find_config_path()` in aes_monitor.py.

**aes_config.ini** (in monitor/):
```ini
[aes]
host     = 127.0.0.1
port     = 17471
password = ${AES_PASSWORD}

[bridge]
exe = ..\bridge\bin\Release\net48\AESBridge.exe   # optional; see "Release layout" for the lookup order

[dashboard]
endpoint   = ${DASHBOARD_ENDPOINT}   # base URL up to /api/ingest (no trailing slash)
ingest_key = ${INGEST_API_KEY}
timeout    = 10
```

**.env** (project root — loaded by monitor on startup, checked in monitor/ first then parent):
```
AES_PASSWORD=your_aes_password
DASHBOARD_ENDPOINT=https://your-dashboard.com/api/ingest
INGEST_API_KEY=your_shared_secret
```

---

## Protocol — Port 17471 (Sync, USE THIS ONE)

**Architecture:** We connect TO AES (ClientInit). No registration needed —
AES pushes data immediately on connect and on every score change.

**Handshake sequence:**
1. We send 0xA0 (BeginConnectionV1)
2. AES echoes 0xA0
3. AES sends 0x11 + RSA-2048 public key XML
4. We send 0x11 + our RSA-2048 public key XML
5. We send 0x12 + RSA-encrypt(our IV, AES pubkey) + RSA-encrypt(our Key, AES pubkey)
6. AES sends 0x12 + RSA-encrypt(their IV, our pubkey) + RSA-encrypt(their Key, our pubkey)
7. Set up stream cipher (see below)
8. AES sends 0x13 (RequestPassword) — encrypted
9. We send 0x14 + password bytes — encrypted
10. AES sends 0x15 (PasswordValid) + 0xFE (ConnectionInitialized) — encrypted
11. We send 0xFE (ConnectionInitialized) — encrypted
12. Done — AES immediately pushes EventUpdateAttached

**Stream cipher (custom, not AES-the-algorithm):**
- Key: 64 random bytes, IV: 32 random bytes
- XOR each byte with IV[pos], pos++
- When pos reaches 32: IV = SHA256(IV + Key), pos = 0
- Each direction uses its own state (ours for reading, theirs for writing)

**Wire frame format (after handshake, all encrypted):**
```
[1 byte]  NCCommand  (0x21=NoData, 0x22=Binary, 0x23=Object, 0x24=String)
[4 bytes] CustomCommand LE  (SchedulerNetCommand enum value)
[3 bytes] Data length LE
[1 byte]  Flags  (0x01 = gzip compressed)
[N bytes] Payload
```

**Key SchedulerNetCommand values:**
```
EventUpdateAttached      = 16400   // Full SchedulerFile — parse with AESBridge
RemoteEntryUpdateAttached= 16640   // Score delta — String[] via BinaryFormatter
FinishedPlaysAttached    = 16896   // Auto-print heartbeat — ignore
PrintableMatchesAttached = 16897   // Auto-print heartbeat — ignore
PrintablePlaysAttached   = 16898   // Auto-print heartbeat — ignore
AutoPrintMatchesAttached = 17153   // Auto-print heartbeat — ignore
PlasmaDisplayModeSelected= 12288   // Only needed for display protocol (port 19211)
```

**Timing:**
- Edit in main AES UI (score, pool standings) → RemoteEntryUpdateAttached immediately
- EventUpdateAttached (full file) is sent **only** on AES's fixed 2-minute timer
  (`NetworkControl.UpdateThread`), plus on connect / file open-close / kiosk or
  VolleyStation score sync — **not** on main-UI edits. (Earlier notes said "~2 s
  after a score"; that was the timer happening to fire. Confirmed 2026-09-27:
  standings set at 07:41:53 only arrived via the full update at 07:43:45, exactly
  2 min after the previous one.) So anything real-time must come from
  RemoteEntryUpdateAttached — see its payload types below.
- RemoteEntryUpdateAttached slot [1] = RemoteEntryUpdateType: 33281 MatchData
  (score → /delta, plus the pool's recomputed standings → /pool), 33282 FinishData (pool or bracket ranks → patched
  into the cached play, /pool or /bracket push), 33283 PlayoffData / 33537 OfficialScheduleData (ignored)
- Auto-print batch (16896/16897/16898/17153) fires every ~60 seconds — ignore

---

## Protocol — Port 19211 (Display, DON'T USE)
- AES connects TO US (ServerInit) after seeing our UDP beacon on port 19212
- Hardcoded password: "Display Protocol v3.0"
- Only pushes every ~2 minutes — not suitable for real-time dashboard

---

## RemoteEntryUpdateAttached Payload Format
BinaryFormatter-serialized String[] — decoded via AESBridge.exe --remote flag.

**Correction (verified against decompiled `Match.GetMatchSerialization()`,
`Match.cs:2107-2148`):** index `[1]` is a **hardcoded type discriminator**
(`RemoteEntryUpdateType.MatchData = 33281`), not the event ID — it's always
the literal `33281` regardless of which event you're monitoring. Indices `[4]`
and `[5]` were also mislabeled; they're `WorkTeamNumber` and `TypeOfWorkTeam`
respectively, not "match type"/"max set count". The connector's own decoder
never reads `[1]`, `[4]`, or `[5]` so behavior is unaffected — only the
documentation was wrong. See `aes-decompiled/MODEL_REFERENCE.md` for the full
picture, including three *other* payload shapes AES can send through this
same wire command (finish ranks, pool tiebreaker seeds, official assignments)
that this connector doesn't currently distinguish from score updates.

```
[0] File GUID          e.g. "10b81d5d-989d-4500-964c-699e9ecba383"
[1] Type discriminator  always "33281" for score-entry payloads (RemoteEntryUpdateType.MatchData) — NOT the event ID
[2] Match ID           e.g. "-51376"  (negative int = manually added match)
[3] OutcomeType        "1"=FirstTeamWon, "2"=SecondTeamWon, "3"=Tie,
                       "4"=FirstTeamForfeit, "5"=SecondTeamForfeit
[4] WorkTeamNumber     int — team number reference for work-team logic (not currently used by the connector)
[5] TypeOfWorkTeam     int — Match.WorkTeamType enum value (not currently used by the connector)
[6+] Set score pairs   team1score, team2score per set played
```
Example: [guid, 33281, -51376, 1, 1, 5, 25, 10, 25, 12] = team1 won 25-10 25-12
(the literal `33281` here is the type discriminator, not this event's ID)

---

## SchedulerFile Binary Format
Custom BinaryWriter format (NOT BinaryFormatter). Magic: 660209715 (0x2754AFC3).
AESBridge.exe calls SchedulerFile.Load(bytes) from EventScheduler_Release.exe
and outputs tournament_data.json.

**Key property names in EventScheduler assembly:**
- `m.FirstTeamText` / `m.SecondTeamText` / `m.WorkTeamText` — formatted team name; adds the entry seed
  " (17)" when the file's Seed Display Setting is Default or Always On. The bridge doesn't use these for
  real teams: `TeamName()` takes `TeamAssignment.DivisionTeamAssignment.Team.GetTeamText(true, false)`
  (name + region abbreviation, never the seed), so names don't change with that setting. Unfilled
  slots ("Winner of ...", "Pending Reseed") still come from AES's own text.
- `m.ScoreText` — "25-20, 25-18" formatted string
- `m.Sets` — Match.Set[] where set.FirstTeamScore / set.SecondTeamScore are nullable int
- `m.ScheduledCourtText` — "Court 1" or "No Court"
- `m.CompleteShortName` / `m.CompleteFullName`
- `m.TypeOfOutcome` — Match.OutcomeType enum
- `m.ScheduledEndDateTime` — computed from start + MatchLength
- `m.IsScheduled` — bool
- `div.CodeAlias` / `div.DescriptionAlias` — division code and name
- `bracket.IsPlayoff` — bool
- `bracket.Notes` — string
- `bracket.PlotMatchPositions()` — returns List<MatchPlacement> with X/Y layout
- `ScheduledCourtID` is internal — use reflection or match ScheduledCourtText

---

## tournament_data.json Schema
Written to monitor/ at runtime. This is AESBridge's intermediate output;
the monitor transforms it into the ingest API payload shape before POSTing.

```json
{
  "event": { "name", "eventId", "startDate", "endDate", "lastUpdated" },
  "courts": [{ "courtId", "name" }],
  "matches": [{
    "matchId", "courtId", "courtName", "startTime", "endTime", "matchLength",
    "team1", "team2", "workTeam",   // workTeam is null if not assigned
    "team1Code", "team2Code",       // AES team code per side, null while the side is a slot (see "Team codes")
    "divisionCode", "divisionName", "playId", "playName",
    // playId is the pool's or bracket's PlayID — for playType "playoff" (a pool's
    // own internal tiebreaker bracket), this is the OWNING POOL's PlayID, not the
    // tiebreaker bracket's own (separate) PlayID, so it groups with the pool's matches
    "playType",     // "pool" | "bracket" | "playoff"
    "outcome",      // "Undecided" | "FirstTeamWon" | "SecondTeamWon" | etc.
    "decided",      // bool
    "firstTeamWon", "secondTeamWon",  // bool
    "scoreText",    // "25-20, 25-18"
    "sets": [{ "team1", "team2" }],   // only played sets
    "shortName", "fullName"
  }],
  "pools": [{
    "poolId", "name", "shortName", "fullShortName", "divisionCode", "divisionName",
    // fullShortName is Pool.CompleteShortName, e.g. "R2G1P5" (Round+Group+Pool) — the
    // dashboard is sent this in place of shortName (see ingest schema below)
    "divisionId",   // Division.EventDivisionAssignmentID (public, no reflection) — AES's
                     // real numeric division ID, the same one the dashboard's own direct
                     // AES fetch reads as Divisions[].DivisionId
    "courts": [{ "courtId", "name" }],  // from Pool.Courts (reflection); fallback = first match court
    "date",         // "YYYY-MM-DD" from first scheduled match (venue clock)
    "matchFormat",  // Play.MatchDescription verbatim, e.g. "2 of 3 to 25(15)" or "3 Sets to 25" —
                     // configured per-Pool/Bracket, not per-Division or per-Match, so every match
                     // inside one pool/bracket shares the same format
    "typeOfMatches", // "BestOf" | "NumberOfSets" (Play.MatchType)
    "setCount",      // int — total set slots (odd if BestOf; Play forces this)
    "pointsToWinNormalSet", "pointsToWinDecidingSet",  // int — e.g. 25/15; equal if no
                     // deciding-set difference is configured (NumberOfSets plays usually have
                     // both equal, but not enforced)
    "goldSpotsCount", // AESBridge always emits null here — the real value is computed
                      // downstream by the monitor (_compute_gold_spots()), not the bridge;
                      // see goldSpotsCount note below
    "standings": [{ "team", "wins", "losses", "setsWon", "setsLost", "ptsFor", "ptsAgainst", "finishRank" }]
    // order is AES's own stable pool.Teams roster order (never reorders as the pool plays
    // out) — NOT a rank sort. finishRank is AES's real per-team FinishRank (nullable), a
    // display-only field; it does not drive array order. See "Standings Computation" in
    // bridge/CLAUDE.md.
  }],
  "brackets": [{
    "bracketId", "name", "shortName", "fullName",
    "divisionCode", "divisionName", "isPlayoff", "notes",
    "matchFormat", "typeOfMatches", "setCount",
    "pointsToWinNormalSet", "pointsToWinDecidingSet",  // same shape/meaning as pools[] above
    "matchCount", "decided",
    "roots": [{
      "x", "y",           // float — layout coordinates from PlotMatchPositions()
      "reversed",         // bool
      "doubleCapped",     // bool — true for leaf nodes (first-round matches)
      "match": {
        "matchId", "shortName", "fullName", "team1", "team2",
        "number",           // 1-based position in the bracket's Matches — AES scoresheet "Match #N"
        "courtId", "courtName", "startTime", "endTime",
        "outcome", "decided", "firstTeamWon", "secondTeamWon",
        "scoreText", "sets": [{ "team1", "team2" }]  // ALL set slots incl. unplayed (null)
      },
      "topSource":    { ...recursive },
      "bottomSource": { ...recursive }
    }],
    "matches": [{ "matchId", "lines", "a", "b" }]  // every Bracket.Matches entry; see the ingest bracket below
  }]
}
```

---

## Dashboard Ingest API

The monitor posts to two endpoints on the dashboard server. Auth is
`Authorization: Bearer <INGEST_API_KEY>`. Base URL is set in aes_config.ini `endpoint`.

### POST /api/ingest/delta
Fires on every `CMD_REMOTE_ENTRY_UPDATE` **with set scores present**. Winner-only
updates (outcome set but no sets yet) are suppressed. Undecided + no sets passes
through (signals a score was cleared). Single match only.
```json
{
  "aesEventId": "33281",
  "aesEventIdKey": "PTAwMDAwMzMyODE90",  // derived AES web API string ID (see note below)
  "observedAt": "2025-06-28T17:00:00.123Z",  // when the connector READ this change from AES (frame came
                             // off the socket, before bridge decode) — NOT when the POST goes out. Deltas
                             // post on separate threads and can arrive out of order; the dashboard orders
                             // them by this. Same _utc_iso_ms clock/format as snapshotTime and /pool
                             // observedAt. The pool push triggered by the same update shares the value.
                             // Write-back deltas (AES never echoes them) use the send time.
  "match": {
    "matchId": -51376,
    "playId": -61133,       // pool/bracket PlayID the match belongs to
    "division": "17 Open",
    "courtId": -64759,
    "courtName": "North 14",
    "startTime": "2025-06-28T12:30:00",   // venue clock, no offset
    "endTime":   "2025-06-28T13:30:00",
    "team1": "Sky High 17 Elite",          // seed suffix stripped
    "team2": "COLAVOL 17 Black",
    "team1Code": "g17skyhi1sc",            // AES team code, null while the side is a slot ("Winner of ...");
    "team2Code": null,                     // both omitted only when the match isn't in the cached snapshot
    "workTeam": "414 - 17 Outlaws",        // null if not assigned
    "hasResult": true,
    "outcome": "FirstTeamWon",
    "sets": [{ "ft": 25, "st": 10 }, { "ft": 25, "st": 12 }]
  }
}
```

**Note:** `aesEventId` is the numeric `eventId` integer from the SchedulerFile (e.g. `"33281"`).
`aesEventIdKey` is the AES web API string ID (e.g. `"PTAwMDAwNDUwMjk90"`), **derived** by the
monitor from the numeric ID (or event name, for manually-added events) — see the
`aesEventIdKey derivation` note below. It is not a separate value read from AES; it's computed
in Python. Both fields are sent so the dashboard can match on either.

### POST /api/ingest/snapshot
Fires on first connect, then throttled to every 3 minutes (SNAPSHOT_INTERVAL = 180s).
Full tournament state — dashboard upserts everything and deletes absences.
```json
{
  "aesEventId": "33281",
  "aesEventIdKey": "PTAwMDAwMzMyODE90",
  "writebackEnabled": true,  // this connector's [aes] allow_writeback config value — the
                             // dashboard should gate outbox/score-correction UI on this,
                             // not just assume it's on. See docs/DASHBOARD_OUTBOX_API.md.
                             // Refreshed on every snapshot (connect + every ~3 min), so a
                             // connector that goes offline mid-event will stop refreshing
                             // it, not flip it to false — treat staleness of the whole
                             // snapshot (not just this field) as the "connector is gone"
                             // signal.
  "capabilities": ["finish_ranks_clear", "match_move", "score_clear", "reseed", "vs_results", "sync_data"],
                             // outbox command forms and hosting features this build supports beyond
                             // the originals (CAPABILITIES in aes_monitor.py); the dashboard
                             // only sends those to connectors that list them. Absent = older build.
  "snapshotTime": "2025-06-28T17:00:00.000Z",  // ms precision, same clock as /pool observedAt
  "matches": [ ...same match shape as delta... ],
  "pools": [{
    "playId": 11111,
    "division": "17 Open",
    "divisionId": 213772,    // Division.EventDivisionAssignmentID — required for the dashboard
                             // to create a brand-new Pool row (missing => creation skipped,
                             // existing rows still update fine)
    "name": "Pool 1",        // FullName from assembly, e.g. "Pool 1"
    "shortName": "R2G1P5",   // Pool.CompleteShortName (Round+Group+Pool), not the bare "P1" —
                             // monitor sends fullShortName here in preference to plain shortName
    "courtId": -64759,       // first court ID (required by dashboard schema AND for pool creation)
    "courtName": "North 14", // first court name
    "courts": [{ "courtId": -64759, "name": "North 14" }],  // full array (pools can span multiple courts)
    "date": "2025-06-28",
    "goldSpotsCount": 2,     // how many of THIS POOL's finishers are still structurally in
                             // contention for the division's gold bracket — a per-pool count
                             // that varies by round/pool, NOT the gold bracket's total team
                             // count. null if it can't be determined yet. See goldSpotsCount
                             // note below.
    "matchFormat": "2 of 3 to 25(15)",  // Play.MatchDescription verbatim — human-readable,
                             // built from the four raw fields below. Configured per-pool, so
                             // every match in this pool shares it (not sent per-match — see
                             // matches[] above, which does not carry format fields).
    "typeOfMatches": "BestOf",          // "BestOf" | "NumberOfSets"
    "setCount": 3,
    "pointsToWinNormalSet": 25, "pointsToWinDecidingSet": 15,
    "teams": [{     // array order = AES's own stable pool roster order, kept stable across
                    // snapshots — never re-sorted by rank; only each team's stats update in place
      "name": "Sky High 17 Elite",   // seed suffix stripped
      "matchesWon": 3, "matchesLost": 0,
      "setsWon": 6, "setsLost": 1,
      "pointRatio": 1.42,   // ptsFor/ptsAgainst, null if no points against
      "finishRank": 1,      // AES's real finish rank, nullable — display value only, does not drive array order
      "teamNumber": 2,      // AES's 0-based Play._Teams index (FinishData order) — for finish_ranks write-back
      "entrySeed": 17,      // the team's entry seed into this pool, nullable
      "teamCode": "g17skyhi1sc",  // AES team code, null for a slot ("Pending Reseed", "1st-R1A") — see "Team codes"
      "club": "Sky High Volleyball",  // Team.Club.Name, null for a slot or a team with no club
      "clubRegion": "SC",   // Club.RegionAbbr, null for a slot, no club, or a club that never chose a region
      "position": 2,             // the finishing position this slot stands for (EntrySeedRank) — see "Next match"
      "positionExitSeed": 7,     // that position's seed into the next round, null while a reseed is pending
      "nextMatchId": -51234,     // that position's next match (NextCompetingMatch), null = no future match
      "nextWorkMatchId": -51230, // its next work assignment (NextWorkTeamMatch), null = none
      "nextPendingReseed": false, // true = AES's pool sheet says "Pending Reseed" for this position
      "exitSeed": null      // AES's real exit seed, nullable — set only once a human has confirmed
                             // the pool's final standings in Scheduler (or, in practice, tracks
                             // finishRank 1:1 outside of reseeded plays); dashboard uses a pool
                             // having non-null exitSeed on every team as its "officially finalized" signal
    }]
  }],
  "brackets": [{
    "division": "15 Classic",
    "date": "2026-07-01",           // date of the root (final) match's scheduledStartTime
    "bracketFullName": "Round 4 Championship Division",  // Bracket.CompleteFullName, unmodified
    "bracketShortName": "Gold",      // Bracket.ShortName (bare — fallback: CompleteShortName
                                      // e.g. "R4Gold" — if AES never populated ShortName)
    "bracketFullShortName": "R4Gold", // Bracket.CompleteShortName — scoresheet Pool/Bracket label
    "matchFormat": "2 of 3 to 25(15)", "typeOfMatches": "BestOf", "setCount": 3,
    "pointsToWinNormalSet": 25, "pointsToWinDecidingSet": 15,  // same shape/meaning as pools above
    "root": {
      "matchId": -52833, "matchName": "Round 4 Championship Division Match 15",
      "matchNumber": 7,               // position in the bracket's match list (AES "Match #7"); null if unknown
      "firstTeam": "Winner of Match 13", "secondTeam": "Winner of Match 14",
      "firstTeamWon": false, "secondTeamWon": false,
      "court": "North 77", "scheduledStartTime": "2026-07-01T15:00:00",
      "topSource": { ...recursive, full tree down to leaf matches... },
      "bottomSource": { ...recursive... }
    },
    "consolationRoots": [ { ...same node shape as root... } ],  // AES Roots[1..]: 3rd-place / consolation matches
                                      // (a Reversed root on the same semifinals, or bare matches like 5th place).
                                      // Dashboard uses them only for labels ("Match 10") + scoring format, never
                                      // to wire sources; [] when the bracket has only a final
    "matches": [                      // EVERY match in Bracket.Matches (final's tree, reversed 3rd-place root, bare
                                      // consolation matches, crossovers, if-necessary match), for ranking finishes
                                      // the way AES's Bracket.SuggestedFinishOrder does (dashboard ingest-api.md,
                                      // "Snapshot - Bracket Line Match Fields"; Relay ranks structurally only when
                                      // every match is here with two non-null sides)
      { "matchId": -50533, "lines": [4, 2],   // [FirstTeamNumber, SecondTeamNumber] as stored: 0-based, own order
        "a": { "loserOf": -50529 },           // ReseedFeed.Side: {"slot": n} | {"winnerOf": id} | {"loserOf": id} | null
        "b": { "loserOf": -50532 } }
    ],
    "playId": -50054,                 // Bracket PlayID (bridge bracketId) — same value its matches carry
    "teams": [                        // Play.Teams order; blank slots skipped, seed suffix stripped
      { "name": "Forest Hills Eastern", "finishRank": null,  // null until staff finalize in Scheduler
        "teamNumber": 0, "entrySeed": 3,   // Play._Teams index + seed, for finish_ranks write-back
        "teamCode": "g15fhe1lk",           // AES team code, null for a slot
        "club": "Forest Hills VBC", "clubRegion": "LK",   // same as a pool team's
        "position": 3, "positionExitSeed": 3,             // the five next-match fields, same as a pool team's
        "nextMatchId": null, "nextWorkMatchId": null, "nextPendingReseed": false }
    ]
  }],
  "divisions": [{                     // one per AES division: Division.FinalPlaces, the final standings
    "division": "15 Classic",         // as the director designed them in the scheduler. Same string as
    "divisionId": 148497,             // matches[]/pools[].division; divisionId = EventDivisionAssignmentID
    "finalPlaces": [                  // absoluteRank order
      { "absoluteRank": 3, "overallRank": 3,   // overallRank is tie-aware: both semifinal losers 3
        "groupName": "", "groupRank": 3, "seed": 3,
        "team": "Loser of R3 EliteChampM4",    // the team (seedless, like every other name) once
        "teamCode": null }                     // resolved, else AES's slot text; teamCode null = slot
    ]
  }],
  "courts": [                         // every court in the file, with or without matches (since 2026-11-22),
    { "courtId": -50033, "name": "Court 1" }  // so the dashboard shows empty courts and the move editor can
  ]                                   // target one; older dashboards ignore it
}
```

**Team codes:** every roster entry, match side and final place carries `teamCode`
(`team1Code`/`team2Code` on matches): the team's AES `Team.Code` once AES has assigned a team
(`DivisionTeamAssignment` set — the same test AES's own `Division.IsFinished` uses), **null** while
it's still a slot. Slot text can't be told from team names by pattern ("1st Alliance 15 Gold" is a
real club), so the dashboard reads null as "slot" and a missing field as "older connector". A
resolved team never sends null and no two teams share a code: a blank Code (hand-added teams) or one
that isn't a real code (a club that never chose a region on AES gets no USAV team codes, so AES puts
"Invalid USAV Region" in Code for all its teams — 17 teams at 2025 AAU Wave 3) sends
`gaggle:<GaggleID>`, AES's own team ID,
instead. See `TeamCode()` in bridge/AESBridge.cs.

**Next match (position fields):** every pool and bracket roster entry also carries the five fields AES's
own pool sheet uses for its "Future Matches, based on how you finish your current schedule" table
(`PoolSheetReportControl` iterating `Play.SortedTeams`). A slot stands for the **finishing position**
equal to its entry-seed rank (`EntrySeedRank`), not for the team in it: `NextCompetingMatch`,
`NextWorkTeamMatch` and `NextPendingReseed` look up whichever team holds that position (`FinishRank ==
EntrySeedRank`), and before finishes are set fall back to the entry seed, so they're right before any
names fill in. `positionExitSeed` is that position's seed into the next round (the holder's `ExitSeed`,
else the slot's entry seed unless the rank will be reseeded): the entry seed of the slot it fills there,
which the dashboard uses to pair a placeholder ("1st-R1P1") with its source. All five are always sent,
null (`false`) where AES has none; the last play has no next match. Kept apart from `exitSeed`, which
stays the team's own. See `AppendNextMatchFields()` in bridge/AESBridge.cs (dashboard ADR-018's
2026-10-16 update).
Bracket entries are built from AESBridge's own `brackets[]` field in `tournament_data.json`
(already walks `Bracket.PlotMatchPositions()` — no bridge changes needed for this). The monitor
skips pool-owned tiebreaker brackets (`isPlayoff` — see `IsFromPlayoffBracket` above, these
aren't real divisional brackets) and any bracket AES hasn't seeded yet (no root match). Sent
per the dashboard's `docs/bracket-ingest-spec.md`, added to unblock the Reports tab / bracket
tree UI when AES's own `plays/{date}` endpoint is Cloudflare-blocked.

**Time handling:** match times are the venue's clock reading, as entered on AES's court grid. AESBridge writes them
with no offset and the monitor passes them through unchanged (the dashboard calls the field Eastern), so the PC's time
zone doesn't matter. Only a time carrying `Z` or an offset is converted to Eastern (`_eastern_naive`).

**aesEventIdKey derivation:** AES's web API event ID string isn't stored in the local
SchedulerFile binary — it's derived from the numeric `eventId` (or, for manually-added
events, from the event name with every non-alphanumeric character replaced by `_`, e.g.
`2026 Shoreline Showdown - JV & Freshman` -> `2026_Shoreline_Showdown___JV___Freshman`) via a deterministic encoding: zero-pad the ID into
`"=0000033281="`, base64-encode it, strip `=` padding, substitute `+`→`-`/`/`→`_` for
URL-safety, then append one length-checksum character (`chr(48 + fullBase64Len - trimmedLen)`).
Implemented as `_server_safe_key()` in `monitor/aes_monitor.py`, ported from an independent
reverse-engineering of the same protocol (`gavin-aes-scripts/aes_vsf.py`) and verified against
both his sample data and this project's own real event data (eventId `45029` →
`"PTAwMDAwNDUwMjk90"`, matching the exact string previously used as an example in this file).

---

## Relay hosting

Phase 1 of the dashboard's `docs/plans/relay-hosting-plan.md` (ADR-023): with the event's **Host in Relay**
switch on (dashboard Settings screen) and exactly one `.vsf` of that event next to the config file, Relay Sync
stops connecting to AES and posts `/snapshot` from the file (bridge `--vsf`), on start, whenever the file changes
and every 3 minutes. It reports its state every 10 s to `POST {endpoint}/hosting` and gets the switch back
(contract: the dashboard's `docs/reference/ingest-api.md`, "Relay hosting"). Details in `monitor/CLAUDE.md`,
"Relay hosting". Phase 2 publishes the hosted file to AES's results site (bridge `--publish-json`) every 3–60
minutes and on Publish now, with the AES login saved on the laptop (DPAPI), reads it back from AES's public API,
and stops on another publisher; see monitor/CLAUDE.md. Phase 3 applies the dashboard's scores and finishes to Relay's
own copy as change batches (bridge `--host-apply`), with versions in `data/versions/`; phase 4 adds court moves
(`match_move`); phase 5 pulls VolleyStation's finished results (bridge `--vs-results-json`); phase 7 is AES desktop's
Synchronize Data (bridge `--sync-data-json`, `--sync-preview`, `--sync-apply`: rosters, jersey numbers, team names
from AES registration, merged by AES's own `UpdateWithSyncData`, teams already in a pool or bracket never removed).
The file never reaches Relay's servers. `*.vsf` is gitignored: never commit one (club contacts, officials' records).

## Dashboard Outbox API (score write-back)

Opt-in feature (`[aes] allow_writeback = true` in aes_config.ini, default `false`).
The monitor polls a dashboard endpoint for pending score-correction commands
and applies them into AES over the existing port-17471 connection. **The full
endpoint contract (`GET`/`POST .../outbox`) — the spec for the dashboard repo
(aes-tourney-director) to implement — lives in `docs/DASHBOARD_OUTBOX_API.md`,
not in this file.** Scope: score/outcome corrections only (matches
`RemoteEntryUpdateType.MatchData`) — no work-team reassignment, no
seed/bracket edits. See `docs/WRITE_BACK_EDITOR_SCOPING.md` for why this
approach was chosen over a `.vsf` file editor.

### Score Write-Back — connector-side mechanics

`AESBridge.exe --encode-remote <outFile> <fileIdGuid> <matchId> <outcome>
<workTeamNumber> <typeOfWorkTeam> [<t1> <t2> ...]` builds and validates a
`RemoteEntryUpdateAttached` payload (see the "RemoteEntryUpdateAttached Payload
Format" section above for field meaning) and writes the raw BinaryFormatter
bytes to `outFile`. `monitor/aes_monitor.py` reads that file and sends it over
the already-open AES connection via `cout.send(NCC_OBJECT,
CMD_REMOTE_ENTRY_UPDATE, payload)`.

**Wire framing detail worth getting permanently right:** the NCCommand byte
for this write must be `NCC_OBJECT` (`0x23`, AES's `CommandWithObjectData`) —
**not** `NCC_BINARY` (`0x22`, `CommandWithBinaryData`). AES's `CommandSet.
GetData()` only runs the payload through `BinaryFormatter.Deserialize` when
the NCCommand byte is `CommandWithObjectData`; framing it as `CommandWithBinaryData`
instead makes AES hand `UpdateWithRemoteEntryData` a raw `byte[]`, and
`string[] strArray = (string[]) data;` throws `InvalidCastException` on AES's
live network-receive handler. `NCC_OBJECT` was already defined in
`aes_monitor.py` (previously unused) — reuse it, don't redefine it.

`fileId` (the tournament file's GUID, one per file, required as payload slot
`[0]`) is captured from `tournament_data.json`'s `event.fileId` field (added
to `AESBridge.cs`'s normal decode output for this purpose) on every regular
`EventUpdateAttached` decode.

**AES never echoes a write-back to the connection that sent it** — only to
*other* connected clients — so the normal `CMD_REMOTE_ENTRY_UPDATE` read
branch (which fires `push_delta` for AES-initiated score entry) never sees a
self-originated correction. `send_score_correction()` compensates by
synthesizing the same `{'values': [...]}` shape itself from the args it just
sent (discriminator `33281` reinserted at index 1) and returning it as
`entry_obj`; the main loop calls `push_delta(entry_obj, ...)` on `'applied'`
right after the send, so the dashboard doesn't have to wait out the ~3-minute
snapshot interval to see its own correction reflected.

### Finish ranks write-back (`finish_ranks`)

`AESBridge.exe --encode-finish <outFile> <fileIdGuid> <playId> <rank|-> ...` (one
value per team slot in `Play._Teams` order, `-` = no rank) builds a `FinishData`
(33282) payload — `[fileId, "33282", playId, rank per slot]`, exactly
`Play.GetFinishRankSerialization()`'s shape, with an unranked slot as `""`. The
bridge checks the rank range and duplicates; `SchedulerFile.UpdateWithRemoteEntryData`
ignores the update unless there's one value per slot and throws on a duplicate
rank part-way through. `send_finish_ranks()` in the monitor merges the command
with the cached play's current ranks (`_merge_finish_ranks`), rejects clashes and
non-`overwrite` changes, splits a reorder of existing ranks into clear-then-set
(`_finish_steps`), then the main loop patches the cache (`_apply_finish_data` /
`_apply_bracket_finish_data`) and re-pushes `/pool` or `/bracket` before acking.
Contract: `docs/DASHBOARD_OUTBOX_API.md`. Not yet verified against a live AES.

**Clearing (`rank: null`, capability `finish_ranks_clear`):** a command entry with
`rank: null` clears that team's rank; the monitor passes it to the bridge as `-`,
which goes out as `""`. Verified in the decompiled source: `UpdateWithRemoteEntryData`
turns a slot that fails `int.TryParse` into `FinishRank = null`, and the setter
stores `-1`, the same "unset" value a fresh `TeamAssignment` has (no 0 or other
sentinel). Clears need no `overwrite`; mixed set/clear commands are merged like any
other. Advertised as `capabilities` on every snapshot.

**Verified against a real running AES test instance (2026-07-10):** a write
applies, work-team fields survive an outcome/score-only correction unchanged
(confirmed in AES's own UI — `WT: N` display matches `WorkTeamNumber + 1`,
AES's own formatting), and reverting back to the original score also applies
cleanly. One test-harness gotcha hit along the way, worth remembering for any
future standalone test/debug script (not an issue for `monitor/aes_monitor.py`
itself, whose main loop never does this): **don't close the socket
immediately after `cout.send()`.** AES continuously pushes heartbeat frames in
the background; if those go unread and the socket is closed abruptly right
after sending, the OS can issue a TCP RST instead of a graceful close, which
can abort the connection before AES's app layer (marshaled onto its UI thread
via `Invoke()` — see `NetworkControl.nc_OnDataReceived`) finishes processing
the just-sent write, so it silently never applies. A short read-loop drain (or
just staying connected, as the production monitor already does) avoids this.

---

## Production Deployment Architecture
```
Windows laptop (runs AES Scheduler)
────────────────────────────────────
EventScheduler.exe
  │ port 17471
  │
aes_monitor.py  ←── aes_config.ini ←── .env
  │ subprocess
  ▼
AESBridge.exe
  │ writes data/tournament_data.json next to the exe (intermediate)
  │
  ├── on RemoteEntryUpdate → POST /api/ingest/delta   (immediate)
  ├── on EventUpdate (throttled 3 min) → POST /api/ingest/snapshot
  ├── on EventUpdate, changed pools    → POST /api/ingest/pool (every update)
  └── on EventUpdate, changed brackets → POST /api/ingest/bracket (every update)

Dashboard server (aes-tourney-director, Node.js/Express)
─────────────────────────────────────────────────────────
POST /api/ingest/delta     ← upserts single match result
POST /api/ingest/snapshot  ← upserts all matches + pools + brackets, deletes absences
POST /api/ingest/pool      ← one pool's standings (docs/POOL_STANDINGS_PUSH.md)
POST /api/ingest/bracket   ← one bracket's teams/finish ranks (docs/BRACKET_STANDINGS_PUSH.md)
Auth: Authorization: Bearer <INGEST_API_KEY>
```

---

## Outstanding Issues
1. ~~**goldSpotsCount always null**~~ — **Resolved.** `goldSpotsCount` is a **per-pool**
   value: how many of that specific pool's finishers are structurally still in contention
   for the division's gold bracket — NOT a division-wide constant (a first attempt wrongly
   computed "total teams in the division's gold bracket" and applied that same number to
   every pool in the division, which is meaningless for a 4-team pool). The validated model
   (see `gold_contention_model.md` in project memory, confirmed against Adam's real data
   2026-07-05, and `monitor/aes_gold_contention.py`, the diagnostic script that established
   it): find the division's Gold bracket via `divisions[].finalPlaces` (the `absoluteRank==1`
   entry's logic name / decided winner), backward-BFS from Gold across rounds via entrySeed
   matching to build the full set of "gold ancestor" plays, then for each pool, forward-trace
   each finisher slot's entrySeed to its actual next-round destination play and count how many
   land in that ancestor set. Round-dependent (e.g. Round 1 might keep 3-of-4 per pool, Round 2
   cuts to 2-of-4) — not a fixed ratio. Implemented in `monitor/aes_monitor.py`'s
   `_compute_gold_spots()` (ported from `aes_gold_contention.py`), computed once per snapshot
   from `divisions[]`/`pools[]`/`brackets[]` already in `tournament_data.json` — no bridge
   changes needed beyond `roundIndex`/`groupShortName`/`teamAssignments`, which already existed.
   `AESBridge.cs` itself still always emits `goldSpotsCount: null` for this field; the monitor
   overwrites it in `_pool_payload()`.

   **Second fix (2026-07-07):** the search originally used `exitSeed` (a specific team's
   resolved seed once the pool's own standings are final), which meant a freshly-started event
   with nothing played yet had every `exitSeed` null and silently returned `0` for every pool
   instead of `null` — caught in production the day after shipping. Fixed by switching to
   `entrySeed` throughout: a play's own exitSeed multiset is always the same set of values as
   its own entrySeed multiset (barring reseeds), and entrySeed is structural — known as soon as
   the bracket/schedule is built, not only after the pool is played. See
   `gold_contention_model.md` in project memory for the full writeup.

2. ~~**aesEventId mismatch**~~ — **Resolved.** The connector now also sends `aesEventIdKey`,
   the AES web API string ID (e.g. `PTAwMDAwNDUwMjk90`), derived from the numeric `eventId` via
   `_server_safe_key()` in `monitor/aes_monitor.py`. See "aesEventIdKey derivation" above.
   `aesEventId` (numeric) is still sent for backward compatibility.

## Context
- Adam: tournament director, 20yr experience, ~150 events/yr, Midwest-focused
- Dashboard: Node.js/Express app in separate repo (aes-tourney-director), director-facing
- No tablets used — only main AES UI for score entry
- Bidirectional score submission via RemoteEntryUpdateAttached — **implemented**
  connector-side (bridge `--encode-remote` mode + monitor outbox poll/send, see
  "Dashboard Outbox API" above); the dashboard repo still needs to implement
  the outbox endpoint contract before this is usable end-to-end
