/*
 * AESBridge.cs  —  fixed for external assembly access
 * Internal properties accessed via reflection; all public API used directly.
 */

using System;
using System.Globalization;
using System.IO;
using System.Linq;
using System.Text;
using System.Reflection;
using System.Collections.Generic;
using System.Runtime.Serialization;
using System.Runtime.Serialization.Formatters.Binary;
using AES.Scheduler.Model;

class AESBridge
{
    // Court name → ID lookup built once from sf.Courts
    static Dictionary<string, int> _courtIdByName;
    static HashSet<string> _sharedTeamCodes = new HashSet<string>();

    static int Main(string[] args)
    {
        try
        {
            // --remote mode: decode a RemoteEntryUpdateAttached BinaryFormatter payload
            if (args.Length >= 2 && args[1] == "--remote" && File.Exists(args[0]))
            {
                byte[] payload = File.ReadAllBytes(args[0]);
                Console.WriteLine(DecodeRemoteEntry(payload));
                return 0;
            }

            // --encode-remote mode: build a RemoteEntryUpdateAttached BinaryFormatter
            // payload (the write-back direction) from CLI args and write it to a file.
            if (args.Length >= 1 && args[0] == "--encode-remote")
                return EncodeRemoteEntry(args.Skip(1).ToArray());

            // --encode-finish mode: build a FinishData (33282) payload — a play's finish
            // ranks — for the dashboard's finish_ranks outbox command (ADR-016).
            if (args.Length >= 1 && args[0] == "--encode-finish")
                return EncodeFinishData(args.Skip(1).ToArray());

            // --roundtrip / --edit: save a .vsf back through AES's own code (VsfEditTool.cs).
            // Test modes only; the monitor never calls them.
            if (args.Length >= 1 && args[0] == "--roundtrip")
                return VsfEditTool.RoundTrip(args.Skip(1).ToArray());
            if (args.Length >= 1 && args[0] == "--edit")
                return VsfEditTool.Edit(args.Skip(1).ToArray());
            if (args.Length >= 1 && args[0] == "--ids")
                return VsfEditTool.Ids(args.Skip(1).ToArray());

            // --publish: spike, publishes a .vsf to AES's servers like the Scheduler's Update Now (Publish.cs).
            // The only mode that opens a network connection; asks for the AES login at the console.
            if (args.Length >= 1 && args[0] == "--publish")
                return Publish.Run(args.Skip(1).ToArray());
            // --publish-json: Relay Sync's sign-in check and publish; the login comes on stdin as JSON (Publish.cs).
            if (args.Length >= 1 && args[0] == "--publish-json")
                return Publish.RunJson(args.Skip(1).ToArray());
            // --vs-results-json: Relay Sync's VolleyStation finished results pull while hosting (VsResults.cs).
            if (args.Length >= 1 && args[0] == "--vs-results-json")
                return VsResults.RunJson(args.Skip(1).ToArray());
            if (args.Length >= 1 && args[0] == "--vs-results-file")
                return VsResults.RunFile(args.Skip(1).ToArray());
            if (args.Length >= 1 && args[0] == "--score-times")
                return VsResults.RunScoreTimes(args.Skip(1).ToArray());
            // Synchronize data while hosting (SyncData.cs, phase 7): pull AES registration data, preview and apply AES's merge.
            if (args.Length >= 1 && args[0] == "--sync-data-json")
                return SyncData.RunJson(args.Skip(1).ToArray());
            if (args.Length >= 1 && args[0] == "--sync-preview")
                return SyncData.RunPreview(args.Skip(1).ToArray());
            if (args.Length >= 1 && args[0] == "--sync-apply")
                return SyncData.RunApply(args.Skip(1).ToArray());
            if (args.Length >= 1 && args[0] == "--sync-answer")
                return SyncData.RunAnswer(args.Skip(1).ToArray());

            // --host-batch / --plays: headless host-loop spike (HostBatch.cs). Never touches the network.
            if (args.Length >= 1 && args[0] == "--host-batch")
                return HostBatch.Run(args.Skip(1).ToArray());
            if (args.Length >= 1 && args[0] == "--plays")
                return HostBatch.Plays(args.Skip(1).ToArray());
            // --host-apply: Relay hosting (phase 3): apply one change batch, save, verify by reload, write the parse.
            if (args.Length >= 1 && args[0] == "--host-apply")
                return HostBatch.HostApply(args.Skip(1).ToArray());

            // --vsf: Relay hosting (read-only): check and parse a dropped .vsf into tournament_data.json.
            // Prints one JSON line with the result; never touches the network.
            if (args.Length >= 1 && args[0] == "--vsf")
                return HostFile(args.Skip(1).ToArray());

            byte[] data;
            if (args.Length > 0 && File.Exists(args[0]))
                data = File.ReadAllBytes(args[0]);
            else
            {
                using var ms = new MemoryStream();
                Console.OpenStandardInput().CopyTo(ms);
                data = ms.ToArray();
            }

            if (data.Length == 0) { Console.Error.WriteLine("No data."); return 1; }

            SchedulerFile sf = SchedulerFile.Load(data);
            string json = BuildJson(sf);

            // Write to tournament_data.json next to the input file (or exe if piped)
            string outPath = args.Length > 0
                ? Path.Combine(Path.GetDirectoryName(Path.GetFullPath(args[0])), "tournament_data.json")
                : Path.Combine(AppDomain.CurrentDomain.BaseDirectory, "tournament_data.json");

            File.WriteAllText(outPath, json, Encoding.UTF8);
            Console.WriteLine($"Written to: {outPath}");
            Console.WriteLine($"  Event:   {sf.Event.Name}");
            Console.WriteLine($"  Courts:  {sf.Courts.Length}");
            Console.WriteLine($"  Matches: {sf.Event.Matches.Count(m => m.IsScheduled)} scheduled");
            Console.WriteLine($"  Pools:   {sf.Event.Plays.OfType<Pool>().Count()}");
            Console.WriteLine($"  Updated: {sf.LastUpdatedTimestamp:yyyy-MM-dd HH:mm:ss} UTC");
            return 0;
        }
        catch (Exception ex)
        {
            Console.Error.WriteLine($"Error: {ex.Message}\n{ex.StackTrace}");
            return 1;
        }
    }

    // The tournament_data.json text for a loaded file (the live path and --vsf share it).
    internal static string BuildJson(SchedulerFile sf)
    {
        sf.EnableCaching();

        // Build court name → ID lookup (used to resolve internal ScheduledCourtID)
        _courtIdByName = sf.Courts.ToDictionary(
            c => c.Name ?? "",
            c => c.CourtID,
            StringComparer.OrdinalIgnoreCase);

        // Team codes more than one team carries (see TeamCode)
        try
        {
            _sharedTeamCodes = new HashSet<string>(sf.Teams
                .Select(t => (t.Code ?? "").Trim())
                .Where(c => c != "")
                .GroupBy(c => c, StringComparer.OrdinalIgnoreCase)
                .Where(g => g.Count() > 1)
                .Select(g => g.Key), StringComparer.OrdinalIgnoreCase);
        }
        catch { }

        return ToJson(sf);
    }

