using System;
using System.IO;
using System.Threading;
using Calc;
using Xunit;

namespace Calc.Tests;

// With E2E_SLOW_AFTER=N set (the stryker-net-oom mutationslow row), every run of these tests after the first N sleeps:
// from then on each mutant of Slow runs into Stryker.NET's own timeout (its config's additional-timeout in that row),
// so the run outlives its --timeout after a few mutants were measured. The initial test run counts too.
public class SlowTests
{
    private static void Gate()
    {
        if (!int.TryParse(Environment.GetEnvironmentVariable("E2E_SLOW_AFTER"), out var after))
        {
            return;
        }
        const string counter = "/tmp/e2e-stryker-net-runs";
        var seen = File.Exists(counter) && int.TryParse(File.ReadAllText(counter), out var n) ? n : 0;
        File.WriteAllText(counter, (seen + 1).ToString());
        if (seen >= after)
        {
            Thread.Sleep(TimeSpan.FromHours(1));
        }
    }

    [Fact]
    public void Step()
    {
        Gate();
        Assert.Equal(2, Slow.Step(3));
        Assert.Equal(0, Slow.Step(0));
    }

    [Fact]
    public void Twice()
    {
        Gate();
        Assert.Equal(6, Slow.Twice(3));
    }

    [Fact]
    public void Even()
    {
        Gate();
        Assert.True(Slow.Even(4));
        Assert.False(Slow.Even(3));
    }
}
