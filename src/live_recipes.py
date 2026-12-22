"""Recipes read straight from the community sheet, including while it is still being filled in.

The CSV updater is all-or-nothing. Here a cell that is blank, unrecognised or
contradictory is left empty, and the optimiser skips that one brew.
"""

from __future__ import annotations

import datetime
from dataclasses import dataclass, field

import pandas as pd

from src.alchemy_cleaner import (
    RECIPE_SHEET_URL,
    SPELLING,
    VALID,
    CleanerError,
    clean_matrix,
    clean_text,
    current_matrix,
    download_workbook,
)


@dataclass
class LiveRecipes:
    frame: pd.DataFrame
    sheet: str
    known: int
    total: int
    skipped: list[str] = field(default_factory=list)
    corrected: list[str] = field(default_factory=list)
    fetched_at: datetime.datetime | None = None


def build_live_recipes(payload: bytes, reward_keys: list[str]) -> LiveRecipes:
    matrix = current_matrix(payload, reward_keys)
    grid = clean_matrix(matrix, reward_keys)
    names = matrix.ingredients
    values = [["" for _ in names] for _ in names]
    known, skipped = 0, []
    for i, row in enumerate(names):
        for j in range(i, len(names)):
            left, right = grid[i][j], grid[j][i]
            if left.classification == right.classification == "blank":
                continue
            invalid = next((a for a in (left, right) if a.classification not in VALID), None)
            if invalid:
                skipped.append(f"{row} + {names[j]}: {clean_text(invalid.source_value)}")
            elif left.normalised_value != right.normalised_value:
                skipped.append(f"{row} + {names[j]}: {left.normalised_value} or {right.normalised_value}")
            else:
                values[i][j] = values[j][i] = left.normalised_value
                known += 1
    if not known:
        raise CleanerError(f"{matrix.sheet} has no usable recipes yet.")
    rules = [a.mapping_rule for row in grid for a in row]
    return LiveRecipes(
        frame=pd.DataFrame(values, index=names, columns=names),
        sheet=matrix.sheet,
        known=known,
        total=len(names) * (len(names) + 1) // 2,
        skipped=skipped,
        corrected=list(dict.fromkeys(r.removeprefix(SPELLING) for r in rules if r.startswith(SPELLING))),
        fetched_at=datetime.datetime.now(datetime.timezone.utc),
    )


def fetch_live_recipes(reward_keys: list[str], url: str = RECIPE_SHEET_URL, timeout: int = 20) -> LiveRecipes:
    return build_live_recipes(download_workbook(url, timeout), reward_keys)
