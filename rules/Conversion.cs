using Newtonsoft.Json;
using osu.Game.Beatmaps;
using osu.Game.Beatmaps.Legacy;
using osu.Game.IO.Legacy;
using osu.Game.Online.API;
using osu.Game.Online.API.Requests.Responses;
using osu.Game.Replays;
using osu.Game.Replays.Legacy;
using osu.Game.Rulesets;
using osu.Game.Rulesets.Mods;
using osu.Game.Rulesets.Scoring;
using osu.Game.Scoring;
using osu.Game.Scoring.Legacy;

namespace Tsg.Rules;

public class ConversionRequest
{
    [JsonProperty("osu")] public byte[] Osu = Array.Empty<byte>();
    [JsonProperty("md5")] public string Md5 = "";
    [JsonProperty("beatmap_id")] public int BeatmapId;
    [JsonProperty("ruleset_id")] public int RulesetId;
    [JsonProperty("user_id")] public int UserId;
    [JsonProperty("username")] public string Username = "";
    [JsonProperty("ended_at")] public DateTimeOffset EndedAt;
    [JsonProperty("mods")] public APIMod[] Mods = Array.Empty<APIMod>();
    [JsonProperty("statistics")] public Dictionary<HitResult, int> Statistics = new Dictionary<HitResult, int>();
    [JsonProperty("maximum_statistics")] public Dictionary<HitResult, int> MaximumStatistics = new Dictionary<HitResult, int>();
    [JsonProperty("total_score")] public long TotalScore;
    [JsonProperty("total_score_without_mods")] public long? TotalScoreWithoutMods;
    [JsonProperty("max_combo")] public int MaxCombo;
    [JsonProperty("accuracy")] public double Accuracy;
    [JsonProperty("passed")] public bool Passed = true;
    [JsonProperty("pauses")] public int[] Pauses = Array.Empty<int>();

    /// <summary>[time, x, y, buttons], x and y may be null.</summary>
    [JsonProperty("frames")] public double?[][] Frames = Array.Empty<double?[]>();

    /// <summary>Running totals of the client, in the order they came.</summary>
    [JsonProperty("packets")] public Packet[] Packets = Array.Empty<Packet>();

    /// <summary>Read from a file, so there are no packets.</summary>
    [JsonIgnore] public bool FromFile;

    [JsonIgnore] public string Client = "tsg";

    public class Packet
    {
        [JsonProperty("time")] public double Time;
        [JsonProperty("combo")] public int Combo;
        [JsonProperty("statistics")] public Dictionary<HitResult, int> Statistics = new Dictionary<HitResult, int>();
    }
}

public class ConversionResult
{
    /// <summary>Why the play cannot go to the rankings, null when it can.</summary>
    [JsonProperty("refused")] public string? Refused;

    /// <summary>Whether all mods count. Plays with any others are saved too, without pp and leaderboards.</summary>
    [JsonProperty("ranked")] public bool Ranked = true;

    /// <summary>Speed of Double Time or Half Time when it is not the usual one.</summary>
    [JsonProperty("speed")] public double? Speed;

    [JsonProperty("score")] public long Score;
    [JsonProperty("mods")] public int Mods;
    [JsonProperty("classic")] public bool Classic;
    [JsonProperty("n300")] public int N300;
    [JsonProperty("n100")] public int N100;
    [JsonProperty("n50")] public int N50;
    [JsonProperty("ngeki")] public int Geki;
    [JsonProperty("nkatu")] public int Katu;
    [JsonProperty("nmiss")] public int Miss;
    [JsonProperty("max_combo")] public int MaxCombo;
    [JsonProperty("perfect")] public bool Perfect;
    [JsonProperty("grade")] public string Grade = "D";

    /// <summary>Packets in which the order of hits was a guess.</summary>
    [JsonProperty("guessed")] public int Guessed;

    /// <summary>Only for a file: what the play looks like, since nobody sent it next to the replay.</summary>
    [JsonProperty("play")] public object? Play;

    /// <summary>A whole .osr file as the lazer client writes it.</summary>
    [JsonProperty("osr")] public byte[] Osr = Array.Empty<byte>();

    /// <summary>Only the compressed frames, as stable sends them and bancho keeps them.</summary>
    [JsonProperty("frames")] public byte[] Frames = Array.Empty<byte>();
}

public static class Conversion
{
    // what exists in stable and counts there. the rest of lazer mods counts where the official server says so
    private static readonly HashSet<string> stable = new HashSet<string>
    {
        "NF", "EZ", "HD", "HR", "SD", "PF", "DT", "NC", "HT", "FL", "SO", "TD", "RX", "AP", "CL",
        "FI", "MR", "1K", "2K", "3K", "4K", "5K", "6K", "7K", "8K", "9K",
    };

    // cheats of the TSG client: played openly, saved in rankings of their own.
    // they change nothing in how a play is counted, so only the replay file knows about them
    private static readonly HashSet<string> cheats = new HashSet<string> { "AA", "RXC", "TW", "HDR", "FLR", "ARC" };

