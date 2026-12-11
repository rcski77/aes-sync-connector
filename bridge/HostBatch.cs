/*
 * HostBatch.cs  —  spike: a headless "host loop" over a .vsf, using AES's own model
 *
 * Tests whether something other than the AES Scheduler (Relay) could hold an event's
 * .vsf on event day: apply a batch of court moves, scores, finishes and reseeds the way
 * the Scheduler's own screens do, save with AES's own SchedulerFile.Save, and build the
 * exact bytes AES's publish would send. See docs/WRITE_BACK_EDITOR_SCOPING.md,
 * "Headless host loop". Dev/test only: the monitor never calls these modes.
 *
 * NEVER opens a network connection. --host-batch only builds the PostEvent bytes and
 * writes them to a file.
 *
 *   AESBridge.exe --host-batch <in.vsf> <out.vsf> <changes.json> [<payload.bin>]
 *
 *   changes.json is either an array of changes or
 *   { "forceResultsImport": false, "changes": [ ... ] }. Changes apply in order:
 *
 *     { "op": "move",  "match": -50012, "court": "Court 3", "start": "2025-03-01T09:00" }
 *         Court.ScheduleMatch, refusing a slot another match holds (same as --edit move).
 *     { "op": "score", "match": -50012, "sets": [[25, 20], [25, 18]] }
 *         A MatchData payload through SchedulerFile.UpdateWithRemoteEntryData (as --edit score).
 *     { "op": "score", "match": -50012, "clear": true }
 *         The same payload with outcome Undecided and no sets: the match is not played again.
 *     { "op": "finish", "play": -50010, "ranks": [2, 1, 4, 3] }
 *         One rank (or null) per team slot in Play.Teams order: a FinishData payload through
 *         UpdateWithRemoteEntryData, the shape --encode-finish builds. If AES's in-order apply
 *         would hit a rank another slot still holds (its setter throws part-way), a clearing
 *         payload goes first, as the monitor's _finish_steps does.
 *     { "op": "reseed", "play": -50010, "team": 0, "seed": 2 }
 *     { "op": "reseed", "round": -50006, "team": "<team code>", "seed": 2 }
 *         Play.TeamAssignment.ReseedSeed, exactly as ReseedTeamsControl's drag does: the team
 *         must be one of the round's ReseedingTeams, the seed one of its ActualReseedingSeeds;
 *         whoever holds that seed already is cleared first. "team" is a slot index in the
 *         play, or a team code. "seed": null clears.
 *     { "op": "reseed-tier", "round": -50006, "teams": [{ "play": -50010, "team": 1, "seed": 7 }, ...] }
 *         One tier of a round's reseed, whole (Relay hosting phase 4b): every team named must be one of the
 *         round's ReseedingTeams, and the seeds given must be exactly those teams' own natural seeds
 *         (ExitSeedIgnoringReseed), each once, so a tier never takes another tier's seed. Clears the named teams'
 *         ReseedSeed (and any other team in the round still holding one of those seeds), then sets each.
 *         Every "seed": null clears the tier.
 *     { "op": "reseed-flag", "play": -50010, "rank": 1, "value": true }
 *         Design change, not event-day work: marks finish rank N of a play as reseeded
 *         (Play.Teams[N-1].RankWillBeReseeded, what EditPoolControl/EditBracketControl's
 *         "Reseeds" list sets). AES's setter clears every ReseedSeed in the round.
 *
 *   Then: save, reload, check the reloaded file holds exactly the in-memory state (every
 *   match and play slot, data and AES's display text), list every value that differs from
 *   the input, and print what each changed match side and play slot now shows.
 *
 *   <payload.bin>, if given, gets the plaintext frame AES's publish would send for
 *   PostEvent (NetworkControl.UpdateThreadLoop -> NetConnection.SendCommand): NCCommand
 *   0x23, command 9216 LE, 3-byte length, flags (1 = gzip, used when > 4096 bytes), then
 *   BinaryFormatter(object[] { Save() bytes, forceResultsImport }). Before the stream cipher.
 *   The AuthenticationCommit frame (email + password) AES sends first is NOT built.
 *
 *   AESBridge.exe --plays <in.vsf>
 *       Lists rounds, plays and team slots (entry seed, finish rank, reseed flag, reseed
 *       seed, team code) to pick batch targets from, and each round's reseeding teams.
 *
 * Only ever run against a COPY of a finished event (the copy keeps the real FileID).
 */

using System;
using System.Collections;
using System.Collections.Generic;
using System.Globalization;
using System.IO;
using System.IO.Compression;
using System.Linq;
using System.Runtime.Serialization.Formatters.Binary;
using System.Web.Script.Serialization;
using AES.Scheduler.Model;

static class HostBatch
{
    const int MatchDataType = 33281;    // RemoteEntryUpdateType.MatchData
    const int FinishDataType = 33282;   // RemoteEntryUpdateType.FinishData
    const int PostEventCommand = 9216;  // SchedulerNetCommand.PostEvent
    const byte CommandWithObjectData = 0x23;

    // ── format check ───────────────────────────────────────────────────────

    // The newest format the referenced EventScheduler assembly reads (SchedulerFile.CURRENT_VERSION).
    public static int SupportedVersion
    {
        get
        {
            var f = typeof(SchedulerFile).GetField("CURRENT_VERSION",
                System.Reflection.BindingFlags.Static | System.Reflection.BindingFlags.NonPublic);
            return f == null ? 660209715 : (int)f.GetRawConstantValue();
        }
    }

