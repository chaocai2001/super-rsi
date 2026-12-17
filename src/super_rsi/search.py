"""Lightweight lesson matching, adapted from super-memory's search.py.

Copyright (c) 2026 chaocai2001. Distributed under the MIT license in LICENSE.
Tokenization is reused locally; this module has no super-memory dependency.
"""

from __future__ import annotations

import json
import re
from itertools import combinations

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


SCHEMA_KEYS = frozenset({
    "when", "not_when", "required_capabilities", "lesson_id", "scope", "statement", "privacy_scope",
    "task_id", "session_id", "recall_id", "outcome_source", "observation_summary",
})


def score_lesson(statement: str, when: str, query: str) -> float:
    query_terms = tokenize(query)
    if query_terms <= SCHEMA_KEYS:
        return 0.0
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


# Deliberately narrower than machine translation. Expansion is a tiebreaker
# below even a weak original match, and never changes the stored query.
PHRASES = {
    "经验召回": "lesson recall", "召回": "recall", "经验复用": "lesson reuse",
    "反馈": "feedback", "证据": "evidence", "结果时间": "outcome timestamp",
    "任务重试": "worker retry", "重试": "retry", "退避": "backoff",
    "后台任务": "background worker", "修复": "repair", "测试收集": "test collection",
    "会话过滤": "session exclusion", "增量日志": "incremental log",
    "数据库迁移": "database migration", "回滚": "rollback",
}


def expand_query(query: str) -> str:
    words = tokenize(query)
    extra = []
    for chinese, english in PHRASES.items():
        if chinese in query:
            extra.append(english)
        elif set(english.split()) <= words:
            extra.append(chinese)
    return " ".join(extra)


def retrieval_score(statement: str, when: str, queries: list[str], expansions: list[str]) -> float:
    direct = max(score_lesson(statement, when, query) for query in queries)
    if direct or not expansions:
        return direct
    # Ignore weak single-character/stem matches from translated phrases.
    translated = max(score_lesson(statement, when, query) for query in expansions)
    return round(0.49 * translated / (translated + 8), 4) if translated >= 3 else 0.0


def capability_set(names: list[str]) -> set[str]:
    # Only normalize known spellings. Unrecognized requirements remain exact.
    known = {"shell", "terminal", "execute_code", "test", "python", "python3", "sqlite", "filesystem"}
    result = set()
    for name in names:
        key = name.strip().lower().replace("-", "_")
        result.add(key if key in known else name)
    return result


def duplicate_candidates(lessons: list[dict], limit: int = 10) -> list[dict]:
    """Rank lexical neighbors for inspection. No identity or evidence changes."""
    tokens = [tokenize(item["statement"]) for item in lessons]
    pairs = []
    for i, j in combinations(range(len(lessons)), 2):
        left, right = lessons[i], lessons[j]
        if (left["project"], left["privacy_scope"]) != (right["project"], right["privacy_scope"]):
            continue
        overlap = tokens[i] & tokens[j]
        if not overlap:
            continue
        score = len(overlap) / len(tokens[i] | tokens[j])
        if score < 0.12 or (len(overlap) < 3 and score < 0.5):
            continue
        pairs.append((score, i, j))
    pairs.sort(key=lambda row: -row[0])
    fields = ("lesson_id", "statement", "scope", "required_capabilities", "status")
    return [
        {"similarity": round(score, 4),
         "lessons": [{key: lessons[k][key] for key in fields} for k in (i, j)]}
        for score, i, j in pairs[:limit]
    ]


def related_rules(lessons: list[dict], prompt: str, recalled: set[str]) -> list[dict]:
    """Private, same-project references for duplicate checking, never for attribution."""
    if not prompt:
        return []
    expanded = expand_query(prompt)
    candidates = []
    for lesson in lessons:
        if lesson["lesson_id"] in recalled or lesson["privacy_scope"] != "project":
            continue
        score = max(score_lesson(lesson["statement"], lesson["scope"]["when"], text)
                    for text in (prompt, expanded) if text)
        if score >= 10:
            candidates.append((score, lesson))
    result = []
    for _, item in sorted(candidates, key=lambda pair: -pair[0]):
        rule = {key: item[key] for key in ("statement", "scope", "required_capabilities")}
        if len(json.dumps([*result, rule], ensure_ascii=False)) <= 2400:
            result.append(rule)
        if len(result) == 3:
            break
    return result
