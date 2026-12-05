"""Sign-offs that end the caller's turn straight away (numen/audio.py is_closing)."""

import pytest

from numen.audio import is_closing


@pytest.mark.parametrize("text", [
    "Thank you, that's all.", "Thank you. That's all.", "No thank you, that's all.", "Okay, bye.",
    "Thanks. Bye.", "Goodbye!", "That's it.", "No thanks, nothing else.", "Thanks, have a good day.",
    "No, thank you. That's- That's all.", "No, thank you. Uh- That's all.", "Um, no, that's it.",
])
def test_sign_offs(text):
    assert is_closing(text)


@pytest.mark.parametrize("text", [
    "Thank you.", "Thanks.", "Okay.", "Yes.", "No.",  # may go on: "thanks, and what about..."
    "Thanks, and what about the bundle?", "Is that all the courses?", "What's the bye-law?",
    "That's all I wanted to know about pricing, but what about badges?",
])
def test_not_sign_offs(text):
    assert not is_closing(text)
