from __future__ import annotations

import pytest

from demo_zero.policy import screen_sensitive_terms


@pytest.mark.parametrize(
    "text",
    [
        "Ek hafta ho gaya, kachra nahi uthaya.",
        "एक हफ्ता हो गया, कचरा नहीं उठाया।",
        "Pichle hafta se paani nahi aa raha hai.",
        "Streetlight has been off for ek hafta in Bhokar.",
    ],
)
def test_hafta_meaning_week_is_not_flagged_sensitive(text: str) -> None:
    assert screen_sensitive_terms(text) == []


@pytest.mark.parametrize(
    "text",
    [
        "Local goons are doing hafta maang from shopkeepers near the market.",
        "Officer hafta mang raha hai for clearing the file.",
        "Hafta vasooli happening near bus stand.",
        "दुकानदार से हफ्ता मांग रहे हैं।",
        "बाजार में हफ्ता वसूली हो रही है।",
        "अवैध वसूली की शिकायत है।",
    ],
)
def test_hafta_extortion_phrases_are_flagged_sensitive(text: str) -> None:
    assert screen_sensitive_terms(text) != []