    // ── --vsf (Relay hosting, read-only) ─────────────────────────────────────
    // --vsf <in.vsf> <out.json>: the format check of HostBatch.LoadChecked, then the same parse as the live
    // path, written to <out.json>. stdout is one JSON line: {"ok":true,"format":N,"supported":M} or
    // {"ok":false,"reason":"refused_format"|"load_failed","format":N,"supported":M,"error":"..."}. The error
    // text is the loader's own message, never file contents. Exit 0 for both; 2 for bad arguments.
    static int HostFile(string[] args)
    {
        if (args.Length != 2 || !File.Exists(args[0])) { Console.Error.WriteLine("Usage: --vsf <in.vsf> <out.json>"); return 2; }
        int supported = HostBatch.SupportedVersion;
        int version = 0;
        string Result(bool ok, string reason, string error) =>
            "{\"ok\": " + B(ok) + (reason == null ? "" : ", \"reason\": " + S(reason)) +
            ", \"format\": " + version + ", \"supported\": " + supported +
            (error == null ? "" : ", \"error\": " + S(error)) + "}";
        byte[] data;
        try { data = File.ReadAllBytes(args[0]); }
        catch (Exception ex) { Console.WriteLine(Result(false, "load_failed", ex.GetType().Name + ": " + ex.Message)); return 0; }
        if (data.Length < 8) { Console.WriteLine(Result(false, "load_failed", "not a scheduler file")); return 0; }
        version = BitConverter.ToInt32(data, 0);
        if (version > supported) { Console.WriteLine(Result(false, "refused_format", "format newer than this AES assembly")); return 0; }
        if (version <= 0) { Console.WriteLine(Result(false, "load_failed", "not a scheduler format version")); return 0; }
        SchedulerFile sf;
        try { sf = SchedulerFile.Load(data); }
        catch (Exception ex) { Console.WriteLine(Result(false, "load_failed", ex.GetType().Name + ": " + ex.Message)); return 0; }
        try
        {
            File.WriteAllText(args[1], BuildJson(sf), Encoding.UTF8);
        }
        catch (Exception ex) { Console.WriteLine(Result(false, "load_failed", "parse: " + ex.GetType().Name + ": " + ex.Message)); return 0; }
        Console.WriteLine(Result(true, null, null));
        return 0;
    }

    // ── Remote entry decoder ───────────────────────────────────────────────────
    // Decodes a RemoteEntryUpdateAttached BinaryFormatter payload.
    // Uses a custom binder so version differences between the monitor and
    // the EventScheduler assembly don't prevent deserialization.

#pragma warning disable SYSLIB0011
    class AnyVersionBinder : SerializationBinder
    {
        public override Type BindToType(string assemblyName, string typeName)
        {
            foreach (var asm in AppDomain.CurrentDomain.GetAssemblies())
            {
                var t = asm.GetType(typeName);
                if (t != null) return t;
            }
            // Try partial name match (strips version/culture/token)
            string shortName = typeName.Split(',')[0].Trim();
            foreach (var asm in AppDomain.CurrentDomain.GetAssemblies())
            {
                var t = asm.GetType(shortName);
                if (t != null) return t;
            }
            return Type.GetType(typeName);  // last resort, may return null — acceptable
        }
    }
#pragma warning restore SYSLIB0011

#pragma warning disable SYSLIB0011  // BinaryFormatter is obsolete but functional on net48
    static string DecodeRemoteEntry(byte[] data)
    {
        try
        {
            var fmt = new BinaryFormatter { Binder = new AnyVersionBinder() };
            object obj;
            using (var ms = new MemoryStream(data))
                obj = fmt.Deserialize(ms);

            if (obj == null)
                return "{}";

            var sb = new StringBuilder("{");
            sb.Append($"\"objectType\": {S(obj.GetType().Name)}");

            // String[] is the actual format of GetMatchSerialization/GetFinishRankSerialization
            if (obj is string[] arr)
            {
                sb.Append(", \"values\": [");
                for (int i = 0; i < arr.Length; i++)
                {
                    if (i > 0) sb.Append(", ");
                    sb.Append(arr[i] == null ? "null" : S(arr[i]));
                }
                sb.Append("]");
            }
            else
            {
                // Fallback: reflection dump for other types
                var flags = BindingFlags.Public | BindingFlags.NonPublic | BindingFlags.Instance;
                foreach (var prop in obj.GetType().GetProperties(flags))
                {
                    try
                    {
                        var val = prop.GetValue(obj);
                        if (val == null) continue;
                        string vs = val is Array a
                            ? $"[{string.Join(", ", a.Cast<object>().Select(x => x?.ToString() ?? "null"))}]"
                            : val.ToString();
                        sb.Append($", \"{prop.Name}\": {S(vs)}");
                    }
                    catch { }
                }
            }

            sb.Append("}");
            return sb.ToString();
        }
        catch (Exception ex)
        {
            return $"{{\"error\": {S(ex.Message)}}}";
        }
    }
#pragma warning restore SYSLIB0011

    // ── Remote entry encoder ───────────────────────────────────────────────────
    // Builds a RemoteEntryUpdateAttached BinaryFormatter payload (the write-back
    // direction) — the inverse of DecodeRemoteEntry above. AES's own apply logic
    // (SchedulerFile.UpdateWithRemoteEntryData) has no try/catch, so every check
    // in ValidateEncodeArgs below maps to a specific crash traced in that method
    // on AES's live network thread, not a style preference. No SerializationBinder
    // is needed here (unlike decoding) — a bare string[] round-trips through
    // BinaryFormatter identically regardless of which process writes it.

    static int EncodeRemoteEntry(string[] a)
    {
        // a[0]=outFile a[1]=fileId a[2]=matchId a[3]=outcome a[4]=workTeamNumber
        // a[5]=typeOfWorkTeam a[6..]=set score pairs (team1, team2, team1, team2, ...)
        string err = ValidateEncodeArgs(a);
        if (err != null) { Console.Error.WriteLine($"Error: {err}"); return 1; }

        int trailing = a.Length - 6;
        var arr = new string[6 + trailing];
        arr[0] = a[1];       // FileID GUID, as-is
        arr[1] = "33281";    // RemoteEntryUpdateType.MatchData — hardcoded, never caller-supplied
        arr[2] = a[2];
        arr[3] = a[3];
        arr[4] = a[4];
        arr[5] = a[5];
        for (int i = 0; i < trailing; i++) arr[6 + i] = a[6 + i];

        try
        {
#pragma warning disable SYSLIB0011
            using var ms = new MemoryStream();
            new BinaryFormatter().Serialize(ms, arr);
            File.WriteAllBytes(a[0], ms.ToArray());
#pragma warning restore SYSLIB0011
        }
        catch (Exception ex)
        {
            Console.Error.WriteLine($"Error: {ex.Message}");
            return 1;
        }
        return 0;
    }

