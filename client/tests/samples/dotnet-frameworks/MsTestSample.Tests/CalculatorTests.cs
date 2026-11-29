using Microsoft.VisualStudio.TestTools.UnitTesting;

namespace MsTestSample.Tests;

public static class Calculator
{
    public static int Add(int a, int b) => a + b;
    public static int Divide(int a, int b) => b == 0 ? throw new System.DivideByZeroException("e2e-divide-by-zero") : a / b;
}

[TestClass]
public class CalculatorTests
{
    [TestMethod]
    public void AddPasses() => Assert.AreEqual(3, Calculator.Add(1, 2));

    [TestMethod]
    public void AddFails() => Assert.AreEqual(5, Calculator.Add(2, 2), "e2e-add");

    [TestMethod, Ignore("not today")]
    public void Skipped() { }

    [TestMethod]
    [DataRow(2, 1, 2)]
    [DataRow(4, 2, 3)]
    public void DivideTheory(int a, int b, int expected) => Assert.AreEqual(expected, Calculator.Divide(a, b), "e2e-divide");

    [TestMethod]
    public void Throws() => Calculator.Divide(1, 0);
}

[TestClass]
public class GreeterTests
{
    [TestMethod]
    public void Greets() => Assert.AreEqual("hi x", "hi " + "x");
}
