"""Zero-AI deterministic contract test ensuring frontend STRATEGY_GLOSSARY stays in sync with backend strategies."""

from __future__ import annotations

import re
from pathlib import Path

from cairn.strategy import list_strategy_metadata

_GLOSSARY_PATH = Path(__file__).resolve().parents[1] / "web" / "src" / "lib" / "glossary.ts"


def _parse_strategy_glossary_titles(ts_source: str) -> dict[str, str]:
    """Extract `{strategy_key: title}` from `STRATEGY_GLOSSARY` in `web/src/lib/glossary.ts`."""
    m = re.search(
        r"export const STRATEGY_GLOSSARY:[\s\S]*?=\s*\{([\s\S]*?)\n\};",
        ts_source,
    )
    assert m is not None, "Could not locate STRATEGY_GLOSSARY block in web/src/lib/glossary.ts"
    block = m.group(1)

    entries: dict[str, str] = {}
    for key_match in re.finditer(r"^\s{2}([a-z0-9_]+):\s*\{\s*\n\s*title:\s*\"([^\"]+)\"", block, re.MULTILINE):
        entries[key_match.group(1)] = key_match.group(2)
    return entries


def test_frontend_strategy_glossary_matches_backend_metadata() -> None:
    """Every registered backend strategy must exist in STRATEGY_GLOSSARY with an identical display_name."""
    source = _GLOSSARY_PATH.read_text(encoding="utf-8")
    glossary_titles = _parse_strategy_glossary_titles(source)
    backend_strats = list_strategy_metadata()

    missing: list[str] = []
    mismatched: list[str] = []
    for meta in backend_strats:
        stype = str(meta["type"]).lower()
        display_name = str(meta["display_name"]).strip()
        if stype not in glossary_titles:
            missing.append(f"{stype} ({display_name})")
        elif glossary_titles[stype] != display_name:
            mismatched.append(f"{stype}: backend='{display_name}' != glossary='{glossary_titles[stype]}'")

    assert not missing, f"Strategies missing from web/src/lib/glossary.ts: {missing}"
    assert not mismatched, f"Strategy title drift between backend & glossary.ts: {mismatched}"