    static string ValidateEncodeArgs(string[] a)
    {
        if (a.Length < 6)
            return "usage: --encode-remote <outFile> <fileId> <matchId> <outcome> <workTeamNumber> <typeOfWorkTeam> [t1 t2 ...]";
        if ((a.Length - 6) % 2 != 0)
            return "trailing set-score values must come in (team1, team2) pairs";

        if (!Guid.TryParse(a[1], out _)) return $"fileId is not a valid GUID: {a[1]}";
        if (!int.TryParse(a[2], out _)) return $"matchId is not an integer: {a[2]}";

        if (!int.TryParse(a[3], out int outcome) || outcome < 0 || outcome > 5)
            return $"outcome must be an integer 0-5 (Match.OutcomeType): {a[3]}";
        if (!int.TryParse(a[4], out _)) return $"workTeamNumber is not an integer: {a[4]}";
        if (!int.TryParse(a[5], out int workTeamType) || workTeamType < 0 || workTeamType > 9)
            return $"typeOfWorkTeam must be an integer 0-9 (Match.WorkTeamType): {a[5]}";

        for (int i = 6; i < a.Length; i++)
        {
            if (!int.TryParse(a[i], out int score) || score < 0 || score > 199)
                return $"set score out of range (0-199) or not an integer: {a[i]}";
        }

        if (outcome != 0 && a.Length == 6)
            return "outcome is decided (non-Undecided) but no set scores were supplied";

        return null;
    }

    // ── Finish ranks encoder ───────────────────────────────────────────────────
    // Builds a RemoteEntryUpdateAttached FinishData payload: [fileId, "33282", playId,
    // rank per team in Play._Teams order], the same shape as AES's own
    // Play.GetFinishRankSerialization(), where an unranked slot is "" (int?.ToString()).
    // SchedulerFile.UpdateWithRemoteEntryData ignores the update unless there is one
    // value per team slot, and assigns FinishRank slot by slot; the setter throws
    // (on AES's network thread) on a rank above the team count or a rank another
    // team in the play already holds. The count and duplicates are checked here;
    // the monitor merges with the play's current ranks and orders writes so a
    // one-by-one assignment never collides (see send_finish_ranks).

    static int EncodeFinishData(string[] a)
    {
        // a[0]=outFile a[1]=fileId a[2]=playId a[3..]=one rank per team slot ("-" = no rank)
        string err = ValidateFinishArgs(a);
        if (err != null) { Console.Error.WriteLine($"Error: {err}"); return 1; }

        int slots = a.Length - 3;
        var arr = new string[3 + slots];
        arr[0] = a[1];       // FileID GUID, as-is
        arr[1] = "33282";    // RemoteEntryUpdateType.FinishData — hardcoded, never caller-supplied
        arr[2] = a[2];
        for (int i = 0; i < slots; i++) arr[3 + i] = a[3 + i] == "-" ? "" : a[3 + i];

        try
        {
#pragma warning disable SYSLIB0011
            using var ms = new MemoryStream();
            new BinaryFormatter().Serialize(ms, arr);
            File.WriteAllBytes(a[0], ms.ToArray());
#pragma warning restore SYSLIB0011
        }
        catch (Exception ex)
        {
            Console.Error.WriteLine($"Error: {ex.Message}");
            return 1;
        }
        return 0;
    }

    static string ValidateFinishArgs(string[] a)
    {
        if (a.Length < 4)
            return "usage: --encode-finish <outFile> <fileId> <playId> <rank|-> [<rank|-> ...] (one per team slot)";
        if (!Guid.TryParse(a[1], out _)) return $"fileId is not a valid GUID: {a[1]}";
        if (!int.TryParse(a[2], out _)) return $"playId is not an integer: {a[2]}";

        int slots = a.Length - 3;
        var seen = new HashSet<int>();
        for (int i = 3; i < a.Length; i++)
        {
            if (a[i] == "-") continue;
            if (!int.TryParse(a[i], out int rank) || rank < 1 || rank > slots)
                return $"rank must be an integer 1-{slots} or '-': {a[i]}";
            if (!seen.Add(rank))
                return $"rank {rank} is given to more than one team";
        }
        return null;
    }

    // ── Team names ─────────────────────────────────────────────────────────────
    // AES's TeamText/FirstTeamText append the entry seed, " (17)", when the file's Seed Display Setting
    // is Default or Always On, so names would change with a Scheduler display option (some events show
    // seeds, some hide them). Team.GetTeamText(showRegionAbbr: true, showCode: false) is the name with its
    // region abbreviation and never the seed or division: the same text TeamText gives with seeds off.
    // A slot with no team yet falls back to AES's own text ("Winner of ...", "Pending Reseed").

    internal static string TeamName(Play.TeamAssignment ta, Func<string> fallback)
    {
        try
        {
            var team = ta?.DivisionTeamAssignment?.Team;
            if (team != null) return team.GetTeamText(true, false);
        }
        catch { }
        try { return fallback(); } catch { return ""; }
    }

    static string T1(Match m) => TeamName(m.FirstTeam, () => m.FirstTeamText);
    static string T2(Match m) => TeamName(m.SecondTeam, () => m.SecondTeamText);

    // ── Team codes ─────────────────────────────────────────────────────────────
    // AES tells a team from a slot by DivisionTeamAssignment being set (Division.IsFinished uses the same
    // test); slot text alone can't ("Pending Reseed (92)" vs a real club named "1st Alliance"). So every
    // roster entry, match side and final place carries the team's Team.Code, or null while it's a slot.
    // A resolved team never gets null, and no two teams share a code: when Code is blank (a hand-added team)
    // or not a real code (a club that never chose a region on AES gets no USAV team codes, and AES puts
    // "Invalid USAV Region" in Code instead: 17 teams shared it at 2025 AAU Wave 3), the team sends
    // "gaggle:<GaggleID>", AES's own team ID, instead.

    static string TeamCode(Team team)
    {
        if (team == null) return null;
        try
        {
            string code = (team.Code ?? "").Trim();
            if (code != "" && !code.Any(char.IsWhiteSpace) && !_sharedTeamCodes.Contains(code)) return code;
            return $"gaggle:{team.GaggleID}";
        }
        catch { return null; }
    }

    internal static string TeamCode(Play.TeamAssignment ta)
    {
        try { return TeamCode(ta?.DivisionTeamAssignment?.Team); } catch { return null; }
    }

    // The team's club (Team.Club.Name) and its region abbreviation (Club.RegionAbbr, e.g. "GL"), for the
    // public results site's clubs list. Null for a slot, a team with no club, or a blank value.
    internal static Club TeamClub(Play.TeamAssignment ta)
    {
        try { return ta?.DivisionTeamAssignment?.Team?.Club; } catch { return null; }
    }

    internal static string Blank2Null(string s) => string.IsNullOrWhiteSpace(s) ? null : s.Trim();

    // ── Reflection helpers ─────────────────────────────────────────────────
    // Used for properties that are public in source but internal in the binary,
    // or where the decompiler showed a different name than the compiled assembly.

    static T Reflect<T>(object obj, string propName, T fallback = default)
    {
        if (obj == null) return fallback;
        try
        {
            var flags = BindingFlags.Public | BindingFlags.NonPublic | BindingFlags.Instance;
            var val = obj.GetType().GetProperty(propName, flags)?.GetValue(obj)
                   ?? obj.GetType().GetField(propName, flags)?.GetValue(obj);
            return val is T t ? t : fallback;
        }
        catch { return fallback; }
    }

    static string RStr(object obj, string propName) => Reflect<string>(obj, propName, "");
    static int    RInt(object obj, string propName) => Reflect<int>(obj, propName, -1);

    // ── Top-level ──────────────────────────────────────────────────────────

