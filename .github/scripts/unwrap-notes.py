"""Join the hard-wrapped lines of a CHANGELOG entry: GitHub release notes show every newline as a line break.

Reads Markdown on stdin, writes it to stdout. A line continues the previous paragraph or list item unless it is
blank, a heading, the start of a list item, or inside a fenced code block.
"""
import re
import sys

START = re.compile(r"^\s*([-*+]|\d+[.)])\s|^#|^\s*```|^\s*>|^\s*\|")

out, fenced = [], False
for line in sys.stdin.read().splitlines():
    if line.lstrip().startswith("```"):
        fenced = not fenced
        out.append(line)
        continue
    if fenced or not line.strip() or START.match(line) or not out or not out[-1].strip() or out[-1].lstrip().startswith(("#", "```")):
        out.append(line)
    else:
        out[-1] = out[-1].rstrip() + " " + line.strip()
sys.stdout.write("\n".join(out) + "\n")
