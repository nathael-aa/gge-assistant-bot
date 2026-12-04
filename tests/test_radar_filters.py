import re

import pytest

import utils
from cogs.radar import _filters_line
from utils import SUPPORTED_LANGS


@pytest.fixture(scope="module", autouse=True)
def _langs():
    utils.charger_langues()


@pytest.mark.parametrize("lang", SUPPORTED_LANGS)
def test_filters_line_is_translated(lang):
    prefs = {"raison": "spy", "pseudo": True, "colombe": True, "position": False}
    line = _filters_line(lang, prefs)
    assert utils.t(lang, "rad_btn_pseudo") in line
    assert utils.t(lang, "rad_btn_dove") in line
    assert utils.t(lang, "rad_btn_pos") not in line
    assert "spy" not in line and not re.search(r"\{(?!e_)[^{}]*\}", line)


def test_filters_line_without_filter():
    assert _filters_line("en", {"raison": "spy", "mouvements": False}) == utils.t("en", "rad_list_no_filter")