    static string ToJson(SchedulerFile sf)
    {
        var sb = new StringBuilder();
        sb.AppendLine("{");

        // Event
        sb.AppendLine("  \"event\": {");
        sb.AppendLine($"    \"name\":        {S(sf.Event.Name)},");
        sb.AppendLine($"    \"eventId\":     {sf.Event.EventID},");
        sb.AppendLine($"    \"startDate\":   {S(sf.Event.StartDate.ToString("yyyy-MM-dd"))},");
        sb.AppendLine($"    \"endDate\":     {S(sf.Event.EndDate.ToString("yyyy-MM-dd"))},");
        sb.AppendLine($"    \"lastUpdated\": {S(sf.LastUpdatedTimestamp.ToString("o"))},");
        sb.AppendLine($"    \"fileId\":      {S(sf.FileID.ToString())},");
        sb.AppendLine($"    \"manualAddition\": {B(sf.Event.ManualAddition)}");
        sb.AppendLine("  },");

        // Courts
        AppendArray(sb, "courts", sf.Courts,
            c => $"{{\"courtId\": {c.CourtID}, \"name\": {S(c.Name)}}}");

        // Divisions — final place groups (Gold/Silver/Bronze) and their seed resolution.
        // Exploratory addition: Division.FinalPlaces is public, no reflection needed.
        AppendArray(sb, "divisions", sf.Event.Divisions, DivisionJson);

        // Matches
        var matches = sf.Event.Matches
            .Where(m => m.IsScheduled)
            .OrderBy(m => m.ScheduledStartDateTime)
            .ThenBy(m => CourtId(m))
            .ToArray();
        AppendArray(sb, "matches", matches, MatchJson);

        // Pools
        var pools = sf.Event.Plays
            .OfType<Pool>()
            .OrderBy(p => { try { return p.OwningGroup?.OwningRound?.OwningDivision?.CodeAlias ?? ""; } catch { return ""; } })
            .ThenBy(p => p.CompleteShortName ?? "")
            .ToArray();
        AppendArray(sb, "pools", pools, PoolJson);

        // Reseeds (Relay hosting phase 4b): each round with reseeds, from AES's own model (ReseedFeed.cs)
        string reseeds;
        try { reseeds = ReseedFeed.Json(sf); } catch (Exception ex) { Console.Error.WriteLine("reseeds: " + ex.Message); reseeds = "[]"; }
        sb.AppendLine($"  \"reseeds\": {reseeds},");

        // Brackets
        var brackets = sf.Event.Plays
            .OfType<Bracket>()
            .OrderBy(p => { try { return p.OwningGroup?.OwningRound?.OwningDivision?.CodeAlias ?? ""; } catch { return ""; } })
            .ThenBy(p => p.CompleteShortName ?? "")
            .ToArray();
        AppendArrayLast(sb, "brackets", brackets, BracketJson);

        sb.AppendLine("}");
        return sb.ToString();
    }

    // ── Court ID ───────────────────────────────────────────────────────────
    // ScheduledCourtID is internal — get it via reflection, or fall back to
    // looking up the court name from the public ScheduledCourtText property.

    static int CourtId(Match m)
    {
        // Try reflection on internal property first
        int id = RInt(m, "ScheduledCourtID");
        if (id >= 0) return id;

        // Fall back: resolve from court name
        try
        {
            string courtName = m.ScheduledCourtText; // "Court 1" or "No Court"
            if (_courtIdByName.TryGetValue(courtName, out int found)) return found;
        }
        catch { }
        return -1;
    }

    // ── Match ──────────────────────────────────────────────────────────────

    // A match time as the file's clock reads it (the venue's local time, as entered on AES's court grid), with no
    // offset whatever the DateTime's Kind says: an offset would make the monitor convert it.
    static string Wall(DateTime t) => t.ToString("yyyy-MM-ddTHH:mm:ss", CultureInfo.InvariantCulture);

    static string MatchJson(Match m)
    {
        // Division / play info via reflection (internal in binary)
        string divCode  = "", divName = "", playName = "", playType = "";
        int playId = -1;
        try
        {
            var div = m.OwningPlay?.OwningGroup?.OwningRound?.OwningDivision;
            if (div != null)
            {
                divCode = div.CodeAlias ?? "";
                divName = div.DescriptionAlias ?? "";
            }
            if (m.OwningPlay is Bracket tieBracket && tieBracket.IsPlayoff)
            {
                // This match belongs to a pool's own internal tiebreaker bracket
                // (Pool.PlayoffBracket) — attribute it to the owning pool's PlayID
                // instead of the tiebreaker bracket's own separate PlayID, so
                // downstream consumers can group it with the pool's other matches.
                playId = tieBracket.OwningPool.PlayID;
            }
            else
            {
                playId = RInt(m.OwningPlay, "PlayID");
            }
            playName = RStr(m.OwningPlay, "Name");
            if (string.IsNullOrEmpty(playName)) playName = m.OwningPlay?.CompleteShortName ?? "";
            playType = m.OwningPlay is Pool    ? "pool"
                     : m.OwningPlay is Bracket b && (bool)(typeof(Bracket)
                           .GetProperty("IsPlayoff")?.GetValue(b) ?? false) ? "playoff"
                     : m.OwningPlay is Bracket ? "bracket"
                     : "other";
        }
        catch { }

        // Sets — only include sets where both scores were actually entered
        var sets = m.Sets.Where(s => s.FirstTeamScore.HasValue && s.SecondTeamScore.HasValue).ToArray();
        var setsJson = new StringBuilder("[");
        for (int i = 0; i < sets.Length; i++)
        {
            if (i > 0) setsJson.Append(", ");
            setsJson.Append($"{{\"team1\": {sets[i].FirstTeamScore.Value}, " +
                            $"\"team2\": {sets[i].SecondTeamScore.Value}}}");
        }
        setsJson.Append("]");

        var sb = new StringBuilder("{");
        sb.Append($"\"matchId\":      {m.MatchID}, ");
        sb.Append($"\"courtId\":      {CourtId(m)}, ");
        sb.Append($"\"courtName\":    {S(m.ScheduledCourtText)}, ");
        sb.Append($"\"startTime\":    {S(Wall(m.ScheduledStartDateTime))}, ");
        sb.Append($"\"endTime\":      {S(Wall(m.ScheduledEndDateTime))}, ");
        sb.Append($"\"matchLength\":  {m.MatchLength}, ");
        sb.Append($"\"team1\":        {S(T1(m))}, ");
        sb.Append($"\"team2\":        {S(T2(m))}, ");
        sb.Append($"\"team1Code\":    {S(TeamCode(m.FirstTeam))}, ");
        sb.Append($"\"team2Code\":    {S(TeamCode(m.SecondTeam))}, ");
        sb.Append($"\"workTeam\":     {S(TeamName(m.WorkTeam, () => m.WorkTeamText))}, ");
        sb.Append($"\"workTeamNumber\": {m.WorkTeamNumber}, ");
        sb.Append($"\"typeOfWorkTeam\": {S(m.TypeOfWorkTeam.ToString())}, ");
        sb.Append($"\"divisionCode\": {S(divCode)}, ");
        sb.Append($"\"divisionName\": {S(divName)}, ");
        sb.Append($"\"playId\":       {playId}, ");
        sb.Append($"\"playName\":     {S(playName)}, ");
        sb.Append($"\"playType\":     {S(playType)}, ");
        sb.Append($"\"outcome\":      {S(m.TypeOfOutcome.ToString())}, ");
        sb.Append($"\"decided\":      {B(m.TypeOfOutcome != Match.OutcomeType.Undecided)}, ");
        sb.Append($"\"firstTeamWon\": {B(m.FirstTeamWon)}, ");
        sb.Append($"\"scoreText\":    {S(m.ScoreText)}, ");
        sb.Append($"\"sets\":         {setsJson}, ");
        sb.Append($"\"shortName\":    {S(m.CompleteShortName)}, ");
        sb.Append($"\"fullName\":     {S(m.CompleteFullName)}");
        sb.Append("}");
        return sb.ToString();
    }

