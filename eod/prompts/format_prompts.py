#!/usr/bin/env python3
"""Tiny formatter for Earn or Die prompt templates (stdlib only).

Usage:
  python3 format_prompts.py <template> [key=value ...]
      Load <template> (a filename in this folder, or a path), replace
      {footer} with the contents of footer.txt and each {key} with the
      value given as key=value, then print the result.

  python3 format_prompts.py --check
      Verify every template (except footer.txt and winner.txt) contains
      the {footer} placeholder, and list all placeholders per file.
"""
import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
FOOTER_EXEMPT = {"footer.txt", "winner.txt"}
PLACEHOLDER = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)\}")


def load(name):
    p = Path(name)
    if not p.exists():
        p = HERE / name
    return p.read_text(encoding="utf-8")


def render(name, values):
    text = load(name)
    if "{footer}" in text:
        text = text.replace("{footer}", load("footer.txt").rstrip("\n"))
    for key, value in values.items():
        text = text.replace("{" + key + "}", value)
    return text


def check():
    ok = True
    for path in sorted(HERE.glob("*.txt")):
        placeholders = sorted(set(PLACEHOLDER.findall(path.read_text(encoding="utf-8"))))
        listing = ", ".join("{%s}" % p for p in placeholders) or "(none)"
        if path.name in FOOTER_EXEMPT:
            status = "EXEMPT"
        elif "footer" in placeholders:
            status = "OK - has {footer}"
        else:
            status = "FAIL - MISSING {footer}"
            ok = False
        print(f"{path.name}: {status} | placeholders: {listing}")
    print("CHECK:", "PASS" if ok else "FAIL")
    return 0 if ok else 1


def main(argv):
    if not argv:
        print(__doc__)
        return 2
    if argv[0] == "--check":
        return check()
    values = {}
    for arg in argv[1:]:
        if "=" not in arg:
            print(f"error: expected key=value, got {arg!r}", file=sys.stderr)
            return 2
        key, value = arg.split("=", 1)
        values[key] = value
    print(render(argv[0], values))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
