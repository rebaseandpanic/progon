using Xunit;

namespace XunitV3Sample.Tests;

public class GreeterTests
{
    [Fact]
    public void Greets() => Assert.Equal("hello, ada", "hello, " + "ada");
}