    // ── Round ordering ─────────────────────────────────────────────────────
    // Round.PreviousRound is public; walking it gives a reliable round order
    // for backward seed-tracing (e.g. gold bracket -> feeder pools) without
    // parsing naming conventions like the "R1"/"R2" prefix in CompleteShortName.

    internal static int RoundIndex(AES.Scheduler.Model.Round round)
    {
        int idx = 0;
        for (var r = round; r?.PreviousRound != null; r = r.PreviousRound) idx++;
        return idx;
    }

    // ── Pool ───────────────────────────────────────────────────────────────

    static string PoolJson(Pool pool)
    {
        string divCode = "", divName = "", poolName = "", shortName = "", fullShortName = "", date = "";
        int roundIndex = -1;
        string roundShortName = "", groupName = "", groupShortName = "";
        int? divisionId = null;
        var courtsJson = new StringBuilder("[");
        try
        {
            var div = pool.OwningGroup?.OwningRound?.OwningDivision;
            if (div != null)
            {
                divCode = div.CodeAlias ?? "";
                divName = div.DescriptionAlias ?? "";
                divisionId = div.EventDivisionAssignmentID;
            }
            var round = pool.OwningGroup?.OwningRound;
            if (round != null)
            {
                roundShortName = round.ShortName ?? "";
                roundIndex = RoundIndex(round);
            }
            groupName = pool.OwningGroup?.FullName ?? "";
            groupShortName = pool.OwningGroup?.ShortName ?? "";
            poolName  = RStr(pool, "FullName");
            if (string.IsNullOrEmpty(poolName)) poolName = pool.CompleteFullName ?? pool.CompleteShortName ?? "";
            shortName = RStr(pool, "ShortName");
            if (string.IsNullOrEmpty(shortName)) shortName = pool.CompleteShortName ?? "";
            // CompleteShortName = Round.ShortName + Group.ShortName + Pool.ShortName,
            // e.g. "R2G1P5" — unlike `shortName` above (bare "P5"), this always includes
            // round/group context, which the dashboard prefers to display.
            fullShortName = pool.CompleteShortName ?? "";

            // Try to read Courts collection directly from the Pool/Play object
            bool gotCourts = false;
            try
            {
                var flags = BindingFlags.Public | BindingFlags.NonPublic | BindingFlags.Instance;
                var courtsVal = pool.GetType().GetProperty("Courts", flags)?.GetValue(pool)
                             ?? pool.GetType().GetField("Courts", flags)?.GetValue(pool);
                if (courtsVal is System.Collections.IEnumerable seq)
                {
                    bool firstC = true;
                    foreach (var c in seq)
                    {
                        if (!firstC) courtsJson.Append(", ");
                        courtsJson.Append($"{{\"courtId\": {RInt(c, "CourtID")}, \"name\": {S(RStr(c, "Name"))}}}");
                        firstC = false;
                        gotCourts = true;
                    }
                }
            }
            catch { }

            // Fall back: derive single court from first scheduled match
            var first = pool.Matches?.FirstOrDefault(m => m.IsScheduled);
            if (first != null)
            {
                date = first.ScheduledStartDateTime.ToString("yyyy-MM-dd");
                if (!gotCourts)
                    courtsJson.Append($"{{\"courtId\": {CourtId(first)}, \"name\": {S(first.ScheduledCourtText ?? "")}}}");
            }
        }
        catch { }
        courtsJson.Append("]");

        List<Standing> standings;
        try { standings = ComputeStandings(pool); }
        catch { standings = new List<Standing>(); }

        // Emit standings in AES's own pool.Teams roster order (the same array
        // used below to build teamAssignments), NOT sorted by any computed or
        // AES-ranked finish position. Sorting by finish position — whether our
        // own win/set-diff/point-diff order, or AES's real FinishRank — makes
        // the array reorder as the pool plays out, which makes pool-flyout rows
        // visibly reshuffle on the dashboard (it writes `teams` straight to the
        // UI with no re-sort of its own). pool.Teams never reorders, so we use
        // it as the stable display order and just attach each team's current
        // computed stats (and its real FinishRank, as a display-only field) by
        // team-name lookup.
        var standingByTeam = new Dictionary<string, Standing>();
        foreach (var st in standings)
            if (!string.IsNullOrEmpty(st.Team)) standingByTeam[st.Team] = st;

        var orderedStandings = new List<Standing>();
        var usedTeams = new HashSet<string>();
        try
        {
            foreach (var ta in pool.Teams)
            {
                string tt;
                try { tt = TeamName(ta, () => ta.TeamText); } catch { continue; }
                if (string.IsNullOrEmpty(tt) || !usedTeams.Add(tt)) continue;
                var st = standingByTeam.TryGetValue(tt, out var found) ? found : new Standing { Team = tt };
                st.FinishRank = ta.FinishRank;
                orderedStandings.Add(st);
            }
        }
        catch { }
        // Any team present in computed standings but not in pool.Teams (shouldn't
        // normally happen) is appended at the end so its stats are never dropped.
        foreach (var st in standings)
            if (!string.IsNullOrEmpty(st.Team) && usedTeams.Add(st.Team))
                orderedStandings.Add(st);
        standings = orderedStandings;

        var sb = new StringBuilder("{");
        sb.Append($"\"poolId\":       {pool.PlayID}, ");
        sb.Append($"\"name\":         {S(poolName)}, ");
        sb.Append($"\"shortName\":    {S(shortName)}, ");
        sb.Append($"\"fullShortName\": {S(fullShortName)}, ");
        sb.Append($"\"divisionCode\": {S(divCode)}, ");
        sb.Append($"\"divisionName\": {S(divName)}, ");
        sb.Append($"\"divisionId\":   {N(divisionId)}, ");
        sb.Append($"\"courts\":       {courtsJson}, ");
        sb.Append($"\"date\":         {S(date)}, ");
        sb.Append($"\"goldSpotsCount\": null, ");
        sb.Append($"\"roundShortName\": {S(roundShortName)}, ");
        sb.Append($"\"roundIndex\":     {roundIndex}, ");
        sb.Append($"\"groupName\":      {S(groupName)}, ");
        sb.Append($"\"groupShortName\": {S(groupShortName)}, ");
        sb.Append($"\"matchFormat\":    {S(pool.MatchDescription)}, ");
        sb.Append($"\"typeOfMatches\":  {S(pool.TypeOfMatches.ToString())}, ");
        sb.Append($"\"setCount\":       {pool.SetCount}, ");
        sb.Append($"\"pointsToWinNormalSet\":   {pool.PointsToWinNormalSet}, ");
        sb.Append($"\"pointsToWinDecidingSet\": {pool.PointsToWinDecidingSet}, ");
        sb.Append("\"standings\": [");
        for (int i = 0; i < standings.Count; i++)
        {
            if (i > 0) sb.Append(", ");
            var st = standings[i];
            sb.Append("{");
            sb.Append($"\"team\": {S(st.Team)}, ");
            sb.Append($"\"wins\": {st.Wins}, ");
            sb.Append($"\"losses\": {st.Losses}, ");
            sb.Append($"\"setsWon\": {st.SetsWon}, ");
            sb.Append($"\"setsLost\": {st.SetsLost}, ");
            sb.Append($"\"ptsFor\": {st.PtsFor}, ");
            sb.Append($"\"ptsAgainst\": {st.PtsAgainst}, ");
            sb.Append($"\"finishRank\": {N(st.FinishRank)}");
            sb.Append("}");
        }
        sb.Append("], ");

        // Exploratory addition: the pool's Play.TeamAssignment seed chain
        // (EntrySeed -> FinishRank -> ExitSeed). Play.Teams is public, no reflection needed.
        sb.Append("\"teamAssignments\": [");
        var poolTeamAssignments = pool.Teams;
        for (int i = 0; i < poolTeamAssignments.Length; i++)
        {
            if (i > 0) sb.Append(", ");
            sb.Append(TeamAssignmentJson(poolTeamAssignments[i]));
        }
        sb.Append("]}");
        return sb.ToString();
    }