    // Reports the input's format version and loads it, or returns null with a clear message
    // when AES's loader would refuse it. Every .vsf mode loads through here.
    public static SchedulerFile LoadChecked(byte[] data, string path)
    {
        if (data.Length < 8) { Console.Error.WriteLine($"Not a scheduler file (only {data.Length} bytes): {path}"); return null; }
        int version = BitConverter.ToInt32(data, 0);
        int supported = SupportedVersion;
        Console.WriteLine($"Format:    {version} (this bridge's AES assembly writes {supported})" +
            (version < supported ? "; converted up on load, saved as " + supported : ""));
        if (version > supported)
        {
            Console.Error.WriteLine($"Refusing {path}: format {version} is newer than this AES assembly understands ({supported}). " +
                "Files from AES's servers always come in the newest format; update bridge/EventScheduler.exe to a Scheduler release that reads it.");
            return null;
        }
        if (version <= 0)
        {
            Console.Error.WriteLine($"Refusing {path}: header {version} is not a scheduler format version.");
            return null;
        }
        try { return SchedulerFile.Load(data); }
        catch (Exception ex)
        {
            Console.Error.WriteLine($"AES could not load {path} (format {version}): {ex.Message}");
            return null;
        }
    }

    // ── --plays ────────────────────────────────────────────────────────────

    public static int Plays(string[] args)
    {
        if (args.Length != 1 || !File.Exists(args[0])) { Console.Error.WriteLine("Usage: --plays <in.vsf>"); return 2; }
        SchedulerFile sf = LoadChecked(File.ReadAllBytes(args[0]), args[0]);
        if (sf == null) return 1;
        foreach (Division d in sf.Event.Divisions)
        {
            Console.WriteLine($"DIVISION {d.CodeAlias}");
            foreach (Round r in d.Rounds)
            {
                Console.WriteLine($"  ROUND {r.RoundID} {r.ShortName}");
                foreach (Play p in r.Plays)
                {
                    Console.WriteLine($"    PLAY {p.PlayID} {p.CompleteShortName} ({(p is Pool ? "pool" : "bracket")})");
                    Play.TeamAssignment[] teams = p.Teams;
                    for (int i = 0; i < teams.Length; i++)
                        Console.WriteLine($"      slot {i}: entry {Show(teams[i].EntrySeed)}  finish {Show(teams[i].FinishRank)}" +
                            $"  rank {i + 1} reseeded {teams[i].RankWillBeReseeded}  reseed {Show(teams[i].ReseedSeed)}" +
                            $"  exit {Show(teams[i].ExitSeed)}  {Code(teams[i]) ?? "-"}");
                }
                Play.TeamAssignment[] reseeding = r.ReseedingTeams;
                if (reseeding.Length > 0)
                    Console.WriteLine($"    RESEEDING teams {string.Join(", ", reseeding.Select(Describe))}; seeds {string.Join(", ", r.ActualReseedingSeeds)}");
            }
        }
        return 0;
    }

    // ── --host-batch ───────────────────────────────────────────────────────

    public static int Run(string[] args)
    {
        if (args.Length < 3 || args.Length > 4)
        {
            Console.Error.WriteLine("Usage: --host-batch <in.vsf> <out.vsf> <changes.json> [<payload.bin>]");
            return 2;
        }
        string inPath = args[0], outPath = args[1], changesPath = args[2], payloadPath = args.Length > 3 ? args[3] : null;
        if (!File.Exists(inPath)) { Console.Error.WriteLine($"Not found: {inPath}"); return 2; }
        if (!File.Exists(changesPath)) { Console.Error.WriteLine($"Not found: {changesPath}"); return 2; }
        foreach (string p in new[] { outPath, payloadPath }.Where(x => x != null))
            if (string.Equals(Path.GetFullPath(p), Path.GetFullPath(inPath), StringComparison.OrdinalIgnoreCase))
            { Console.Error.WriteLine("Refusing to overwrite the input file."); return 2; }

        List<Dictionary<string, object>> changes;
        bool force;
        try { changes = ReadChanges(File.ReadAllText(changesPath), out force); }
        catch (Exception ex) { Console.Error.WriteLine($"Bad changes file: {ex.Message}"); return 2; }

        byte[] input = File.ReadAllBytes(inPath);
        SchedulerFile sf = LoadChecked(input, inPath);
        if (sf == null) return 1;
        Console.WriteLine($"Contents:  {sf.Teams.Length} teams, {sf.Courts.Length} courts, {sf.Event.Matches.Length} matches, {sf.Event.Plays.Length} plays");

        SchedulerFile original = SchedulerFile.Load(input);
        Dictionary<string, string> before = Snapshot(original);

        for (int i = 0; i < changes.Count; i++)
        {
            string label = $"#{i + 1} {Summary(changes[i])}";
            string error;
            try { error = Apply(sf, changes[i]); }
            catch (Exception ex) { error = "AES threw: " + ex.Message; }
            if (error != null) { Console.Error.WriteLine($"Change {label} failed: {error}"); return 1; }
            Console.WriteLine($"Applied:   {label}");
        }

        Dictionary<string, string> edited = Snapshot(sf);
        byte[] saved = sf.Save(outPath);
        Console.WriteLine($"Saved:     {Path.GetFullPath(outPath)} ({input.Length} -> {saved.Length} bytes)");
        Console.WriteLine($"Stable:    {VsfEditTool.SameData(saved, SchedulerFile.Load(saved).Save())}");

        // Reload from disk: does the file hold exactly what the model held before saving?
        SchedulerFile reloaded = SchedulerFile.Load(File.ReadAllBytes(outPath));
        Dictionary<string, string> after = Snapshot(reloaded);
        var lost = edited.Keys.Union(after.Keys)
            .Where(k => Get(edited, k) != Get(after, k)).OrderBy(k => k, StringComparer.Ordinal).ToList();
        foreach (string k in lost) Console.WriteLine($"MISMATCH:  {k}: in memory {Get(edited, k)}, reloaded {Get(after, k)}");
        Console.WriteLine(lost.Count == 0
            ? $"Reload:    identical to the edited model ({after.Count} values checked)"
            : $"Reload:    {lost.Count} value(s) differ from the edited model");

        // Every value that changed from the input, data first, then what AES now displays.
        var changed = before.Keys.Union(after.Keys)
            .Where(k => Get(before, k) != Get(after, k)).OrderBy(k => k, StringComparer.Ordinal).ToList();
        Console.WriteLine($"Changed:   {changed.Count} value(s) differ from the input");
        foreach (string k in changed.Where(k => !k.Contains(" text")))
            Console.WriteLine($"  data     {k}: {Get(before, k)} -> {Get(after, k)}");
        foreach (string k in changed.Where(k => k.Contains(" text")))
            Console.WriteLine($"  shows    {k}: {Get(before, k)} -> {Get(after, k)}");

        if (payloadPath != null)
        {
            string err = WritePayload(payloadPath, saved, force);
            if (err != null) { Console.Error.WriteLine($"Payload failed: {err}"); return 1; }
        }
        return lost.Count == 0 ? 0 : 1;
    }

