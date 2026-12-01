using Calc;
using Xunit;

namespace Calc.Tests;

public class AllocTests
{
    // 128 MiB of native memory, freed again: the mutants of Fill's loop run the test host out of memory.
    [Fact]
    public void FillKeepsEachBlock()
    {
        Assert.Equal(2, Alloc.Fill(2));
    }
}
