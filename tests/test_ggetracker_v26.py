import pytest

from cogs.kingdoms_league import rank_change
from utils import division_arrow


@pytest.mark.parametrize(
    "ali, expected",
    [
        # emojis not loaded in tests: emo() falls back to the Unicode defaults
        ({"division": 3, "projected_division": 4}, " 📈 🏅"),
        ({"division": 3, "projected_division": 2}, " 📉 🏅"),
        ({"division": 3, "projected_division": 3}, ""),
        ({"division": 3, "projected_division": None}, ""),  # round unknown
        ({"division": 3}, ""),  # field absent (older API answers)
    ],
)
def test_division_arrow(ali, expected):
    assert division_arrow(ali) == expected


@pytest.mark.parametrize(
    "rank, previous, expected",
    [(3, 7, " ▲4"), (7, 3, " ▼4"), (5, 5, ""), (1, None, " 🆕")],
)
def test_rank_change(rank, previous, expected):
    assert rank_change(rank, previous) == expected
