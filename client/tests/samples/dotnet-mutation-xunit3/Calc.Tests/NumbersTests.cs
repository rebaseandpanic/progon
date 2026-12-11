using Calc;
using Xunit;

namespace Calc.Tests;

public class NumbersTests
{
    [Fact]
    public void Clamp()
    {
        Assert.Equal(3, Numbers.Clamp(5, 0, 3));
        Assert.Equal(0, Numbers.Clamp(-1, 0, 3));
        Assert.Equal(2, Numbers.Clamp(2, 0, 3));
    }

    // Zero is never checked on purpose, so some mutants survive.
    [Fact]
    public void SignWeak()
    {
        Assert.Equal(1, Numbers.Sign(5));
        Assert.Equal(-1, Numbers.Sign(-5));
    }
}
