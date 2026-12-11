/*
 * SyncData.cs  —  AES desktop's "Synchronize Data" without the Scheduler (Relay hosting phase 7)
 *
 *   AESBridge.exe --sync-data-json                                         (Relay Sync, JSON on stdin)
 *   AESBridge.exe --sync-preview <working.vsf> <answer.json>                (Relay Sync, read-only)
 *   AESBridge.exe --sync-apply   <working.vsf> <answer.json> <out.vsf> [<out.json>]
 *   AESBridge.exe --sync-answer  <file.vsf> <answer.json>                   (tests: the answer AES's server would
 *                                                                           send for this file as it is)
 *
 * What the Scheduler's Network screen does (NetworkControl.btnSynchronizeData_Click, the EventSyncAttached case):
 *   1. Open syncservice.advancedeventsystems.com:18743 with "SyncService Protocol v3.1" (as Publish.cs)
 *   2. AuthenticationCommit  string[] { email, password }
 *   3. RequestEventSync      (object) eventId  -> EventSyncAttached (object[]) | EventSyncFailed | EventSyncDenied
 *   4. SchedulerFile.UpdateWithSyncData(answer) on the open file.
 * The answer is an object[]: [0] the event (string[]), [1..9] string[][]: divisions, clubs, teams, users, team
 * entries, event users, roster entries, officials' conflicts, event images. UpdateWithSyncData merges it by AES id and
 * then removes everything imported from AES (ManualAddition false) that the answer no longer has.
 *
 * --sync-data-json only pulls: stdin ONE JSON object {"email", "password", "eventId", "answerFile"}; the answer is
 * written to answerFile as JSON ([[event strings], [[division strings]...], ...], nulls kept). stdout ONE line, never
 * the credentials or a name:
 *   {"ok": bool, "result": "answer" | sign_in_invalid | sign_in_failed | sync_denied | sync_failed | bad_answer |
 *    bad_command | connection_closed | no_answer | connect_failed | version_refused | bad_input | error,
 *    "counts": {"divisions": N, ...}, "bytes": N, "seconds": S, "detail": "..."}
 *
 * --sync-preview / --sync-apply run AES's own UpdateWithSyncData on the loaded file, after one change to the answer:
 * every team entry already in a pool or bracket (not hand-added) that the answer drops, or moves to another division,
 * is put back into the answer's team entries (index 5) with its current division, so AES's merge keeps it where it
 * plays (AES desktop removes it silently: the pool keeps a team the division no longer has). A team dropped online
 * keeps its roster (its roster entries are put back too; AES's removal guards keep its team, club and users). A team
 * re-entered online under a new entry id is kept under its old one, with the new entry's roster. A division the answer
 * drops is put back while it has rounds or a kept team. Then divisions, clubs, teams, team entries, roster entries,
 * users, event users, conflicts and images are compared by AES id before and after. stdout ONE line:
 *   {"ok": true, "result": "changes" | "up_to_date", "needsConfirm": bool, "summary": {...}, "format", "supported"}
 *   {"ok": false, "reason": bad_input | bad_answer | refused_format | load_failed | rejected | verify_failed | error,
 *    "error": "...", "format", "supported"}
 * summary (team and division names only, never a player's name):
 *   jerseyNumbers, playersAdded, playersRemoved: [{team, count}]   (players only; staff changes are otherChanges)
 *   teamsChanged: [{team, was, changes: name|code|club}]
 *   teamsAdded: [{team, division}]           teamsKept: [{team, division, reason: dropped|moved, play}]
 *   divisions: {added: [...], changed: [...]} eventChanged: [name|dates|location|other]
 *   and, beyond the dashboard's contract: teamsRemoved: [{team, division}] (not in a pool or bracket),
 *   teamsMoved: [{team, from, to}] (not in a pool or bracket), divisionsKept: [{division, reason}],
 *   otherChanges: N (staff, users' details, officials, conflicts, images, club contacts, ages and genders)
 * needsConfirm: the file changes and teamsAdded, teamsKept, divisions, eventChanged, teamsRemoved, teamsMoved or
 *   divisionsKept has anything. Kept teams or divisions alone change nothing (the file already has them): up_to_date,
 *   needsConfirm false, the summary still naming them.
 * --sync-apply writes nothing when nothing changed (up_to_date); otherwise saves <out.vsf>, reloads it, checks the
 * reload holds exactly the merged model and that no match or pool/bracket slot changed (only AES's display text may),
 * and writes the parse to <out.json> (as --vsf). Any failure deletes both. Exit 0 whatever the result; 2 for arguments.
 */

using System;
using System.Collections;
using System.Collections.Concurrent;
using System.Collections.Generic;
using System.Diagnostics;
using System.Globalization;
using System.IO;
using System.Linq;
using System.Reflection;
using System.Security.Cryptography;
using System.Text;
using System.Web.Script.Serialization;
using AES.Scheduler.Model;
using Colib.Util;

static class SyncData
{
    const string Host = "syncservice.advancedeventsystems.com";
    const int Port = 18743;
    const string ProtocolPassword = "SyncService Protocol v3.1";

    const int ReceivedBadCommand = 256;
    const int AuthenticationCommit = 8192, AuthenticationValid = 8208, AuthenticationFailed = 8224, AuthenticationInvalid = 8225;
    const int RequestEventSync = 8704, EventSyncAttached = 8720, EventSyncFailed = 8736, EventSyncDenied = 8737;

