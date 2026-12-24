using System.Globalization;
using Newtonsoft.Json;
using osu.Game.IO.Legacy;
using osu.Game.Replays.Legacy;
using osu.Game.Rulesets.Judgements;
using osu.Game.Rulesets.Mania.Objects;
using osu.Game.Rulesets.Mods;
using osu.Game.Rulesets.Objects;
using osu.Game.Rulesets.Objects.Types;
using osu.Game.Rulesets.Osu.Objects;
using osu.Game.Rulesets.Scoring;
using osu.Game.Scoring;
using osu.Game.Scoring.Legacy;
using osuTK;
using SharpCompress.Compressors.LZMA;

namespace Tsg.Rules;

/// <summary>A replay sent in as a file, from any lazer client.</summary>
public class FileRequest
{
    [JsonProperty("osr")] public byte[] Osr = Array.Empty<byte>();
    [JsonProperty("osu")] public byte[] Osu = Array.Empty<byte>();
    [JsonProperty("beatmap_id")] public int BeatmapId;
    [JsonProperty("user_id")] public int UserId;
    [JsonProperty("username")] public string Username = "";
}

/// <summary>
/// Reads the .osr file of lazer into the same request a play sent by the client makes. The only thing
/// missing in the file is when each hit happened; <see cref="FileJudge"/> finds that out from the cursor.
/// </summary>
public static class ReplayFile
{
    private const int max_frames_size = 64 * 1024 * 1024;

    public static ConversionRequest Read(FileRequest file)
    {
        using var reader = new SerializationReader(new MemoryStream(file.Osr));
        int mode = reader.ReadByte();
        int version = reader.ReadInt32();
        if (version < 30000001)
            throw new InvalidDataException("not a replay of lazer");

        string md5 = reader.ReadString();
        reader.ReadString();
        reader.ReadString();
        for (int i = 0; i < 6; i++)
            reader.ReadUInt16();
        int totalScore = reader.ReadInt32();
        int maxCombo = reader.ReadUInt16();
        reader.ReadBoolean();
        reader.ReadInt32();
        reader.ReadString();
        var date = reader.ReadDateTime();
        byte[] frames = reader.ReadByteArray();
        reader.ReadInt64();
        var info = JsonConvert.DeserializeObject<LegacyReplaySoloScoreInfo>(decompress(reader.ReadByteArray(), 1024 * 1024))
                   ?? throw new InvalidDataException("no score in the replay");

        return new ConversionRequest
        {
            Osu = file.Osu,
            Md5 = md5,
            BeatmapId = file.BeatmapId,
            RulesetId = mode,
            UserId = file.UserId,
            Username = file.Username,
            EndedAt = new DateTimeOffset(DateTime.SpecifyKind(date, DateTimeKind.Utc)),
            Mods = info.Mods,
            Statistics = info.Statistics,
            MaximumStatistics = info.MaximumStatistics,
            TotalScore = (uint)totalScore,
            TotalScoreWithoutMods = info.TotalScoreWithoutMods,
            MaxCombo = maxCombo,
            Accuracy = accuracy(mode, info.Statistics, info.MaximumStatistics),
            Passed = info.Rank != ScoreRank.F,
            Pauses = info.Pauses,
            Frames = readFrames(decompress(frames, max_frames_size)),
            FromFile = true,
            Client = info.ClientVersion,
        };
    }

    private static double accuracy(int mode, IReadOnlyDictionary<HitResult, int> statistics, IReadOnlyDictionary<HitResult, int> maximum)
    {
        var processor = LegacyMap.CreateRuleset(mode).CreateScoreProcessor();
        double sum(IReadOnlyDictionary<HitResult, int> of) => of.Where(s => s.Key.AffectsAccuracy()).Sum(s => (double)processor.GetBaseScoreForResult(s.Key) * s.Value);
        double best = sum(maximum);
        return best > 0 ? sum(statistics) / best : 0;
    }

