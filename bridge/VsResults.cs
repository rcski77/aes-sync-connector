/*
 * VsResults.cs  —  VolleyStation finished results from AES's sync service, without the Scheduler
 *
 *   AESBridge.exe --vs-results-json            (Relay Sync, JSON on stdin)
 *   AESBridge.exe --vs-results-file <raw.json> (tests: the same output line from a recorded server answer)
 *
 * What the Scheduler's Network screen does for an event whose VolleyStation integration is on
 * (NetworkControl: UpdateInterface asks RequestEventVolleystationIntegration on file open; Sync Scores /
 * Auto Sync Scores sends GetVolleyStationMatchResults every 3 minutes), over the same connection class
 * and sign-in the publisher uses (Publish.cs):
 *   1. Open syncservice.advancedeventsystems.com:18743 with "SyncService Protocol v3.1"
 *   2. AuthenticationCommit             string[] { email, password }
 *   3. RequestEventVolleystationIntegration  (object) eventId    -> EventVolleystationIntegration (bool) | ...Denied | ...Failed
 *      (only when "checkIntegration" is true; Relay Sync asks once per hosting start)
 *   4. GetVolleyStationMatchResults     (object) eventId    -> VolleyStationMatchResult (a JSON list of
 *      VolleyStationMatchResultsDto) | ...Denied | ...Failed
 * The JSON is read with AES's own Newtonsoft and DTO types, exactly as the Scheduler reads it. Nothing is written
 * to any .vsf: Relay Sync decides what to apply and applies it through --host-apply.
 *
 * stdin, ONE JSON object (never the command line or the environment):
 *   {"email": "...", "password": "...", "eventId": 12345, "checkIntegration": true, "pull": true,
 *    "rawFile": "<optional path: the server's JSON as received, for recording test data>"}
 * stdout, ONE JSON line that never holds the credentials:
 *   {"ok": bool, "result": "<word>", "integration": true|false|null, "count": N, "results": [...], "detail": "..."}
 *   result: results | integration_off | sign_in_invalid | sign_in_failed | integration_denied | integration_failed |
 *           results_denied | results_failed | bad_answer | bad_command | connection_closed | no_answer |
 *           connect_failed | version_refused | bad_input | error
 *   each result: {"matchResultId", "matchId", "eventId", "firstTeamId", "firstTeamName", "secondTeamId",
 *                 "secondTeamName", "outcome" (AES's Match.OutcomeType name), "sets": [[score, oppositeScore], ...]
 *                 (by OrderIndex; "orders" lists the OrderIndex of each), "updatedDate" (ISO 8601 or null)}
 * Exit 0 whatever the result; 2 for bad arguments.
 */

using System;
using System.Collections.Concurrent;
using System.Collections.Generic;
using System.Globalization;
using System.IO;
using System.Linq;
using System.Text;
using System.Web.Script.Serialization;
using AES.Scheduler.Shared.Models;
using Colib.Util;

static class VsResults
{
    const string Host = "syncservice.advancedeventsystems.com";
    const int Port = 18743;
    const string ProtocolPassword = "SyncService Protocol v3.1";

    // SchedulerNetCommand values (Colib.Util.SchedulerNetCommand)
    const int ReceivedBadCommand = 256;
    const int AuthenticationCommit = 8192, AuthenticationValid = 8208, AuthenticationFailed = 8224, AuthenticationInvalid = 8225;
    const int RequestEventVolleystationIntegration = 8721, EventVolleystationIntegration = 8722,
              EventVolleystationIntegrationDenied = 8723, EventVolleystationIntegrationFailed = 8724;
    const int GetVolleyStationMatchResults = 16912, VolleyStationMatchResult = 16913,
              VolleyStationMatchResultDenied = 16914, VolleyStationMatchResultFailed = 16915;

    // --vs-results-file <raw.json>: the same reading and output line from a recorded (or hand-made) server answer.
    // No network. For tests of Relay Sync's apply rules.
    public static int RunFile(string[] args)
    {
        if (args.Length != 1 || !File.Exists(args[0])) { Console.Error.WriteLine("Usage: --vs-results-file <raw.json>"); return 2; }
        List<VolleyStationMatchResultsDto> list;
        try
        {
            list = Newtonsoft.Json.JsonConvert.DeserializeObject<List<VolleyStationMatchResultsDto>>(File.ReadAllText(args[0]))
                   ?? new List<VolleyStationMatchResultsDto>();
        }
        catch (Exception ex)
        {
            Console.WriteLine(Line(false, "bad_answer", true, null, "the results couldn't be read: " + ex.GetType().Name));
            return 0;
        }
        Console.WriteLine(Line(true, "results", true, list, null));
        return 0;
    }

