using osu.Game.Beatmaps;
using osu.Game.Beatmaps.Formats;
using osu.Game.IO;
using osu.Game.Rulesets;
using osu.Game.Rulesets.Catch;
using osu.Game.Rulesets.Catch.Objects;
using osu.Game.Rulesets.Judgements;
using osu.Game.Rulesets.Mania;
using osu.Game.Rulesets.Mods;
using osu.Game.Rulesets.Objects;
using osu.Game.Rulesets.Objects.Legacy;
using osu.Game.Rulesets.Objects.Types;
using osu.Game.Rulesets.Osu;
using osu.Game.Rulesets.Osu.Objects;
using osu.Game.Rulesets.Scoring;
using osu.Game.Rulesets.Scoring.Legacy;
using osu.Game.Rulesets.Taiko;
using osu.Game.Rulesets.Taiko.Objects;

namespace Tsg.Rules;

/// <summary>What a judgement is worth in score v1.</summary>
public enum Kind
{
    /// <summary>300/100/50/miss with the combo multiplier: circles, spinners, fruits, taiko hits, mania notes.</summary>
    Main,

    /// <summary>A few points and one combo, breaks it when missed: slider heads (value from <see cref="Step.Body"/>), ticks, droplets.</summary>
    Tick,

    /// <summary>The end of a slider: a few points and one combo, missing it does not break the combo.</summary>
    Tail,

    /// <summary>Points only: tiny droplets.</summary>
    Points,

    /// <summary>The 300/100/50 of a whole slider, given at its end.</summary>
    Body,

    /// <summary>Points only, never counted as missed: spinner spins, bananas, drum roll ticks.</summary>
    Bonus,
}

/// <summary>One judged element of a map, in the order in which it is played.</summary>
public class Step
{
    public required Kind Kind;
    public required double Time;
    public int Index;
    public required HitObject Object;

    /// <summary>The result lazer reports for it when it is played perfectly.</summary>
    public HitResult MaxResult;

    public int Points;
    public bool Combo;
    public bool Kiai;
    public bool Strong;

    /// <summary>Which statistic of the client this step is read from, null when it follows from another step.</summary>
    public Counter? Counter;

    /// <summary>For a slider body: the step whose result decides about its value (its head), when it has no result of its own.</summary>
    public Step? Source;

    public HitResult? Result;
    public bool StrongHit;

    public bool Hit => Result != null && Result.Value.IsHit();
}

/// <summary>Statistics of the client that belong together, e.g. "large tick hit" and "large tick miss".</summary>
public enum Counter
{
    Main,
    LargeTick,
    SmallTick,
    Tail,
    LargeBonus,
    SmallBonus,
}

/// <summary>A map with everything needed to count score v1 on it.</summary>
public class LegacyMap
{
    public readonly int RulesetId;
    public readonly Ruleset Ruleset;
    public readonly Mod[] Mods;
    public readonly IBeatmap Playable;
    public readonly List<Step> Steps = new List<Step>();
    public readonly int DifficultyStars;
    public readonly double ModMultiplier;
    public readonly int MaxCombo;

    public LegacyMap(IBeatmap beatmap, int rulesetId, Func<Ruleset, Mod[]> mods)
    {
        RulesetId = rulesetId;
        Ruleset = CreateRuleset(rulesetId);
        Mods = mods(Ruleset);

        var working = new FlatWorkingBeatmap(beatmap);
        var source = working.Beatmap;
        Playable = working.GetPlayableBeatmap(Ruleset.RulesetInfo, Mods);

        DifficultyStars = peppyStars(source, rulesetId);
        ModMultiplier = ((ILegacyRuleset)Ruleset).CreateLegacyScoreSimulator()
                                                 .GetLegacyScoreMultiplier(Mods, LegacyBeatmapConversionDifficultyInfo.FromBeatmap(source))
                        * CustomSpeedFactor(Ruleset, Mods, LegacyBeatmapConversionDifficultyInfo.FromBeatmap(source));

        foreach (var obj in Playable.HitObjects)
            add(obj);

        // LINQ sorting is stable: elements at the same time stay in the order of the map
        Steps = Steps.OrderBy(s => s.Time).ToList();
        for (int i = 0; i < Steps.Count; i++)
            Steps[i].Index = i;
        MaxCombo = Steps.Count(s => s.Combo);
    }

    /// <summary>
    /// Stable knows DT only at 1.5x and HT only at 0.75x. At another speed the bonus or penalty is as big
    /// as the change of speed: DT at 1.25x gives half of the bonus. The same is counted in the TSG client.
    /// </summary>
    public static double CustomSpeedFactor(Ruleset ruleset, Mod[] mods, LegacyBeatmapConversionDifficultyInfo difficulty)
    {
        if (mods.OfType<ModRateAdjust>().FirstOrDefault() is not ModRateAdjust mod || mod.SpeedChange.IsDefault)
            return 1;

        double full = ((ILegacyRuleset)ruleset).CreateLegacyScoreSimulator().GetLegacyScoreMultiplier(new Mod[] { mod }, difficulty);
        double wanted = 1 + (full - 1) * (mod.SpeedChange.Value - 1) / (mod.SpeedChange.Default - 1);
        return Math.Max(0.1, wanted) / full;
    }