    private static string decompress(byte[] data, int limit)
    {
        using var input = new MemoryStream(data);
        byte[] properties = new byte[5];
        input.ReadExactly(properties);
        byte[] size = new byte[8];
        input.ReadExactly(size);
        long length = BitConverter.ToInt64(size);
        // the file comes from a player: neither its size nor its dictionary is trusted
        if (length < 0 || length > limit || BitConverter.ToUInt32(properties, 1) > 128 * 1024 * 1024)
            throw new InvalidDataException("the replay is too large");

        using var lzma = LzmaStream.Create(properties, input, input.Length - input.Position, length);
        using var reader = new StreamReader(lzma);
        return reader.ReadToEnd();
    }

    private static double?[][] readFrames(string text)
    {
        var frames = new List<double?[]>();
        double time = 0;

        foreach (string part in text.Split(',', StringSplitOptions.RemoveEmptyEntries))
        {
            string[] f = part.Split('|');
            if (f.Length < 4 || f[0] == "-12345")
                continue;

            time += number(f[0]);
            frames.Add(new double?[] { time, number(f[1]), number(f[2]), number(f[3]) });
        }

        return frames.ToArray();

        static double number(string s) => double.Parse(s, NumberStyles.Float, CultureInfo.InvariantCulture);
    }
}

/// <summary>
/// Puts the results of a finished play on the elements of the map without the packets of the client.
///
/// In osu! and osu!mania the presses are judged again by the rules of lazer, which gives the counts of the
/// game nearly always. In the other modes, and with Relax, only the highest combo says where the mistakes were.
/// The totals always end up the same as in the file.
/// </summary>
public static class FileJudge
{
    /// <returns>How many results had to be changed to match the totals of the file.</returns>
    public static int Apply(LegacyMap map, ConversionRequest request)
    {
        var totals = request.Statistics;
        var mains = map.Steps.Where(s => s.Counter == Counter.Main).ToList();
        var ticks = map.Steps.Where(s => s.Counter == Counter.LargeTick).ToList();
        var tails = map.Steps.Where(s => s.Counter == Counter.Tail).ToList();
        var frames = request.Frames.Where(f => f[1] != null && f[2] != null).ToArray();

        // a failed play ends somewhere in the middle
        double end = request.Passed || frames.Length == 0 ? double.PositiveInfinity : frames[^1][0]!.Value;
        int judged = totals.Where(t => t.Key is >= HitResult.Miss and <= HitResult.Perfect).Sum(t => t.Value);
        if (!request.Passed)
        {
            mains = mains.Take(judged).ToList();
            ticks = ticks.Where(t => t.Time <= end).ToList();
            tails = tails.Where(t => t.Time <= end).ToList();
        }

        bool clicks = map.RulesetId == 0 && !map.Mods.Any(m => m is ModRelax || m.Acronym == "AP");
        if (clicks)
            judge(mains, frames);
        else if (map.RulesetId == 3)
            judgeMania(mains, request.Frames);
        else
            spread(mains, totals.GetValueOrDefault(HitResult.Miss), request.MaxCombo);

        var changed = match(mains, totals);

        double[] away = map.RulesetId == 0 ? distances(ticks.Concat(tails).ToList(), frames) : new double[ticks.Count + tails.Count];
        worst(ticks, away.Take(ticks.Count).ToArray(), totals.GetValueOrDefault(HitResult.LargeTickMiss), HitResult.LargeTickHit, HitResult.LargeTickMiss);
        worst(tails, away.Skip(ticks.Count).ToArray(), tails.Count - totals.GetValueOrDefault(HitResult.SliderTailHit), HitResult.SliderTailHit, HitResult.IgnoreMiss);

        if (clicks)
            fitCombo(map, mains, changed, ticks, away, request.MaxCombo);

        int small = totals.GetValueOrDefault(HitResult.SmallTickHit);
        foreach (var step in map.Steps.Where(s => s.Counter == Counter.SmallTick && s.Time <= end))
            step.Result = small-- > 0 ? HitResult.SmallTickHit : HitResult.SmallTickMiss;

        int large = totals.GetValueOrDefault(HitResult.LargeBonus);
        foreach (var step in mains.Where(s => s.Strong && s.Hit).Take(large).ToList())
        {
            step.StrongHit = true;
            large--;
        }

        foreach (var step in map.Steps.Where(s => s.Counter == Counter.LargeBonus).Take(Math.Max(0, large)))
            step.Result = HitResult.LargeBonus;
        foreach (var step in map.Steps.Where(s => s.Counter == Counter.SmallBonus).Take(totals.GetValueOrDefault(HitResult.SmallBonus)))
            step.Result = HitResult.SmallBonus;

        return changed.Count;
    }

