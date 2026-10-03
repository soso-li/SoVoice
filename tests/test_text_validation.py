from __future__ import annotations

import pytest

from sovoice.text_validation import required_text


def test_required_text_preserves_or_trims_with_one_shared_limit() -> None:
    assert required_text("  hello  ", "text") == "hello"
    assert required_text("  hello  ", "text", preserve=True) == "  hello  "

    with pytest.raises(ValueError, match="non-empty"):
        required_text("   ", "text")
    with pytest.raises(ValueError, match="too long"):
        required_text("x" * 10_001, "text")
