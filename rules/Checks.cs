using System.Text.Json;
using osu.Game.Beatmaps.Legacy;
using osu.Game.Rulesets.Scoring;
using osu.Game.Rulesets.Mods;
using osu.Game.Rulesets.Objects;

namespace Tsg.Rules;

/// <summary>Checks run by hand against scores set in stable.</summary>
public static class Checks
{
    private record Row(long id, int mode, long score, int n300, int n100, int n50, int ngeki, int nkatu, int nmiss, int max_combo, int mods, string osu);

    /// <summary>Full combos only: the order of 300s and 100s is unknown, so the score has to lie between both extremes.</summary>
    public static void FullCombos(string file)
    {
        var totals = new SortedDictionary<string, int>();
        double widest = 0;

        void note(string what, Row row, string detail)
        {
            string key = $"mode {row.mode}: {what}";
            totals[key] = totals.GetValueOrDefault(key) + 1;
            if (what != "exact" && what != "inside")
                Console.WriteLine($"{key} id={row.id} mods={row.mods} {detail}");
        }

        foreach (string line in File.ReadLines(file))
        {
            var row = JsonSerializer.Deserialize<Row>(line)!;
            LegacyMap map;

            try
            {
                map = new LegacyMap(LegacyMap.Read(File.ReadAllBytes(row.osu)), row.mode, r => r.ConvertFromLegacyMods((LegacyMods)row.mods).ToArray());
            }
            catch (Exception e)
            {
                note("map failed", row, e.Message);
                continue;
            }

            var mains = map.Steps.Where(s => s.Kind == Kind.Body || (s.Kind == Kind.Main)).ToList();
            foreach (var step in map.Steps)
                step.Result = step.Kind == Kind.Bonus ? null : step.MaxResult;
            foreach (var step in mains)
            {
                step.Source = null;
                step.Result = row.mode == 3 ? HitResult.Perfect : HitResult.Great;
            }

            if (row.mode == 1)
            {
                foreach (var step in map.Steps.Where(s => s.Strong).Take(row.ngeki + row.nkatu))
                    step.StrongHit = true;
                Console.WriteLine($"taiko {row.id}: strong {map.Steps.Count(s => s.Strong)}, kiai {map.Steps.Count(s => s.Kiai)}, notes {mains.Count}, first types {string.Join(' ', map.Steps.Take(6).Select(s => s.Object.GetType().Name))}");
            }

            if (row.mode == 2)
            {
                foreach (var step in map.Steps.Where(s => s.Kind == Kind.Points).Take(row.nkatu))
                    step.Result = HitResult.SmallTickMiss;
            }

            var worse = row.mode switch
            {
                3 => Enumerable.Repeat(HitResult.Meh, row.n50).Concat(Enumerable.Repeat(HitResult.Ok, row.n100))
                               .Concat(Enumerable.Repeat(HitResult.Good, row.nkatu)).Concat(Enumerable.Repeat(HitResult.Great, row.n300)).ToList(),
                2 => new List<HitResult>(),
                _ => Enumerable.Repeat(HitResult.Meh, row.n50).Concat(Enumerable.Repeat(HitResult.Ok, row.n100)).ToList(),
            };

            int notes = row.n300 + row.n100 + row.n50 + (row.mode == 3 ? row.ngeki + row.nkatu : 0);

            if (row.mode != 2 && notes != mains.Count)
            {
                note("other number of objects", row, $"{notes} in the score, {mains.Count} on the map");
                continue;
            }

            if (row.mode != 3 && row.max_combo != map.MaxCombo)
            {
                note("other combo", row, $"{row.max_combo} in the score, {map.MaxCombo} on the map");
                continue;
            }

            long with(IEnumerable<int> places)
            {
                foreach (var step in mains)
                    step.Result = row.mode == 3 ? HitResult.Perfect : HitResult.Great;
                foreach (var (place, result) in places.Zip(worse))
                    mains[place].Result = result;
                return map.Count();
            }

            long a = with(Enumerable.Range(0, mains.Count)), b = with(Enumerable.Range(0, mains.Count).Reverse());
            long low = Math.Min(a, b), high = Math.Max(a, b);
            bool bonus = map.Steps.Any(s => s.Kind == Kind.Bonus);

            if (row.mode == 0)
            {
                var (geki, _) = map.CountSections();
                if (worse.Count == 0 && geki != row.ngeki)
                    note("other geki", row, $"{row.ngeki} in the score, {geki} counted");
            }

            if (row.mode == 0 && row.score >= low && row.score <= high && low > 0)
                widest = Math.Max(widest, (high - low) / (double)low);

            if (row.score == low && low == high)
                note("exact", row, "");
            else if (row.score >= low && row.score <= high)
                note("inside", row, "");
            else if (bonus && row.score > high && (row.mode != 0 || worse.Count > 0 || (row.score - high) % 100 == 0))
                note("above by a bonus", row, $"{row.score - high}");
            else
                note("WRONG", row, $"score {row.score}, expected {low}..{high}, stars {map.DifficultyStars}, mult {map.ModMultiplier}, bonus {bonus}");
        }

        Console.WriteLine($"widest interval {widest:P1}");

        foreach (var (key, value) in totals)
            Console.WriteLine($"{value,6}  {key}");
    }

