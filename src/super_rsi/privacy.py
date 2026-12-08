from __future__ import annotations

import re

from .schema import EvidenceError

SECRET_PATTERNS = [
    re.compile(r"(?i)\b(?:api[_-]?key|token|secret|password)\s*[:=]\s*\S+"),
    re.compile(r"\b(?:sk|pk)-[A-Za-z0-9_-]{12,}"),
    re.compile(r"(?:/Users/|/home/)[^/\s]+"),
    re.compile(r"[A-Za-z]:\\Users\\[^\\\s]+"),
]


def assert_public_text(text: str, project: str = "") -> None:
    for pattern in SECRET_PATTERNS:
        if pattern.search(text):
            raise EvidenceError("public lesson contains a secret or user-specific path")
    if len(project) >= 4 and project.lower() in text.lower():
        raise EvidenceError("public lesson still contains its source project identifier")