    // ── Bracket ────────────────────────────────────────────────────────────
    // Uses Bracket.PlotMatchPositions() — the same method AES uses internally
    // to build the bracket tree — giving us the recursive TopSource/BottomSource
    // structure with X/Y coordinates, matching the public results API format.

    static string BracketJson(Bracket bracket)
    {
        string divCode = "", divName = "", bracketName = "", bracketShortName = "", notes = "";
        bool isPlayoff = false;
        int roundIndex = -1;
        string roundShortName = "", groupName = "", groupShortName = "";
        try
        {
            var div  = bracket.OwningGroup?.OwningRound?.OwningDivision;
            divCode  = div?.CodeAlias ?? "";
            divName  = div?.DescriptionAlias ?? "";
            // Bracket (a Play subclass, same as Pool) exposes bare FullName/ShortName
            // reflection properties distinct from the round-prefixed CompleteFullName/
            // CompleteShortName — e.g. FullName "Championship Division" vs CompleteFullName
            // "Round 4 Championship Division"; ShortName "Gold" vs CompleteShortName "R4Gold".
            // Previously this reflected a nonexistent "Name" property (always fell back to
            // CompleteShortName), so "name" and "shortName" were both wrongly emitting the
            // round-prefixed "R4Gold" instead of the bare "Championship Division"/"Gold".
            bracketName = RStr(bracket, "FullName");
            if (string.IsNullOrEmpty(bracketName)) bracketName = bracket.CompleteFullName ?? "";
            bracketShortName = RStr(bracket, "ShortName");
            if (string.IsNullOrEmpty(bracketShortName)) bracketShortName = bracket.CompleteShortName ?? "";
            isPlayoff = bracket.IsPlayoff;
            notes     = bracket.Notes ?? "";
            var round = bracket.OwningGroup?.OwningRound;
            if (round != null)
            {
                roundShortName = round.ShortName ?? "";
                roundIndex = RoundIndex(round);
            }
            groupName = bracket.OwningGroup?.FullName ?? "";
            groupShortName = bracket.OwningGroup?.ShortName ?? "";
        }
        catch { }

        // Build the bracket tree using AES's own layout engine
        List<Bracket.MatchPlacement> placements = null;
        try { placements = bracket.PlotMatchPositions(); }
        catch { }

        // Find root nodes — those not referenced as TopSource or BottomSource by any other
        string rootsJson = "[]";
        if (placements != null && placements.Count > 0)
        {
            var referenced = new HashSet<Bracket.MatchPlacement>(
                placements.Where(p => p.TopSource    != null).Select(p => p.TopSource)
                .Concat(placements.Where(p => p.BottomSource != null).Select(p => p.BottomSource))
            );
            var roots = placements.Where(p => !referenced.Contains(p)).ToList();

            var rSb = new StringBuilder("[");
            for (int i = 0; i < roots.Count; i++)
            {
                if (i > 0) rSb.Append(", ");
                rSb.Append(MatchPlacementJson(roots[i], new HashSet<int>()));
            }
            rSb.Append("]");
            rootsJson = rSb.ToString();
        }

        var sb = new StringBuilder("{");
        sb.Append($"\"bracketId\":    {bracket.PlayID}, ");
        sb.Append($"\"name\":         {S(bracketName)}, ");
        sb.Append($"\"shortName\":    {S(bracketShortName)}, ");
        sb.Append($"\"fullName\":     {S(bracket.CompleteFullName)}, ");
        sb.Append($"\"fullShortName\": {S(bracket.CompleteShortName)}, ");
        sb.Append($"\"divisionCode\": {S(divCode)}, ");
        sb.Append($"\"divisionName\": {S(divName)}, ");
        sb.Append($"\"isPlayoff\":    {B(isPlayoff)}, ");
        sb.Append($"\"notes\":        {S(notes)}, ");
        sb.Append($"\"roundShortName\": {S(roundShortName)}, ");
        sb.Append($"\"roundIndex\":     {roundIndex}, ");
        sb.Append($"\"groupName\":      {S(groupName)}, ");
        sb.Append($"\"groupShortName\": {S(groupShortName)}, ");
        sb.Append($"\"matchFormat\":    {S(bracket.MatchDescription)}, ");
        sb.Append($"\"typeOfMatches\":  {S(bracket.TypeOfMatches.ToString())}, ");
        sb.Append($"\"setCount\":       {bracket.SetCount}, ");
        sb.Append($"\"pointsToWinNormalSet\":   {bracket.PointsToWinNormalSet}, ");
        sb.Append($"\"pointsToWinDecidingSet\": {bracket.PointsToWinDecidingSet}, ");
        sb.Append($"\"matchCount\":   {bracket.Matches.Length}, ");
        sb.Append($"\"decided\":      {bracket.Matches.Count(m => m.TypeOfOutcome != Match.OutcomeType.Undecided)}, ");
        sb.Append($"\"roots\": {rootsJson}, ");
        sb.Append($"\"matches\": {BracketMatchesJson(bracket)}, ");

        // Exploratory addition: the bracket's Play.TeamAssignment seed chain
        // (EntrySeed -> FinishRank -> ExitSeed). Play.Teams is public, no reflection needed.
        sb.Append("\"teamAssignments\": [");
        var bracketTeamAssignments = bracket.Teams;
        for (int i = 0; i < bracketTeamAssignments.Length; i++)
        {
            if (i > 0) sb.Append(", ");
            sb.Append(TeamAssignmentJson(bracketTeamAssignments[i]));
        }
        sb.Append("]");
        sb.Append("}");
        return sb.ToString();
    }

    // Every match in Bracket.Matches (the final's tree, a reversed 3rd-place root, bare consolation matches,
    // crossovers, an if-necessary match) with its two bracket lines as AES stores them (0-based, in order) and
    // its two sides as the reseed feed writes them. Relay ranks bracket finishes from these the way
    // Bracket.SuggestedFinishOrder does, and only when every match is here.
    static string BracketMatchesJson(Bracket bracket)
    {
        var parts = new List<string>();
        foreach (var m in bracket.Matches)
        {
            try
            {
                parts.Add($"{{\"matchId\": {m.MatchID}, \"lines\": [{m.FirstTeamNumber}, {m.SecondTeamNumber}], " +
                    $"\"a\": {ReseedFeed.Side(m.FirstTypeOfCompetingTeam, m.FirstTeamNumber, m.FirstTeamSourceMatch)}, " +
                    $"\"b\": {ReseedFeed.Side(m.SecondTypeOfCompetingTeam, m.SecondTeamNumber, m.SecondTeamSourceMatch)}}}");
            }
            catch { }
        }
        return "[" + string.Join(", ", parts) + "]";
    }

