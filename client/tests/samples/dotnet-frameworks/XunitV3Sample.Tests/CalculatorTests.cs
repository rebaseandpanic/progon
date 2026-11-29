using System;
using Xunit;

namespace XunitV3Sample.Tests;

public static class Calculator
{
    public static int Add(int a, int b) => a + b;
    public static int Divide(int a, int b) => b == 0 ? throw new DivideByZeroException("e2e-divide-by-zero") : a / b;
}

public class CalculatorTests
{
    [Fact]
    public void AddPasses() => Assert.Equal(3, Calculator.Add(1, 2));

    [Fact]
    public void AddFails() => Assert.True(Calculator.Add(2, 2) == 5, "e2e-add");

    [Fact(Skip = "not today")]
    public void Skipped() { }

    [Theory]
    [InlineData(2, 1, 2)]
    [InlineData(4, 2, 3)]
    public void DivideTheory(int a, int b, int expected) => Assert.True(Calculator.Divide(a, b) == expected, "e2e-divide");

    [Fact]
    public void Throws() => Calculator.Divide(1, 0);
}
