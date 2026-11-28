using System.Threading.Tasks;
using Calc;

namespace Calc.Tests;

public class NumbersTests
{
    [Test]
    public async Task Clamp()
    {
        await Assert.That(Numbers.Clamp(5, 0, 3)).IsEqualTo(3);
        await Assert.That(Numbers.Clamp(-1, 0, 3)).IsEqualTo(0);
        await Assert.That(Numbers.Clamp(2, 0, 3)).IsEqualTo(2);
    }

    // Zero is never checked on purpose, so some mutants survive.
    [Test]
    public async Task SignWeak()
    {
        await Assert.That(Numbers.Sign(5)).IsEqualTo(1);
        await Assert.That(Numbers.Sign(-5)).IsEqualTo(-1);
    }
}
