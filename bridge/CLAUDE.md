# AES Bridge — C# Project Context

## What This Does
Loads an AES Scheduler binary payload (SchedulerFile format) by invoking the
`AES.Scheduler.Model` assembly from EventScheduler_Release.exe, then serializes
the tournament data to `tournament_data.json`. Also decodes `RemoteEntryUpdate`
BinaryFormatter payloads via `--remote` flag, and encodes a score correction
into that same wire format via `--encode-remote` (the write-back direction —
see "Encoding (--encode-remote)" below and root CLAUDE.md's "Dashboard Outbox
API").

## Build
```bash
# From this directory (bridge/)
"C:\Program Files\dotnet\dotnet.exe" build AESBridge.csproj -c Release
# Output: bin\Release\net48\AESBridge.exe
```
`dotnet` is NOT on the PowerShell PATH — use Git Bash or the full path above.
Always build after editing AESBridge.cs to catch C# string escaping bugs early.

## Usage
```
AESBridge.exe <path-to-binary>           # parse SchedulerFile → tournament_data.json
AESBridge.exe <path-to-binary> --remote  # decode RemoteEntryUpdate String[] payload
AESBridge.exe --vsf <in.vsf> <out.json>   # Relay hosting: format check + the same parse, one JSON result line
AESBridge.exe --encode-remote <outFile> <fileIdGuid> <matchId> <outcome> <workTeamNumber> <typeOfWorkTeam> [<t1> <t2> ...]
                                          # encode a score correction (write-back direction)
AESBridge.exe --roundtrip <in.vsf> <out.vsf>        # test: load + save through AES's own code
AESBridge.exe --edit <in.vsf> <out.vsf> <op> ...    # test: edit through AES's model, save, recheck
AESBridge.exe --ids <in.vsf>                        # test: list team/court/match ids for --edit
AESBridge.exe --host-batch <in.vsf> <out.vsf> <changes.json> [<payload.bin>]
                                                    # spike: apply a JSON batch, save, recheck, build PostEvent bytes
AESBridge.exe --plays <in.vsf>                      # spike: list rounds/plays/slots and reseeding teams
AESBridge.exe --host-apply <in.vsf> <out.vsf> <changes.json> <out.json>
                                                    # Relay Sync: apply one change batch, save, verify by reload, write the parse
AESBridge.exe --publish <file.vsf> --key <ServerSafeKey> [--force-results-import]
                                                    # by hand: publish to AES's servers like Update Now (asks for the AES login)
AESBridge.exe --publish-json                        # Relay Sync: sign-in check or publish; one JSON object on stdin, one JSON line out
AESBridge.exe --vs-results-json                     # Relay Sync: VolleyStation finished results; JSON on stdin, one JSON line out
AESBridge.exe --vs-results-file <raw.json>          # tests: the same line from a recorded server answer
AESBridge.exe --score-times <file.vsf>              # checks: each match's id and LastScoreDateTimeEntered, one JSON line each
AESBridge.exe --sync-data-json                      # Relay Sync: pull AES registration data (RequestEventSync); JSON on stdin
AESBridge.exe --sync-preview <working.vsf> <answer.json>                    # Relay Sync: AES's merge on the file, summary only
AESBridge.exe --sync-apply <working.vsf> <answer.json> <out.vsf> [<out.json>]  # Relay Sync: the merge, saved and verified
AESBridge.exe --sync-answer <file.vsf> <answer.json> [--hand-team <out.vsf>]  # tests: the answer AES would send for this file
```
`--sync-data-json` (`SyncData.cs`, Relay hosting phase 7: AES desktop's Synchronize Data) reads `{"email", "password",
"eventId", "answerFile"}` from stdin only, signs in, sends `RequestEventSync` (8704) and waits up to 90 s for
`EventSyncAttached` (8720; `EventSyncFailed` 8736 = `sync_failed`, `EventSyncDenied` 8737 = `sync_denied`). The answer
(`object[]`: [0] the event `string[]`, [1..9] `string[][]`: divisions, clubs, teams, users, team entries, event users,
roster entries, conflicts, images) goes to `answerFile` as JSON, nulls kept. One line out, never the credentials or a
name: `{"ok", "result": "answer"|sign_in_invalid|sign_in_failed|sync_denied|sync_failed|bad_answer|bad_command|
connection_closed|no_answer|connect_failed|version_refused|bad_input|error, "counts": {section: rows}, "bytes",
"seconds", "detail"}`.
`--sync-preview` / `--sync-apply` load the file, then put back into the answer every team entry already in a pool or
bracket (a `Play.TeamAssignment.DivisionTeamAssignment`; not hand-added) that the answer drops or moves to another
division, with its current division (and, for a dropped team, its roster entries; AES's own removal guards then keep its
team, club and users; a team re-entered online under a new entry id is kept under its old id with the new entry's
roster), and every division it drops that has rounds or a kept team; then call AES's `SchedulerFile.UpdateWithSyncData`
(AES desktop would remove such a team silently: `RemoveTeam(ta, force)`, leaving the pool pointing at a team the
division no longer has, and re-adding a moved one without its seed). Divisions, clubs, teams, team entries, roster
entries, users, event users, conflicts and images are compared by AES id before and after; no match or play slot may
change (`HostBatch.Snapshot`, display text aside). One line: `{"ok", "result": "changes"|"up_to_date", "needsConfirm",
"summary": {jerseyNumbers, playersAdded, playersRemoved: [{team, count}], teamsChanged: [{team, was, changes}],
teamsAdded: [{team, division}], teamsKept: [{team, division, reason: dropped|moved, play}], divisions: {added, changed},
eventChanged, teamsRemoved, teamsMoved, divisionsKept, otherChanges}, "format", "supported"}` or `{"ok": false, "reason":
bad_answer|refused_format|load_failed|rejected|verify_failed|error, "error"}`. Players only in the player counts (staff
changes are `otherChanges`). `needsConfirm`: the file changes and `teamsAdded`, `teamsKept`, `divisions`,
`eventChanged`, `teamsRemoved`, `teamsMoved` or `divisionsKept` has anything; kept teams alone are `up_to_date`, not
asked. `--sync-apply` writes nothing for `up_to_date`; otherwise saves, reloads (must equal the
merged model), writes the parse to `<out.json>` like `--vsf`, and deletes both outputs on any failure. No network.
`--vs-results-json` (`VsResults.cs`, Relay hosting phase 5) reads `{"email", "password", "eventId", "checkIntegration",
"pull", "rawFile"}` from stdin only, signs in to the sync service, asks `RequestEventVolleystationIntegration` (when
`checkIntegration`), sends `GetVolleyStationMatchResults`, and reads the answer with AES's own Newtonsoft and
`VolleyStationMatchResultsDto`, as `NetworkControl` does. One line out: `{"ok", "result", "integration", "count",
"results": [{"matchResultId", "matchId", "eventId", "firstTeamId", "firstTeamName", "secondTeamId", "secondTeamName",
"outcome", "sets": [[score, opposite], ...], "orders", "updatedDate"}], "detail"}`; `result` is `results`,
`integration_off`, `sign_in_invalid`, `sign_in_failed`, `integration_denied`, `integration_failed`, `results_denied`,
`results_failed`, `bad_answer`, `bad_command`, `connection_closed`, `no_answer`, `connect_failed`, `version_refused`,
`bad_input` or `error`. Never the credentials. No file is written but the optional `rawFile` (the server's JSON as
received, for recording test data).
`--publish-json` reads `{"action": "signin"|"publish", "email", "password", "file", "key", "forceResultsImport"}`
from stdin only (never the command line or the environment) and prints one line `{"ok", "result", "bytes",
"detail"}` that never holds the credentials. `result`: `signed_in`, `published`, `sign_in_invalid`, `sign_in_failed`,
`post_failed`, `post_denied`, `bad_command`, `connection_closed`, `no_answer`, `connect_failed`, `version_refused`,
`error`, or (before connecting) `bad_input`, `load_failed`, `refused_key` (the file's `ServerSafeKey` isn't the
`key`). Exit 0 for every result, 2 for arguments. "signin" is `AuthenticationCommit` alone (the service answers
`AuthenticationValid`/`Invalid`/`Failed`, as for the Scheduler's own sign-in). AES's `NetConnection` writes its own
`errors.log` (stack traces) into the working folder; Relay Sync runs the bridge from `data/`.
`--vsf` is what Relay Sync's hosting mode calls (monitor/CLAUDE.md, "Relay hosting"). It refuses a format
newer than `HostBatch.SupportedVersion` (the assembly's `SchedulerFile.CURRENT_VERSION`), loads the file with
`SchedulerFile.Load`, and writes `<out.json>` through `BuildJson`, the same code the live path uses (so a hosted
file and AES's push of the same file give identical JSON). stdout is one line:
`{"ok": true, "format": N, "supported": M}` or `{"ok": false, "reason": "refused_format"|"load_failed", "format": N,
"supported": M, "error": "..."}`, exit 0 either way (2 for bad arguments). No network.

`--host-apply` (in `HostBatch.cs`) is what Relay Sync runs for each change batch while hosting (monitor/CLAUDE.md,
"change batches and versions"). Same changes as `--host-batch`, applied whole or not at all: each through AES's
model in order; then no data value may have changed outside the matches and plays the batch names (display text
may: results flow into later matches); then save to `<out.vsf>`, reload from disk, and the reload must equal the
edited model; then `<out.json>` gets the parse (`BuildJson`, as `--vsf`). Any failure deletes both outputs. One
line on stdout, exit 0 (2 for arguments): `{"ok": true, "format", "supported", "changed"}` or `{"ok": false,
"reason": "bad_input"|"refused_format"|"load_failed"|"rejected"|"verify_failed"|"error", "index" (rejected: the
0-based change refused), "error", "format", "supported"}`. `score` takes an optional `outcome` (`FirstTeamWon`,
`SecondTeamWon`, `Tie`, checked against the sets; `FirstTeamForfeit`, `SecondTeamForfeit` taken as given, with sets
or `[]`) and keeps the match's work team. `scoredAt` (optional, ISO with Z or an offset, within a day of now) then
replaces the `LastScoreDateTimeEntered` AES's handler wrote, in the same form. No network.

`--host-batch` and `--plays` are in `HostBatch.cs` (headless host-loop spike; see
`docs/WRITE_BACK_EDITOR_SCOPING.md`, "Headless host loop"). They never open a network
connection. `changes.json` is an array, or `{ "forceResultsImport": false, "changes": [...] }`,
applied in order:
```json
{ "op": "move",   "match": -50073, "court": "Dunes 2", "start": "2025-02-09T08:00" }
{ "op": "score",  "match": -50073, "sets": [[20, 25], [22, 25]] }
{ "op": "finish", "play": -50010, "ranks": [1, 2, 4, 3] }          // one per Play.Teams slot, null = none
{ "op": "reseed", "play": -50010, "team": 1, "seed": 2 }           // team = slot index or team code
{ "op": "reseed", "round": -50006, "team": "g12fwvbc1ho", "seed": 1 } // seed null = clear
{ "op": "reseed-tier", "round": -50006, "teams": [{ "play": -50010, "team": 1, "seed": 7 }] } // one tier, whole
{ "op": "reseed-flag", "play": -50010, "rank": 1, "value": true }   // design change: rank N is reseeded
```
`reseed-tier` (Relay hosting phase 4b, the dashboard's `reseed` command): every team must be one of the round's
`ReseedingTeams` and the seeds exactly those teams' own `ExitSeedIgnoringReseed`, each once (all null = clear). It
clears the named teams' `ReseedSeed` and any other holder of those seeds in the round (a team whose finish moved
after its reseed: AES keeps the seed, and the setter refuses a seed held twice), then sets each. `reseed` likewise
clears a holder anywhere in the round, not only among the reseeding teams.
It prints every value that changed from the input (data, then AES's display text for each
match side and play slot), fails if the reloaded file differs from the edited model, and
writes `<payload.bin>` as the plaintext PostEvent frame (before the stream cipher; no
credentials). Every `.vsf` mode prints the input's format version and refuses one newer
than the referenced assembly's `SchedulerFile.CURRENT_VERSION`. Cross-check outputs with
`python -I tools/vsf_xcheck.py <before.vsf> <after.vsf> [<payload.bin>]`.
`--roundtrip`, `--edit` and `--ids` are test modes in `VsfEditTool.cs` (the monitor never calls
them); see `docs/WRITE_BACK_EDITOR_SCOPING.md`, "Round-trip test". Run them only on a copy
of a finished event: the copy keeps the real event's FileID. Before opening a test file in AES,
block that AES copy's network; AES contacts its sync service on every file open.
Output JSON is written next to the input file (or next to AESBridge.exe if piped).
`--encode-remote` writes raw BinaryFormatter bytes to `<outFile>` instead (binary,
not JSON — the caller sends it straight over the wire, never through stdout/`text=True`
subprocess capture, which would corrupt it).

## Project Config (AESBridge.csproj)
- Target: net48 (x86) — must match EventScheduler.exe architecture
- EventScheduler.exe is copied to bin/ as EventScheduler_Release.exe at build time

## Key Files
| File | Purpose |
|------|---------|
| AESBridge.cs | The bridge: parse, decode and encode modes |
| VsfEditTool.cs | Test modes that save a .vsf through AES's own code (`--roundtrip`, `--edit`, `--ids`) |
| ReseedFeed.cs | The parse's `reseeds[]` (Relay hosting phase 4b): each round with reseeds from AES's own model |
| HostBatch.cs | Headless host-loop spike (`--host-batch`, `--plays`) and the shared format check |
| Publish.cs | `--publish` (by hand, sign-in typed at the console) and `--publish-json` (Relay Sync, login on stdin): AES's own `NetConnection`, `AuthenticationCommit`, `PostEvent` |
| VsResults.cs | `--vs-results-json` (VolleyStation finished results, phase 5) |
| SyncData.cs | `--sync-data-json` (pull AES registration data), `--sync-preview` / `--sync-apply` (AES's `UpdateWithSyncData`, scheduled teams kept), `--sync-answer` (tests). With Publish.cs and VsResults.cs, the only modes that open a network connection |
| AESBridge.csproj | .NET 4.8 x86 project |
| EventScheduler.exe | AES dependency — required at build and runtime |
| bin/Release/net48/AESBridge.exe | Compiled output |
| bin/Release/net48/EventScheduler_Release.exe | AES assembly loaded at runtime |

---

## Assembly Access Pattern

The EventScheduler assembly has many internal/private members. Two strategies are used:

**Direct access** — for properties confirmed public in the binary:
```csharp
m.FirstTeamText, m.ScoreText, m.Sets, m.IsScheduled, etc.
```

**Reflection** — for internal properties or when the compiled name differs:
```csharp
static T Reflect<T>(object obj, string propName, T fallback = default)
static string RStr(object obj, string propName)  // string shorthand
static int    RInt(object obj, string propName)  // int shorthand
```

When in doubt, use reflection — it won't throw, just returns the fallback.

---

## Encoding (`--encode-remote`) — the write-back direction

`EncodeRemoteEntry(args)` builds a `string[]` matching AES's own
`Match.GetMatchSerialization()` shape and `BinaryFormatter().Serialize()`s it
to a file — the exact inverse of `DecodeRemoteEntry`. No custom
`SerializationBinder` is needed here (binders are deserialization-only; a bare
`string[]`/`System.String` round-trips identically regardless of which
process wrote it).

**Why the validation matters:** AES's own apply logic
(`SchedulerFile.UpdateWithRemoteEntryData`, in the decompiled source — see
root CLAUDE.md's "Score Write-Back") has **no try/catch anywhere**. A
malformed payload throws on AES's live network-receive thread, not in our
process. `ValidateEncodeArgs` is the only thing standing between a bad
outbox command and a crash in the director's live AES session:

| Check | Why (maps to a specific crash in `UpdateWithRemoteEntryData`) |
|---|---|
| `args.Length >= 6` | `strArray[4]`/`[5]` are read unconditionally before the set-pairs loop — `IndexOutOfRangeException` on a short array |
| `(trailing) % 2 == 0` | The set-pairs loop reads two array slots per iteration; an odd trailing count throws on the dangling final element |
| `Guid.TryParse(fileId)` | Not itself a crash risk (a bad GUID just never matches `SchedulerFile.FileID` and no-ops) — rejected anyway as a caller-bug signal |
| `int.TryParse(matchId)` | `int.Parse` throws `FormatException` on non-numeric |
| `int.TryParse(outcome)`, range `0-5` | `Match.OutcomeType` has 6 members; out-of-range doesn't throw (C# enum casts aren't validated) but corrupts `TypeOfOutcome` silently — rejected for data hygiene |
| `int.TryParse(workTeamNumber)` | `int.Parse` throws on non-numeric; no enum bound, plain int index |
| `int.TryParse(typeOfWorkTeam)`, range `0-9` | `Match.WorkTeamType` has exactly 10 members |
| each set score `int.TryParse`, range `0-199` | `int.Parse` throws on non-numeric; the upper bound is a defensive sanity clamp, not an AES constraint |
| decided outcome (`!= 0`) requires ≥1 set pair | Not a crash risk — a "decided, zero sets" match is unambiguously bad data, cheap to catch here |

The encoder has no live `Match`/`SchedulerFile` loaded in this mode, so it
**cannot** verify "does this include every currently-scored set for this
match" — `UpdateWithRemoteEntryData` clears any `Sets` slot beyond what's
supplied, so sending a partial list silently wipes later sets. That invariant
is the caller's job (`monitor/aes_monitor.py`'s `_merge_for_encode`, see
monitor/CLAUDE.md), not this validation.

---

## Known Match Properties (AES.Scheduler.Model.Match)

Confirmed present via reflection dump of EventScheduler_Release.exe:

| Property | Type | Notes |
|---|---|---|
| `FirstTeamText` | string | Team name with seed, e.g. "Sky High 17 Elite (GL)" |
| `SecondTeamText` | string | Same for team 2 |
| `WorkTeamText` | string | Ref/work team; empty string if not assigned |
| `WorkTeamNumber` | int | Public. Raw index paired with `TypeOfWorkTeam` — emitted in JSON as `workTeamNumber` alongside the formatted `workTeam` text, needed (unmodified) by write-back's `--encode-remote` so a score-only correction doesn't clear an assigned work team |
| `TypeOfWorkTeam` | Match.WorkTeamType | Public. Emitted as `typeOfWorkTeam` (enum name string, same style as `outcome`). 10 members: None, NextHigher, NextLower, PreviousWinner, PreviousLoser, InternalAbsolute, ExternalAbsolute, CustomText, AnotherMatchWinner, AnotherMatchLoser (int values 0-9) |
| `ScoreText` | string | "25-20, 25-18" formatted |
| `Sets` | Match.Set[] | All set slots; FirstTeamScore/SecondTeamScore are nullable int |
| `ScheduledCourtText` | string | "Court 1" or "No Court" |
| `ScheduledCourtID` | int | Internal — access via `RInt(m, "ScheduledCourtID")` |
| `ScheduledStartDateTime` | DateTime | Venue clock: the time as entered on AES's court grid, not a true instant and not UTC |
| `ScheduledEndDateTime` | DateTime | Computed from start + MatchLength |
| `MatchLength` | int | Minutes |
| `TypeOfOutcome` | Match.OutcomeType | Undecided / FirstTeamWon / SecondTeamWon / Tie / Forfeit variants |
| `FirstTeamWon` | bool | |
| `CompleteShortName` | string | e.g. "R1P1M1" |
| `CompleteFullName` | string | e.g. "Round 1 Pool 1 Match 1" |
| `IsScheduled` | bool | Only scheduled matches are included in output |
| `OwningPlay` | Play | Pool or Bracket this match belongs to; `OwningPlay.PlayID` (via reflection, `RInt`) is the same ID as `pool.PlayID`/`bracket.PlayID` — used as `matches[].playId`, **except** when `OwningPlay` is a pool's own tiebreaker bracket (see below) |
| `IsFromPlayoffBracket` | bool | Public, computed as `OwningPlay is Bracket && ((Bracket)OwningPlay).IsPlayoff`. True for matches generated by a **pool's own internal tiebreaker bracket** (`Pool.PlayoffBracket`, used to resolve 2-3 way stat ties via head-to-head mini-bracket play) — NOT a division's actual gold/playoff bracket, despite the name. Same flag AES's own `Play.TeamStats`/`Division.TeamStats` use to exclude these from official stats. Used in `ComputeStandings()` to exclude tiebreaker matches. |

**`playId` for tiebreaker matches:** `MatchJson()` special-cases matches whose
`OwningPlay` is a pool's tiebreaker bracket (`OwningPlay is Bracket b && b.IsPlayoff`):
instead of using that bracket's own `PlayID` (a separate, unrelated ID — e.g. a
pool with `poolId -50754` had its tiebreaker bracket at `PlayID -50755`), the
match's `playId` is set to `b.OwningPool.PlayID` (public, no reflection needed).
Without this, a tiebreaker match's `playId` would never match any pool's `poolId`,
so downstream consumers that group matches by `playId == pool.poolId` (e.g. a
dashboard's "match results" list for a pool) would silently drop the tiebreaker
result even though it's fully present and decided in the data.

## Known Play Properties (AES.Scheduler.Model.Play — shared base of Pool and Bracket)

Match-format config lives here, not on `Division` or `Match` — one format per
pool/bracket, shared by every match inside it (`Play.SetCount`'s setter pushes
the value down to `match.SetCount` for every `Match` in the play). All public,
no reflection needed:

| Property | Notes |
|---|---|
| `TypeOfMatches` | `Play.MatchType` enum: `BestOf` or `NumberOfSets` |
| `SetCount` | int — total set slots. Forced odd when `TypeOfMatches == BestOf` |
| `PointsToWinNormalSet` | int, e.g. `25` |
| `PointsToWinDecidingSet` | int, e.g. `15` — same as `PointsToWinNormalSet` if no deciding-set difference is configured |
| `MatchDescription` | string, AES's own formatted summary — `"2 of 3 to 25(15)"` (BestOf) or `"3 Sets to 25"` (NumberOfSets); reused verbatim as `matchFormat` |

Emitted on `pools[]`/`brackets[]` (one per play), not on `matches[]` — see
schema below.

## Known Pool Properties (AES.Scheduler.Model.Pool)

| Property | Notes |
|---|---|
| `PlayID` | Unique ID |
| `FullName` | e.g. "Pool 1" — accessed via `RStr(pool, "FullName")` |
| `ShortName` | e.g. "P1" — accessed via `RStr(pool, "ShortName")` |
| `CompleteShortName` | e.g. "R1P1" — fallback if FullName/ShortName unavailable |
| `Courts` | Court[] — accessed via reflection; each court has `CourtID` (int) and `Name` (string) |
| `Matches` | Match[] — iterate to compute standings and find date |
| `OwningGroup?.OwningRound?.OwningDivision` | Chain to get division; `Division.EventDivisionAssignmentID` (public, no reflection) is the numeric `divisionId` sent in `pools[]` |

## Known Bracket Properties (AES.Scheduler.Model.Bracket)

| Property | Notes |
|---|---|
| `PlayID` | Unique ID |
| `FullName` | Bare name, e.g. `"Championship Division"` — internal, accessed via `RStr(bracket, "FullName")`; fallback `CompleteFullName` |
| `ShortName` | Bare short name, e.g. `"Gold"` — internal, accessed via `RStr(bracket, "ShortName")`; fallback `CompleteShortName` |
| `CompleteShortName` | Round-prefixed, e.g. `"R4Gold"` |
| `CompleteFullName` | Round-prefixed, e.g. `"Round 4 Championship Division"` |
| `IsPlayoff` | bool |
| `Notes` | string |
| `Matches` | Match[] |
| `PlotMatchPositions()` | Returns `List<MatchPlacement>` with X/Y layout for bracket tree |

**Verified against a real web-API response for the same bracket** (`PlayId -61004`, event 45032):
`FullName: "Championship Division"`, `ShortName: "Gold"`, `CompleteShortName: "R4Gold"`,
`CompleteFullName: "Round 4 Championship Division"`. Bracket is a `Play` subclass (same base
as Pool), so it exposes the same bare-vs-complete distinction Pool does — see `FullName`/
`ShortName` in the Pool table above.

## MatchPlacement Structure
Returned by `Bracket.PlotMatchPositions()`:
- `Match` — the match at this node
- `X`, `Y` — float layout coordinates (nullable)
- `Reversed` — bool
- `DoubleCapped` — bool, true for leaf nodes (first-round matches)
- `TopSource`, `BottomSource` — recursive MatchPlacement references

Root nodes are those not referenced as TopSource or BottomSource by any other placement.

---

## tournament_data.json Output Schema

```json
{
  "event":   { "name", "eventId", "startDate", "endDate", "lastUpdated", "fileId", "manualAddition" },
  // fileId: SchedulerFile.FileID (Guid), one per tournament file — required as payload
  // slot [0] when building a write-back RemoteEntryUpdate; see "Encoding (--encode-remote)"
  "courts":  [{ "courtId", "name" }],
  "matches": [{
    "matchId", "courtId", "courtName",
    "startTime", "endTime",   // venue clock, "yyyy-MM-ddTHH:mm:ss", no offset (Wall() in AESBridge.cs)
    "matchLength",            // minutes
    "workTeamNumber", "typeOfWorkTeam",  // raw fields behind the formatted "workTeam" text below
    "team1", "team2", "workTeam",
    "divisionCode", "divisionName", "playId", "playName", "playType",
    "outcome", "decided", "firstTeamWon",
    "scoreText",
    "sets": [{ "team1", "team2" }],   // only played sets (both scores present)
    "shortName", "fullName"
  }],
  "pools": [{
    "poolId",
    "name",          // Pool.FullName (reflection), e.g. "Pool 1"; fallback: CompleteFullName
    "shortName",     // Pool.ShortName (reflection), e.g. "P1"; fallback: CompleteShortName
    "fullShortName", // Pool.CompleteShortName always, e.g. "R2G1P5" (Round+Group+Pool) — dashboard prefers this
    "divisionCode", "divisionName",
    "divisionId",  // Division.EventDivisionAssignmentID, int|null
    "courts": [{ "courtId", "name" }],  // Pool.Courts (reflection); fallback: single entry from first match
    "date",        // "YYYY-MM-DD" (venue clock), from first scheduled match
    "goldSpotsCount", // always null here — bridge doesn't compute this, see goldSpotsCount note below
    "matchFormat", "typeOfMatches", "setCount",
    "pointsToWinNormalSet", "pointsToWinDecidingSet",  // see "Known Play Properties" above
    "standings": [{ "team", "wins", "losses", "setsWon", "setsLost", "ptsFor", "ptsAgainst", "finishRank" }]
  }],
  // Relay hosting phase 4b (ReseedFeed.cs): one entry per round with a flagged reseed rank, AES's own values.
  "reseeds": [{
    "roundId", "roundShortName", "roundName", "roundIndex", "divisionCode", "divisionName", "divisionId",
    "divisionRounds": [{ "roundId", "shortName", "index" }],  // the age group's rounds in AES's order (names can repeat)
    "plays": [{ "playId", "kind", "shortName", "groupId", "groupName", "teamCount",   // group: Play.OwningGroup
                "reseedRanks",   // finish ranks flagged RankWillBeReseeded
                "rankSeeds",     // rankSeeds[r-1] = SortedSeeds[r-1], the seed a team finishing r exits with
                "matches" }],    // brackets only: [{ matchId, shortName, a, b, start, decided }], a side {slot}|{winnerOf}|{loserOf}
    "teams": [{ "playId", "teamNumber", "reseeding", "entrySeed", "finishRank",
                "naturalSeed",   // ExitSeedIgnoringReseed
                "reseedSeed", "exitSeed", "teamCode", "lostMatchId", "team", "club", "region",  // lostMatchId: brackets
                "matchesWon", "matchesLost", "setsWon", "setsLost", "pointsFor", "pointsAgainst",
                "matchPercent", "setPercent", "pointRatio" }],  // TeamStats; null where AES's is NaN
    "played",            // [[codeA, codeB]]: decided matches in this age group's rounds up to and including this one
    "seedsOnOffer",      // Round.ActualReseedingSeeds
    "suggestedOrder",    // Round.SuggestedReseedOrder as [{ playId, teamNumber }]
    "next": [{ "playId", "roundId", "kind", "shortName", "fullName",
               "slots": [{ "teamNumber", "entrySeed", "teamCode", "team", "club", "region" }],  // teamCode null = stand-in
               "matches" }]      // as above
  }],
  "brackets": [{
    "bracketId",
    "name",          // Bracket.FullName (reflection), e.g. "Championship Division"; fallback: CompleteFullName
    "shortName",     // Bracket.ShortName (reflection), e.g. "Gold"; fallback: CompleteShortName
    "fullName",      // Bracket.CompleteFullName always, e.g. "Round 4 Championship Division"
    "fullShortName", // Bracket.CompleteShortName always, e.g. "R4Gold" (Round+bracket short name)
    "divisionCode", "divisionName", "isPlayoff", "notes",
    "matchFormat", "typeOfMatches", "setCount",
    "pointsToWinNormalSet", "pointsToWinDecidingSet",  // same shape/meaning as pools[] above
    "matchCount", "decided",
    "roots": [{
      "x", "y", "reversed", "doubleCapped",
      "match": {
        "matchId", "shortName", "fullName", "team1", "team2",
        "courtId", "courtName", "startTime", "endTime",
        "outcome", "decided", "firstTeamWon", "scoreText",
        "sets": [{ "team1", "team2" }]   // ALL slots incl. unplayed (null values)
      },
      "topSource": { ...recursive },
      "bottomSource": { ...recursive }
    }]
  }]
}
```

Note: bracket match `sets` include ALL set slots (including unplayed, with null scores)
so the renderer knows the maximum set count. Top-level match `sets` only include played sets.

---

## Standings Computation
Pool standings stats (wins/losses/sets/points) are computed by AESBridge from match results
(not read from AES directly):
- `pool.Matches` concatenates the pool's own round-robin matches with any matches from its
  internal tiebreaker bracket (`Pool.PlayoffBracket`) — the latter are excluded via
  `m.IsFromPlayoffBracket` before computing stats, mirroring AES's own internal filtering
- Win/loss from `m.TypeOfOutcome`
- Sets won/lost from comparing `s.FirstTeamScore` vs `s.SecondTeamScore` per set
- Points for/against summed across all sets

**Order** is NOT our own win/set-diff/point-diff sort (that's only used as a lookup source,
never emitted in that order) — and, as of 2026-07, it's also no longer sorted by AES's own
`Play.TeamAssignment.FinishRank` either. `PoolJson()` used to re-sort by `FinishRank` so the
connector's order would track AES's real finish order instead of our computed fallback, but
*any* rank-based ordering reorders the array as a pool plays out, and the dashboard writes
`teams` straight to the UI with no re-sort of its own — so a rank-sorted array made pool-
flyout rows visibly reshuffle mid-pool for connector-fed events (see
`connector-pool-fields-update.md` in the dashboard repo). `PoolJson()` now emits `standings`
in `pool.Teams`' own roster order (the same never-reordered array used to build
`teamAssignments`), looking up each team's computed stats by `TeamText` and attaching AES's
real `FinishRank` (nullable — until AES has ranked that team) as a per-team `finishRank`
field. That field is a display value only; it does not drive array order.

The monitor's `_pool_payload()` reads `finishRank` straight from each `standings` entry
(no longer derived positionally from array index).

**Bug fix (2026-07-08) — placeholder team leaking into standings for pools with a 2-set
playoff/tiebreaker:** `ComputeStandings()` used to register roster candidates (`Reg()`) from
`allMatches` (round-robin + `Pool.PlayoffBracket` matches together) before filtering
`IsFromPlayoffBracket` matches out of the win/loss computation. When AES has scheduled a
pool's tiebreaker but its first match isn't decided yet, the second tiebreaker match's
`FirstTeamText`/`SecondTeamText` is a placeholder like `"Winner of Match 1"` — that text got
registered into `teams`, and since it's absent from `pool.Teams` (the real roster), `PoolJson()`'s
"team present in standings but not in `pool.Teams`" fallback (meant to catch genuinely
unexpected cases) re-appended it as a bogus all-zero standings row. Fixed by registering roster
candidates from `regularMatches` (post-`IsFromPlayoffBracket`-filter) instead of `allMatches` —
see `docs/ingest-api.md` in aes-tourney-director for the server-side description of this same
placeholder-row quirk (that doc's guidance was to build `teams` from the roster and drop
placeholder entries; this fix makes the bridge's own "roster" computation actually exclude them
at the source instead of relying on the dashboard's name-pattern backstop filter).

---

## Outstanding / Known Gaps
- `goldSpotsCount` — the bridge always emits `null` for this field; it is NOT computed here.
  It's a per-pool value (how many of that pool's finishers are still structurally in
  contention for the division's gold bracket), computed downstream by the monitor's
  `_compute_gold_spots()` using `roundIndex`/`groupShortName`/`teamAssignments` (already
  emitted by `PoolJson()`/`BracketJson()`) plus `divisions[].finalPlaces` and
  `brackets[].roots`. See monitor/CLAUDE.md and `gold_contention_model.md` in project memory
  for the model — a first attempt here wrongly computed a division-wide bracket-size
  constant instead of a per-pool contention count; don't repeat that mistake.
- Pool standings `team` names include seed suffix (e.g. "(GL)") — stripped by `_strip_seed()` in monitor.
- `workTeam` is an empty string when not assigned; monitor coerces to null.
- The AES web API event ID string (e.g. `PTAwMDAwNDUwMjk90`) is not stored in the SchedulerFile
  binary, but the monitor now derives it from the numeric `eventId` (see `_server_safe_key()` in
  monitor/CLAUDE.md) using the new `manualAddition` field on the `event` block. No further
  assembly access needed for this.