    // --score-times <file.vsf>: each match's id and LastScoreDateTimeEntered as JSON lines (tests and checks of the
    // finish times phase 5 writes; no names). No network, nothing written.
    public static int RunScoreTimes(string[] args)
    {
        if (args.Length != 1 || !File.Exists(args[0])) { Console.Error.WriteLine("Usage: --score-times <file.vsf>"); return 2; }
        TextWriter stdout = Console.Out;
        AES.Scheduler.Model.SchedulerFile sf;
        Console.SetOut(TextWriter.Null);
        try { sf = HostBatch.LoadChecked(File.ReadAllBytes(args[0]), Path.GetFileName(args[0])); }
        finally { Console.SetOut(stdout); }
        if (sf == null) return 1;
        foreach (AES.Scheduler.Model.Match m in sf.Event.Matches)
            stdout.WriteLine("{\"matchId\": " + m.MatchID + ", \"lastScoreDateTimeEntered\": " + Q(m.LastScoreDateTimeEntered) + "}");
        return 0;
    }

    public static int RunJson(string[] args)
    {
        if (args.Length != 0) { Console.Error.WriteLine("Usage: --vs-results-json  (reads one JSON object on stdin)"); return 2; }
        Dictionary<string, object> input = null;
        try
        {
            string text;
            using (var r = new StreamReader(Console.OpenStandardInput(), new UTF8Encoding(false))) text = r.ReadToEnd();
            input = new JavaScriptSerializer().Deserialize<Dictionary<string, object>>(text);
        }
        catch { }
        if (input == null) { Console.WriteLine(Line(false, "bad_input", null, null, "stdin is not a JSON object")); return 0; }

        string Str(string k) => input.TryGetValue(k, out object v) ? v as string : null;
        bool Flag(string k, bool dflt) => input.TryGetValue(k, out object v) && v is bool b ? b : dflt;
        string email = Str("email")?.Trim(), password = Str("password"), rawFile = Str("rawFile");
        int eventId = input.TryGetValue("eventId", out object e) && e is int id ? id : 0;
        bool check = Flag("checkIntegration", true), pull = Flag("pull", true);
        input = null;
        if (string.IsNullOrEmpty(email) || string.IsNullOrEmpty(password) || eventId <= 0 || (!check && !pull))
        {
            Console.WriteLine(Line(false, "bad_input", null, null, "needs an email, a password, an eventId above 0, and something to do"));
            return 0;
        }

        string result = Session(email, password, eventId, check, pull, rawFile, out bool? integration,
                                out List<VolleyStationMatchResultsDto> list, out string detail);
        email = null; password = null;
        Console.WriteLine(Line(result == "results" || result == "integration_off" || (result == "integration_on"),
                               result, integration, list, detail));
        return 0;
    }