    // ── --host-apply (Relay hosting, phase 3) ──────────────────────────────

    // AESBridge.exe --host-apply <in.vsf> <out.vsf> <changes.json> <out.json>
    //
    // What Relay Sync runs for each change batch while it hosts a .vsf. The same changes as --host-batch, applied
    // whole or not at all: every change goes through AES's model in order, then the file is saved to <out.vsf>,
    // loaded again from disk and checked (it must hold exactly the edited model, and no data value may have changed
    // outside the matches and plays the batch names; AES's display text may change anywhere, as results flow into
    // later matches). Then <out.json> gets the saved file's parse (the same JSON as --vsf). Nothing is left behind
    // when any step fails. No network. stdout is one JSON line, exit 0 (2 for bad arguments):
    //   {"ok": true, "format": N, "supported": M, "changed": K}
    //   {"ok": false, "reason": "bad_input"|"refused_format"|"load_failed"|"rejected"|"verify_failed"|"error",
    //    "index": i (rejected: the 0-based change AES refused), "error": "...", "format": N, "supported": M}
    public static int HostApply(string[] args)
    {
        if (args.Length != 4) { Console.Error.WriteLine("Usage: --host-apply <in.vsf> <out.vsf> <changes.json> <out.json>"); return 2; }
        string inPath = args[0], outPath = args[1], changesPath = args[2], jsonPath = args[3];
        foreach (string p in new[] { outPath, jsonPath, changesPath })
            if (string.Equals(Path.GetFullPath(p), Path.GetFullPath(inPath), StringComparison.OrdinalIgnoreCase))
            { Console.Error.WriteLine("Refusing to overwrite the input file."); return 2; }

        int supported = SupportedVersion, version = 0;
        string Result(bool ok, string reason, int? index, string error, int changedCount) =>
            "{\"ok\": " + AESBridge.B(ok) + (reason == null ? "" : ", \"reason\": " + AESBridge.S(reason)) +
            (index.HasValue ? ", \"index\": " + index.Value : "") +
            ", \"format\": " + version + ", \"supported\": " + supported +
            (ok ? ", \"changed\": " + changedCount : "") +
            (error == null ? "" : ", \"error\": " + AESBridge.S(error.Length > 300 ? error.Substring(0, 300) : error)) + "}";
        int Fail(string reason, string error, int? index = null)
        {
            foreach (string p in new[] { outPath, jsonPath })
                try { if (File.Exists(p)) File.Delete(p); } catch { }
            Console.WriteLine(Result(false, reason, index, error, 0));
            return 0;
        }

        List<Dictionary<string, object>> changes;
        try { changes = ReadChanges(File.ReadAllText(changesPath), out _); }
        catch (Exception ex) { return Fail("bad_input", "changes: " + ex.Message); }
        if (changes.Count == 0) return Fail("bad_input", "no changes");

        byte[] input;
        try { input = File.ReadAllBytes(inPath); }
        catch (Exception ex) { return Fail("load_failed", ex.GetType().Name + ": " + ex.Message); }
        if (input.Length < 8) return Fail("load_failed", "not a scheduler file");
        version = BitConverter.ToInt32(input, 0);
        if (version > supported) return Fail("refused_format", "format newer than this AES assembly");
        if (version <= 0) return Fail("load_failed", "not a scheduler format version");

        try
        {
            SchedulerFile sf, original;
            try { sf = SchedulerFile.Load(input); original = SchedulerFile.Load(input); }
            catch (Exception ex) { return Fail("load_failed", ex.GetType().Name + ": " + ex.Message); }
            Dictionary<string, string> before = Snapshot(original);

            // The keys a change may alter: its match, or every slot of the plays it touches.
            var targets = new List<string>();
            for (int i = 0; i < changes.Count; i++)
            {
                string error;
                try
                {
                    targets.AddRange(Targets(sf, changes[i]));
                    error = Apply(sf, changes[i]);
                }
                catch (Exception ex) { error = ex.Message; }
                if (error != null) return Fail("rejected", error, i);
            }

            Dictionary<string, string> edited = Snapshot(sf);
            var unexpected = edited.Keys.Union(before.Keys)
                .Where(k => !k.Contains(" text") && Get(before, k) != Get(edited, k) && !targets.Any(t => k.StartsWith(t, StringComparison.Ordinal)))
                .OrderBy(k => k, StringComparer.Ordinal).ToList();
            if (unexpected.Count > 0)
                return Fail("verify_failed", "changed outside the batch: " +
                    string.Join("; ", unexpected.Take(5).Select(k => $"{k}: {Get(before, k)} -> {Get(edited, k)}")));

            sf.Save(outPath);
            SchedulerFile reloaded = SchedulerFile.Load(File.ReadAllBytes(outPath));
            Dictionary<string, string> after = Snapshot(reloaded);
            var lost = edited.Keys.Union(after.Keys).Where(k => Get(edited, k) != Get(after, k)).OrderBy(k => k, StringComparer.Ordinal).ToList();
            if (lost.Count > 0)
                return Fail("verify_failed", "the saved file differs from the edited model: " +
                    string.Join("; ", lost.Take(5).Select(k => $"{k}: {Get(edited, k)} vs {Get(after, k)}")));

            File.WriteAllText(jsonPath, AESBridge.BuildJson(reloaded), System.Text.Encoding.UTF8);
            int changedCount = before.Keys.Union(after.Keys).Count(k => Get(before, k) != Get(after, k));
            Console.WriteLine(Result(true, null, null, null, changedCount));
            return 0;
        }
        catch (Exception ex) { return Fail("error", ex.GetType().Name + ": " + ex.Message); }
    }

