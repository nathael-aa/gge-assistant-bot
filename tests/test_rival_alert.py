import re

import pytest

import utils
from cogs.evenements import rival_alert_desc
from utils import SUPPORTED_LANGS, format_num

# Emoji placeholders ({e_...}) are filled from the live emoji list, which tests do not load.
RAW_PLACEHOLDER = re.compile(r"\{(?!e_)[^{}]*\}")


@pytest.mark.parametrize("lg", SUPPORTED_LANGS)
@pytest.mark.parametrize("mon_score", [1_000, 4_000])  # overtaken / closing in
def test_rival_alert_has_no_raw_placeholder(lg, mon_score):
    utils.charger_langues()
    desc = rival_alert_desc(lg, "Rival42", 5_000, mon_score, 5_000 / mon_score * 100)
    assert "Rival42" in desc
    assert format_num(5_000) in desc and format_num(mon_score) in desc
    assert not RAW_PLACEHOLDER.search(desc), desc
