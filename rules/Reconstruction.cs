using osu.Game.Rulesets.Scoring;

namespace Tsg.Rules;

/// <summary>State of the play as the client reported it together with a packet of replay frames.</summary>
public record Snapshot(double Time, IReadOnlyDictionary<HitResult, int> Statistics, int Combo);

/// <summary>
/// Puts results of a play on the elements of the map.
///
/// The client sends the running totals about five times a second. Between two packets only a few
/// elements are judged and always in the order of the map, so the totals say what was hit.
/// The only guess is the order of different results inside one packet, and the combo narrows it down.
/// </summary>
public class Reconstruction
{
    private static readonly HitResult[] main = { HitResult.Miss, HitResult.Meh, HitResult.Ok, HitResult.Good, HitResult.Great, HitResult.Perfect };

    // how far before the end of a packet a missed slider end may still be waiting for its result
    private const double tail_leniency = 40;

    private readonly LegacyMap map;
    private readonly Dictionary<Counter, Queue<Step>> waiting;
    private Dictionary<HitResult, int> previous = new Dictionary<HitResult, int>();

    /// <summary>Packets in which the order of results had to be guessed.</summary>
    public int Guessed { get; private set; }

    /// <summary>Results the client reported but the map has no elements for them.</summary>
    public int Surplus { get; private set; }

    /// <summary>Elements that never got a result.</summary>
    public int Missing => waiting.Where(w => w.Key is Counter.Main or Counter.LargeTick).Sum(w => w.Value.Count);

    /// <summary>Totals that went down between packets, which cannot happen in a real play.</summary>
    public int Reversed { get; private set; }

    /// <summary>Long breaks between packets with many hits in them: the connection was lost and some packets with it.</summary>
    public int Gaps { get; private set; }

    private double? lastTime;

    public Reconstruction(LegacyMap map)
    {
        this.map = map;
        waiting = Enum.GetValues<Counter>().ToDictionary(c => c, c => new Queue<Step>(map.Steps.Where(s => s.Counter == c)));
    }

    public void Apply(IEnumerable<Snapshot> snapshots)
    {
        foreach (var snapshot in snapshots)
            apply(snapshot);
    }

    private int difference(Snapshot now, HitResult result)
    {
        int change = now.Statistics.GetValueOrDefault(result) - previous.GetValueOrDefault(result);
        if (change < 0)
            Reversed++;
        return Math.Max(0, change);
    }

    private List<Step> take(Counter counter, int count)
    {
        var taken = new List<Step>();
        while (count-- > 0 && waiting[counter].TryDequeue(out var step))
            taken.Add(step);
        Surplus += count + 1;
        return taken;
    }