    // Snapshot key prefixes a change may alter (see Snapshot): "match <id> " for a move or score, "play <id> slot " for
    // each play whose slots a finish or reseed sets.
    static IEnumerable<string> Targets(SchedulerFile sf, Dictionary<string, object> c)
    {
        switch (Str(c, "op"))
        {
            case "move":
            case "score":
                return new[] { $"match {Int(c, "match")} " };
            case "finish":
                return new[] { $"play {Int(c, "play")} slot " };
            case "reseed":
            case "reseed-tier":
            case "reseed-flag":
            {
                Round round = null;
                if (c.ContainsKey("play")) round = sf.GetPlayByID(Int(c, "play"))?.OwningGroup?.OwningRound;
                else if (c.ContainsKey("round"))
                {
                    int roundId = Int(c, "round");
                    round = sf.Event.Divisions.SelectMany(d => d.Rounds).FirstOrDefault(x => x.RoundID == roundId);
                }
                return round == null ? new string[0] : round.Plays.Select(p => $"play {p.PlayID} slot ").ToArray();
            }
            default:
                return new string[0];
        }
    }

    // ── changes ────────────────────────────────────────────────────────────

    static List<Dictionary<string, object>> ReadChanges(string json, out bool force)
    {
        object root = new JavaScriptSerializer().DeserializeObject(json);
        force = false;
        object list = root;
        if (root is Dictionary<string, object> obj)
        {
            if (obj.TryGetValue("forceResultsImport", out object f)) force = f is bool b ? b : throw new Exception("forceResultsImport must be true or false");
            if (!obj.TryGetValue("changes", out list)) throw new Exception("expected \"changes\"");
        }
        if (!(list is object[] items)) throw new Exception("changes must be an array");
        return items.Select(x => x as Dictionary<string, object> ?? throw new Exception("each change must be an object")).ToList();
    }

    static string Apply(SchedulerFile sf, Dictionary<string, object> c)
    {
        switch (Str(c, "op"))
        {
            case "move":
            {
                // Same code path as --edit move (no-bump rule included).
                string op = $"move:{Int(c, "match")}={Str(c, "court")}@{Str(c, "start")}";
                return VsfEditTool.Apply(sf, op, new List<Func<SchedulerFile, string>>());
            }
            case "score": return Score(sf, c);
            case "finish": return Finish(sf, c);
            case "reseed": return Reseed(sf, c);
            case "reseed-tier": return ReseedTier(sf, c);
            case "reseed-flag":
            {
                Play play = sf.GetPlayByID(Int(c, "play"));
                if (play == null) return $"no play {Int(c, "play")}";
                int rank = Int(c, "rank");
                if (rank < 1 || rank > play.Teams.Length) return $"rank must be 1..{play.Teams.Length}";
                if (!(c.TryGetValue("value", out object v) && v is bool value)) return "\"value\" must be true or false";
                play.Teams[rank - 1].RankWillBeReseeded = value; // what the pool/bracket editor's Reseeds list sets
                return play.Teams[rank - 1].RankWillBeReseeded == value ? null : "AES did not keep the flag";
            }
            default: return $"unknown op '{Str(c, "op")}'";
        }
    }

