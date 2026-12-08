"""Lightweight lesson matching, adapted from super-memory's search.py.

Copyright (c) 2026 chaocai2001. Distributed under the MIT license in LICENSE.
Tokenization is reused locally; this module has no super-memory dependency.
"""

from __future__ import annotations

import re

from .schema import ValidationError

STOP_WORDS = frozenset("a an and or the of to in on for with is are be as by".split())


def normalize_queries(query: str | list[str]) -> list[str]:
    if isinstance(query, str):
        queries = [query]
    elif isinstance(query, list):
        queries = query
    else:
        raise ValidationError("query must be a string or a list of non-empty strings")
    if not queries or any(not isinstance(item, str) or not item.strip() for item in queries):
        raise ValidationError("query must contain non-empty strings")
    return list(dict.fromkeys(item.strip() for item in queries))


def tokenize(text: str) -> set[str]:
    """ASCII words and CJK bigrams, retaining lone CJK characters."""
    text = text.lower()
    tokens = set(re.findall(r"[a-z0-9_]+(?:[\-\.][a-z0-9_]+)*", text))
    for run in re.findall(r"[一-鿿]+", text):
        if len(run) == 1:
            tokens.add(run)
        else:
            tokens.update(run[index:index + 2] for index in range(len(run) - 1))
    return tokens - STOP_WORDS


def weak_tokenize(text: str) -> set[str]:
    """Low-confidence CJK unigrams and simple English stems."""
    text = text.lower()
    weak = set()
    for run in re.findall(r"[一-鿿]+", text):
        if len(run) > 1:
            weak.update(run)
    for token in re.findall(r"[a-z]+", text):
        if len(token) > 4:
            for suffix in ("ing", "ed", "es", "s"):
                if token.endswith(suffix) and len(token) - len(suffix) >= 3:
                    weak.add(token[:-len(suffix)])
                    break
    return weak - tokenize(text) - STOP_WORDS


def score_lesson(statement: str, when: str, query: str) -> float:
    query_terms = tokenize(query)
    statement_terms = tokenize(statement)
    when_terms = tokenize(when)
    statement_matches = query_terms & statement_terms
    when_matches = query_terms & when_terms
    strong_matches = statement_matches | when_matches
    score = 5.0 * len(statement_matches) + 3.0 * len(when_matches)

    # Derive weak query terms only from words that did not already match strongly.
    unmatched = query_terms - strong_matches
    weak_query = weak_tokenize(" ".join(sorted(unmatched)))
    weak_fields = weak_tokenize(statement) | weak_tokenize(when)
    weak_matches = (
        weak_query & (statement_terms | when_terms | weak_fields)
    ) | (unmatched & weak_fields)
    strong_aliases = strong_matches | weak_tokenize(" ".join(sorted(strong_matches)))
    weak_matches -= strong_aliases
    return score + min(0.5 * len(weak_matches), 2.0)
