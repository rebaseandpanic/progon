using Xunit;

namespace Sample.Mtp.Tests;

public class GreeterTests
{
    [Fact]
    public void Greets() => Assert.Equal("hello, ada", "hello, " + "ada");
}
