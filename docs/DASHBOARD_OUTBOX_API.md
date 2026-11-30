# Dashboard Outbox API (score write-back)

**This is the implementation spec for the dashboard repo (aes-tourney-director).
Nothing in this file is implemented there yet — it's the contract to build
against.** The connector (`aes-sync-connector`) already implements its side:
it polls `GET .../outbox`, sends any returned corrections into AES over the
existing live connection, and acks the result via `POST .../outbox/{id}/ack`.
See `CLAUDE.md`'s "Score Write-Back — connector-side mechanics" section in
that repo if you need to understand how the connector consumes what you
return here, but it isn't necessary to implement this side.

Feature is opt-in on the connector (`[aes] allow_writeback = true` in
`aes_config.ini`, default `false`) — until a director explicitly turns it on
for their event, the connector never calls these endpoints. Scope: score and
outcome corrections (`score_correction`), and pool/bracket finish ranks
(`finish_ranks`, see below) — no work-team reassignment, no reseed seeds (AES
takes no remote update for those).

**Capabilities.** Every snapshot also carries `"capabilities": [...]`, the
outbox command forms this connector build supports beyond the originals.
Currently `"finish_ranks_clear"` (`finish_ranks` entries with `rank: null`, see
below), `"match_move"` (court moves, applied only while hosting a `.vsf`; below), `"reseed"` (one reseed tier, only
while hosting; below) and `"score_clear"`
(`score_correction` with `"clear": true`, `outcome` `"Undecided"` and no sets: the result removed; only while hosting,
a live AES acks it `rejected`). A missing field means an older connector with none of them.

