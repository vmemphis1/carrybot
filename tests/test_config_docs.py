"""Every config parameter is documented (in config.yaml and in the README table)."""

from __future__ import annotations

import sys

import yaml

from tests.conftest import ROOT

sys.path.insert(0, str(ROOT / "tools"))
from gen_config_docs import END, INLINE_LEAVES, OPAQUE, START, parse  # noqa: E402


# Maps of blocks (profiles, fee scenarios, ETF sleeves) are documented one entry each;
# small inline maps (INLINE_LEAVES) as one setting.


def leaf_keys(d: dict, prefix: str = "") -> list[str]:
    out = []
    for k, v in d.items():
        path = f"{prefix}{k}"
        if path in INLINE_LEAVES:
            out.append(path)
            continue
        if path in OPAQUE and isinstance(v, dict):
            out += [f"{path}.{name}" for name in v]  # each profile / scenario is one documented entry
            continue
        if isinstance(v, dict):
            out += leaf_keys(v, path + ".")
        else:
            out.append(path)
    return out


def test_every_key_has_a_comment():
    rows = parse((ROOT / "config.yaml").read_text())
    documented = {k for k, v, desc in rows if v != "(section)" and desc}
    keys = set(leaf_keys(yaml.safe_load((ROOT / "config.yaml").read_text())))
    assert keys - documented == set(), f"undocumented config keys: {sorted(keys - documented)}"


def test_readme_reference_is_up_to_date():
    readme = (ROOT / "README.md").read_text()
    block = readme.split(START, 1)[1].split(END, 1)[0]
    keys = leaf_keys(yaml.safe_load((ROOT / "config.yaml").read_text()))
    missing = [k for k in keys if f"`{k}`" not in block]
    assert not missing, f"README config reference is stale; run `python tools/gen_config_docs.py --write`. Missing: {missing}"