    static string Session(string email, string password, int eventId, bool check, bool pull, string rawFile,
                          out bool? integration, out List<VolleyStationMatchResultsDto> list, out string detail)
    {
        integration = null; list = null; detail = null;
        var replies = new BlockingCollection<KeyValuePair<int, object>>();
        var nc = new NetConnection();
        nc.OnDataReceived += (c, cmd, type, data) => replies.Add(new KeyValuePair<int, object>(cmd, data));
        nc.OnConnectionLost += c => replies.Add(new KeyValuePair<int, object>(-1, null));
        try
        {
            if (!nc.Open(Host, Port, ProtocolPassword)) return "connect_failed";
            nc.StartReceiveThread();
            nc.SendCommand(AuthenticationCommit, (object)new string[] { email, password });

            // 1. the sign-in
            string step = Await(replies, 30, out int cmd, out object data,
                AuthenticationValid, AuthenticationInvalid, AuthenticationFailed);
            if (step != null) return step;
            if (cmd == AuthenticationInvalid) return "sign_in_invalid";
            if (cmd == AuthenticationFailed) return "sign_in_failed";

            // 2. is the event's VolleyStation integration on?
            if (check)
            {
                nc.SendCommand(RequestEventVolleystationIntegration, (object)eventId);
                step = Await(replies, 30, out cmd, out data,
                    EventVolleystationIntegration, EventVolleystationIntegrationDenied, EventVolleystationIntegrationFailed);
                if (step != null) return step;
                if (cmd == EventVolleystationIntegrationDenied) { integration = false; return "integration_denied"; }
                if (cmd == EventVolleystationIntegrationFailed) return "integration_failed";
                integration = data is bool on && on;
                if (integration == false) return "integration_off";
                if (!pull) return "integration_on";
            }

            // 3. the finished results
            nc.SendCommand(GetVolleyStationMatchResults, (object)eventId);
            step = Await(replies, 90, out cmd, out data,
                VolleyStationMatchResult, VolleyStationMatchResultDenied, VolleyStationMatchResultFailed);
            if (step != null) return step;
            if (cmd == VolleyStationMatchResultDenied) return "results_denied";
            if (cmd == VolleyStationMatchResultFailed) return "results_failed";
            string json = data?.ToString() ?? "";
            if (!string.IsNullOrEmpty(rawFile))
            {
                try { File.WriteAllText(rawFile, json, new UTF8Encoding(false)); }
                catch (Exception ex) { detail = "raw file not written: " + ex.GetType().Name; }
            }
            try
            {
                // As NetworkControl's VolleyStationMatchResult case: AES's own Newtonsoft and DTO.
                list = Newtonsoft.Json.JsonConvert.DeserializeObject<List<VolleyStationMatchResultsDto>>(json)
                       ?? new List<VolleyStationMatchResultsDto>();
            }
            catch (Exception ex)
            {
                detail = "the results couldn't be read: " + ex.GetType().Name;
                return "bad_answer";
            }
            return "results";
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

    // Waits for one of `wanted` (other replies the service volunteers are skipped). Returns null with cmd/data set,
    // or a failure word.
    static string Await(BlockingCollection<KeyValuePair<int, object>> replies, int seconds, out int cmd, out object data,
                        params int[] wanted)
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

    static string Line(bool ok, string result, bool? integration, List<VolleyStationMatchResultsDto> list, string detail)
    {
        var sb = new StringBuilder("{\"ok\": ").Append(ok ? "true" : "false")
            .Append(", \"result\": ").Append(Q(result))
            .Append(", \"integration\": ").Append(integration == null ? "null" : integration.Value ? "true" : "false");
        if (list != null)
        {
            sb.Append(", \"count\": ").Append(list.Count).Append(", \"results\": [");
            bool first = true;
            foreach (VolleyStationMatchResultsDto r in list)
            {
                if (r == null) continue;
                if (!first) sb.Append(", ");
                first = false;
                var sets = (r.ScoreSets ?? Enumerable.Empty<ScoreSet>()).Where(s => s != null).OrderBy(s => s.OrderIndex).ToList();
                sb.Append("{\"matchResultId\": ").Append(r.MatchResultId)
                  .Append(", \"matchId\": ").Append(r.MatchId)
                  .Append(", \"eventId\": ").Append(r.EventId)
                  .Append(", \"firstTeamId\": ").Append(r.FirstTeamId)
                  .Append(", \"firstTeamName\": ").Append(Q(r.FirstTeamName))
                  .Append(", \"secondTeamId\": ").Append(r.SecondTeamId)
                  .Append(", \"secondTeamName\": ").Append(Q(r.SecondTeamName))
                  .Append(", \"outcome\": ").Append(Q(r.MatchOutcomeType.ToString()))
                  .Append(", \"sets\": [").Append(string.Join(", ", sets.Select(s => $"[{s.Score}, {s.OppositeScore}]"))).Append(']')
                  .Append(", \"orders\": [").Append(string.Join(", ", sets.Select(s => s.OrderIndex.ToString(CultureInfo.InvariantCulture)))).Append(']')
                  .Append(", \"updatedDate\": ").Append(r.UpdatedDate == null ? "null" : Q(IsoDate(r.UpdatedDate.Value)))
                  .Append('}');
            }
            sb.Append(']');
        }
        if (detail != null) sb.Append(", \"detail\": ").Append(Q(detail));
        return sb.Append('}').ToString();
    }

    // "o" keeps what the server said: a Z for UTC, an offset for local, nothing for an unspecified time.
    static string IsoDate(DateTime d) => d.ToString("o", CultureInfo.InvariantCulture);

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