    public static IBeatmap Read(byte[] osuFile)
    {
        using var reader = new LineBufferedReader(new MemoryStream(osuFile));
        return Decoder.GetDecoder<Beatmap>(reader).Decode(reader);
    }

    public static Ruleset CreateRuleset(int id) => id switch
    {
        0 => new OsuRuleset(),
        1 => new TaikoRuleset(),
        2 => new CatchRuleset(),
        3 => new ManiaRuleset(),
        _ => throw new ArgumentException("unknown ruleset"),
    };

    private static int peppyStars(IBeatmap map, int rulesetId)
    {
        int drain = 0;

        if (map.HitObjects.Count > 0)
        {
            int breaks = map.Breaks.Sum(b => (int)Math.Round(b.EndTime) - (int)Math.Round(b.StartTime));
            drain = ((int)Math.Round(map.HitObjects[^1].StartTime) - (int)Math.Round(map.HitObjects[0].StartTime) - breaks) / 1000;
        }

        var difficulty = map.Difficulty.Clone();
        if (rulesetId == 1)
            difficulty.CircleSize = 2;

        return LegacyRulesetExtensions.CalculateDifficultyPeppyStars(difficulty, map.HitObjects.Count, drain);
    }

    private static Counter? counterOf(HitResult max) => max switch
    {
        HitResult.Great or HitResult.Perfect => Counter.Main,
        HitResult.LargeTickHit => Counter.LargeTick,
        HitResult.SmallTickHit => Counter.SmallTick,
        HitResult.SliderTailHit => Counter.Tail,
        HitResult.LargeBonus => Counter.LargeBonus,
        HitResult.SmallBonus => Counter.SmallBonus,
        _ => null,
    };

    private Step push(HitObject obj, Kind kind, int points = 0, bool combo = false, double? time = null)
    {
        var max = obj.Judgement.MaxResult;
        var step = new Step
        {
            Kind = kind,
            Object = obj,
            Time = time ?? obj.GetEndTime(),
            MaxResult = max,
            Counter = counterOf(max),
            Points = points,
            Combo = combo,
        };
        Steps.Add(step);
        return step;
    }

    private void add(HitObject obj)
    {
        switch (obj)
        {
            // osu!
            case Slider slider:
            {
                Step? head = null;

                foreach (var nested in slider.NestedHitObjects)
                {
                    switch (nested)
                    {
                        case SliderHeadCircle:
                            head = push(nested, Kind.Tick, 30, true);
                            break;

                        case SliderTailCircle:
                            push(nested, Kind.Tail, 30, true);
                            break;

                        case SliderRepeat:
                            push(nested, Kind.Tick, 30, true);
                            break;

                        case SliderTick:
                            push(nested, Kind.Tick, 10, true);
                            break;
                    }
                }

                var body = push(slider, Kind.Body);
                if (body.Counter == null)
                    body.Source = head;
                break;
            }

            case Spinner spinner:
                foreach (var nested in spinner.NestedHitObjects)
                    push(nested, Kind.Bonus, nested is SpinnerBonusTick ? 1100 : 100, time: spinner.EndTime);
                push(spinner, Kind.Main, combo: true);
                break;

            case HitCircle:
                push(obj, Kind.Main, combo: true);
                break;

            // osu!catch
            case JuiceStream or BananaShower:
                foreach (var nested in obj.NestedHitObjects)
                    add(nested);
                break;

            case Banana:
                push(obj, Kind.Bonus, 1100);
                break;

            case TinyDroplet:
                push(obj, Kind.Points, 10);
                break;

            case Droplet:
                push(obj, Kind.Tick, 100, true);
                break;

            case Fruit:
                push(obj, Kind.Main, combo: true);
                break;

            // osu!taiko
            case Hit hit:
            {
                var step = push(hit, Kind.Main, combo: true);
                step.Strong = hit.IsStrong;
                step.Kiai = kiai(hit.StartTime);
                break;
            }

            case DrumRoll roll:
                foreach (var tick in roll.NestedHitObjects.OfType<DrumRollTick>())
                {
                    int points = kiai(roll.StartTime) ? (int)(300 * 1.2f) : 300;
                    push(tick, Kind.Bonus, tick.IsStrong ? points + points / 5 : points);
                }

                break;

            case Swell swell:
                push(swell, Kind.Bonus).Kiai = kiai(swell.EndTime);
                break;

            // osu!mania
            case osu.Game.Rulesets.Mania.Objects.HoldNote hold:
                push(hold.Head, Kind.Main, combo: true);
                push(hold.Tail, Kind.Main, combo: true);
                break;

            case osu.Game.Rulesets.Mania.Objects.Note:
                push(obj, Kind.Main, combo: true);
                break;
        }
    }

    private bool kiai(double time) => Playable.ControlPointInfo.EffectPointAt(time).KiaiMode;

