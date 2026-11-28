using Reqnroll;
using Xunit;

namespace ReqnrollSample.Tests;

[Binding]
public class CalculatorSteps
{
    private int _a;
    private int _b;
    private int _result;

    [Given("the numbers {int} and {int}")]
    public void GivenTheNumbers(int a, int b) => (_a, _b) = (a, b);

    [When("they are added")]
    public void WhenAdded() => _result = _a + _b;

    [When("they are divided")]
    public void WhenDivided() => _result = _a / _b;

    [Then("the result is {int}")]
    public void ThenTheResultIs(int expected) => Assert.Equal(expected, _result);
}
