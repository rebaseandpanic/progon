# Stryker.NET's config (JSON with comments) without its comments, on one line: the text out of strings after `//` to
# the end of its line and between `/*` and `*/` (across lines) is left out, strings are kept as they are (a JSON string
# cannot span lines). The runner looks for a key's value in what it prints.
{
    out = ""
    n = length($0)
    i = 1
    string = 0
    while (i <= n) {
        c = substr($0, i, 1)
        next_c = substr($0, i + 1, 1)
        if (block) {
            if (c == "*" && next_c == "/") { block = 0; i += 2 } else { i++ }
            continue
        }
        if (string) {
            out = out c
            if (c == "\\") { out = out next_c; i += 2; continue }
            if (c == "\"") { string = 0 }
            i++
            continue
        }
        if (c == "\"") { string = 1; out = out c; i++; continue }
        if (c == "/" && next_c == "/") { break }
        if (c == "/" && next_c == "*") { block = 1; i += 2; continue }
        out = out c
        i++
    }
    printf "%s", out
}