**Check `writebackEnabled` before showing any correction UI.** Every
`/api/ingest/snapshot` payload (the connector's existing full-state push, sent
on connect and every ~3 minutes) includes a `writebackEnabled` boolean
mirroring that connector's `allow_writeback` config value. If it's `false` (or
the connector predates this field and it's simply absent), the connector never
polls `GET .../outbox` at all — any command you queue would sit unacked
forever with the director having no idea their correction was silently
ignored. Gate the "correct this score" UI action on the most recent snapshot's
`writebackEnabled` being `true`, and treat a stale/missing snapshot (no push
in the last ~3-5 minutes) the same as `false` — the connector may be offline
entirely.

## GET /api/ingest/outbox
Auth: `Authorization: Bearer <INGEST_API_KEY>` (same per-event key already used
for `/delta` and `/snapshot` — scopes the request to one event/connector
implicitly, no separate event-id param needed).

Returns pending (not-yet-acked) score-correction commands for this event, oldest
first. Recommend capping the response (e.g. 20) and collapsing to only the
latest command per `matchId` if multiple corrections for the same match are
queued — older ones are superseded, not meaningful to apply in sequence.

Response 200:
```json
{
  "commands": [
    {
      "id": "cmd_abc123",
      "type": "score_correction",
      "matchId": -51376,
      "outcome": "FirstTeamWon",
      "sets": [{"team1": 25, "team2": 10}, {"team1": 25, "team2": 12}],
      "createdAt": "2026-07-10T18:02:11Z",
      "requestedBy": "adam@example.com"
    }
  ]
}
```
- `id`: dashboard-assigned, unique, used for ack.
- `outcome`: optional. One of `Undecided | FirstTeamWon | SecondTeamWon | Tie |
  FirstTeamForfeit | SecondTeamForfeit`. Omit to leave the match's current
  outcome unchanged.
- `sets`: **required if the correction touches scores.** Must be the FULL
  corrected list of sets for the match, in order — not a partial diff. AES's
  own apply logic clears any set slot beyond what's sent, so an incomplete
  list silently wipes later sets. Populate this from the dashboard's own
  current view of the match (itself fed by our `/delta` and `/snapshot`
  pushes), not from a single-field edit. Omit entirely only for an
  outcome-only correction (e.g. converting a match to forfeit without
  touching set scores) — the connector falls back to the last sets it saw
  for that match.
- `requestedBy`: optional, audit/log display only.

### `finish_ranks` commands

Set some or all of a pool's or bracket's finish ranks (the dashboard's ADR-016). The
connector sends them to AES as a `FinishData` (`RemoteEntryUpdateType` 33282)
update — the same payload AES's own Results Entry sends.

```json
{
  "id": "cmd_def456",
  "type": "finish_ranks",
  "playId": -50054,
  "finishRanks": [
    { "teamNumber": 4, "rank": 17, "name": "Forest Hills Eastern" },
    { "teamNumber": 9, "rank": 18, "name": "Sky High 17 Elite" }
  ],
  "overwrite": false,
  "createdAt": "2026-10-02T18:02:11Z",
  "requestedBy": null
}
```
- `playId`: the pool's or bracket's PlayID (the same `playId` the `/pool` and
  `/bracket` pushes carry).
- `finishRanks`: only the teams to change. `teamNumber` is AES's
  `Play.TeamAssignment.TeamNumber` — the team's 0-based index in the play's
  `_Teams`, blank slots included — which `/pool` and `/bracket` now send on
  every team as `teamNumber` (with `entrySeed`). `name` is optional; when
  present the connector rejects the command if that slot now holds a
  different team.
- `overwrite`: optional, default `false`. Without it, a command that changes a
  rank AES already has (to a different rank) is rejected.

**Clearing ranks (`rank: null`)** — only to connectors whose latest snapshot lists
`"finish_ranks_clear"` in `capabilities` (older connectors reject a null rank as
a bad command). An entry `{ "teamNumber": n, "rank": null, "name": "..." }`
clears that team's rank: the connector sends a blank slot (`""`), which AES's
`UpdateWithRemoteEntryData` reads as `FinishRank = null` — the same value AES's
own Results Entry sends for an unranked team. To clear a whole play, list every
team with `rank: null`:

```json
{
  "id": "cmd_ghi789",
  "type": "finish_ranks",
  "playId": -61133,
  "finishRanks": [
    { "teamNumber": 0, "rank": null, "name": "Sky High 17 Elite" },
    { "teamNumber": 1, "rank": null, "name": "COLAVOL 17 Black" },
    { "teamNumber": 2, "rank": null, "name": "414 - 17 Outlaws" },
    { "teamNumber": 3, "rank": null, "name": "Forest Hills Eastern" }
  ]
}
```
- A clear never needs `overwrite` — the null is the explicit request. The
  `name` check still applies: a clear naming a team that's no longer in that
  slot is `rejected`.
- **Mixed commands work**: some entries null, some ranked. They're merged and
  checked like any other command — a rank given to a team must not collide with
  a rank that stays, and changing an existing different rank still needs
  `overwrite`. A rank freed by a clear in the same command can be given to
  another team (the connector orders or splits the writes so AES never sees two
  teams holding it).
- Ack: `applied` once the blank ranks are sent, including when AES already had
  every named team unranked (nothing to send; the play is still re-pushed).

What the connector does with it:
1. **Merge** with the play's current ranks from its cached copy (the last full
   update, kept live by incoming `FinishData` updates), so teams the command
   doesn't name keep their ranks. AES's payload needs one value per team slot.
2. **Reject** (`rejected`, not retried) when a rank would end up held by two
   teams (AES's `FinishRank` setter throws part-way through the update), when
   an existing different rank would change without `overwrite`, when a rank is
   outside 1..slot count, on a roster mismatch, or for a pool's own playoff
   bracket (AES doesn't allow finishes there).
3. **Send** it. AES assigns ranks slot by slot, so a reorder of ranks AES already
   has (e.g. a swap, only with `overwrite`) goes out as two updates: clear the
   changed slots, then set the final ranks.
4. **Update the cache and re-push** `/pool` or `/bracket` right away — AES
   doesn't echo an update back to the client that sent it.
5. **Ack.** A play not in the cache yet, or no tournament file ID yet, is
   `failed` (transient).

### `match_move` commands (Relay hosting only)

```json
{ "id": "cmd_jkl012", "type": "match_move", "matchId": -50030, "courtId": -50033,
  "courtName": "Court 1", "start": "2026-10-31T18:00", "createdAt": "...", "requestedBy": "staff" }
```

Queued by the dashboard only while this connector hosts the event's `.vsf` (AES's live protocol has no move
message), and only for a build listing `"match_move"`. `start` is a wall-clock time on the court grid (the venue's
clock; the dashboard calls it Eastern) and is written to the file as given; the match keeps its
length. Applied with the batch's other commands through `AESBridge.exe --host-apply` (`move`, AES's
`Court.ScheduleMatch`). Acks: `applied`; `rejected` for a match or court the file doesn't have, a played match, or a
slot another match holds (AES's reason). See monitor/CLAUDE.md, "Relay hosting: court moves".

### `reseed` commands (Relay hosting only)

```json
{ "id": "cmd_mno345", "type": "reseed", "roundId": -53796, "label": "18 & Under R1 2nds",
  "teams": [{ "playId": -54863, "teamNumber": 1, "seed": 52 }, ...], "createdAt": "...", "requestedBy": "staff" }
```

One tier of one round's reseed, whole: each team (play and AES slot) gets `seed`; every `seed` null clears the tier.
Queued only while this connector hosts the `.vsf`, for a build listing `"reseed"`. Applied with the batch through
`AESBridge.exe --host-apply` (`reseed-tier`: clears the named teams' `ReseedSeed` and any other holder of those seeds
in the round, then sets each). The batch becomes a new version. Acks: `applied`; `rejected` for a round the file has
no reseeds in, a team that isn't reseeding now (its finish changed), or seeds that aren't exactly the teams' own
natural seeds (AES's reason). See monitor/CLAUDE.md, "Relay hosting: reseeds".

## POST /api/ingest/outbox/{id}/ack
Auth: same Bearer key. Sent once per command, after the connector has
attempted to apply it (successfully or not).

Request:
```json
{ "status": "applied", "detail": null }
```
`status` is one of:
- `applied` — sent to AES successfully. Terminal: do not re-return this
  command id from GET again. This does **not** confirm AES's UI updated — AES
  does not echo write-backs back to the sender on the same connection (it only
  rebroadcasts to *other* connected clients), and there is no application-level
  ack in the protocol. The correction should show up in the dashboard's own
  state on the next `/delta` or `/snapshot` push from the connector (worst
  case ~3 minutes later, on AES's own periodic broadcast timer) — treat that
  as the actual confirmation signal, not this ack.
- `rejected` — the connector validated the command as malformed (bad outcome
  value, empty sets on a decided match, etc.). Retrying the identical command
  will fail again; surface this to the director rather than auto-retrying.
- `failed` — transient (AES not connected, subprocess timeout, tournament
  file ID not yet known at connector startup). Safe to leave pending and let
  it come back on a later GET, or resubmit.

Response 200: any body, dashboard just needs to record the ack. Ack delivery
should be idempotent — a duplicate ack for an already-terminal command (e.g.
the connector retried after a network blip) should not error.

Recommend: if a command has been outstanding (returned by GET, no ack seen)
for longer than ~2 minutes, treat it as lost (connector likely restarted
before sending) and include it again in the next GET response.

## Confirmed working (2026-07-10)
The connector side of this was verified live against a running AES test
instance — score corrections apply, outcome/winner flips apply, and
crucially, fields this feature doesn't touch (work-team assignment) survive
unchanged. So the piece you're building here is the only missing link between
a director clicking "fix this score" in the dashboard UI and it actually
landing in AES.