    static readonly string[] Sections =
        { "event", "divisions", "clubs", "teams", "users", "teamEntries", "eventUsers", "rosterEntries", "conflicts", "images" };

    // ── --sync-data-json (pull) ─────────────────────────────────────────────

    public static int RunJson(string[] args)
    {
        if (args.Length != 0) { Console.Error.WriteLine("Usage: --sync-data-json  (reads one JSON object on stdin)"); return 2; }
        Dictionary<string, object> input = null;
        try
        {
            string text;
            using (var r = new StreamReader(Console.OpenStandardInput(), new UTF8Encoding(false))) text = r.ReadToEnd();
            input = new JavaScriptSerializer().Deserialize<Dictionary<string, object>>(text);
        }
        catch { }
        if (input == null) { Console.WriteLine(PullLine(false, "bad_input", null, 0, 0, "stdin is not a JSON object")); return 0; }
        string Str(string k) => input.TryGetValue(k, out object v) ? v as string : null;
        string email = Str("email")?.Trim(), password = Str("password"), answerFile = Str("answerFile");
        int eventId = input.TryGetValue("eventId", out object e) && e is int id ? id : 0;
        input = null;
        if (string.IsNullOrEmpty(email) || string.IsNullOrEmpty(password) || eventId <= 0 || string.IsNullOrEmpty(answerFile))
        {
            Console.WriteLine(PullLine(false, "bad_input", null, 0, 0, "needs an email, a password, an eventId above 0 and an answerFile"));
            return 0;
        }
        var clock = Stopwatch.StartNew();
        string result = Session(email, password, eventId, out object answer, out string detail);
        email = null; password = null;
        int[] counts = null;
        long bytes = 0;
        if (result == "answer")
        {
            try
            {
                object[] parsed = Normalize(answer);
                counts = Counts(parsed);
                string json = AnswerJson(parsed);
                File.WriteAllText(answerFile, json, new UTF8Encoding(false));
                bytes = new FileInfo(answerFile).Length;
            }
            catch (Exception ex)
            {
                result = "bad_answer";
                detail = "the answer couldn't be read: " + ex.GetType().Name;
                try { if (File.Exists(answerFile)) File.Delete(answerFile); } catch { }
            }
        }
        Console.WriteLine(PullLine(result == "answer", result, counts, bytes, clock.Elapsed.TotalSeconds, detail));
        return 0;
    }

    static string Session(string email, string password, int eventId, out object answer, out string detail)
    {
        answer = null; detail = null;
        var replies = new BlockingCollection<KeyValuePair<int, object>>();
        var nc = new NetConnection();
        nc.OnDataReceived += (c, cmd, type, data) => replies.Add(new KeyValuePair<int, object>(cmd, data));
        nc.OnConnectionLost += c => replies.Add(new KeyValuePair<int, object>(-1, null));
        try
        {
            if (!nc.Open(Host, Port, ProtocolPassword)) return "connect_failed";
            nc.StartReceiveThread();
            nc.SendCommand(AuthenticationCommit, (object)new string[] { email, password });
            string step = Await(replies, 30, out int cmd, out object data, AuthenticationValid, AuthenticationInvalid, AuthenticationFailed);
            if (step != null) return step;
            if (cmd == AuthenticationInvalid) return "sign_in_invalid";
            if (cmd == AuthenticationFailed) return "sign_in_failed";

            nc.SendCommand(RequestEventSync, (object)eventId);
            step = Await(replies, 90, out cmd, out data, EventSyncAttached, EventSyncFailed, EventSyncDenied);
            if (step != null) return step;
            if (cmd == EventSyncDenied) return "sync_denied";
            if (cmd == EventSyncFailed) return "sync_failed";
            answer = data;
            return "answer";
        }
        catch (InvalidPasswordException)
        {
            detail = "the server refused this client's protocol version";
            return "version_refused";
        }
        catch (Exception ex)
        {
            detail = ex.GetType().Name;
            return "error";
        }
        finally
        {
            try { nc.Close(); } catch { }
        }
    }

    static string Await(BlockingCollection<KeyValuePair<int, object>> replies, int seconds, out int cmd, out object data, params int[] wanted)
    {
        cmd = 0; data = null;
        DateTime deadline = DateTime.UtcNow.AddSeconds(seconds);
        while (DateTime.UtcNow < deadline)
        {
            if (!replies.TryTake(out var reply, TimeSpan.FromSeconds(1))) continue;
            if (reply.Key == -1) return "connection_closed";
            if (reply.Key == ReceivedBadCommand) return "bad_command";
            if (Array.IndexOf(wanted, reply.Key) >= 0) { cmd = reply.Key; data = reply.Value; return null; }
        }
        return "no_answer";
    }

    static string PullLine(bool ok, string result, int[] counts, long bytes, double seconds, string detail)
    {
        var sb = new StringBuilder("{\"ok\": ").Append(ok ? "true" : "false").Append(", \"result\": ").Append(Q(result));
        if (counts != null)
        {
            sb.Append(", \"counts\": {");
            for (int i = 1; i < Sections.Length; i++)
                sb.Append(i > 1 ? ", " : "").Append(Q(Sections[i])).Append(": ").Append(counts[i]);
            sb.Append('}');
        }
        if (bytes > 0) sb.Append(", \"bytes\": ").Append(bytes);
        sb.Append(", \"seconds\": ").Append(Math.Round(seconds, 1).ToString(CultureInfo.InvariantCulture));
        if (detail != null) sb.Append(", \"detail\": ").Append(Q(detail));
        return sb.Append('}').ToString();
    }

