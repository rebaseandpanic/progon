using System;
using System.Collections.Generic;
using System.Runtime.InteropServices;

namespace Calc;

public static class Alloc
{
    // Keeps n blocks of 64 MiB of native memory (outside the GC heap and its hard limit), each written so its pages
    // are committed. The mutant `i--` of the loop never ends and grows the test host until the kernel's OOM killer
    // of the container's cgroup kills it.
    public static int Fill(int n)
    {
        var blocks = new List<IntPtr>();
        for (var i = 0; i < n; i++)
        {
            var size = 64 * 1024 * 1024;
            var block = Marshal.AllocHGlobal(size);
            for (var j = 0; j < size; j += 4096)
            {
                Marshal.WriteByte(block, j, 1);
            }
            blocks.Add(block);
        }
        foreach (var block in blocks)
        {
            Marshal.FreeHGlobal(block);
        }
        return blocks.Count;
    }
}
