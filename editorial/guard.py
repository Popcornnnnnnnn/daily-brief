#!/usr/bin/env python3
"""P2: Editorial wording guard (anti-AI-slop), title grounding, and period-summary anti-hallucination gate."""
from __future__ import annotations

import re
from typing import Any, Iterable, Optional

try:
    from .config import PLAIN_TERMS, SLOP_PHRASES_EN, SLOP_PHRASES_ZH
except ImportError:
    from config import PLAIN_TERMS, SLOP_PHRASES_EN, SLOP_PHRASES_ZH

# Matches Latin entity names (e.g. Claude, GPT-5, DeepSeek, Anthropic, v2.4)
LATIN_ENTITY_RE = re.compile(r"\b[A-Za-z][A-Za-z0-9._-]{1,}\b")
# Matches 3+ digit numbers, decimals, or percentages (e.g. 400, 14.5, 92%, 1,200)
SPECIFIC_NUM_RE = re.compile(r"(?<![A-Za-z0-9])(?:\d{1,3}(?:,\d{3})+|\d+\.\d+%?|\d+%|\d{3,})(?![A-Za-z0-9])")


def find_slop_phrases(text: str) -> list[str]:
    """Return all AI-slop / clickbait phrases detected in text."""
    hits: list[str] = []
    lower = text.lower()
    for phrase in SLOP_PHRASES_ZH:
        if phrase in text:
            hits.append(phrase)
    for phrase in SLOP_PHRASES_EN:
        if phrase.lower() in lower:
            hits.append(phrase)
    return hits


def check_title_grounding(
    title: str,
    source_text: str,
    *,
    extra_plain_terms: Iterable[str] = (),
) -> dict[str, Any]:
    """Verify every Latin proper entity and specific number in a title is grounded in source_text."""
    allowed = set(PLAIN_TERMS) | {t.lower() for t in extra_plain_terms}
    src_lower = source_text.lower()
    ungrounded_entities: list[str] = []
    ungrounded_numbers: list[str] = []

    for m in LATIN_ENTITY_RE.finditer(title):
        tok = m.group(0)
        low = tok.lower()
        if low in allowed:
            continue
        # Only gate likely brand/model/product tokens (capitalized, mixed-case, or containing digits)
        if any(c.isupper() for c in tok) or any(c.isdigit() for c in tok):
            if low not in src_lower:
                ungrounded_entities.append(tok)

    for m in SPECIFIC_NUM_RE.finditer(title):
        num = m.group(0)
        if num.replace(",", "") not in source_text.replace(",", ""):
            ungrounded_numbers.append(num)

    slop = find_slop_phrases(title)
    passed = not ungrounded_entities and not ungrounded_numbers and not slop
    return {
        "passed": passed,
        "ungrounded_entities": sorted(set(ungrounded_entities)),
        "ungrounded_numbers": sorted(set(ungrounded_numbers)),
        "slop_phrases": slop,
    }


def verify_period_summary(
    generated_text: str,
    source_entries: list[dict[str, Any]],
    *,
    fallback_template: str,
    known_entities: Iterable[str] = (),
    extra_plain_terms: Iterable[str] = (),
) -> dict[str, Any]:
    """Hard anti-hallucination gate for LLM-written weekly/monthly leads and section intros.

    If `generated_text` introduces any Latin entity, specific number (3+ digits / decimal / %),
    or known company/product term absent from `source_entries`, rejects it and returns
    `fallback_template` cleanly.
    """
    corpus_parts = []
    for entry in source_entries:
        corpus_parts.append(str(entry.get("title") or ""))
        corpus_parts.append(str(entry.get("summary") or ""))
        corpus_parts.append(str(entry.get("source_name") or ""))
    corpus = "\n".join(corpus_parts)
    corpus_lower = corpus.lower()
    corpus_nocomma = corpus.replace(",", "")

    allowed = set(PLAIN_TERMS) | {t.lower() for t in extra_plain_terms}
    violations: list[str] = []

    # 1. Check Latin entities
    for m in LATIN_ENTITY_RE.finditer(generated_text):
        tok = m.group(0)
        low = tok.lower()
        if low in allowed:
            continue
        if any(c.isupper() for c in tok) or any(c.isdigit() for c in tok):
            if low not in corpus_lower:
                violations.append(f"ungrounded_entity:{tok}")

    # 2. Check 3+ digit / decimal / percentage numbers
    for m in SPECIFIC_NUM_RE.finditer(generated_text):
        num = m.group(0)
        if num.replace(",", "") not in corpus_nocomma:
            violations.append(f"ungrounded_number:{num}")

    # 3. Check explicit known Chinese/English company or product lexicon
    for entity in known_entities:
        ent = entity.strip()
        if ent and ent.lower() in generated_text.lower() and ent.lower() not in corpus_lower:
            violations.append(f"ungrounded_known_entity:{ent}")

    # 4. Check AI-slop phrases
    for phrase in find_slop_phrases(generated_text):
        violations.append(f"slop_phrase:{phrase}")

    deduped = sorted(set(violations))
    if deduped:
        return {
            "accepted": False,
            "used_fallback": True,
            "final_text": fallback_template,
            "violations": deduped,
        }
    return {
        "accepted": True,
        "used_fallback": False,
        "final_text": generated_text.strip(),
        "violations": [],
    }


def deterministic_period_lead(period_label: str, entries: list[dict[str, Any]], *, max_titles: int = 3) -> str:
    """Safe zero-LLM template fallback when a generated period summary fails grounding checks."""
    count = len(entries)
    top = [str(e.get("title") or "").strip() for e in entries[:max_titles] if str(e.get("title") or "").strip()]
    if not top:
        return f"{period_label}共收录 {count} 条精选事件。"
    return f"{period_label}共收录 {count} 条精选事件，重点包括：{'；'.join(top)}。"