    static int[] Counts(object[] answer)
    {
        var c = new int[Sections.Length];
        c[0] = 1;
        for (int i = 1; i < Sections.Length; i++) c[i] = ((string[][])answer[i]).Length;
        return c;
    }

    // The answer in UpdateWithSyncData's shape: object[] { string[], string[][] x 9 }. Takes what the network gives
    // (string[] / string[][]) or what JSON gives (object[] of object[]; numbers and bools turned into their text).
    static object[] Normalize(object raw)
    {
        if (!(raw is IList top) || top.Count < 10) throw new FormatException("the answer must be a list of 10 sections");
        var o = new object[10];
        o[0] = Row(top[0]);
        for (int i = 1; i < 10; i++)
        {
            if (!(top[i] is IList rows)) throw new FormatException($"section {i} must be a list");
            o[i] = rows.Cast<object>().Select(Row).ToArray();
        }
        return o;
    }

    static string[] Row(object raw)
    {
        if (raw is string[] s) return s;
        if (!(raw is IList list)) throw new FormatException("each row must be a list of strings");
        return list.Cast<object>().Select(v => v == null ? null : v is string str ? str
            : v is bool b ? (b ? "True" : "False") : Convert.ToString(v, CultureInfo.InvariantCulture)).ToArray();
    }

    static string AnswerJson(object[] answer)
    {
        var sb = new StringBuilder("[");
        sb.Append(RowJson((string[])answer[0]));
        for (int i = 1; i < answer.Length; i++)
        {
            sb.Append(",\n[");
            string[][] rows = (string[][])answer[i];
            for (int r = 0; r < rows.Length; r++) sb.Append(r > 0 ? ",\n" : "").Append(RowJson(rows[r]));
            sb.Append(']');
        }
        return sb.Append("]\n").ToString();
    }

    static string RowJson(string[] row) => "[" + string.Join(", ", row.Select(Q)) + "]";

    static object[] ReadAnswer(string path)
    {
        var js = new JavaScriptSerializer { MaxJsonLength = int.MaxValue, RecursionLimit = 16 };
        return Normalize(js.DeserializeObject(File.ReadAllText(path)));
    }

    // ── --sync-answer (tests) ───────────────────────────────────────────────

    // The answer AES's server would send for this file as it is: every item imported from AES (ManualAddition false),
    // in UpdateWithSyncData's field order. A sync with it changes nothing; tests edit it to make a change.
    // With --hand-team <out.vsf>, also writes a copy of the file with one team added by hand (ManualAddition, as the
    // Scheduler's own Add Team does) to the first division: AES's merge must keep it, as the answer never lists it.
    public static int RunAnswer(string[] args)
    {
        string handOut = null;
        if (args.Length == 4 && args[2] == "--hand-team") { handOut = args[3]; args = args.Take(2).ToArray(); }
        if (args.Length != 2 || !File.Exists(args[0]))
        {
            Console.Error.WriteLine("Usage: --sync-answer <file.vsf> <answer.json> [--hand-team <out.vsf>]");
            return 2;
        }
        TextWriter stdout = Console.Out;
        SchedulerFile sf;
        Console.SetOut(TextWriter.Null);
        try { sf = HostBatch.LoadChecked(File.ReadAllBytes(args[0]), Path.GetFileName(args[0])); }
        finally { Console.SetOut(stdout); }
        if (sf == null) return 1;
        object[] answer = AnswerOf(sf);
        File.WriteAllText(args[1], AnswerJson(answer), new UTF8Encoding(false));
        if (handOut != null)
        {
            Team t = sf.AddTeam("Hand Added Test Team", "", sf.Clubs.FirstOrDefault());
            sf.Event.Divisions.First().AddTeam(t);
            sf.Save(handOut);
        }
        int[] counts = Counts(answer);
        stdout.WriteLine(PullLine(true, "answer", counts, new FileInfo(args[1]).Length, 0, null));
        return 0;
    }

