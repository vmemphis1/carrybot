from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from carrybot.config import Config, load_config, with_overrides

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="session")
def base_cfg() -> Config:
    return load_config(ROOT / "config.yaml")


@pytest.fixture
def cfg(base_cfg: Config) -> Config:
    return base_cfg


def override(cfg: Config, **sections) -> Config:
    """override(cfg, strategy={"haircut": 0.5})"""
    return with_overrides(cfg, sections)


def run(coro):
    return asyncio.run(coro)
