# Whether Stryker.NET's JSON config sets its test runner: prints `string` when the `stryker-config` object of the
# root object has a `test-runner` property whose value is a string, nothing else. As Stryker.NET 5.2.0 reads it
# (System.Text.Json, comments skipped): property names are case-sensitive and compared after their escapes are
# decoded; a property out of `stryker-config` does not count; of a repeated property the last one does; `null` or
# another value sets none. It scans for that property and does not validate the JSON: Stryker.NET refuses a file
# that is not JSON itself, and a character that is no JSON is passed over, so the reader always ends.
{ text = text $0 "\n" }

function hexval(c) { return index("0123456789abcdef", tolower(c)) - 1 }

# the string that starts at the quote at `pos`; sets `pos` past its closing quote, `token` to its decoded text
function read_string(    c, out, code, k) {
    out = ""
    pos++
    while (pos <= n) {
        c = substr(text, pos, 1)
        if (c == "\"") { pos++; token = out; return 1 }
        if (c == "\\") {
            c = substr(text, pos + 1, 1)
            if (c == "u") {
                code = 0
                for (k = 2; k <= 5; k++) code = code * 16 + hexval(substr(text, pos + k, 1))
                # a name of the config is ASCII: another character only has to differ from it
                out = out (code > 31 && code < 127 ? sprintf("%c", code) : "\001")
                pos += 6
                continue
            }
            out = out (c == "n" ? "\n" : c == "t" ? "\t" : c == "r" ? "\r" : c == "b" ? "\b" : c == "f" ? "\f" : c)
            pos += 2
            continue
        }
        out = out c
        pos++
    }
    return 0
}

# moves `pos` past white space and comments
function skip(    c, next_c, end) {
    while (pos <= n) {
        c = substr(text, pos, 1)
        next_c = substr(text, pos + 1, 1)
        if (c == " " || c == "\t" || c == "\n" || c == "\r") { pos++; continue }
        if (c == "/" && next_c == "/") {
            end = index(substr(text, pos), "\n")
            pos = end ? pos + end : n + 1
            continue
        }
        if (c == "/" && next_c == "*") {
            end = index(substr(text, pos + 2), "*/")
            pos = end ? pos + 2 + end + 1 : n + 1
            continue
        }
        return
    }
}

END {
    sub(/^\357\273\277/, "", text)  # a UTF-8 byte order mark, which Stryker.NET's reader skips
    n = length(text)
    pos = 1
    depth = 0       # open objects and arrays
    config = 0      # the depth of the stryker-config object, 0 when not in it
    expect_key = 0  # an object's next string is a property name
    key = ""        # the name of the property whose value comes next, at `depth`
    found = ""
    while (pos <= n) {
        skip()
        if (pos > n) break
        c = substr(text, pos, 1)
        if (c == "{" || c == "[") {
            if (c == "{" && depth == 1 && kind[1] == "{" && key == "stryker-config") {
                config = depth + 1
                found = ""  # a repeated stryker-config replaces the one before
            }
            if (config && depth == config && key == "test-runner") found = ""  # an object or an array sets none
            if (c == "[" && depth == 1 && key == "stryker-config") found = ""
            depth++
            kind[depth] = c
            expect_key = (c == "{")
            key = ""
            pos++
            continue
        }
        if (c == "}" || c == "]") {
            if (depth == config) config = 0
            depth--
            expect_key = 0
            key = ""
            pos++
            continue
        }
        if (c == ",") { expect_key = (kind[depth] == "{"); key = ""; pos++; continue }
        if (c == ":") { expect_key = 0; pos++; continue }
        if (c == "\"") {
            if (!read_string()) break
            if (expect_key) { key = token; expect_key = 0; continue }
            if (depth == 1 && key == "stryker-config") found = ""
            if (config && depth == config && key == "test-runner") found = "string"
            continue
        }
        # a literal or a number: null and the others set no runner; a repeated stryker-config that is no object
        # replaces the one before
        if (config && depth == config && key == "test-runner") found = ""
        if (depth == 1 && key == "stryker-config") found = ""
        start = pos
        while (pos <= n && index(" \t\r\n,:]}/", substr(text, pos, 1)) == 0) pos++
        if (pos == start) pos++  # a character that is no JSON (a lone `/`): Stryker.NET refuses the file itself
    }
    if (found != "") print found
}