    // A MatchData payload, the one AES's own score entry sends, through UpdateWithRemoteEntryData: outcome, sets and
    // LastScoreDateTimeEntered change together, and the match's work team is sent back unchanged (AES overwrites it).
    // "outcome" (FirstTeamWon, SecondTeamWon or Tie) is optional; without it the winner comes from the sets. A forfeit
    // (FirstTeamForfeit, SecondTeamForfeit) is taken as given, with any sets or none. The sets given replace all of
    // the match's sets (AES clears any slot past them).
    static string Score(SchedulerFile sf, Dictionary<string, object> c)
    {
        int id = Int(c, "match");
        Match m = sf.GetMatchByID(id);
        if (m == null) return $"no match {id}";
        if (c.TryGetValue("clear", out object clearValue) && clearValue is bool clear && clear)
        {
            // What AES's score entry sends for a match with its scores removed: outcome Undecided, no sets (AES clears every
            // set slot past the ones sent), the work team sent back unchanged.
            string[] blank =
            {
                sf.FileID.ToString(), MatchDataType.ToString(CultureInfo.InvariantCulture), id.ToString(CultureInfo.InvariantCulture),
                ((int)Match.OutcomeType.Undecided).ToString(CultureInfo.InvariantCulture),
                m.WorkTeamNumber.ToString(CultureInfo.InvariantCulture), ((int)m.TypeOfWorkTeam).ToString(CultureInfo.InvariantCulture),
            };
            if (sf.UpdateWithRemoteEntryData(blank) == null) return "AES did not clear the score";
            return ScoreHolds(sf.GetMatchByID(id), Match.OutcomeType.Undecided, new List<int[]>());
        }
        // A forfeit (FirstTeamForfeit / SecondTeamForfeit, as VolleyStation results can carry: phase 5) may come with
        // sets or none; AES's MatchData takes the outcome as given either way.
        object outcomeValue = c.TryGetValue("outcome", out object ov) ? ov : null;
        bool forfeit = outcomeValue is string ofs && (ofs == "FirstTeamForfeit" || ofs == "SecondTeamForfeit");
        object[] sets = c.TryGetValue("sets", out object s) ? s as object[] : null;
        if (sets == null || (sets.Length == 0 && !forfeit)) return "\"sets\" must be [[ft, st], ...]";
        var pairs = new List<int[]>();
        foreach (object set in sets)
        {
            if (!(set is object[] pair) || pair.Length != 2 || !(pair[0] is int ft) || !(pair[1] is int st) || ft < 0 || st < 0 || ft > 199 || st > 199)
                return "each set must be [ft, st], 0 to 199";
            pairs.Add(new[] { ft, st });
        }
        if (pairs.Count > m.Sets.Length) return $"match {id} has only {m.Sets.Length} set(s)";
        int won1 = pairs.Count(p => p[0] > p[1]), won2 = pairs.Count(p => p[1] > p[0]);
        Match.OutcomeType outcome;
        if (forfeit)
            outcome = (Match.OutcomeType)Enum.Parse(typeof(Match.OutcomeType), (string)outcomeValue);
        else if (outcomeValue != null)
        {
            object o = outcomeValue;
            if (!(o is string name) || !new[] { "FirstTeamWon", "SecondTeamWon", "Tie" }.Contains(name))
                return "\"outcome\" must be FirstTeamWon, SecondTeamWon, Tie, FirstTeamForfeit or SecondTeamForfeit";
            outcome = (Match.OutcomeType)Enum.Parse(typeof(Match.OutcomeType), name);
            if ((outcome == Match.OutcomeType.FirstTeamWon && won1 <= won2) || (outcome == Match.OutcomeType.SecondTeamWon && won2 <= won1)
                || (outcome == Match.OutcomeType.Tie && won1 != won2))
                return $"outcome {name} doesn't match the sets ({won1}-{won2})";
        }
        else
        {
            if (won1 == won2) return "no winner from those sets";
            outcome = won1 > won2 ? Match.OutcomeType.FirstTeamWon : Match.OutcomeType.SecondTeamWon;
        }
        var payload = new List<string>
        {
            sf.FileID.ToString(), MatchDataType.ToString(CultureInfo.InvariantCulture),
            id.ToString(CultureInfo.InvariantCulture), ((int)outcome).ToString(CultureInfo.InvariantCulture),
            m.WorkTeamNumber.ToString(CultureInfo.InvariantCulture), ((int)m.TypeOfWorkTeam).ToString(CultureInfo.InvariantCulture),
        };
        foreach (int[] p in pairs)
        {
            payload.Add(p[0].ToString(CultureInfo.InvariantCulture));
            payload.Add(p[1].ToString(CultureInfo.InvariantCulture));
        }
        if (sf.UpdateWithRemoteEntryData(payload.ToArray()) == null) return "AES did not apply the score";
        string held = ScoreHolds(sf.GetMatchByID(id), outcome, pairs);
        if (held == null) StampScoredAt(sf.GetMatchByID(id), c);
        return held;
    }

