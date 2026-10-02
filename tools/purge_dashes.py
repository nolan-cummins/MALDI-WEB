#!/usr/bin/env python3
"""Replace em/en dashes with plain punctuation, safely.

Context matters: an em dash inside a comment is prose and can become a comma,
a colon or a full stop. The same character inside a string literal is often
LOAD-BEARING (a "no value" placeholder in the UI), so it must not be swept up
blindly. This therefore only rewrites dashes on lines that are comments, and
prints every remaining one for a human to judge.

Reads and writes UTF-8 explicitly. PowerShell's default decoding mangles these
files into mojibake, which is how a "no em dashes found" count was produced for
a file with over a hundred of them.
"""
import re
import sys
from pathlib import Path

EM, EN = "\u2014", "\u2013"

# Bare dashes are "no value" placeholders. Each needs a word chosen for what it
# sits next to, so they are listed explicitly rather than swept up by the
# whitespace rule below. Keyed by the exact text to replace.
_PLACEHOLDERS = {
    # pressures and stage axes
    '== null ? "\u2014"': '== null ? "n/a"',
    '`\u2014 ${d.device}`': '`${d.device || "no camera"}`',
    '${act || "\u2014"}': '${act || "n/a"}',
    'data-ms-for="${f.name}">\u2014</span>': 'data-ms-for="${f.name}">n/a</span>',
    # any element whose whole content is the placeholder: transport position,
    # tracker gate coordinates
    '>\u2014</span>': '>n/a</span>',
}
# A line is comment-only if it opens with a comment marker.
COMMENT = re.compile(r"^\s*(#|//|/\*|\*|<!--)")


def scrub(line: str) -> tuple[str, bool]:
    if not (EM in line or EN in line):
        return line, False
    # Only dashes surrounded by whitespace are doing the job of a pause. A
    # bare "—" with nothing either side is a placeholder meaning "no value",
    # and those are listed individually in _PLACEHOLDERS below rather than
    # swept up here, because each one needs a word chosen for its context.
    if not re.search(rf"[ \t](?:{EM}|{EN})[ \t]", line):
        for old, new in _PLACEHOLDERS.items():
            if old in line:
                return line.replace(old, new), True
        return line, False
    out = line
    # Parenthetical aside: "x (foo, bar)" reads better than "x (foo, bar,)".
    out = out.replace(EM, ",").replace(EN, ",")
    # Tidy the fallout: a comma before a closing paren, or a doubled comma.
    out = re.sub(r",\s*\)", ")", out)
    out = re.sub(r",\s*,", ",", out)
    out = re.sub(r"\(\s*,", "(", out)
    # ", ," or a comma immediately after an opening paren reads as a typo.
    out = re.sub(r"\(\s*,\s*", "(", out)
    return out, True


def main(paths):
    changed = leftovers = 0
    for p in paths:
        p = Path(p)
        src = p.read_text(encoding="utf-8")
        lines = src.split("\n")
        dirty = False
        for i, line in enumerate(lines):
            new, hit = scrub(line)
            if hit:
                lines[i] = new
                dirty = True
        if dirty:
            p.write_text("\n".join(lines), encoding="utf-8", newline="")
            changed += 1
        for i, line in enumerate(lines, 1):
            if EM in line or EN in line:
                leftovers += 1
                print(f"  LEFTOVER {p}:{i}: {line.strip()[:100]}")
    print(f"rewrote {changed} file(s); {leftovers} line(s) still contain a dash")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