    static object[] AnswerOf(SchedulerFile sf)
    {
        Event ev = sf.Event;
        var o = new object[10];
        o[0] = new[] { ev.Name, ev.StartDate.ToBinary().ToString(CultureInfo.InvariantCulture),
                       ev.EndDate.ToBinary().ToString(CultureInfo.InvariantCulture), ev.LocationName, N(ev.LocationStateID),
                       N(ev.EventTypeID), N(ev.EventMetaTypeID), N(ev.AffiliationID), N(ev.RegionID), ev.City };
        o[1] = ev.Divisions.Where(d => !d.ManualAddition).Select(DivisionRow).ToArray();
        o[2] = sf.Clubs.Where(c => !c.ManualAddition).Select(c => new[] { N(c.ThrongID), c.Name, c.DayPhone, c.Email, c.City,
                       c.StateAbbr, c.Zip, c.RegionAbbr }).ToArray();
        o[3] = sf.Teams.Where(t => !t.ManualAddition).Select(t => new[] { N(t.GaggleID), t.Name, t.Code, N(RInt(t, "ThrongID")),
                       t.RelevantAge.HasValue ? N(t.RelevantAge.Value) : "", N((int)t.GenderClassType) }).ToArray();
        o[4] = sf.Users.Where(u => !u.ManualAddition).Select(u => new[] { N(RInt(u, "UserID")), u.FirstName, u.LastName, u.RegionAbbr,
                       u.ScoreKeeper.ToString(), N((int)u.ScoreKeeperCertificationType), N(u.ScoreKeeperRating),
                       u.Referee.ToString(), N((int)u.RefereeCertificationType), N(u.RefereeRating),
                       u.Address1A, u.Address2A, u.CityA, u.StateAbbrA, u.ZipA }).ToArray();
        o[5] = ev.Divisions.SelectMany(d => d.Teams).Where(t => !t.ManualAddition).Select(t => new[] {
                       N(t.EventGaggleAssignmentID), N(t.OwningDivision.EventDivisionAssignmentID), N(RInt(t, "GaggleID")) }).ToArray();
        o[6] = ev.EventUsers.Where(u => !u.ManualAddition).Select(u => new[] { N(RInt(u, "EventUserAssignmentID")),
                       N(RInt(u, "UserID")), N((int)u.EventUserType) }).ToArray();
        o[7] = ev.Divisions.SelectMany(d => d.Teams).SelectMany(t => t.Users).Where(u => !u.ManualAddition).Select(RosterRow).ToArray();
        o[8] = ev.Conflicts.Where(c => !c.ManualAddition).Select(c => new[] { N(RInt(c, "ConflictID")),
                       N(RInt(c.OwningUserAssignment, "EventUserAssignmentID")),
                       c.StartTime.ToBinary().ToString(CultureInfo.InvariantCulture),
                       c.EndTime.ToBinary().ToString(CultureInfo.InvariantCulture), c.Comment }).ToArray();
        o[9] = Images(ev).Where(i => !i.ManualAddition).Select(i => new[] { N(i.EventImageID), i.Caption, i.WebSiteAddress,
                       i.IsSponsor.ToString(), AES.Scheduler.Model.Util.MiscExtensions.SerializeToString(i.Img ?? new byte[0]) }).ToArray();
        return o;
    }

    static string[] DivisionRow(Division d) => new[] { N(d.EventDivisionAssignmentID), d.DescriptionAlias, d.CodeAlias,
        d.RelevantAge.HasValue ? N(d.RelevantAge.Value) : "", N((int)d.GenderClassType) };

    static string[] RosterRow(Division.TeamAssignment.UserAssignment u) => new[] { N(u.EventGaggleUserAssignmentID),
        N(u.OwningTeamAssignment.EventGaggleAssignmentID), N(u.UserID),
        u.JerseyNumber.HasValue ? N(u.JerseyNumber.Value) : "", N((int)u.GaggleUserType) };

    static Event.Image[] Images(Event ev)
    {
        object v = Prop(ev, "Images");
        return v is IEnumerable e ? e.Cast<Event.Image>().ToArray() : new Event.Image[0];
    }

    // ── --sync-preview / --sync-apply ───────────────────────────────────────

    public static int RunPreview(string[] args)
    {
        if (args.Length != 2) { Console.Error.WriteLine("Usage: --sync-preview <working.vsf> <answer.json>"); return 2; }
        return Merge(args[0], args[1], null, null);
    }

    public static int RunApply(string[] args)
    {
        if (args.Length < 3 || args.Length > 4) { Console.Error.WriteLine("Usage: --sync-apply <working.vsf> <answer.json> <out.vsf> [<out.json>]"); return 2; }
        foreach (string p in args.Skip(1))
            if (string.Equals(Path.GetFullPath(p), Path.GetFullPath(args[0]), StringComparison.OrdinalIgnoreCase))
            { Console.Error.WriteLine("Refusing to overwrite the input file."); return 2; }
        return Merge(args[0], args[1], args[2], args.Length > 3 ? args[3] : null);
    }

