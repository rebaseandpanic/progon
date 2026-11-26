using System.Threading;
using Xunit;

namespace Sample.Mtp.Tests;

public class HangTests
{
    [Fact]
    [Trait("Category", "Hang")]
    public void HangsForever() => Thread.Sleep(Timeout.Infinite);
}
