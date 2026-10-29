#!/usr/bin/env python3
"""Check that a reworded paper still carries every fact of the reference version.

Compares, per section file, the number macros (\\Num...), citations, labels,
cross-references, figures/tables and equations between a reference copy of the
Overleaf project (v12) and your edited copy. Rewording is free; anything listed
as MISSING was dropped and must be put back (or dropped on purpose).

usage: python check_facts.py <reference_project_dir> <edited_project_dir>
"""
import re, sys, glob, os

PATTERNS = {
    "numbers": r"\\(Num[A-Za-z]+)",
    "citations": r"\\cite\{([^}]*)\}",
    "labels": r"\\label\{([^}]*)\}",
    "refs": r"\\(?:eq)?ref\{([^}]*)\}",
    "figures/tables": r"\\(?:figfile|tabfile|includegraphics)(?:\[[^]]*\])?\{([^}]*)\}",
    "equations": r"\\begin\{(equation)\}",
}


def items(text, pat):
    out = []
    for m in re.findall(pat, text):
        out += [x.strip() for x in m.split(",")] if "cite" in pat else [m]
    return out


def strip_comments(t):
    return re.sub(r"(?<!\\)%.*", "", t)


ref_dir, new_dir = sys.argv[1], sys.argv[2]
problems = 0
for ref in sorted(glob.glob(os.path.join(ref_dir, "sections", "*.tex"))):
    name = os.path.basename(ref)
    new = os.path.join(new_dir, "sections", name)
    if not os.path.exists(new):
        print(f"{name}: FILE MISSING"); problems += 1; continue
    a, b = strip_comments(open(ref).read()), strip_comments(open(new).read())
    lines = []
    for kind, pat in PATTERNS.items():
        ra, rb = items(a, pat), items(b, pat)
        missing = sorted(set(ra) - set(rb))
        if kind == "equations" and len(rb) < len(ra):
            missing = [f"{len(ra) - len(rb)} equation(s)"]
        if missing:
            lines.append(f"  MISSING {kind}: {', '.join(missing)}")
    wa, wb = len(a.split()), len(b.split())
    status = "ok" if not lines else "CHECK"
    print(f"{name}: {status}  (words {wa} -> {wb})")
    for l in lines:
        print(l)
    problems += len(lines)
print("\nAll facts, citations, figures and equations still present." if not problems
      else f"\n{problems} item group(s) to check before submitting.")
