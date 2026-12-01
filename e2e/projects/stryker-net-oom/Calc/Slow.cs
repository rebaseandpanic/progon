namespace Calc;

public static class Slow
{
    public static int Step(int n)
    {
        if (n > 0)
        {
            return n - 1;
        }
        return 0;
    }

    public static int Twice(int n) => n * 2;

    public static bool Even(int n) => n % 2 == 0;
}
