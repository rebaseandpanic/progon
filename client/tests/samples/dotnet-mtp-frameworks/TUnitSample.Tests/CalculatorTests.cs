using System.Threading.Tasks;

namespace TUnitSample.Tests;

public static class Calculator
{
    public static int Add(int a, int b) => a + b;
    public static int Divide(int a, int b) => b == 0 ? throw new System.DivideByZeroException("e2e-divide-by-zero") : a / b;
}

public class CalculatorTests
{
    [Test]
    public async Task AddPasses() => await Assert.That(Calculator.Add(1, 2)).IsEqualTo(3);

    [Test]
    public async Task AddFails() => await Assert.That(Calculator.Add(2, 2)).IsEqualTo(5).Because("e2e-add");

    [Test, Skip("not today")]
    public void Skipped() { }

    [Test]
    [Arguments(2, 1, 2)]
    [Arguments(4, 2, 3)]
    public async Task DivideTheory(int a, int b, int expected) => await Assert.That(Calculator.Divide(a, b)).IsEqualTo(expected).Because("e2e-divide");

    [Test]
    public void Throws() => Calculator.Divide(1, 0);

    [Test, Category("Slow")]
    public async Task SlowPasses() => await Task.Delay(10);
}