    static int Merge(string inPath, string answerPath, string outPath, string jsonPath)
    {
        int supported = HostBatch.SupportedVersion, version = 0;
        string Head(bool ok) => "{\"ok\": " + (ok ? "true" : "false");
        string Tail() => ", \"format\": " + version + ", \"supported\": " + supported + "}";
        int Fail(string reason, string error)
        {
            foreach (string p in new[] { outPath, jsonPath }.Where(x => x != null))
                try { if (File.Exists(p)) File.Delete(p); } catch { }
            if (error != null && error.Length > 300) error = error.Substring(0, 300);
            Console.WriteLine(Head(false) + ", \"reason\": " + Q(reason) + (error == null ? "" : ", \"error\": " + Q(error)) + Tail());
            return 0;
        }

        object[] answer;
        try { answer = ReadAnswer(answerPath); }
        catch (Exception ex) { return Fail("bad_answer", ex.GetType().Name + ": " + ex.Message); }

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

            State before = State.Of(original);
            Dictionary<string, string> playsBefore = HostBatch.Snapshot(original);
            var kept = new List<Kept>();
            var divisionsKept = new List<string>();
            try { KeepScheduled(sf, answer, kept, divisionsKept); }
            catch (Exception ex) { return Fail("bad_answer", "the answer doesn't fit this file: " + ex.GetType().Name + ": " + ex.Message); }

            try { sf.UpdateWithSyncData(answer); }
            catch (Exception ex) { return Fail("rejected", "AES's merge refused the answer: " + ex.GetType().Name + ": " + ex.Message); }

            State after = State.Of(sf);
            string summary = Summary(before, after, kept, divisionsKept, out bool changed, out bool confirm);
            string okLine(string result) => Head(true) + ", \"result\": " + Q(result) + ", \"needsConfirm\": " +
                (confirm ? "true" : "false") + ", \"summary\": " + summary + Tail();

            // A sync never touches matches, scores, finishes or seeds; AES's display text may change with a team's name.
            Dictionary<string, string> playsAfter = HostBatch.Snapshot(sf);
            var touched = playsBefore.Keys.Union(playsAfter.Keys)
                .Where(k => !k.Contains(" text") && Get(playsBefore, k) != Get(playsAfter, k)).OrderBy(k => k, StringComparer.Ordinal).ToList();
            if (touched.Count > 0)
                return Fail("verify_failed", "the merge changed matches or plays: " +
                    string.Join("; ", touched.Take(5).Select(k => $"{k}: {Get(playsBefore, k)} -> {Get(playsAfter, k)}")));

            if (outPath == null || !changed)
            {
                Console.WriteLine(okLine(changed ? "changes" : "up_to_date"));
                return 0;
            }

            sf.Save(outPath);
            SchedulerFile reloaded = SchedulerFile.Load(File.ReadAllBytes(outPath));
            var lost = State.Of(reloaded).Differences(after).ToList();
            Dictionary<string, string> playsReloaded = HostBatch.Snapshot(reloaded);
            lost.AddRange(playsAfter.Keys.Union(playsReloaded.Keys).Where(k => Get(playsAfter, k) != Get(playsReloaded, k)));
            if (lost.Count > 0)
                return Fail("verify_failed", "the saved file differs from the merged model: " + string.Join("; ", lost.Take(5)));
            if (jsonPath != null)
                File.WriteAllText(jsonPath, AESBridge.BuildJson(reloaded), Encoding.UTF8);
            Console.WriteLine(okLine("changes"));
            return 0;
        }
        catch (Exception ex) { return Fail("error", ex.GetType().Name + ": " + ex.Message); }
    }

    class Kept { public int Entry; public string Reason, Play; }

    // Puts back into the answer every team entry already in a pool or bracket that it drops or moves, so AES's merge
    // keeps it where it plays; and every division it drops that still has rounds or a kept team.
    static void KeepScheduled(SchedulerFile sf, object[] answer, List<Kept> kept, List<string> divisionsKept)
    {
        // Team entries in a play, with the play of the latest round they're in.
        var inPlay = new Dictionary<int, string>();
        foreach (Division d in sf.Event.Divisions)
            foreach (Round r in d.Rounds)
                foreach (Play p in r.Plays)
                    foreach (Play.TeamAssignment pta in p.Teams)
                    {
                        Division.TeamAssignment dta;
                        try { dta = pta.DivisionTeamAssignment; } catch { dta = null; }
                        if (dta != null) inPlay[dta.EventGaggleAssignmentID] = p.CompleteFullName;
                    }

        var entries = ((string[][])answer[5]).ToList();
        var roster = ((string[][])answer[7]).ToList();
        int Id(string[] row, int i) => int.Parse(row[i], CultureInfo.InvariantCulture);

        foreach (Division.TeamAssignment ta in sf.Event.Divisions.SelectMany(d => d.Teams).ToArray())
        {
            if (ta.ManualAddition || !inPlay.TryGetValue(ta.EventGaggleAssignmentID, out string play)) continue;
            int id = ta.EventGaggleAssignmentID, division = ta.OwningDivision.EventDivisionAssignmentID, gaggle = RInt(ta, "GaggleID");
            int at = entries.FindIndex(row => Id(row, 0) == id);
            if (at >= 0)
            {
                if (Id(entries[at], 1) != division)
                {
                    entries[at] = new[] { N(id), N(division), entries[at][2] };
                    kept.Add(new Kept { Entry = id, Reason = "moved", Play = play });
                }
                continue;
            }
            // Re-entered online under a new entry id: keep the old entry, with the new entry's roster.
            int again = entries.FindIndex(row => Id(row, 2) == gaggle && sf.GetDivisionTeamAssignmentByID(Id(row, 0)) == null);
            if (again >= 0)
            {
                string[] other = entries[again];
                entries.RemoveAt(again);
                entries.Add(new[] { N(id), N(division), N(gaggle) });
                for (int i = 0; i < roster.Count; i++)
                    if (roster[i].Length > 1 && roster[i][1] == other[0])
                        roster[i] = new[] { roster[i][0], N(id) }.Concat(roster[i].Skip(2)).ToArray();
                if (Id(other, 1) != division) kept.Add(new Kept { Entry = id, Reason = "moved", Play = play });
                continue;
            }
            // Dropped online: keep it, and its roster.
            entries.Add(new[] { N(id), N(division), N(gaggle) });
            var listed = new HashSet<string>(roster.Select(row => row[0]));
            foreach (Division.TeamAssignment.UserAssignment u in ta.Users)
                if (!u.ManualAddition && !listed.Contains(N(u.EventGaggleUserAssignmentID)))
                    roster.Add(RosterRow(u));
            kept.Add(new Kept { Entry = id, Reason = "dropped", Play = play });
        }

        var divisions = ((string[][])answer[1]).ToList();
        var keptDivisions = new HashSet<int>(entries.Select(row => Id(row, 1)));
        foreach (Division d in sf.Event.Divisions)
        {
            if (d.ManualAddition || divisions.Any(row => Id(row, 0) == d.EventDivisionAssignmentID)) continue;
            bool hasKept = kept.Any(k => sf.GetDivisionTeamAssignmentByID(k.Entry)?.OwningDivision == d);
            if (d.Rounds.Length == 0 && !hasKept) continue;
            divisions.Add(DivisionRow(d));
            divisionsKept.Add(d.DescriptionAlias);
        }

        answer[1] = divisions.ToArray();
        answer[5] = entries.ToArray();
        answer[7] = roster.ToArray();
    }

    // ── the comparison ──────────────────────────────────────────────────────

    class State
    {
        public string[] Event = new string[0];
        public Dictionary<int, string[]> Divisions = new Dictionary<int, string[]>(), Clubs = new Dictionary<int, string[]>(),
            Teams = new Dictionary<int, string[]>(), Entries = new Dictionary<int, string[]>(), Roster = new Dictionary<int, string[]>(),
            Users = new Dictionary<int, string[]>(), EventUsers = new Dictionary<int, string[]>(),
            Conflicts = new Dictionary<int, string[]>(), Images = new Dictionary<int, string[]>();

        // Team / division labels: a team entry's team name, a division's description.
        public string TeamOfEntry(int entry) =>
            Entries.TryGetValue(entry, out var e) && Teams.TryGetValue(int.Parse(e[1]), out var t) ? t[0] : $"team entry {entry}";
        public string DivisionName(int id) => Divisions.TryGetValue(id, out var d) ? d[0] : $"division {id}";

        public static State Of(SchedulerFile sf)
        {
            var s = new State();
            Event ev = sf.Event;
            s.Event = new[] { ev.Name, ev.StartDate.ToBinary().ToString(CultureInfo.InvariantCulture),
                ev.EndDate.ToBinary().ToString(CultureInfo.InvariantCulture), ev.LocationName, N(ev.LocationStateID), ev.City,
                N(ev.EventTypeID), N(ev.EventMetaTypeID), N(ev.AffiliationID), N(ev.RegionID) };
            foreach (Division d in ev.Divisions)
                s.Divisions[d.EventDivisionAssignmentID] = new[] { d.DescriptionAlias, d.CodeAlias,
                    d.RelevantAge.HasValue ? N(d.RelevantAge.Value) : "", N((int)d.GenderClassType) };
            foreach (Club c in sf.Clubs)
                s.Clubs[c.ThrongID] = new[] { c.Name, c.DayPhone, c.Email, c.City, c.StateAbbr, c.Zip, c.RegionAbbr };
            foreach (Team t in sf.Teams)
                s.Teams[t.GaggleID] = new[] { t.Name, t.Code, N(RInt(t, "ThrongID")),
                    t.RelevantAge.HasValue ? N(t.RelevantAge.Value) : "", N((int)t.GenderClassType) };
            foreach (Division d in ev.Divisions)
                foreach (Division.TeamAssignment t in d.Teams)
                {
                    s.Entries[t.EventGaggleAssignmentID] = new[] { N(d.EventDivisionAssignmentID), N(RInt(t, "GaggleID")) };
                    foreach (Division.TeamAssignment.UserAssignment u in t.Users)
                        s.Roster[u.EventGaggleUserAssignmentID] = new[] { N(t.EventGaggleAssignmentID), N(u.UserID),
                            u.JerseyNumber.HasValue ? N(u.JerseyNumber.Value) : "", N((int)u.GaggleUserType),
                            u.GaggleUserMetaType.ToString() };
                }
            foreach (User u in sf.Users)
                s.Users[RInt(u, "UserID")] = new[] { u.FirstName, u.LastName, u.RegionAbbr, u.ScoreKeeper.ToString(),
                    N((int)u.ScoreKeeperCertificationType), N(u.ScoreKeeperRating), u.Referee.ToString(),
                    N((int)u.RefereeCertificationType), N(u.RefereeRating), u.Address1A, u.Address2A, u.CityA, u.StateAbbrA, u.ZipA };
            foreach (Event.UserAssignment u in ev.EventUsers)
                s.EventUsers[RInt(u, "EventUserAssignmentID")] = new[] { N(RInt(u, "UserID")), N((int)u.EventUserType) };
            foreach (Event.UserAssignment.Conflict c in ev.Conflicts)
                s.Conflicts[RInt(c, "ConflictID")] = new[] { N(RInt(c.OwningUserAssignment, "EventUserAssignmentID")),
                    c.StartTime.ToBinary().ToString(CultureInfo.InvariantCulture), c.EndTime.ToBinary().ToString(CultureInfo.InvariantCulture), c.Comment };
            foreach (Event.Image i in Images(ev))
                s.Images[i.EventImageID] = new[] { i.Caption, i.WebSiteAddress, i.IsSponsor.ToString(), Hash(i.Img) };
            return s;
        }

        IEnumerable<KeyValuePair<string, Dictionary<int, string[]>>> Tables()
        {
            yield return new KeyValuePair<string, Dictionary<int, string[]>>("division", Divisions);
            yield return new KeyValuePair<string, Dictionary<int, string[]>>("club", Clubs);
            yield return new KeyValuePair<string, Dictionary<int, string[]>>("team", Teams);
            yield return new KeyValuePair<string, Dictionary<int, string[]>>("team entry", Entries);
            yield return new KeyValuePair<string, Dictionary<int, string[]>>("roster entry", Roster);
            yield return new KeyValuePair<string, Dictionary<int, string[]>>("user", Users);
            yield return new KeyValuePair<string, Dictionary<int, string[]>>("event user", EventUsers);
            yield return new KeyValuePair<string, Dictionary<int, string[]>>("conflict", Conflicts);
            yield return new KeyValuePair<string, Dictionary<int, string[]>>("image", Images);
        }

        // What differs from `other`, as "<table> <id>" (no values: they hold names).
        public IEnumerable<string> Differences(State other)
        {
            if (!Event.SequenceEqual(other.Event)) yield return "event";
            var mine = Tables().ToList();
            var theirs = other.Tables().ToList();
            for (int i = 0; i < mine.Count; i++)
                foreach (int id in mine[i].Value.Keys.Union(theirs[i].Value.Keys))
                    if (!mine[i].Value.TryGetValue(id, out var a) || !theirs[i].Value.TryGetValue(id, out var b) || !a.SequenceEqual(b))
                        yield return mine[i].Key + " " + id;
        }
    }

    static string Summary(State b, State a, List<Kept> kept, List<string> divisionsKept, out bool changed, out bool confirm)
    {
        int other = 0;
        var jersey = new Dictionary<string, int>(StringComparer.Ordinal);
        var added = new Dictionary<string, int>(StringComparer.Ordinal);
        var removed = new Dictionary<string, int>(StringComparer.Ordinal);
        void Bump(Dictionary<string, int> d, string team) => d[team] = d.TryGetValue(team, out int n) ? n + 1 : 1;
        const string Player = "VolleyballPlayer";

        foreach (int id in b.Roster.Keys.Union(a.Roster.Keys))
        {
            b.Roster.TryGetValue(id, out var was);
            a.Roster.TryGetValue(id, out var now);
            if (was != null && now != null && was.SequenceEqual(now)) continue;
            if (was == null) { if (now[4] == Player) Bump(added, a.TeamOfEntry(int.Parse(now[0]))); else other++; continue; }
            if (now == null) { if (was[4] == Player) Bump(removed, b.TeamOfEntry(int.Parse(was[0]))); else other++; continue; }
            if (was[4] == Player && now[4] == Player && was[2] != now[2]) Bump(jersey, a.TeamOfEntry(int.Parse(now[0])));
            if (was[0] != now[0] || was[1] != now[1] || was[3] != now[3] || was[4] != now[4] || (was[4] != Player && was[2] != now[2])) other++;
        }

        // Teams: name, code, club (another club, or the club's name changed). Ages and genders count as other.
        var teamsChanged = new List<string>();
        foreach (int g in b.Teams.Keys.Intersect(a.Teams.Keys))
        {
            string[] was = b.Teams[g], now = a.Teams[g];
            var what = new List<string>();
            if (was[0] != now[0]) what.Add("name");
            if (was[1] != now[1]) what.Add("code");
            string clubWas = b.Clubs.TryGetValue(int.Parse(was[2]), out var cw) ? cw[0] : null;
            string clubNow = a.Clubs.TryGetValue(int.Parse(now[2]), out var cn) ? cn[0] : null;
            if (was[2] != now[2] || clubWas != clubNow) what.Add("club");
            if (was[3] != now[3] || was[4] != now[4]) other++;
            if (what.Count > 0)
                teamsChanged.Add("{\"team\": " + Q(now[0]) + ", \"was\": " + (was[0] != now[0] ? Q(was[0]) : "null") +
                                 ", \"changes\": [" + string.Join(", ", what.Select(Q)) + "]}");
        }
        other += b.Teams.Keys.Except(a.Teams.Keys).Count() + a.Teams.Keys.Except(b.Teams.Keys).Count(g => !a.Entries.Values.Any(e => e[1] == N(g)));

        // Team entries: added, removed (not in a play), moved (not in a play).
        var teamsAdded = new List<string>();
        var teamsRemoved = new List<string>();
        var teamsMoved = new List<string>();
        foreach (int id in b.Entries.Keys.Union(a.Entries.Keys))
        {
            b.Entries.TryGetValue(id, out var was);
            a.Entries.TryGetValue(id, out var now);
            if (was == null)
                teamsAdded.Add("{\"team\": " + Q(a.TeamOfEntry(id)) + ", \"division\": " + Q(a.DivisionName(int.Parse(now[0]))) + "}");
            else if (now == null)
                teamsRemoved.Add("{\"team\": " + Q(b.TeamOfEntry(id)) + ", \"division\": " + Q(b.DivisionName(int.Parse(was[0]))) + "}");
            else if (was[0] != now[0])
                teamsMoved.Add("{\"team\": " + Q(a.TeamOfEntry(id)) + ", \"from\": " + Q(b.DivisionName(int.Parse(was[0]))) +
                               ", \"to\": " + Q(a.DivisionName(int.Parse(now[0]))) + "}");
            else if (was[1] != now[1]) other++;
        }

        var teamsKept = kept.Select(k => "{\"team\": " + Q(a.TeamOfEntry(k.Entry)) + ", \"division\": " +
            Q(a.DivisionName(int.Parse(a.Entries[k.Entry][0]))) + ", \"reason\": " + Q(k.Reason) + ", \"play\": " + Q(k.Play) + "}").ToList();

        var divAdded = a.Divisions.Keys.Except(b.Divisions.Keys).Select(id => a.Divisions[id][0]).ToList();
        var divChanged = b.Divisions.Keys.Where(id => !a.Divisions.ContainsKey(id) || !b.Divisions[id].SequenceEqual(a.Divisions[id]))
            .Select(id => a.Divisions.TryGetValue(id, out var d) ? d[0] : b.Divisions[id][0]).ToList();

        var eventChanged = new List<string>();
        if (b.Event[0] != a.Event[0]) eventChanged.Add("name");
        if (b.Event[1] != a.Event[1] || b.Event[2] != a.Event[2]) eventChanged.Add("dates");
        if (b.Event[3] != a.Event[3] || b.Event[4] != a.Event[4] || b.Event[5] != a.Event[5]) eventChanged.Add("location");
        if (!b.Event.Skip(6).SequenceEqual(a.Event.Skip(6))) eventChanged.Add("other");

        // Everything else: club contacts, users, officials, conflicts, images.
        // (a club's new name is a "club" change on each of its teams; a club with no team counts here)
        foreach (int id in b.Clubs.Keys.Union(a.Clubs.Keys))
            if (!b.Clubs.TryGetValue(id, out var x) || !a.Clubs.TryGetValue(id, out var y) || !x.Skip(1).SequenceEqual(y.Skip(1)) ||
                (x[0] != y[0] && !a.Teams.Values.Any(t => t[2] == N(id)))) other++;
        foreach (var pair in new[] { (b.Users, a.Users), (b.EventUsers, a.EventUsers), (b.Conflicts, a.Conflicts), (b.Images, a.Images) })
            foreach (int id in pair.Item1.Keys.Union(pair.Item2.Keys))
                if (!pair.Item1.TryGetValue(id, out var x) || !pair.Item2.TryGetValue(id, out var y) || !x.SequenceEqual(y)) other++;

        string Counted(Dictionary<string, int> d) => "[" + string.Join(", ", d.OrderBy(kv => kv.Key, StringComparer.Ordinal)
            .Select(kv => "{\"team\": " + Q(kv.Key) + ", \"count\": " + kv.Value + "}")) + "]";
        string List(IEnumerable<string> items) => "[" + string.Join(", ", items) + "]";

        // Whether the file changes at all is the comparison itself; a difference none of the lists names is "other".
        changed = b.Differences(a).Any();
        int listed = jersey.Count + added.Count + removed.Count + teamsChanged.Count + teamsAdded.Count + teamsRemoved.Count +
                     teamsMoved.Count + divAdded.Count + divChanged.Count + eventChanged.Count + other;
        if (changed && listed == 0) other = 1;
        // Kept teams and divisions change nothing by themselves (the file already has them): with nothing else changed
        // there is nothing to apply, so nothing to ask. Along with a change, they're part of what the director confirms.
        confirm = changed && teamsAdded.Count + kept.Count + divAdded.Count + divChanged.Count + eventChanged.Count +
                  teamsRemoved.Count + teamsMoved.Count + divisionsKept.Count > 0;
        return "{\"jerseyNumbers\": " + Counted(jersey) + ", \"playersAdded\": " + Counted(added) +
               ", \"playersRemoved\": " + Counted(removed) + ", \"teamsChanged\": " + List(teamsChanged) +
               ", \"teamsAdded\": " + List(teamsAdded) + ", \"teamsKept\": " + List(teamsKept) +
               ", \"divisions\": {\"added\": " + List(divAdded.Select(Q)) + ", \"changed\": " + List(divChanged.Select(Q)) + "}" +
               ", \"eventChanged\": " + List(eventChanged.Select(Q)) +
               ", \"teamsRemoved\": " + List(teamsRemoved) + ", \"teamsMoved\": " + List(teamsMoved) +
               ", \"divisionsKept\": " + List(divisionsKept.Select(d => "{\"division\": " + Q(d) + ", \"reason\": \"dropped\"}")) +
               ", \"otherChanges\": " + other + "}";
    }

    // ── helpers ─────────────────────────────────────────────────────────────

    static string N(int v) => v.ToString(CultureInfo.InvariantCulture);

    static string Hash(byte[] b)
    {
        if (b == null) return "";
        using (var sha = SHA256.Create()) return Convert.ToBase64String(sha.ComputeHash(b));
    }

    static object Prop(object o, string name) =>
        o?.GetType().GetProperty(name, BindingFlags.Instance | BindingFlags.Public | BindingFlags.NonPublic)?.GetValue(o);

    static int RInt(object o, string name) => Prop(o, name) is int i ? i : throw new MissingMemberException(o?.GetType().Name, name);

    static string Get(Dictionary<string, string> d, string k) => d.TryGetValue(k, out string v) ? v : "(absent)";

    static string Q(string s)
    {
        if (s == null) return "null";
        var sb = new StringBuilder("\"");
        foreach (char c in s)
        {
            if (c == '"' || c == '\\') sb.Append('\\').Append(c);
            else if (c < ' ') sb.Append("\\u").Append(((int)c).ToString("x4"));
            else sb.Append(c);
        }
        return sb.Append('"').ToString();
    }
}
