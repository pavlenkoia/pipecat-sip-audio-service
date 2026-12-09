"""Recognize explicit time-zone wording that must not be spoken in interviews."""

import re

_TIMEZONE = re.compile(
    r'\b(?:часов\w*\s+пояс\w*|(?:utc|gmt|мск)\b|'
    r'местн\w*\s+врем(?:я|ен\w*)|время\s+местн\w*|'
    r'по\s+[а-яё-]+(?:ому|ему)\s+времени\b|'
    r'[а-яё-]+(?:ое|ому|ого)\s+время\s+(?:города\s+)?[а-яё-]+)',
    re.IGNORECASE,
)


def has_timezone(text: str) -> bool:
    return bool(_TIMEZONE.search(text))
