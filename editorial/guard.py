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

# Common English non-proper sentence starters (plain Title-case only; never exempts acronyms/brands/numbers).
ENGLISH_SENTENCE_STARTERS: frozenset[str] = frozenset({
    "the", "this", "that", "these", "those", "in", "on", "at", "by", "for", "with", "from",
    "after", "before", "while", "when", "where", "separately", "meanwhile", "however",
    "no", "not", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten",
    "all", "both", "each", "some", "many", "most", "more", "other", "another", "also",
    "still", "even", "only", "just", "first", "second", "third", "today", "yesterday",
    "here", "there", "why", "what", "how", "who", "its", "their", "our", "your", "an",
    "as", "if", "or", "but", "and", "yet", "so", "to", "of", "up", "out", "over", "under",
    "across", "beyond", "through", "between", "against", "without", "within", "during",
    "despite", "unlike", "inside", "outside", "alongside", "starting", "following",
    "using", "building", "running", "frontier", "enterprise", "developers", "developer",
    "hardware", "software", "systems", "finance", "open-source", "published", "updated",
    "note", "source", "sources", "major", "minor", "critical", "key", "one", "multiple",
    "several", "early", "recent", "further", "finally", "overall", "broadly", "beyond",
})


def _is_sentence_starter(text: str, start: int, tok: str) -> bool:
    """Return True only for plain Title-case common English words positioned at sentence/bullet start."""
    if tok.lower() not in ENGLISH_SENTENCE_STARTERS:
        return False
    # Never exempt acronyms, camelCase brands, or tokens containing digits/dots
    if any(c.isdigit() or c == "." for c in tok):
        return False
    if not (tok[0].isupper() and tok[1:].islower()):
        return False
    prefix = text[:start].rstrip()
    if not prefix:
        return True
    # Strip trailing markdown bold/italic/quote/bullet markers before checking boundary
    stripped = re.sub(r"[\*_`\"'“”‘’(\[]+$", "", prefix).rstrip()
    if not stripped:
        return True
    return stripped[-1] in ".!?:;\n—–-"


def _strip_markdown_inline(text: str) -> str:
    text = re.sub(r"!\[([^\]]*)\]\([^)]+\)", r"\1", text)
    text = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", text)
    text = re.sub(r"`([^`]+)`", r"\1", text)
    text = re.sub(r"\*\*([^*]+)\*\*", r"\1", text)
    text = re.sub(r"\*([^*]+)\*", r"\1", text)
    text = re.sub(r"</?[a-zA-Z][^>]*>", "", text)
    return text


def _is_plain_hyphen_compound(tok: str, allowed: set[str], corpus_lower: str) -> bool:
    """Allow hyphenated compounds like 'SSD-backed' when every capitalized/digit part is plain or grounded."""
    if "-" not in tok:
        return False
    parts = [p for p in tok.split("-") if p]
    if len(parts) < 2:
        return False
    for p in parts:
        pl = p.lower()
        if any(c.isupper() for c in p) or any(c.isdigit() for c in p):
            if pl not in allowed and pl not in corpus_lower:
                return False
    return True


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
    ignore_sentence_starters: bool = False,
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
        if ignore_sentence_starters and _is_sentence_starter(title, m.start(), tok):
            continue
        # Only gate likely brand/model/product tokens (capitalized, mixed-case, or containing digits)
        if any(c.isupper() for c in tok) or any(c.isdigit() for c in tok):
            if low not in src_lower and not _is_plain_hyphen_compound(tok, allowed, src_lower):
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
    ignore_sentence_starters: bool = False,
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
        corpus_parts.append(str(entry.get("body") or ""))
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
        if ignore_sentence_starters and _is_sentence_starter(generated_text, m.start(), tok):
            continue
        if any(c.isupper() for c in tok) or any(c.isdigit() for c in tok):
            if low not in corpus_lower and not _is_plain_hyphen_compound(tok, allowed, corpus_lower):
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


def deterministic_period_lead_en(period_label: str, entries: list[dict[str, Any]], *, max_titles: int = 3) -> str:
    """Safe zero-LLM English fallback when a generated brief summary fails grounding checks."""
    count = len(entries)
    top = [str(e.get("title") or "").strip() for e in entries[:max_titles] if str(e.get("title") or "").strip()]
    if not top:
        return f"{period_label} covers {count} verified stories."
    return f"{period_label} covers {count} verified stories, led by: {'; '.join(top)}."