    /// <summary>
    /// A click takes the first note under the cursor, it waits only until the time of the note before it,
    /// and hitting a note gives up on the earlier ones.
    /// </summary>
    private static void judge(List<Step> steps, double?[][] frames)
    {
        // how long before its time a note reacts to a click at all
        const double early = 400;

        var notes = steps.Select(s => (step: s, obj: s.Object as OsuHitObject)).ToList();
        foreach (var (step, obj) in notes)
            step.Result = obj is Spinner or null or not HitCircle ? HitResult.Great : null;

        var circles = notes.Where(n => n.step.Result == null).Select(n => (n.step, obj: n.obj!)).ToList();
        var windows = circles.Select(c => c.obj.HitWindows.WindowFor(HitResult.Meh)).ToArray();
        bool[] done = new bool[circles.Count];
        int first = 0, held = 0;

        foreach (double?[] frame in frames)
        {
            double time = frame[0]!.Value;
            int buttons = (int)(frame[3] ?? 0);
            // mouse and keyboard are the same two buttons in lazer
            int keys = ((buttons & 5) != 0 ? 1 : 0) | ((buttons & 10) != 0 ? 2 : 0);
            int pressed = keys & ~held;
            held = keys;

            while (first < circles.Count && (done[first] || time > circles[first].obj.StartTime + windows[first]))
                done[first++] = true;
            for (int button = 1; button <= 2; button++)
            {
                if ((pressed & button) != 0)
                    click(time, new Vector2((float)frame[1]!.Value, (float)frame[2]!.Value));
            }
        }

        foreach (var (step, _) in circles)
            step.Result ??= HitResult.Miss;

        void click(double time, Vector2 cursor)
        {
            for (int i = first; i < circles.Count && circles[i].obj.StartTime - time <= early; i++)
            {
                var obj = circles[i].obj;
                if (done[i] || Vector2.Distance(cursor, obj.StackedPosition) > obj.Radius)
                    continue;
                for (int before = first; before < i; before++)
                {
                    if (!done[before] && time < circles[before].obj.StartTime)
                        return;
                }

                var result = obj.HitWindows.ResultFor(time - obj.StartTime);
                if (result is HitResult.None or HitResult.Miss)
                    return;
                for (int before = first; before <= i; before++)
                    done[before] = true;
                circles[i].step.Result = result;
                return;
            }
        }
    }