    private void apply(Snapshot now)
    {
        var mainResults = main.SelectMany(r => Enumerable.Repeat(r, difference(now, r))).ToList();
        int tickHits = difference(now, HitResult.LargeTickHit), tickMisses = difference(now, HitResult.LargeTickMiss);
        int smallHits = difference(now, HitResult.SmallTickHit), smallMisses = difference(now, HitResult.SmallTickMiss);

        var mains = take(Counter.Main, mainResults.Count);
        var ticks = take(Counter.LargeTick, tickHits + tickMisses);

        fillInOrder(take(Counter.SmallTick, smallHits + smallMisses), HitResult.SmallTickHit, smallHits, HitResult.SmallTickMiss);
        var tails = fillTails(now.Time, difference(now, HitResult.SliderTailHit));
        fillBonus(mains, difference(now, HitResult.LargeBonus), difference(now, HitResult.SmallBonus));

        if (mains.Count > 50 && now.Time - (lastTime ?? map.Steps[0].Time) > 3000)
            Gaps++;
        lastTime = now.Time;

        int misses = mainResults.Count(r => r == HitResult.Miss);
        var hits = mainResults.Where(r => r != HitResult.Miss).ToList();
        if ((misses + tickMisses > 0 && hits.Count + tickHits > 0) || hits.Distinct().Count() > 1)
            Guessed++;

        // breaks go where the reported combo says the last one was, the rest right before it
        var order = mains.Concat(ticks).Concat(tails).OrderBy(s => s.Index).ToList();
        int lastBreak = misses + tickMisses == 0 ? -1 : findLastBreak(order, misses > 0, tickMisses > 0, now.Combo);

        for (int i = lastBreak; i >= 0; i--)
        {
            if (order[i].Counter == Counter.Main && misses > 0)
            {
                order[i].Result = HitResult.Miss;
                misses--;
            }
            else if (order[i].Counter == Counter.LargeTick && tickMisses > 0)
            {
                order[i].Result = HitResult.LargeTickMiss;
                tickMisses--;
            }
        }

        // only when the combo and the totals disagree
        foreach (var step in order.Where(s => s.Result == null))
        {
            if (step.Counter == Counter.Main && misses > 0)
            {
                step.Result = HitResult.Miss;
                misses--;
            }
            else if (step.Counter == Counter.LargeTick && tickMisses > 0)
            {
                step.Result = HitResult.LargeTickMiss;
                tickMisses--;
            }
        }

        foreach (var step in ticks.Where(s => s.Result == null))
            step.Result = HitResult.LargeTickHit;

        // worse hits in the middle: on average neither better nor worse for the player
        var left = mains.Where(s => s.Result == null).ToList();
        var arranged = arrange(hits);
        for (int i = 0; i < left.Count && i < arranged.Count; i++)
            left[i].Result = arranged[i];

        previous = new Dictionary<HitResult, int>(now.Statistics);
    }

    private static int findLastBreak(List<Step> order, bool main, bool tick, int combo)
    {
        int best = -1, bestDistance = int.MaxValue, after = 0;

        for (int i = order.Count - 1; i >= 0; i--)
        {
            bool possible = order[i].Counter switch
            {
                Counter.Main => main,
                Counter.LargeTick => tick,
                _ => false,
            };

            if (possible && Math.Abs(after - combo) < bestDistance)
            {
                best = i;
                bestDistance = Math.Abs(after - combo);
            }

            if (order[i].Counter != Counter.Tail || order[i].Hit)
                after++;
        }

        return best;
    }

    private static List<HitResult> arrange(List<HitResult> hits)
    {
        var sorted = hits.OrderByDescending(r => r).ToList();
        var front = new List<HitResult>();
        var back = new List<HitResult>();
        for (int i = 0; i < sorted.Count; i++)
            (i % 2 == 0 ? front : back).Add(sorted[i]);
        back.Reverse();
        return front.Concat(back).ToList();
    }

    private static void fillInOrder(List<Step> steps, HitResult hit, int hits, HitResult miss)
    {
        for (int i = 0; i < steps.Count; i++)
            steps[i].Result = i < hits ? hit : miss;
    }

    /// <summary>A missed slider end is not reported by name, it shows only as an end that should have been hit by now.</summary>
    private List<Step> fillTails(double time, int hits)
    {
        var queue = waiting[Counter.Tail];
        var due = new List<Step>();
        while (queue.TryPeek(out var step) && step.Time <= time - tail_leniency)
            due.Add(queue.Dequeue());

        int missed = Math.Max(0, due.Count - hits);
        while (due.Count < hits && queue.TryDequeue(out var step))
            due.Add(step);

        for (int i = 0; i < due.Count; i++)
            due[i].Result = i < missed ? HitResult.IgnoreMiss : HitResult.SliderTailHit;

        return due;
    }

    private void fillBonus(List<Step> mains, int large, int small)
    {
        // osu!taiko: the second key of a strong hit is reported as a large bonus, like a finished swell
        foreach (var step in mains.Where(s => s.Strong).Take(large))
        {
            step.StrongHit = true;
            large--;
        }

        foreach (var step in take(Counter.LargeBonus, large))
            step.Result = HitResult.LargeBonus;
        foreach (var step in take(Counter.SmallBonus, small))
            step.Result = HitResult.SmallBonus;
    }
}