def audit_edition_markdown(
    markdown_text: str,
    *,
    source_entries: Optional[list[dict[str, Any]]] = None,
    known_entities: Iterable[str] = (),
    extra_plain_terms: Iterable[str] = (),
    period_label: str = "Today's edition",
    require_stories: bool = True,
    require_summary: bool = False,
) -> dict[str, Any]:
    """Audit a drafted Daily Brief Markdown edition for slop phrases, title grounding, and 90s summary grounding.

    When `source_entries` is provided (e.g. from `--plan`), it is treated as the **authoritative**
    grounding corpus for both story titles and the 90-second summary so an LLM cannot launder a
    hallucinated entity or metric by repeating it in both its summary and body. When `source_entries`
    is omitted, titles and summary are audited for internal consistency against the story bodies.
    """
    body = markdown_text
    if body.startswith("---\n"):
        end_fm = body.find("\n---\n", 4)
        if end_fm != -1:
            body = body[end_fm + 5 :]

    # Extract summary section (## heading OR bold/callout opening summary)
    summary_match = re.search(
        r"^(?:##\s+|>\s*\*\*|\*\*)(?:The\s+)?(?:Today in 90 seconds|In 90 seconds|90-second (?:brief|overview)|In 30 seconds|30-second summary|Key points|Highlights|Summary)\**\s*\n+(.*?)(?=^##\s+|\Z)",
        body,
        re.M | re.S | re.I,
    )
    summary_text = _strip_markdown_inline(summary_match.group(1)).strip() if summary_match else ""

    # Extract every ### story heading and its body (stopping at next ## or ###)
    story_entries: list[dict[str, Any]] = []
    heading_matches = list(re.finditer(r"^(#{2,3})\s+(.+)$", body, re.M))
    for idx, hm in enumerate(heading_matches):
        level = hm.group(1)
        if level != "###":
            continue
        title = _strip_markdown_inline(hm.group(2)).strip()
        start_pos = hm.end()
        end_pos = heading_matches[idx + 1].start() if idx + 1 < len(heading_matches) else len(body)
        story_body = _strip_markdown_inline(body[start_pos:end_pos]).strip()
        story_entries.append({"title": title, "summary": story_body, "body": story_body})

    authoritative_mode = source_entries is not None
    extra_sources = list(source_entries or [])
    authoritative_corpus = "\n".join(
        f"{e.get('title') or ''}\n{e.get('summary') or ''}\n{e.get('body') or ''}\n{e.get('source_name') or ''}"
        for e in extra_sources
    )

    title_checks: list[dict[str, Any]] = []
    for story in story_entries:
        grounding_corpus = authoritative_corpus if authoritative_mode else story["body"]
        res = check_title_grounding(
            story["title"],
            grounding_corpus,
            extra_plain_terms=extra_plain_terms,
            ignore_sentence_starters=True,
        )
        title_checks.append({"title": story["title"], **res})

    failed_titles = [tc for tc in title_checks if not tc["passed"]]

    summary_corpus_entries = extra_sources if authoritative_mode else story_entries
    summary_check: Optional[dict[str, Any]] = None
    if summary_text:
        fallback = deterministic_period_lead_en(period_label, extra_sources or story_entries)
        summary_check = verify_period_summary(
            summary_text,
            summary_corpus_entries,
            fallback_template=fallback,
            known_entities=known_entities,
            extra_plain_terms=extra_plain_terms,
            ignore_sentence_starters=True,
        )

    structural_errors: list[str] = []
    if require_stories and not story_entries:
        structural_errors.append("no_story_headings_found:expected_h3_stories")
    if require_summary and not summary_text:
        structural_errors.append("missing_summary_section:expected_today_in_90_seconds")

    slop_phrases = sorted(set(find_slop_phrases(_strip_markdown_inline(body))))
    passed = (
        not structural_errors
        and not slop_phrases
        and not failed_titles
        and (summary_check is None or bool(summary_check["accepted"]))
    )
    return {
        "passed": passed,
        "authoritative_source_grounding": authoritative_mode,
        "story_count": len(story_entries),
        "structural_errors": structural_errors,
        "slop_phrases": slop_phrases,
        "summary_check": summary_check,
        "title_checks": title_checks,
        "failed_titles": failed_titles,
    }
