"""Masking of personal data. Pattern matching only: it finds emails and phone numbers
written in common ways, and misses names, addresses and unusual formats."""

import re
from typing import Any

EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+")
# An optional +, then 9 to 15 digits. Between two digits there may be up to two of:
# space, dot, dash, bracket. Two are needed for numbers written like "(020) 7946-0018".
PHONE = re.compile(r"(?<![\w.])\+?\(?\d(?:[\s().-]{0,2}\d){8,14}(?![\w])")


def mask_text(text: str) -> str:
    return PHONE.sub("[phone]", EMAIL.sub("[email]", text))


def mask_personal_data(value: Any) -> Any:
    """Return a copy with emails and phone numbers masked in every string, at any depth."""
    if isinstance(value, str):
        return mask_text(value)
    if isinstance(value, list):
        return [mask_personal_data(item) for item in value]
    if isinstance(value, dict):
        return {mask_text(key) if isinstance(key, str) else key: mask_personal_data(item) for key, item in value.items()}
    return value
