"""Mutation check: how many small planted mistakes do the new tests catch?

For each changed line of new code, make one small change (>= becomes >, + becomes -,
100 becomes 101 ...), run the tests, and see whether any test fails. A mistake that
no test notices "survives". Some survivors are harmless (equivalent) changes, so
treat the score as a guide, not a proof.
"""
import re
from pathlib import Path

# (name, regex, replacement). The replacement is text, or a function of the match.
OPERATORS = [
    ("ge->gt", r">=", ">"),
    ("le->lt", r"<=", "<"),
    ("gt->ge", r"(?<=\s)>(?=\s)", ">="),  # spaces required, so generics are left alone
    ("lt->le", r"(?<=\s)<(?=\s)", "<="),
    ("eq->ne", r"==", "!="),
    ("ne->eq", r"!=", "=="),
    ("and->or", r"&&", "||"),
    ("or->and", r"\|\|", "&&"),
    ("plus->minus", r"(?<=\s)\+(?=\s)", "-"),
    ("minus->plus", r"(?<=\s)-(?=\s)", "+"),
    ("times->divide", r"(?<=\s)\*(?=\s)", "/"),
    ("true->false", r"\btrue\b", "false"),
    ("false->true", r"\bfalse\b", "true"),
    ("drop !", r"!(?=[\w(])", ""),
    ("int+1", r"(?<![\w.])\d+(?![\w.])", lambda m: str(int(m.group()) + 1)),
    ("int-1", r"(?<![\w.])[1-9]\d*(?![\w.])", lambda m: str(int(m.group()) - 1)),
    ("return->default", r"\breturn\s+(?!default\b)[^;]+;", "return default;"),
    ("divide->times", r"(?<=\s)/(?=\s)", "*"),
    ("mod->times", r"(?<=\s)%(?=\s)", "*"),
    ("add-assign->subtract", r"\+=", "-="),
    ("subtract-assign->add", r"-=", "+="),
    ("inc->dec", r"\+\+", "--"),
    ("dec->inc", r"--", "++"),
    ("empty string", r'"(?:[^"\\]|\\.)+"', '""'),
    ("remove throw", r"\bthrow\s+[^;]+;", ";"),
    ("remove call", r"^\s*(?!(?:return|throw|await|base|this)\b)[\w.?]+\(.*\);\s*$", ";"),
    ("swap method", r"(?<=\.)(?:Min|Max|First|Last|FirstOrDefault|LastOrDefault|Any|All|"
                    r"StartsWith|EndsWith|ToUpper|ToLower|ToUpperInvariant|ToLowerInvariant)(?=[(<])",
     lambda m: SWAPS[m.group()]),
]
PAIRS = [("Min", "Max"), ("First", "Last"), ("FirstOrDefault", "LastOrDefault"), ("Any", "All"),
         ("StartsWith", "EndsWith"), ("ToUpper", "ToLower"), ("ToUpperInvariant", "ToLowerInvariant")]
SWAPS = {**dict(PAIRS), **{b: a for a, b in PAIRS}}
SKIP_LINE = re.compile(r"^\s*(//|/\*|\*|using\s|namespace\s|\[)")


def _in_string(code, position):
    return code[:position].count('"') % 2 == 1


def ignored(root):
    """Mutants known to change nothing, from `.mutation-ignore` lines 'file:line:operator'."""
    path = Path(root, ".mutation-ignore")
    if not path.exists():
        return set()
    rows = [l.strip() for l in path.read_text(encoding="utf-8").splitlines()]
    return {tuple(r.rsplit(":", 2)) for r in rows if r and not r.startswith("#")}


def candidates(root, changed):
    """All single-edit mutants on changed lines: dicts with file, line, start, end, new."""
    found, skip = [], ignored(root)
    for rel, lines in sorted(changed.items()):
        path = Path(root, rel)
        if path.suffix != ".cs" or not path.exists():
            continue
        text = path.read_text(encoding="utf-8-sig").splitlines()
        for number in sorted(lines):
            if not 1 <= number <= len(text) or SKIP_LINE.match(text[number - 1]):
                continue
            code = text[number - 1].split("//")[0]
            for name, pattern, replacement in OPERATORS:
                for match in re.finditer(pattern, code):
                    if _in_string(code, match.start()):
                        continue
                    if (rel, str(number), name) in skip:
                        continue
                    new = replacement(match) if callable(replacement) else replacement
                    found.append({"file": rel, "line": number, "start": match.start(),
                                  "end": match.end(), "operator": name, "new": new,
                                  "code": text[number - 1].strip()})
    return found


def split(found):
    """Alternate mutants into two sets: one the agent may be shown, one kept for the final score."""
    return found[0::2], found[1::2]


def pick(found, limit):
    """At most `limit` mutants, spread evenly so every region is represented."""
    if limit <= 0 or len(found) <= limit:
        return found
    step = len(found) / limit
    return [found[int(i * step)] for i in range(limit)]


def apply(root, mutant):
    """Edit the file; returns the original text so the caller can restore it."""
    path = Path(root, mutant["file"])
    raw = path.read_bytes()
    lines = raw.decode("utf-8-sig").splitlines(keepends=True)
    row = lines[mutant["line"] - 1]
    lines[mutant["line"] - 1] = row[:mutant["start"]] + mutant["new"] + row[mutant["end"]:]
    path.write_text("".join(lines), encoding="utf-8", newline="")
    return raw


def run(workspace, chosen, new_classes):
    """Run each chosen mutant against the tests."""
    killed_new = killed_old = invalid = 0
    survivors = []
    for mutant in chosen:
        path = Path(workspace.root, mutant["file"])
        original = apply(workspace.root, mutant)
        try:
            counts, _, _ = workspace.test(coverage=False, restore=False)
        finally:
            path.write_bytes(original)
        if counts["total"] == 0:
            invalid += 1  # did not compile or timed out
        elif counts["passed"] == counts["total"] and counts["ok"]:
            survivors.append({k: mutant[k] for k in ("file", "line", "operator", "new", "code")})
        elif any(c.split(".")[-1] in new_classes for c in counts["failed_classes"]):
            killed_new += 1
        else:
            killed_old += 1  # only the old tests noticed
    valid = killed_new + killed_old + len(survivors)
    return {"candidates": len(chosen), "invalid": invalid, "valid": valid,
            "killed_by_new_tests": killed_new, "killed_by_old_tests_only": killed_old,
            "score": round(killed_new / valid, 2) if valid else None, "survivors": survivors}