    // ── Team assignment (seed chain) ──────────────────────────────────────
    // Play.TeamAssignment: EntrySeed -> FinishRank (in this play) -> ExitSeed
    // (becomes next round's EntrySeed). Shared by pools and brackets.

    static string TeamAssignmentJson(Play.TeamAssignment ta)
    {
        string team = "";
        try { team = TeamName(ta, () => ta.TeamText); } catch { }

        var sb = new StringBuilder("{");
        sb.Append($"\"teamNumber\": {ta.TeamNumber}, ");
        sb.Append($"\"entrySeed\":  {N(ta.EntrySeed)}, ");
        sb.Append($"\"finishRank\": {N(ta.FinishRank)}, ");
        sb.Append($"\"reseedSeed\": {N(ta.ReseedSeed)}, ");
        sb.Append($"\"exitSeed\":   {N(ta.ExitSeed)}, ");
        sb.Append($"\"teamCode\":   {S(TeamCode(ta))}, ");
        var club = TeamClub(ta);
        sb.Append($"\"club\":       {S(Blank2Null(club?.Name))}, ");
        sb.Append($"\"clubRegion\": {S(Blank2Null(club?.RegionAbbr))}, ");
        AppendNextMatchFields(sb, ta);
        sb.Append($"\"team\":       {S(team)}");
        sb.Append("}");
        return sb.ToString();
    }

    // Where this slot's finishing position goes next, as AES's own pool sheet prints it ("Future Matches,
    // based on how you finish your current schedule", PoolSheetReportControl iterating Play.SortedTeams).
    // A slot stands for the finishing position equal to its entry-seed rank (EntrySeedRank), not for the
    // team in it: NextCompetingMatch / NextWorkTeamMatch / NextPendingReseed already look up whichever
    // team holds that position (FinishRank == EntrySeedRank) and fall back to the entry seed before
    // finishes are set. positionExitSeed is that position's seed into the next round, the entry seed of the
    // slot it fills there (the dashboard pairs a placeholder with its source by it); null while a reseed
    // is pending. Not `exitSeed`, which stays the team's own (the dashboard's "pool finalized" signal).
    // All five are always sent, null (false) where AES has none: the last play has no next match.
    static void AppendNextMatchFields(StringBuilder sb, Play.TeamAssignment ta)
    {
        int? position = null, positionExitSeed = null, nextMatchId = null, nextWorkMatchId = null;
        bool pendingReseed = false;
        try { position = ta.EntrySeedRank; } catch { }
        try { nextMatchId = ta.NextCompetingMatch?.MatchID; } catch { }
        try { nextWorkMatchId = ta.NextWorkTeamMatch?.MatchID; } catch { }
        try { pendingReseed = ta.NextPendingReseed; } catch { }
        try
        {
            if (position.HasValue)
            {
                var holder = ta.OwningPlay.Teams.FirstOrDefault(t => t.FinishRank == position);
                if (holder != null) positionExitSeed = holder.ExitSeed;
                else if (!ta.RankWillBeReseeded) positionExitSeed = ta.EntrySeed;
            }
        }
        catch { }
        sb.Append($"\"position\":         {N(position)}, ");
        sb.Append($"\"positionExitSeed\": {N(positionExitSeed)}, ");
        sb.Append($"\"nextMatchId\":      {N(nextMatchId)}, ");
        sb.Append($"\"nextWorkMatchId\":  {N(nextWorkMatchId)}, ");
        sb.Append($"\"nextPendingReseed\": {B(pendingReseed)}, ");
    }

    // ── Division ───────────────────────────────────────────────────────────
    // Division.FinalPlaces: flat, director-assigned list of (GroupName, Seed)
    // entries. Count of entries where GroupName == "Gold" is the gold-bracket
    // advancement count — see WRITE_BACK_EDITOR_SCOPING.md for context.

    // A resolved place's team is named the same way as everywhere else (TeamName: no seed suffix, which
    // FinalPlace.TeamText adds under the Seed Display Setting); a slot keeps AES's TeamText ("Winner of ...").

    static string DivisionJson(Division div)
    {
        var sb = new StringBuilder("{");
        sb.Append($"\"divisionCode\": {S(div.CodeAlias)}, ");
        sb.Append($"\"divisionName\": {S(div.DescriptionAlias)}, ");
        sb.Append($"\"divisionId\":   {div.EventDivisionAssignmentID}, ");
        sb.Append("\"finalPlaces\": [");
        var finalPlaces = div.FinalPlaces;
        for (int i = 0; i < finalPlaces.Length; i++)
        {
            if (i > 0) sb.Append(", ");
            var fp = finalPlaces[i];
            Team resolved = null;
            try { resolved = fp.DivisionTeamAssignment?.Team; } catch { }
            string team = "";
            try { team = resolved != null ? resolved.GetTeamText(true, false) : fp.TeamText; } catch { }

            sb.Append("{");
            sb.Append($"\"absoluteRank\": {fp.AbsoluteRank}, ");
            sb.Append($"\"groupName\":    {S(fp.GroupName)}, ");
            sb.Append($"\"groupRank\":    {fp.GroupRank}, ");
            sb.Append($"\"overallRank\":  {fp.OverallRank}, ");
            sb.Append($"\"seed\":         {N(fp.Seed)}, ");
            sb.Append($"\"teamCode\":     {S(TeamCode(resolved))}, ");
            sb.Append($"\"team\":         {S(team)}");
            sb.Append("}");
        }
        sb.Append("]}");
        return sb.ToString();
    }