    // Phase 5: "scoredAt" (VolleyStation's UpdatedDate) replaces the "now" AES's MatchData handler just wrote into
    // LastScoreDateTimeEntered, in the same form (the laptop's local clock, DateTime.ToString()), so the finish time
    // is when VolleyStation finished the match, not when Relay Sync pulled it. Only for a time with an explicit zone
    // (Z or an offset: no guessing which clock it is on), within a day of now, and only where AES wrote one (a score
    // with sets). Anything else keeps AES's own value. Not part of the verified snapshot: it's display text.
    static void StampScoredAt(Match m, Dictionary<string, object> c)
    {
        if (m == null || string.IsNullOrEmpty(m.LastScoreDateTimeEntered)) return;
        if (!(c.TryGetValue("scoredAt", out object v) && v is string text)) return;
        if (!System.Text.RegularExpressions.Regex.IsMatch(text.Trim(), @"(Z|[+-]\d\d:?\d\d)$")) return;
        if (!DateTimeOffset.TryParse(text, CultureInfo.InvariantCulture, DateTimeStyles.None, out DateTimeOffset at)) return;
        if (Math.Abs((DateTimeOffset.Now - at).TotalHours) > 24) return;
        m.LastScoreDateTimeEntered = at.ToLocalTime().DateTime.ToString();
    }

    static string ScoreHolds(Match m, Match.OutcomeType outcome, List<int[]> pairs)
    {
        if (m == null) return "the match is gone";
        if (m.TypeOfOutcome != outcome) return $"outcome is {m.TypeOfOutcome}, not {outcome}";
        Match.Set[] sets = m.Sets;
        for (int i = 0; i < sets.Length; i++)
        {
            int? ft = i < pairs.Count ? pairs[i][0] : (int?)null, st = i < pairs.Count ? pairs[i][1] : (int?)null;
            if (sets[i].FirstTeamScore != ft || sets[i].SecondTeamScore != st)
                return $"set {i + 1} is {Show(sets[i].FirstTeamScore)}-{Show(sets[i].SecondTeamScore)}";
        }
        return null;
    }

    static string Finish(SchedulerFile sf, Dictionary<string, object> c)
    {
        int playId = Int(c, "play");
        Play play = sf.GetPlayByID(playId);
        if (play == null) return $"no play {playId}";
        if (play is Bracket b && b.OwningPool != null) return "AES does not take finishes on a pool's tiebreaker bracket";
        Play.TeamAssignment[] teams = play.Teams;
        if (!(c.TryGetValue("ranks", out object r) && r is object[] raw)) return "\"ranks\" must be an array";
        if (raw.Length != teams.Length) return $"play {playId} has {teams.Length} slots; give one rank (or null) per slot";
        var target = new int?[raw.Length];
        for (int i = 0; i < raw.Length; i++)
        {
            if (raw[i] == null) continue;
            if (!(raw[i] is int v) || v < 1 || v > teams.Length) return $"rank {raw[i]} out of range 1..{teams.Length}";
            target[i] = v;
        }
        if (target.Where(x => x.HasValue).GroupBy(x => x).Any(g => g.Count() > 1)) return "duplicate rank";

        // AES applies slot by slot and its FinishRank setter throws if another slot still holds
        // the rank. Clear first when that would happen.
        int?[] current = teams.Select(t => t.FinishRank).ToArray();
        bool clash = false;
        for (int i = 0; i < target.Length && !clash; i++)
        {
            current[i] = target[i];
            clash = target[i].HasValue && current.Where((x, j) => j != i && x == target[i]).Any();
        }
        if (clash)
        {
            if (sf.UpdateWithRemoteEntryData(FinishPayload(sf, playId, new int?[target.Length])) == null) return "AES did not apply the clearing payload";
            Console.WriteLine($"           (cleared play {playId}'s ranks first: AES's in-order apply would clash)");
        }
        if (sf.UpdateWithRemoteEntryData(FinishPayload(sf, playId, target)) == null) return "AES did not apply the finish ranks";
        return teams.Select(t => t.FinishRank).SequenceEqual(target) ? null : "AES did not keep the ranks";
    }

    // [fileId, "33282", playId, rank per slot ("" = none)]: Play.GetFinishRankSerialization()'s shape.
    static string[] FinishPayload(SchedulerFile sf, int playId, int?[] ranks) =>
        new[] { sf.FileID.ToString(), FinishDataType.ToString(CultureInfo.InvariantCulture), playId.ToString(CultureInfo.InvariantCulture) }
            .Concat(ranks.Select(x => x.HasValue ? x.Value.ToString(CultureInfo.InvariantCulture) : ""))
            .ToArray();

