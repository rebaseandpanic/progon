using NUnit.Framework;

namespace NUnitMtpSample.Tests;

public static class Calculator
{
    public static int Add(int a, int b) => a + b;
    public static int Divide(int a, int b) => b == 0 ? throw new System.DivideByZeroException("e2e-divide-by-zero") : a / b;
}

public class CalculatorTests
{
    [Test]
    public void AddPasses() => Assert.That(Calculator.Add(1, 2), Is.EqualTo(3));

    [Test]
    public void AddFails() => Assert.That(Calculator.Add(2, 2), Is.EqualTo(5), "e2e-add");

    [Test, Ignore("not today")]
    public void Skipped() { }

    [TestCase(2, 1, 2)]
    [TestCase(4, 2, 3)]
    public void DivideTheory(int a, int b, int expected) => Assert.That(Calculator.Divide(a, b), Is.EqualTo(expected), "e2e-theory");

    [Test]
    public void Throws() => Calculator.Divide(1, 0);
}

public class GreeterTests
{
    [Test]
    public void Greets() => Assert.That("hi " + "x", Is.EqualTo("hi x"));
}
