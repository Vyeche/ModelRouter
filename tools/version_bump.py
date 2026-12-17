#!/usr/bin/env python3
"""Work out and apply ModelRouter's next numbers (docs/RELEASING.md): RELEASE.FEATURE.BUG plus a build number.

    python3 tools/version_bump.py --bug        a fix: BUG goes up
    python3 tools/version_bump.py --feature    a new feature: FEATURE goes up, BUG back to 0
    python3 tools/version_bump.py --release    a breaking change: RELEASE goes up, FEATURE and BUG back to 0
    python3 tools/version_bump.py              a plain change: only BUILD goes up

Every kind raises BUILD by one: one change merged to main, one build. Run it once, on the branch, before the pull
request; it writes the four numbers in version.py. Use --dry-run to see the result without writing it.

The Gitea tests check run `--check` on every pull request: it fails when BUILD didn't go up, or when a reset was
forgotten, so the number can't sit still while main moves.

Standard library only. Touches nothing but the four number lines in version.py.
"""
import argparse
import os
import re
import subprocess

HERE = os.path.dirname(os.path.realpath(__file__))
ROOT = os.path.dirname(HERE)
NUMBERS = ("RELEASE", "FEATURE", "BUG", "BUILD")
LINE = re.compile(r"^(RELEASE|FEATURE|BUG|BUILD)[ \t]*=[ \t]*(\d+)[ \t]*(#.*)?$", re.MULTILINE)
KINDS = {
    "release": "a breaking change: RELEASE goes up, FEATURE and BUG back to 0",
    "feature": "a new feature: FEATURE goes up, BUG back to 0",
    "bug": "a fix: BUG goes up",
    "build": "a plain change: only BUILD goes up",
}


def read_numbers(text):
    """The four numbers in version.py's text, in NUMBERS order."""
    got = {m.group(1): int(m.group(2)) for m in LINE.finditer(text)}
    missing = [n for n in NUMBERS if n not in got]
    if missing:
        raise SystemExit(f"version.py is missing {', '.join(missing)}")
    return got


def bumped(old, kind):
    """The next numbers for a change of this kind. Every kind raises BUILD by one."""
    new = dict(old)
    new["BUILD"] = old["BUILD"] + 1
    if kind == "release":
        new["RELEASE"] = old["RELEASE"] + 1
        new["FEATURE"] = new["BUG"] = 0
    elif kind == "feature":
        new["FEATURE"] = old["FEATURE"] + 1
        new["BUG"] = 0
    elif kind == "bug":
        new["BUG"] = old["BUG"] + 1
    return new


def written(text, new):
    """version.py's text with the four numbers set; its comments and every other line stay as they are."""
    def one(m):
        tail = f"  {m.group(3)}" if m.group(3) else ""
        return f"{m.group(1)} = {new[m.group(1)]}{tail}"
    return LINE.sub(one, text)


def dotted(numbers):
    return ".".join(str(numbers[k]) for k in NUMBERS)


def base_numbers(repo, ref):
    """The numbers in version.py at `ref`, read from git (the branch this change is based on)."""
    got = subprocess.run(["git", "-C", repo, "show", f"{ref}:version.py"], capture_output=True, text=True)
    if got.returncode != 0:
        raise SystemExit(f"can't read version.py from {ref}: {got.stderr.strip()} (fetch it first)")
    return read_numbers(got.stdout)


def check(repo, ref, text):
    """A pull request's numbers against `ref`'s: BUILD must be higher, and a reset must not be forgotten."""
    old, base = read_numbers(text), base_numbers(repo, ref)
    if old["BUILD"] <= base["BUILD"]:
        raise SystemExit(f"the build number didn't go up ({base['BUILD']} on {ref}, {old['BUILD']} here): run\n"
                         f"  python3 tools/version_bump.py [--bug | --feature | --release]\n"
                         f"for what this change is, and push again. Without it the page would show an old build.")
    if old["RELEASE"] > base["RELEASE"]:
        if old["FEATURE"] or old["BUG"]:
            raise SystemExit(f"RELEASE went up ({base['RELEASE']} -> {old['RELEASE']}) but FEATURE and BUG weren't "
                             f"reset to 0: run  python3 tools/version_bump.py --release")
    elif old["FEATURE"] > base["FEATURE"] and old["BUG"]:
        raise SystemExit(f"FEATURE went up ({base['FEATURE']} -> {old['FEATURE']}) but BUG wasn't reset to 0: run  "
                         f"python3 tools/version_bump.py --feature")
    released = old["RELEASE"] > base["RELEASE"]
    for k in ("RELEASE", "FEATURE", "BUG"):
        if old[k] < base[k]:
            # A release resets everything below it; a feature bump resets BUG only.
            if released or (k == "BUG" and old["FEATURE"] > base["FEATURE"]):
                continue
            raise SystemExit(f"{k} went down ({base[k]} -> {old[k]}): only a release may reset the numbers below it")
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    kind = ap.add_mutually_exclusive_group()
    for k, help_text in KINDS.items():
        kind.add_argument(f"--{k}", action="store_const", const=k, dest="kind", help=help_text)
    ap.add_argument("--check", action="store_true",
                    help="only check (for CI): BUILD must be higher than it is on --base")
    ap.add_argument("--base", default="origin/main", help="the ref to compare with in --check (default: origin/main)")
    ap.add_argument("--repo", default=ROOT, help="the repository to read version.py in (default: this one)")
    ap.add_argument("--dry-run", action="store_true", help="print the next numbers without writing them")
    a = ap.parse_args(argv)
    path = os.path.join(a.repo, "version.py")
    with open(path) as f:
        text = f.read()
    if a.check:
        return check(a.repo, a.base, text)
    kind = a.kind or "build"
    old = read_numbers(text)
    new = bumped(old, kind)
    print(f"{dotted(old)} -> {dotted(new)} ({kind})")
    if not a.dry_run:
        with open(path, "w") as f:
            f.write(written(text, new))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