    static string Reseed(SchedulerFile sf, Dictionary<string, object> c)
    {
        c.TryGetValue("team", out object team);
        Play.TeamAssignment ta;
        Round round;
        if (c.ContainsKey("play"))
        {
            Play play = sf.GetPlayByID(Int(c, "play"));
            if (play == null) return $"no play {Int(c, "play")}";
            round = play.OwningGroup.OwningRound;
            if (team is int slot)
            {
                if (slot < 0 || slot >= play.Teams.Length) return $"slot must be 0..{play.Teams.Length - 1}";
                ta = play.Teams[slot];
            }
            else ta = play.Teams.FirstOrDefault(t => team is string s && string.Equals(Code(t), s, StringComparison.OrdinalIgnoreCase));
        }
        else if (c.ContainsKey("round"))
        {
            int roundId = Int(c, "round");
            round = sf.Event.Divisions.SelectMany(d => d.Rounds).FirstOrDefault(x => x.RoundID == roundId);
            if (round == null) return $"no round {roundId}";
            if (!(team is string code)) return "with \"round\", \"team\" must be a team code";
            ta = round.Plays.SelectMany(p => p.Teams).FirstOrDefault(t => string.Equals(Code(t), code, StringComparison.OrdinalIgnoreCase));
        }
        else return "give \"play\" or \"round\"";
        if (ta == null) return $"no team '{team}' there";

        // ReseedTeamsControl only offers the round's ReseedingTeams (teams whose finish rank is a
        // reseeded rank) and its ActualReseedingSeeds (those teams' seeds ignoring the reseed).
        Play.TeamAssignment[] reseeding = round.ReseedingTeams;
        if (!reseeding.Contains(ta))
            return $"{Describe(ta)} is not a reseeding team in round {round.RoundID} (needs a finish rank that is flagged RankWillBeReseeded); " +
                   (reseeding.Length == 0 ? "this round has none" : "reseeding: " + string.Join(", ", reseeding.Select(Describe)));
        c.TryGetValue("seed", out object seedValue);
        if (seedValue == null) { ta.ReseedSeed = null; return ta.ReseedSeed == null ? null : "AES did not clear the reseed"; }
        if (!(seedValue is int seed)) return "\"seed\" must be a number or null";
        int[] seeds = round.ActualReseedingSeeds;
        if (!seeds.Contains(seed)) return $"seed {seed} is not one of this round's reseeding seeds ({string.Join(", ", seeds)})";

        // The drag-drop in ReseedTeamsControl: clear whoever holds the seed, then set it. The holder can be a team that
        // no longer reseeds (its finish changed after the reseed; AES keeps the seed), so look across the round.
        Play.TeamAssignment holder = round.Plays.SelectMany(p => p.Teams).FirstOrDefault(x => x.ReseedSeed == seed);
        if (holder != null && holder != ta) holder.ReseedSeed = null;
        ta.ReseedSeed = seed;
        return ta.ReseedSeed == seed ? null : "AES did not keep the reseed";
    }

    static string ReseedTier(SchedulerFile sf, Dictionary<string, object> c)
    {
        int roundId = Int(c, "round");
        Round round = sf.Event.Divisions.SelectMany(d => d.Rounds).FirstOrDefault(x => x.RoundID == roundId);
        if (round == null) return $"no round {roundId}";
        if (!(c.TryGetValue("teams", out object raw) && raw is object[] items) || items.Length == 0)
            return "\"teams\" must be [{ play, team, seed }, ...]";
        Play.TeamAssignment[] reseeding = round.ReseedingTeams;
        var list = new List<KeyValuePair<Play.TeamAssignment, int?>>();
        foreach (object item in items)
        {
            if (!(item is Dictionary<string, object> d)) return "each team must be { play, team, seed }";
            int playId = Int(d, "play");
            Play play = round.Plays.FirstOrDefault(p => p.PlayID == playId);
            if (play == null) return $"play {playId} is not in round {roundId}";
            int slot = Int(d, "team");
            if (slot < 0 || slot >= play.Teams.Length) return $"play {playId}: slot must be 0..{play.Teams.Length - 1}";
            Play.TeamAssignment ta = play.Teams[slot];
            if (!reseeding.Contains(ta)) return $"{Describe(ta)} is not a reseeding team in round {roundId}";
            if (list.Any(x => x.Key == ta)) return $"{Describe(ta)} is named twice";
            d.TryGetValue("seed", out object seedValue);
            if (seedValue != null && !(seedValue is int)) return "\"seed\" must be a number or null";
            list.Add(new KeyValuePair<Play.TeamAssignment, int?>(ta, seedValue as int?));
        }
        bool clear = list.All(x => x.Value == null);
        if (!clear && list.Any(x => x.Value == null)) return "give every team a seed, or none to clear";
        int[] natural = list.Select(x => x.Key.ExitSeedIgnoringReseed.Value).OrderBy(x => x).ToArray();
        if (!clear)
        {
            int[] given = list.Select(x => x.Value.Value).OrderBy(x => x).ToArray();
            if (!given.SequenceEqual(natural))
                return $"the seeds must be these teams' own seeds ({string.Join(", ", natural)}), each once; got {string.Join(", ", given)}";
        }
        var seedSet = new HashSet<int>(natural);
        foreach (Play.TeamAssignment ta in round.Plays.SelectMany(p => p.Teams).ToArray())
            if (ta.ReseedSeed.HasValue && (list.Any(x => x.Key == ta) || seedSet.Contains(ta.ReseedSeed.Value)))
                ta.ReseedSeed = null;
        foreach (var x in list)
            if (x.Value.HasValue) x.Key.ReseedSeed = x.Value;
        foreach (var x in list)
            if (x.Key.ReseedSeed != x.Value) return $"AES did not keep {Describe(x.Key)} at {Show(x.Value)}";
        return null;
    }

    // ── state snapshot ─────────────────────────────────────────────────────

