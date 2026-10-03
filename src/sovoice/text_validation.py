from __future__ import annotations


MAX_REQUIRED_TEXT_LENGTH = 10_000


def required_text(value: object, name: str, *, preserve: bool = False) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be a non-empty string")
    if len(value) > MAX_REQUIRED_TEXT_LENGTH:
        raise ValueError(f"{name} is too long")
    return value if preserve else value.strip()
