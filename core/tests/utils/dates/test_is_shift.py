import pytest

from rustic_ai.core.utils.dates import is_shift


@pytest.mark.parametrize("text", ["+2 days", "-1 day", "push back a week", "2 days later", "bring forward 1 day"])
def test_moves_are_shifts(text):
    assert is_shift(text)


@pytest.mark.parametrize("text", ["friday", "next tuesday 3pm", "in 2 days", "2026-12-09", None, ""])
def test_dates_are_not_shifts(text):
    assert not is_shift(text)