    // Every match and play slot as key -> value: data, plus the text AES displays for it.
    internal static Dictionary<string, string> Snapshot(SchedulerFile sf)
    {
        var s = new Dictionary<string, string>(StringComparer.Ordinal);
        foreach (Match m in sf.Event.Matches)
        {
            string k = $"match {m.MatchID}";
            s[k + " court"] = m.ScheduledCourt?.Name ?? "-";
            s[k + " start"] = m.ScheduledCourt == null ? "-" : m.ScheduledStartDateTime.ToString("yyyy-MM-ddTHH:mm", CultureInfo.InvariantCulture);
            s[k + " length"] = m.MatchLength.ToString(CultureInfo.InvariantCulture);
            s[k + " outcome"] = m.TypeOfOutcome.ToString();
            s[k + " sets"] = string.Join(",", m.Sets.Select(x => $"{Show(x.FirstTeamScore)}-{Show(x.SecondTeamScore)}"));
            s[k + " work team"] = $"{m.TypeOfWorkTeam}/{m.WorkTeamNumber}";
            s[k + " text first"] = m.FirstTeamText;
            s[k + " text second"] = m.SecondTeamText;
            s[k + " text work"] = m.WorkTeamText;
        }
        foreach (Play p in sf.Event.Plays)
        {
            Play.TeamAssignment[] teams = p.Teams;
            for (int i = 0; i < teams.Length; i++)
            {
                string k = $"play {p.PlayID} slot {i}";
                s[k + " entry"] = Show(teams[i].EntrySeed);
                s[k + " finish"] = Show(teams[i].FinishRank);
                s[k + " reseeded"] = teams[i].RankWillBeReseeded.ToString();
                s[k + " reseed"] = Show(teams[i].ReseedSeed);
                s[k + " exit"] = Show(teams[i].ExitSeed);
                s[k + " text"] = teams[i].TeamText;
            }
        }
        return s;
    }

    // ── PostEvent payload ──────────────────────────────────────────────────

    // The plaintext frame NetConnection.SendCommand(PostEvent, object[] { Save(), force }) writes.
    static string WritePayload(string path, byte[] saved, bool force)
    {
        byte[] body;
#pragma warning disable SYSLIB0011
        using (var ms = new MemoryStream())
        {
            new BinaryFormatter().Serialize(ms, new object[] { saved, force });
            body = ms.ToArray();
        }
        bool compressed = body.Length > 4096; // NetConnection.WriteData's threshold
        byte[] data = compressed ? Colib.Util.MiscUtils.CompressData(body) : body;
        if (data.Length > 0xFFFFFF) return "too long for AES's 3-byte length";

        using (var ms = new MemoryStream())
        {
            ms.WriteByte(CommandWithObjectData);
            ms.Write(BitConverter.GetBytes(PostEventCommand), 0, 4);
            ms.Write(BitConverter.GetBytes(data.Length), 0, 3);
            ms.WriteByte((byte)(compressed ? 1 : 0));
            ms.Write(data, 0, data.Length);
            File.WriteAllBytes(path, ms.ToArray());
        }

        // Read it back the way NetConnection.ReceiveCommand + CommandSet.GetData would.
        byte[] frame = File.ReadAllBytes(path);
        int cmd = BitConverter.ToInt32(frame, 1);
        int len = frame[5] | frame[6] << 8 | frame[7] << 16;
        byte[] raw = frame.Skip(9).ToArray();
        if (frame[0] != CommandWithObjectData || cmd != PostEventCommand || len != raw.Length) return "frame header does not read back";
        if ((frame[8] & 1) == 1)
            using (var gz = new GZipStream(new MemoryStream(raw), CompressionMode.Decompress))
            using (var outMs = new MemoryStream()) { gz.CopyTo(outMs); raw = outMs.ToArray(); }
        object[] o = new BinaryFormatter().Deserialize(new MemoryStream(raw)) as object[];
#pragma warning restore SYSLIB0011
        if (o == null || o.Length != 2 || !(o[0] is byte[] file) || !(o[1] is bool f) || f != force || !file.SequenceEqual(saved))
            return "payload does not read back as object[] { saved file, forceResultsImport }";
        SchedulerFile.Load(file);
        Console.WriteLine($"Payload:   {Path.GetFullPath(path)}: PostEvent frame, {frame.Length} bytes " +
            $"({body.Length} serialized, {(compressed ? "gzip" : "uncompressed")}), forceResultsImport={force}; " +
            "reads back to the saved file. Not sent anywhere.");
        return null;
    }

    // ── helpers ────────────────────────────────────────────────────────────

    static string Code(Play.TeamAssignment ta)
    {
        try { return ta.DivisionTeamAssignment?.Team?.Code; } catch { return null; }
    }

    static string Describe(Play.TeamAssignment ta) =>
        $"{ta.OwningPlay.PlayID}/slot {ta.TeamNumber} ({Code(ta) ?? "no team"}, finish {Show(ta.FinishRank)}, reseed {Show(ta.ReseedSeed)})";

    static string Show(int? v) => v.HasValue ? v.Value.ToString(CultureInfo.InvariantCulture) : "-";

    static string Get(Dictionary<string, string> d, string k) => d.TryGetValue(k, out string v) ? v : "(absent)";

    static string Summary(Dictionary<string, object> c) =>
        string.Join(" ", c.Select(kv => $"{kv.Key}={Text(kv.Value)}"));

    static string Text(object v) => v switch
    {
        null => "null",
        object[] a => "[" + string.Join(",", a.Select(Text)) + "]",
        _ => Convert.ToString(v, CultureInfo.InvariantCulture),
    };

    static string Str(Dictionary<string, object> c, string key) =>
        c.TryGetValue(key, out object v) && v is string s ? s : throw new Exception($"\"{key}\" must be a string");

    static int Int(Dictionary<string, object> c, string key) =>
        c.TryGetValue(key, out object v) && v is int i ? i : throw new Exception($"\"{key}\" must be a whole number");
}