    /// <summary>
    /// A press takes the earliest note of its column that is still open, unless the time of the next one has come.
    /// The end of a long note has wider windows and is worth at most 50 after a missed start or a release on the way.
    /// </summary>
    private static void judgeMania(List<Step> steps, double?[][] frames)
    {
        const double release_lenience = 1.5;

        var columns = steps.Where(s => s.Object is not TailNote).GroupBy(s => ((ManiaHitObject)s.Object).Column)
                           .ToDictionary(g => g.Key, g => g.OrderBy(s => s.Object.StartTime).Select(s => new Long(s)).ToList());
        foreach (var step in steps)
            step.Result = null;

        // the start and the end of a long note come one after another for its column
        foreach (var group in steps.Where(s => s.Object is TailNote).GroupBy(s => ((ManiaHitObject)s.Object).Column))
        {
            var starts = columns[group.Key].Where(n => n.Head.Object is HeadNote).ToList();
            var ends = group.OrderBy(s => s.Object.StartTime).ToList();
            for (int i = 0; i < starts.Count && i < ends.Count; i++)
                starts[i].Tail = ends[i];
        }

        var first = columns.ToDictionary(c => c.Key, _ => 0);
        int held = 0;

        foreach (double?[] frame in frames)
        {
            int now = Math.Max(0, (int)(frame[1] ?? 0));
            if (now == held)
                continue;

            double time = frame[0]!.Value;

            foreach (var (column, notes) in columns)
            {
                bool isDown = (now & 1 << column) != 0, was = (held & 1 << column) != 0;
                if (isDown == was)
                    continue;

                for (int i = first[column]; i < notes.Count && notes[i].Start <= time; i++)
                {
                    if (notes[i].Head.Result == null && time - notes[i].Start > notes[i].Window(HitResult.Meh))
                        notes[i].Head.Result = HitResult.Miss;
                    if (notes[i].Tail is Step tail && tail.Result == null && (time - notes[i].End) / release_lenience > notes[i].Window(HitResult.Meh))
                        tail.Result = HitResult.Miss;
                }

                while (first[column] < notes.Count && notes[first[column]].Done)
                    first[column]++;
                if (isDown)
                    press(notes, first[column], time);
                else
                    release(notes, first[column], time);
            }

            held = now;
        }

        foreach (var step in steps)
            step.Result ??= HitResult.Miss;

        static void press(List<Long> notes, int from, double time)
        {
            for (int i = from; i < notes.Count && notes[i].Start - time <= notes[i].Window(HitResult.Miss); i++)
            {
                var note = notes[i];
                if (note.Done || (i + 1 < notes.Count && time >= notes[i + 1].Start))
                    continue;

                if (note.Tail != null)
                {
                    if (time - note.End > note.Window(HitResult.Meh))
                        continue;
                    note.Holding = true;
                }

                if (note.Head.Result != null)
                    continue;

                note.Head.Result = note.Judge(time - note.Start);
                if (note.Head.Result == null)
                    continue;

                for (int before = from; note.Head.Hit && before < i && notes[before].End < note.Start; before++)
                {
                    notes[before].Head.Result ??= HitResult.Miss;
                    if (notes[before].Tail is Step tail)
                        tail.Result ??= HitResult.Miss;
                }

                return;
            }
        }

        static void release(List<Long> notes, int from, double time)
        {
            for (int i = from; i < notes.Count && notes[i].Start - time <= notes[i].Window(HitResult.Miss); i++)
            {
                var note = notes[i];
                if (note.Tail == null || !note.Holding || note.Done)
                    continue;

                var result = note.Judge((time - note.End) / release_lenience);
                if (result > HitResult.Meh && (!note.Head.Hit || note.Broken))
                    result = HitResult.Meh;
                note.Tail.Result = result;
                note.Broken |= result is null or HitResult.Miss;
                note.Holding = false;
                if (result > HitResult.Miss)
                    return;
            }
        }
    }

    /// <summary>A note of osu!mania, with its end when it is a long one.</summary>
    private class Long(Step head)
    {
        public readonly Step Head = head;
        public Step? Tail;
        public bool Holding, Broken;

        public double Start => Head.Object.StartTime;
        public double End => Tail?.Object.StartTime ?? Start;
        public bool Done => (Tail ?? Head).Result != null;

        public double Window(HitResult result) => Head.Object.HitWindows.WindowFor(result);

        public HitResult? Judge(double offset)
        {
            var result = Head.Object.HitWindows.ResultFor(offset);
            return result == HitResult.None ? null : result;
        }
    }

    /// <summary>
    /// Which ticks were missed is only the best guess, and so is where the results changed by <see cref="match"/>
    /// belong. The highest combo of the file is certain, so the guesses are moved until the play has the same.
    /// </summary>
    private static void fitCombo(LegacyMap map, List<Step> mains, List<(Step step, HitResult from)> changed, List<Step> ticks, double[] away, int combo)
    {
        for (int tries = 0; tries < 20; tries++)
        {
            int off = Math.Abs(map.HighestCombo() - combo);
            if (off <= 2)
                return;

            Action? best = null;

            void consider(Step a, Step b)
            {
                (a.Result, b.Result) = (b.Result, a.Result);
                int now = Math.Abs(map.HighestCombo() - combo);
                (a.Result, b.Result) = (b.Result, a.Result);
                if (now >= off)
                    return;

                off = now;
                best = () => (a.Result, b.Result) = (b.Result, a.Result);
            }

            var missed = Enumerable.Range(0, ticks.Count).Where(i => !ticks[i].Hit).OrderBy(i => away[i]).Take(12).Select(i => ticks[i]).ToList();
            var likely = Enumerable.Range(0, ticks.Count).Where(i => ticks[i].Hit).OrderByDescending(i => away[i]).Take(12).Select(i => ticks[i]).ToList();
            foreach (var a in missed)
            foreach (var b in likely)
                consider(a, b);

            foreach (var (step, from) in changed.Where(c => c.from == HitResult.Miss || c.step.Result == HitResult.Miss).Take(6))
            {
                // the other place has what this one had before
                var others = mains.Where(m => m != step && m.Result == from).ToList();
                for (int i = 0; i < others.Count; i += Math.Max(1, others.Count / 100))
                    consider(step, others[i]);
            }

            if (best == null)
                return;
            best();
        }
    }