    /// <summary>
    /// Made up plays on real maps: the results are known, the client's packets are built from them
    /// and the score counted from the packets is compared with the real one.
    /// </summary>
    public static void Packets(string directory, int maps)
    {
        var random = new Random(1);
        var files = Directory.GetFiles(directory, "*.osu").OrderBy(f => f, StringComparer.Ordinal).ToArray();
        random.Shuffle(files);

        var errors = new SortedDictionary<string, List<double>>();
        int problems = 0, failed = 0;

        foreach (string file in files.Take(maps))
        {
            foreach (bool classic in new[] { false, true })
            foreach (double badness in new[] { 0.0, 0.02, 0.10 })
            {
                LegacyMap real, read;

                try
                {
                    var beatmap = LegacyMap.Read(File.ReadAllBytes(file));
                    int ruleset = beatmap.BeatmapInfo.Ruleset.OnlineID;
                    Mod[] mods(osu.Game.Rulesets.Ruleset r) => classic ? new Mod[] { r.CreateMod<ModClassic>()! } : Array.Empty<Mod>();
                    real = new LegacyMap(beatmap, ruleset, mods);
                    read = new LegacyMap(LegacyMap.Read(File.ReadAllBytes(file)), ruleset, mods);
                }
                catch (Exception e)
                {
                    if (failed++ < 5)
                        Console.WriteLine($"{Path.GetFileName(file)}: {e.GetType().Name} {e.Message}");
                    continue;
                }

                if (real.Steps.Count(s => s.Counter == Counter.Main) < 20)
                    continue;

                var snapshots = play(real, random, badness);
                var reconstruction = new Reconstruction(read);
                reconstruction.Apply(snapshots);

                long expected = real.Count(), got = read.Count();
                if (reconstruction.Surplus + reconstruction.Missing + reconstruction.Reversed > 0 && problems++ < 5)
                    Console.WriteLine($"{Path.GetFileName(file)}: surplus {reconstruction.Surplus}, missing {reconstruction.Missing}, reversed {reconstruction.Reversed}");

                string key = $"mode {real.RulesetId}, {(classic ? "CL   " : "no CL")}, mistakes {badness:P0}";
                if (!errors.TryGetValue(key, out var list))
                    errors[key] = list = new List<double>();
                list.Add((got - expected) / (double)Math.Max(1, expected));
            }
        }

        Console.WriteLine($"maps that did not load: {failed}, plays with problems: {problems}");

        foreach (var (key, list) in errors)
        {
            var sizes = list.Select(Math.Abs).Order().ToArray();
            Console.WriteLine($"{key}: plays {list.Count,4}, exact {sizes.Count(e => e == 0),4}, "
                              + $"average {list.Average():P3}, median error {sizes[sizes.Length / 2]:P3}, 99% under {sizes[(int)(sizes.Length * 0.99)]:P3}, worst {sizes[^1]:P3}");
        }
    }

    private static List<Snapshot> play(LegacyMap map, Random random, double badness)
    {
        var snapshots = new List<Snapshot>();
        var totals = new Dictionary<HitResult, int>();
        int combo = 0;
        double next = 0;

        foreach (var step in map.Steps)
        {
            bool bad = random.NextDouble() < badness;
            var result = step.Counter switch
            {
                null => step.MaxResult,
                Counter.Main when bad => random.Next(5) switch { 0 => HitResult.Miss, 1 when map.RulesetId is 0 or 3 => HitResult.Meh, _ when map.RulesetId == 2 => HitResult.Miss, _ => HitResult.Ok },
                Counter.LargeTick when bad => HitResult.LargeTickMiss,
                Counter.SmallTick when bad => HitResult.SmallTickMiss,
                Counter.Tail when bad => HitResult.IgnoreMiss,
                Counter.LargeBonus or Counter.SmallBonus when random.Next(2) == 0 => HitResult.IgnoreMiss,
                _ => step.MaxResult,
            };

            // the client is at most a hit window late, never out of order
            while (step.Time >= next)
            {
                snapshots.Add(new Snapshot(next, new Dictionary<HitResult, int>(totals), combo));
                next += 200;
                if (step.Time - next > 10_000)
                    next = step.Time;
            }

            step.Result = result;
            totals[result] = totals.GetValueOrDefault(result) + 1;

            if (step.Counter is Counter.Main or Counter.LargeTick or Counter.Tail)
            {
                if (result.IsHit())
                    combo++;
                else if (result != HitResult.IgnoreMiss)
                    combo = 0;
            }

            if (step.Strong && result.IsHit() && random.Next(2) == 0)
            {
                step.StrongHit = true;
                totals[HitResult.LargeBonus] = totals.GetValueOrDefault(HitResult.LargeBonus) + 1;
            }
        }

        snapshots.Add(new Snapshot(next + 1000, new Dictionary<HitResult, int>(totals), combo));
        return snapshots;
    }