    private static bool isRanked(Mod mod, int rulesetId) => mod switch
    {
        // any speed is fine, pp and score follow it
        ModRateAdjust => true,
        ModClassic => true,
        ModMirror when rulesetId != 3 => false,
        _ => mod.Ranked || (stable.Contains(mod.Acronym) && mod.UsesDefaultConfiguration),
    };

    public static ConversionResult Convert(ConversionRequest request)
    {
        bool cheating = request.Mods.Any(m => cheats.Contains(m.Acronym));
        if (cheating && request.RulesetId != 0)
            return refuse("cheats work only in osu!");
        if (cheating && request.Mods.Any(m => m.Acronym == "AP"))
            return refuse("there is no ranking for cheats with Autopilot");

        var ruleset = LegacyMap.CreateRuleset(request.RulesetId);
        var mods = new List<Mod>();

        foreach (var apiMod in request.Mods.Where(m => !cheats.Contains(m.Acronym)))
        {
            var mod = apiMod.ToMod(ruleset);
            if (mod is UnknownMod || !mod.UserPlayable || mod is ModScoreV2)
                return refuse($"mod {apiMod.Acronym} cannot be used here");
            mods.Add(mod);
        }

        var beatmap = LegacyMap.Read(request.Osu);
        if (beatmap.BeatmapInfo.Ruleset.OnlineID != request.RulesetId && beatmap.BeatmapInfo.Ruleset.OnlineID != 0)
            return refuse("the map is for another game mode");

        var map = new LegacyMap(beatmap, request.RulesetId, _ => mods.ToArray());

        var final = request.Statistics;
        var reconstruction = new Reconstruction(map);
        int guessed;

        if (request.Frames.Length < 2)
            return refuse("no replay");

        if (request.FromFile)
        {
            int judged = final.Where(s => s.Key is >= HitResult.Miss and <= HitResult.Perfect).Sum(s => s.Value);
            int elements = map.Steps.Count(s => s.Counter == Counter.Main);
            // mods like Random change the map in ways that cannot be repeated here
            if (judged != elements && (request.Passed ? mods.All(m => isRanked(m, request.RulesetId)) : judged > elements))
                return refuse("the replay does not match the map");
            guessed = FileJudge.Apply(map, request);
        }
        else
        {
            reconstruction.Apply(request.Packets.Select(p => new Snapshot(p.Time, p.Statistics, p.Combo)));

            var last = request.Packets.LastOrDefault();
            if (last == null)
                return refuse("no replay");
            if (!sameHits(last.Statistics, final))
                return refuse("the replay is not complete");
            guessed = reconstruction.Guessed;
        }

        // mods like Random or Target Practice change the map itself, and nothing here goes to a leaderboard
        bool ranked = mods.All(m => isRanked(m, request.RulesetId));

        if (ranked && reconstruction.Gaps > 0)
            return refuse("a part of the replay is missing");
        if (ranked && (reconstruction.Reversed > 0 || reconstruction.Surplus > 0))
            return refuse("the replay does not match the map");
        if (ranked && request.Passed && !request.FromFile && reconstruction.Missing > 0)
            return refuse("the replay does not cover the whole map");
        if (ranked && request.MaxCombo > map.MaxCombo)
            return refuse("the combo is higher than the map allows");

        var info = new ScoreInfo(new BeatmapInfo(ruleset.RulesetInfo) { MD5Hash = request.Md5, OnlineID = request.BeatmapId }, ruleset.RulesetInfo)
        {
            User = new APIUser { Id = request.UserId, Username = request.Username },
            Mods = mods.ToArray(),
            Statistics = final,
            MaximumStatistics = request.MaximumStatistics,
            TotalScore = request.TotalScore,
            TotalScoreWithoutMods = request.TotalScoreWithoutMods ?? 0,
            MaxCombo = request.MaxCombo,
            Accuracy = request.Accuracy,
            Date = request.EndedAt,
            Passed = request.Passed,
            ClientVersion = request.Client,
        };
        foreach (int pause in request.Pauses)
            info.Pauses.Add(pause);

        var result = new ConversionResult
        {
            Ranked = ranked,
            Speed = mods.OfType<ModRateAdjust>().FirstOrDefault(m => !m.SpeedChange.IsDefault)?.SpeedChange.Value,
            Score = map.Count(),
            // Daycore is Half Time with another sound, for stable and the website it is just Half Time
            Mods = (int)(ruleset.ConvertToLegacyMods(mods.ToArray()) | (mods.OfType<ModDaycore>().Any() ? LegacyMods.HalfTime : 0)),
            Classic = mods.OfType<ModClassic>().Any(),
            N300 = info.GetCount300() ?? 0,
            N100 = info.GetCount100() ?? 0,
            N50 = info.GetCount50() ?? 0,
            Miss = info.GetCountMiss() ?? 0,
            Geki = info.GetCountGeki() ?? 0,
            Katu = info.GetCountKatu() ?? 0,
            MaxCombo = request.MaxCombo,
            Perfect = request.MaxCombo == map.MaxCombo,
            Guessed = guessed,
        };

        // lazer has no such thing in osu!
        if (request.RulesetId == 0)
            (result.Geki, result.Katu) = map.CountSections();

        result.Grade = StableGrade(request.RulesetId, result, mods);
        info.Rank = ruleset.CreateScoreProcessor().RankFromScore(request.Accuracy, final);

        var frames = request.Frames.Select(f => new LegacyReplayFrame(f[0] ?? 0, (float?)f[1], (float?)f[2], (ReplayButtonState)(int)(f[3] ?? 0)))
                            .OrderBy(f => f.Time).ToList();

        var score = new Score
        {
            ScoreInfo = info,
            Replay = new Replay { Frames = frames.Cast<osu.Game.Rulesets.Replays.ReplayFrame>().ToList() },
        };

        // with the settings of the cheats, so the replay looks the same as the play did
        if (cheating)
            info.APIMods = request.Mods;

        using var stream = new MemoryStream();
        new LegacyScoreEncoder(score, beatmap).Encode(stream, true);
        result.Osr = stream.ToArray();
        result.Frames = ReadFrames(result.Osr);

        if (request.FromFile)
        {
            result.Play = new
            {
                mode = request.RulesetId,
                md5 = request.Md5,
                cheat = cheating,
                passed = request.Passed,
                ended_at = request.EndedAt,
                total_score = request.TotalScore,
                accuracy = request.Accuracy,
                rank = info.Rank.ToString(),
                mods = request.Mods,
                statistics = stringKeys(final),
                maximum_statistics = stringKeys(request.MaximumStatistics),
                client_version = request.Client,
                combo_of_replay = map.HighestCombo(),
            };
        }

        return result;

        static Dictionary<string, int> stringKeys(Dictionary<HitResult, int> of)
            => JsonConvert.DeserializeObject<Dictionary<string, int>>(JsonConvert.SerializeObject(of))!;

        static ConversionResult refuse(string reason) => new ConversionResult { Refused = reason };
    }