    static string MatchPlacementJson(Bracket.MatchPlacement mp, HashSet<int> visited)
    {
        if (mp?.Match == null) return "null";
        if (!visited.Add(mp.Match.MatchID)) return "null";

        var m = mp.Match;

        // 1-based position in the owning bracket's match list: AES's own scoresheet prints this as
        // "Match #N" (ScoreSheetReportControl: owningPlay.Matches.IndexOf(m) + 1). 0 = unknown.
        int number = 0;
        try { number = Array.IndexOf(m.OwningPlay.Matches, m) + 1; } catch { }

        // Include all set slots so renderer knows max sets
        var allSets = m.Sets;
        var setsJson = new StringBuilder("[");
        for (int i = 0; i < allSets.Length; i++)
        {
            if (i > 0) setsJson.Append(", ");
            setsJson.Append($"{{\"team1\": {N(allSets[i].FirstTeamScore)}, " +
                            $"\"team2\": {N(allSets[i].SecondTeamScore)}}}");
        }
        setsJson.Append("]");

        // Recurse — copy visited so sibling branches don't block each other
        string topSrc = mp.TopSource    != null
            ? MatchPlacementJson(mp.TopSource,    new HashSet<int>(visited)) : "null";
        string botSrc = mp.BottomSource != null
            ? MatchPlacementJson(mp.BottomSource, new HashSet<int>(visited)) : "null";

        var sb = new StringBuilder("{");
        sb.Append($"\"x\":            {mp.X?.ToString("F1") ?? "null"}, ");
        sb.Append($"\"y\":            {mp.Y?.ToString("F1") ?? "null"}, ");
        sb.Append($"\"reversed\":     {B(mp.Reversed)}, ");
        sb.Append($"\"doubleCapped\": {B(mp.DoubleCapped)}, ");
        sb.Append("\"match\": {");
        sb.Append($"\"matchId\":      {m.MatchID}, ");
        sb.Append($"\"number\":       {number}, ");
        sb.Append($"\"shortName\":    {S(m.CompleteShortName)}, ");
        sb.Append($"\"fullName\":     {S(m.CompleteFullName)}, ");
        sb.Append($"\"team1\":        {S(T1(m))}, ");
        sb.Append($"\"team2\":        {S(T2(m))}, ");
        sb.Append($"\"courtId\":      {CourtId(m)}, ");
        sb.Append($"\"courtName\":    {S(m.ScheduledCourtText)}, ");
        sb.Append($"\"startTime\":    {S(Wall(m.ScheduledStartDateTime))}, ");
        sb.Append($"\"endTime\":      {S(Wall(m.ScheduledEndDateTime))}, ");
        sb.Append($"\"outcome\":      {S(m.TypeOfOutcome.ToString())}, ");
        sb.Append($"\"decided\":      {B(m.TypeOfOutcome != Match.OutcomeType.Undecided)}, ");
        sb.Append($"\"firstTeamWon\": {B(m.FirstTeamWon)}, ");
        sb.Append($"\"scoreText\":    {S(m.ScoreText)}, ");
        sb.Append($"\"sets\":         {setsJson}");
        sb.Append("}, ");
        sb.Append($"\"topSource\":    {topSrc}, ");
        sb.Append($"\"bottomSource\": {botSrc}");
        sb.Append("}");
        return sb.ToString();
    }

    // ── Standings ──────────────────────────────────────────────────────────

    class Standing
    {
        public string Team;
        public int Wins, Losses, SetsWon, SetsLost, PtsFor, PtsAgainst;
        public int? FinishRank;
    }

    static List<Standing> ComputeStandings(Pool pool)
    {
        var wins = new Dictionary<string, int>();
        var losses = new Dictionary<string, int>();
        var sw = new Dictionary<string, int>();
        var sl = new Dictionary<string, int>();
        var pf = new Dictionary<string, int>();
        var pa = new Dictionary<string, int>();

        void Inc(Dictionary<string, int> d, string k, int by = 1)
        {
            if (!d.ContainsKey(k)) d[k] = 0;
            d[k] += by;
        }

        // Every team scheduled into the pool should appear in standings (with a
        // 0-0 record) even before it has played — not just teams with a decided
        // win/loss — so the roster doesn't shrink/disappear mid-pool-play.
        var teams = new List<string>();
        var seenTeams = new HashSet<string>();
        void Reg(string t) { if (!string.IsNullOrEmpty(t) && seenTeams.Add(t)) teams.Add(t); }

        var allMatches = (pool.Matches ?? new Match[0])
            .Where(m => !string.IsNullOrEmpty(T1(m)) && !string.IsNullOrEmpty(T2(m)))
            .ToArray();

        // Pool.Matches concatenates the pool's own round-robin matches with any
        // matches from its internal tiebreaker bracket (Pool.PlayoffBracket) —
        // used to resolve 2-3 way ties via head-to-head mini-bracket play, not
        // to be confused with a division's actual playoff/gold bracket. Those
        // tiebreaker matches must NOT count toward standings. IsFromPlayoffBracket
        // identifies them exactly (same filter AES's own Play.TeamStats and
        // Division.TeamStats use internally), instead of inferring by count.
        var regularMatches = allMatches.Where(m => !m.IsFromPlayoffBracket).ToArray();

        // Register roster candidates from regular matches only. A playoff/tiebreaker
        // match whose source isn't decided yet has a placeholder FirstTeamText/
        // SecondTeamText like "Winner of Match 1" — registering that (via allMatches)
        // used to leak into `teams`/`standings`, and since it's not a name in
        // pool.Teams either, PoolJson()'s "team present in standings but not in
        // pool.Teams" fallback re-appended it as a bogus all-zero standings row.
        foreach (var m in regularMatches) { Reg(T1(m)); Reg(T2(m)); }

        foreach (var m in regularMatches)
        {
            string t1 = T1(m), t2 = T2(m);

            if (m.TypeOfOutcome == Match.OutcomeType.Undecided) continue;

            if (m.FirstTeamWon)  { Inc(wins, t1); Inc(losses, t2); }
            if (m.SecondTeamWon) { Inc(wins, t2); Inc(losses, t1); }

            foreach (var s in m.Sets)
            {
                int? s1 = s.FirstTeamScore, s2 = s.SecondTeamScore;
                if (!s1.HasValue || !s2.HasValue) continue;
                Inc(pf, t1, s1.Value); Inc(pa, t1, s2.Value);
                Inc(pf, t2, s2.Value); Inc(pa, t2, s1.Value);
                if (s1 > s2) { Inc(sw, t1); Inc(sl, t2); }
                else if (s2 > s1) { Inc(sw, t2); Inc(sl, t1); }
            }
        }

        int G(Dictionary<string, int> d, string k) => d.TryGetValue(k, out var v) ? v : 0;

        // This win/set-diff/point-diff order is discarded by PoolJson() — it only
        // uses this list to look up each team's computed stats by name, then
        // re-emits them in AES's own pool.Teams roster order (stable across
        // snapshots), attaching AES's real FinishRank per-team as a display field.
        return teams
            .Select(t => new Standing { Team=t, Wins=G(wins,t), Losses=G(losses,t),
                                      SetsWon=G(sw,t), SetsLost=G(sl,t), PtsFor=G(pf,t), PtsAgainst=G(pa,t) })
            .OrderByDescending(s => s.Wins)
            .ThenByDescending(s => s.SetsWon - s.SetsLost)
            .ThenByDescending(s => s.PtsFor - s.PtsAgainst)
            .ToList();
    }

    // ── JSON primitives ────────────────────────────────────────────────────

    internal static string S(string s) => s == null ? "null"
        : "\"" + s.Replace("\\","\\\\").Replace("\"","\\\"")
                  .Replace("\r","").Replace("\n"," ") + "\"";
    internal static string N(int? n) => n.HasValue ? n.Value.ToString() : "null";
    internal static string B(bool b) => b ? "true" : "false";

    static void AppendArray<T>(StringBuilder sb, string key,
        IEnumerable<T> items, Func<T,string> toJson)
    {
        sb.Append($"  \"{key}\": [");
        bool first = true;
        foreach (var item in items)
        {
            if (!first) sb.Append(", ");
            sb.Append(toJson(item));
            first = false;
        }
        sb.AppendLine("],");
    }

    static void AppendArrayLast<T>(StringBuilder sb, string key,
        IEnumerable<T> items, Func<T,string> toJson)
    {
        sb.Append($"  \"{key}\": [");
        bool first = true;
        foreach (var item in items)
        {
            if (!first) sb.Append(", ");
            sb.Append(toJson(item));
            first = false;
        }
        sb.AppendLine("]");
    }
}