    /// <summary>A made up play in the shape the gateway gets it, to test the whole way of a score.</summary>
    public static void MakePlay(string osu, int rulesetId, string modNames, double badness, string output)
    {
        byte[] content = File.ReadAllBytes(osu);
        Mod[] mods(osu.Game.Rulesets.Ruleset r) => modNames.Split(',', StringSplitOptions.RemoveEmptyEntries).Select(n => r.CreateModFromAcronym(n)!).ToArray();
        var map = new LegacyMap(LegacyMap.Read(content), rulesetId, mods);
        var snapshots = play(map, new Random(7), badness);

        var replay = map.Ruleset.GetAutoplayMod()!.CreateReplayData(map.Playable, map.Mods).Replay;
        var frames = replay.Frames.Select(f => ((osu.Game.Rulesets.Replays.Types.IConvertibleReplayFrame)f).ToLegacy(map.Playable))
                           .Select(f => new double?[] { f.Time, f.MouseX, f.MouseY, (int)f.ButtonState }).ToList();
        // the game records the cursor all the time, autoplay only where something happens
        var filled = new List<double?[]>();
        foreach (var frame in frames)
        {
            while (filled.Count > 0 && frame[0] - filled[^1][0] > 17)
                filled.Add(new[] { filled[^1][0] + 16, filled[^1][1], filled[^1][2], filled[^1][3] });
            filled.Add(frame);
        }

        int combo = 0, best = 0;

        foreach (var step in map.Steps.Where(s => s.Combo))
        {
            combo = step.Hit ? combo + 1 : step.Kind == Kind.Tail ? combo : 0;
            best = Math.Max(best, combo);
        }

        File.WriteAllText(output, Newtonsoft.Json.JsonConvert.SerializeObject(new
        {
            score = map.Count(),
            map_max_combo = map.MaxCombo,
            max_combo = best,
            statistics = snapshots[^1].Statistics,
            maximum_statistics = map.Steps.GroupBy(s => s.MaxResult).ToDictionary(g => g.Key, g => g.Count()),
            packets = snapshots.Select(s => new { time = s.Time, combo = s.Combo, statistics = s.Statistics }),
            frames = filled,
        }));
    }

    private class Capture
    {
        public int mode = 0;
        public string[] mods = Array.Empty<string>();
        public ConversionRequest.Packet[] packets = Array.Empty<ConversionRequest.Packet>();
        public Judged[] judgements = Array.Empty<Judged>();
        public int max_combo = 0;

        public class Judged
        {
            public string type = "";
            public double start = 0;
            public double end = 0;
            public HitResult result = HitResult.None;
        }
    }

    /// <summary>
    /// Real replays played by the game itself (without a window), with every judgement written down:
    /// the score from the packets against the score from the judgements.
    /// </summary>
    public static void Captures(string directory)
    {
        foreach (string file in Directory.GetFiles(directory, "*.json").OrderBy(f => f, StringComparer.Ordinal))
        {
            var capture = Newtonsoft.Json.JsonConvert.DeserializeObject<Capture>(File.ReadAllText(file))!;
            string osu = Path.Combine(directory, Path.GetFileName(file).Split('.')[0] + ".osu");
            LegacyMap make() => new LegacyMap(LegacyMap.Read(File.ReadAllBytes(osu)), capture.mode,
                r => capture.mods.Select(m => r.CreateModFromAcronym(m)!).ToArray());
            LegacyMap real = make(), read = make();

            // the last judgement counts: rewinding is not possible here, so there is only one
            var results = capture.judgements.GroupBy(j => (j.type, j.start, j.end)).ToDictionary(g => g.Key, g => new Queue<HitResult>(g.Select(j => j.result)));
            int unmatched = 0;
            foreach (var step in real.Steps)
            {
                if (results.TryGetValue((step.Object.GetType().Name, step.Object.StartTime, step.Object.GetEndTime()), out var queue) && queue.TryDequeue(out var result))
                    step.Result = result;
                else if (step.Counter != null)
                    unmatched++;
            }

            var reconstruction = new Reconstruction(read);
            reconstruction.Apply(capture.packets.Select(p => new Snapshot(p.Time, p.Statistics, p.Combo)));
            long a = real.Count(), b = read.Count();
            int different = real.Steps.Zip(read.Steps).Count(p => p.First.Kind != Kind.Bonus && p.First.Counter != null && p.First.Hit != p.Second.Hit);
            var last = capture.packets[^1].Statistics;
            Console.WriteLine($"{Path.GetFileNameWithoutExtension(file),-12} mode {capture.mode} {string.Join("", capture.mods),-8} miss {last.GetValueOrDefault(HitResult.Miss),3} "
                              + $"real {a,9} read {b,9} error {(b - a) / (double)Math.Max(1, a),9:P3} | hits elsewhere {different}, guessed {reconstruction.Guessed}, "
                              + $"surplus {reconstruction.Surplus}, missing {reconstruction.Missing}, reversed {reconstruction.Reversed}, gaps {reconstruction.Gaps}, unmatched {unmatched}, "
                              + $"packets {capture.packets.Length}, combo {capture.max_combo}/{read.MaxCombo}");
        }
    }
}