    /// <summary>All hits, with the first mistake after the highest combo and the others evenly after it.</summary>
    private static void spread(List<Step> steps, int misses, int combo)
    {
        foreach (var step in steps)
            step.Result = HitResult.Great;
        if (misses <= 0 || steps.Count == 0)
            return;

        int start = steps.Count - 1;
        for (int i = 0, reached = 0; i < steps.Count; i++)
        {
            // slider ends and ticks count to the combo too
            reached = steps[i].Index;
            if (reached >= combo)
            {
                start = i;
                break;
            }
        }

        start = Math.Min(start, steps.Count - misses);
        double gap = Math.Max(1, (steps.Count - start) / (double)misses);
        for (int i = 0; i < misses; i++)
            steps[Math.Min(steps.Count - 1, Math.Max(0, start) + (int)(i * gap))].Result = HitResult.Miss;
    }

    /// <summary>Changes as few results as possible, spread over the play, until there are as many of each as in the file.</summary>
    private static List<(Step step, HitResult from)> match(List<Step> steps, IReadOnlyDictionary<HitResult, int> totals)
    {
        var changed = new List<(Step, HitResult)>();
        var left = Enum.GetValues<HitResult>().Where(r => r is >= HitResult.Miss and <= HitResult.Perfect)
                       .ToDictionary(r => r, r => totals.GetValueOrDefault(r) - steps.Count(s => s.Result == r));

        while (true)
        {
            var missing = left.Where(l => l.Value > 0).Select(l => l.Key).ToList();
            var over = left.Where(l => l.Value < 0).Select(l => l.Key).ToList();
            if (missing.Count == 0 || over.Count == 0)
                return changed;

            var to = missing[^1];
            var from = over.MinBy(o => Math.Abs((int)o - (int)to));
            int count = Math.Min(left[to], -left[from]);
            var candidates = steps.Where(s => s.Result == from).ToList();
            for (int i = 0; i < count; i++)
            {
                var step = candidates[(int)((i + 0.5) * candidates.Count / count)];
                step.Result = to;
                changed.Add((step, from));
            }

            left[to] -= count;
            left[from] += count;
        }
    }

    /// <summary>The <paramref name="misses"/> elements farthest from the cursor were missed.</summary>
    private static void worst(List<Step> steps, double[] away, int misses, HitResult hit, HitResult miss)
    {
        foreach (var step in steps)
            step.Result = hit;
        foreach (int i in Enumerable.Range(0, steps.Count).OrderByDescending(i => away[i]).Take(Math.Max(0, misses)))
            steps[i].Result = miss;
    }

    private static double[] distances(List<Step> steps, double?[][] frames)
    {
        double[] times = frames.Select(f => f[0]!.Value).ToArray();
        return steps.Select(step =>
        {
            if (step.Object is not OsuHitObject obj || times.Length == 0)
                return 0;

            int next = Array.BinarySearch(times, step.Time);
            next = Math.Clamp(next < 0 ? ~next : next, 0, times.Length - 1);
            int before = Math.Max(0, next - 1);
            double length = times[next] - times[before];
            float share = length > 0 ? (float)Math.Clamp((step.Time - times[before]) / length, 0, 1) : 1;
            var cursor = Vector2.Lerp(new Vector2((float)frames[before][1]!.Value, (float)frames[before][2]!.Value),
                new Vector2((float)frames[next][1]!.Value, (float)frames[next][2]!.Value), share);
            // not holding anything is as bad as being far away
            bool held = ((int)(frames[before][3] ?? 0) & 15) != 0;
            return Vector2.Distance(cursor, obj.StackedPosition) / obj.Radius + (held ? 0 : 100);
        }).ToArray();
    }
}
