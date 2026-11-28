using System.Threading.Tasks;

namespace TUnitSample.Tests;

public class GreeterTests
{
    [Test]
    public async Task Greets() => await Assert.That("hi " + "x").IsEqualTo("hi x");
}