    /// <summary>
    /// Score v1 of a play, from the results already written into <see cref="Steps"/>.
    /// The formulas are those of stable, the same that lazer uses to convert stable scores.
    /// </summary>
    public long Count()
    {
        if (RulesetId == 3)
            return countMania();

        long score = 0;
        int combo = 0;

        foreach (var step in Steps)
        {
            switch (step.Kind)
            {
                case Kind.Main:
                    if (step.Hit)
                    {
                        score += RulesetId == 1 ? taikoHit(step, combo) : comboHit(valueOf(step.Result!.Value), combo);
                        combo++;
                    }
                    else if (step.Result == HitResult.Miss)
                        combo = 0;

                    break;

                case Kind.Tick:
                    if (step.Hit)
                    {
                        score += step.Points;
                        combo++;
                    }
                    else if (step.Result != null)
                        combo = 0;

                    break;

                case Kind.Tail:
                    if (step.Hit)
                    {
                        score += step.Points;
                        combo++;
                    }

                    break;

                case Kind.Body:
                {
                    var result = step.Source != null ? step.Source.Result : step.Result;
                    if (result != null && result.Value.IsHit())
                        score += comboHit(valueOf(result.Value), combo);
                    break;
                }

                case Kind.Points:
                case Kind.Bonus:
                    if (step.Hit)
                        score += step.Object is Swell ? swell(step, combo) : step.Points;
                    break;
            }
        }

        return score;
    }

    /// <summary>The highest combo of the results written into <see cref="Steps"/>, to compare with the one the client reported.</summary>
    public int HighestCombo()
    {
        int combo = 0, highest = 0;

        foreach (var step in Steps.Where(s => s.Combo && s.Result != null))
        {
            if (step.Hit)
                highest = Math.Max(highest, ++combo);
            else if (step.Kind != Kind.Tail)
                combo = 0;
        }

        return highest;
    }

    private static int valueOf(HitResult result) => result switch
    {
        HitResult.Great or HitResult.Perfect => 300,
        HitResult.Good => 200,
        HitResult.Ok => 100,
        HitResult.Meh => 50,
        _ => 0,
    };

    private int comboHit(int value, int combo)
        => value + (int)(Math.Max(0, combo - 1) * (value / 25 * (DifficultyStars * ModMultiplier)));

    private int taikoHit(Step step, int combo)
    {
        int value = step.Result == HitResult.Great ? 300 : 150;
        value += (int)(value / 35 * 2 * (DifficultyStars + 1) * ModMultiplier) * (Math.Min(100, combo) / 10);
        if (step.Kiai)
            value = (int)(value * 1.2f);
        return step.Strong && step.StrongHit ? value * 2 : value;
    }

    private int swell(Step step, int combo)
    {
        int value = 300 + (int)(300 / 35 * 2 * (DifficultyStars + 1) * ModMultiplier) * (Math.Min(100, combo) / 10);
        if (step.Kiai)
            value = (int)(value * 1.2f);
        return value * 2;
    }

    /// <summary>Half of the million comes from the results, half from a bonus that drops with bad hits.</summary>
    private long countMania()
    {
        var notes = Steps.Where(s => s.Kind == Kind.Main).ToArray();
        if (notes.Length == 0)
            return 0;

        double perNote = 1_000_000 * ModMultiplier * 0.5 / notes.Length;
        double bonus = 100;
        double total = 0;

        foreach (var note in notes)
        {
            (int value, int bonusValue, double change) = note.Result switch
            {
                HitResult.Perfect => (320, 32, 2.0),
                HitResult.Great => (300, 32, 1.0),
                HitResult.Good => (200, 16, -8),
                HitResult.Ok => (100, 8, -24),
                HitResult.Meh => (50, 4, -44),
                _ => (0, 0, double.NegativeInfinity),
            };

            bonus = Math.Clamp(bonus + change, 0, 100);
            total += perNote * value / 320 + perNote * bonusValue * Math.Sqrt(bonus) / 320;
        }

        return (long)Math.Round(total);
    }

    /// <summary>
    /// Numbers of finished combos (coloured sections) without a mistake, as stable counts them in osu!:
    /// geki when every hit in it was a 300, katu when there was a 100 but no 50 or miss.
    /// </summary>
    public (int geki, int katu) CountSections()
    {
        int geki = 0, katu = 0;
        bool all300 = true, clean = true;
        var results = Steps.Where(s => s.Kind is Kind.Main or Kind.Body)
                           .ToDictionary(s => s.Object, s => s.Source != null ? s.Source.Result : s.Result);

        for (int i = 0; i < Playable.HitObjects.Count; i++)
        {
            var obj = Playable.HitObjects[i];
            var next = i + 1 < Playable.HitObjects.Count ? Playable.HitObjects[i + 1] : null;
            var result = results.GetValueOrDefault(obj) ?? HitResult.Miss;
            all300 &= result == HitResult.Great;
            clean &= result is HitResult.Great or HitResult.Ok;

            // in stable a spinner is always a section of its own
            if (next != null && obj is not Spinner && next is not Spinner && next is not IHasComboInformation { NewCombo: true })
                continue;

            if (all300)
                geki++;
            else if (clean)
                katu++;
            all300 = clean = true;
        }

        return (geki, katu);
    }
}