    private static bool sameHits(IReadOnlyDictionary<HitResult, int> a, IReadOnlyDictionary<HitResult, int> b)
        => Enum.GetValues<HitResult>().Where(r => r is >= HitResult.Miss and <= HitResult.Perfect)
               .All(r => a.GetValueOrDefault(r) == b.GetValueOrDefault(r));

    public static byte[] ReadFrames(byte[] osr)
    {
        using var reader = new SerializationReader(new MemoryStream(osr));
        reader.ReadByte();
        reader.ReadInt32();
        for (int i = 0; i < 3; i++)
            reader.ReadString();
        for (int i = 0; i < 6; i++)
            reader.ReadUInt16();
        reader.ReadInt32();
        reader.ReadUInt16();
        reader.ReadBoolean();
        reader.ReadInt32();
        reader.ReadString();
        reader.ReadDateTime();
        return reader.ReadByteArray();
    }

    public static string StableGrade(int mode, ConversionResult r, IReadOnlyList<Mod> mods)
    {
        bool silver = mods.Any(m => m is ModHidden or ModFlashlight || m.Acronym == "FI");
        string ss = silver ? "XH" : "X", s = silver ? "SH" : "S";
        double total;

        switch (mode)
        {
            case 0:
            case 1:
            {
                total = r.N300 + r.N100 + r.N50 + r.Miss;
                double good = r.N300 / total;
                if (r.N300 == total) return ss;
                if (good > 0.9 && r.N50 / total <= 0.01 && r.Miss == 0) return s;
                if ((good > 0.8 && r.Miss == 0) || good > 0.9) return "A";
                if ((good > 0.7 && r.Miss == 0) || good > 0.8) return "B";
                return good > 0.6 ? "C" : "D";
            }

            case 2:
            {
                total = r.N300 + r.N100 + r.N50 + r.Katu + r.Miss;
                double accuracy = (r.N300 + r.N100 + r.N50) / total;
                return accuracy == 1 ? ss : accuracy > 0.98 ? s : accuracy > 0.94 ? "A" : accuracy > 0.9 ? "B" : accuracy > 0.85 ? "C" : "D";
            }

            default:
            {
                total = r.Geki + r.N300 + r.Katu + r.N100 + r.N50 + r.Miss;
                double accuracy = ((r.Geki + r.N300) * 300 + r.Katu * 200 + r.N100 * 100 + r.N50 * 50) / (total * 300);
                return accuracy == 1 ? ss : accuracy > 0.95 ? s : accuracy > 0.9 ? "A" : accuracy > 0.8 ? "B" : accuracy > 0.7 ? "C" : "D";
            }
        }
    }
}
