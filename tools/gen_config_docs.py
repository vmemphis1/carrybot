"""Generate the README's configuration reference from config.yaml's own comments.

Usage: python tools/gen_config_docs.py [--write]
Prints the markdown table; with --write, replaces the block between the
CONFIG-REFERENCE markers in README.md.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
START, END = "<!-- CONFIG-REFERENCE:START -->", "<!-- CONFIG-REFERENCE:END -->"
OPAQUE = ("profiles", "study.fee_scenarios", "portfolio.sleeves")  # maps of blocks: one row per entry
# Small inline maps documented as a single setting (their fields are described in the comment).
INLINE_LEAVES = ("portfolio.policy", "portfolio.proxies", "portfolio.backtest.global_proxy_weights")
KEY_RE = re.compile(r"^(?P<indent>\s*)(?P<key>[A-Za-z_][A-Za-z0-9_]*):\s*(?P<value>[^#]*?)\s*(#\s*(?P<inline>.*))?$")


def parse(text: str) -> list[tuple[str, str, str]]:
    """Return (dotted key, default, description) for every key, in file order."""
    rows: list[tuple[str, str, str]] = []
    stack: list[tuple[int, str]] = []
    comments: list[str] = []
    for raw in text.splitlines():
        line = raw.rstrip()
        stripped = line.strip()
        if not stripped:
            comments = []
            continue
        if stripped.startswith("#"):
            body = stripped.lstrip("#").strip()
            if set(body) <= set("=-"):
                comments = []
                continue
            comments.append(body)
            continue
        if stripped.startswith("- "):
            comments = []
            continue  # list items are documented by their parent key
        m = KEY_RE.match(line)
        if not m:
            comments = []
            continue
        indent = len(m.group("indent"))
        while stack and stack[-1][0] >= indent:
            stack.pop()
        key = ".".join([k for _, k in stack] + [m.group("key")])
        stack_after = stack + [(indent, m.group("key"))]
        if any(key.startswith(o + ".") and key.count(".") > o.count(".") + 1 for o in OPAQUE):
            stack[:] = stack_after
            comments = []
            continue  # inside an override block: documented by the block's own row
        value = m.group("value")
        desc = " ".join(comments + ([m.group("inline")] if m.group("inline") else []))
        rows.append((key, value if value else "(section)" if not desc else "(block: see config.yaml)", desc))
        stack.append((indent, m.group("key")))
        comments = []
    return rows


def table(rows: list[tuple[str, str, str]]) -> str:
    out = ["| Parameter | Default | What it does |", "|---|---|---|"]
    for key, value, desc in rows:
        if value == "(section)":
            continue
        out.append(f"| `{key}` | `{value.replace('|', '/')}` | {desc.replace('|', '/')} |")
    return "\n".join(out)


def main() -> int:
    rows = parse((ROOT / "config.yaml").read_text())
    md = table(rows)
    if "--write" in sys.argv:
        readme = ROOT / "README.md"
        text = readme.read_text()
        pre, rest = text.split(START, 1)
        _, post = rest.split(END, 1)
        readme.write_text(f"{pre}{START}\n{md}\n{END}{post}")
        print(f"updated {readme} ({sum(1 for r in rows if r[1] != '(section)')} parameters)")
    else:
        print(md)
    return 0


if __name__ == "__main__":
    sys.exit(main())
