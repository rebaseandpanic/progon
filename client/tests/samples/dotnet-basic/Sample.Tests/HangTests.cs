using System.Threading;
using Xunit;

namespace Sample.Tests;

public class HangTests
{
    [Fact]
    [Trait("Category", "Hang")]
    public void HangsForever() => Thread.Sleep(Timeout.Infinite);
}
