using Calc;
using Xunit;

namespace Calc.Tests;

public class WordsTests
{
    // A length of 4 is never checked on purpose, so the boundary mutant of line 7 survives.
    [Fact]
    public void IsShort()
    {
        Assert.True(Words.IsShort("ab"));
        Assert.False(Words.IsShort("abcdef"));
    }
}
