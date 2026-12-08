#!/usr/bin/env python3
"""P1: Lightweight 14-day event clustering, representative election, event heat, and 7-day cooldown.

Zero external databases: persists rolling state in one atomic JSON file.
"""
from __future__ import annotations

import contextlib
import datetime as dt
import fcntl
import hashlib
import json
import math
import os
import re
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterator, Optional

RELATIONS = frozenset({"SAME_OCCURRENCE", "SAME_STORY", "UNRELATED", "ROUNDUP"})
TIER_RANK = {"T1": 3, "T1_5": 2, "T2": 1, "EXCLUDE": 0}
TOKEN_RE = re.compile(r"[a-z0-9][a-z0-9._+-]{1,}|[\u4e00-\u9fff]{2,}", re.I)
STOPWORDS = frozenset({
    "the", "and", "for", "with", "from", "that", "this", "into", "over",
    "about", "after", "under", "of", "in", "on", "to", "at", "by", "as",
    "is", "are", "was", "be", "an", "or", "it", "its", "new",
})


@contextlib.contextmanager
def event_store_lock(path: Path) -> Iterator[None]:
    """Advisory file lock around EventStore read-modify-write sequences."""
    lock_path = Path(str(path) + ".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+", encoding="utf-8") as lock_file:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = (json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(prefix=path.name + ".", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(raw)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_name, path)
    finally:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)


def _parse_iso(ts: str) -> dt.datetime:
    parsed = dt.datetime.fromisoformat(ts.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=dt.timezone.utc)
    return parsed.astimezone(dt.timezone.utc)


def _tokenize(text: str) -> set[str]:
    tokens = {m.group(0).lower() for m in TOKEN_RE.finditer(text or "")}
    tokens -= STOPWORDS
    # Add character bigrams for Chinese phrases so partial matches recall cleanly.
    out = set(tokens)
    for tok in tokens:
        if re.fullmatch(r"[\u4e00-\u9fff]{3,}", tok):
            for i in range(len(tok) - 1):
                out.add(tok[i : i + 2])
    return out


def lexical_similarity(a: dict[str, Any], b: dict[str, Any]) -> float:
    ta = _tokenize(f"{a.get('title', '')} {a.get('summary', '')}")
    tb = _tokenize(f"{b.get('title', '')} {b.get('summary', '')}")
    if not ta or not tb:
        return 0.0
    inter = len(ta & tb)
    union = len(ta | tb)
    return inter / union if union else 0.0


def default_pair_judge(candidate: dict[str, Any], existing: dict[str, Any]) -> dict[str, Any]:
    """Deterministic lexical fallback judge when no LLM judge is injected."""
    title_c = str(candidate.get("title") or "")
    if re.search(r"\b(roundup|weekly digest|top \d+|links of the week)\b|周报|汇总|合集", title_c, re.I):
        return {"relation": "ROUNDUP", "confidence": 0.9, "has_new_info": False, "difference": "multi-topic roundup"}
    sim = lexical_similarity(candidate, existing)
    if sim >= 0.45:
        return {"relation": "SAME_OCCURRENCE", "confidence": min(0.95, 0.65 + sim * 0.35), "has_new_info": False, "difference": "high lexical overlap"}
    if sim >= 0.25:
        return {"relation": "SAME_STORY", "confidence": min(0.88, 0.58 + sim * 0.5), "has_new_info": True, "difference": "related follow-up overlap"}
    return {"relation": "UNRELATED", "confidence": 0.9, "has_new_info": True, "difference": "low lexical overlap"}


def elect_representative(items: list[dict[str, Any]]) -> dict[str, Any]:
    """Elect the single authoritative representative for an event.

    Strict precedence:
      1. T1 official first-party
      2. Verified T1_5 official account (first_party / verified_official)
      3. Has fulltext body
      4. Higher average score
      5. Earlier published_at
    """
    if not items:
        raise ValueError("Cannot elect representative from empty list")

    def _key(it: dict[str, Any]) -> tuple[int, int, int, int, float]:
        tier = str(it.get("source_tier") or "T2")
        t_rank = TIER_RANK.get(tier, 0)
        verified_official = 1 if (tier == "T1_5" and it.get("verified_official")) else 0
        has_fulltext = 1 if bool(it.get("has_fulltext") or len(str(it.get("body_original") or it.get("body_zh") or "")) > 400) else 0
        score = int(it.get("avg_score") or 0)
        try:
            pub_ts = _parse_iso(str(it.get("published_at") or "9999-12-31T00:00:00Z")).timestamp()
        except ValueError:
            pub_ts = float("inf")
        # Negate pub_ts so earlier publication wins ties
        return (t_rank, verified_official, has_fulltext, score, -pub_ts)

    return max(items, key=_key)


def compute_event_heat(
    event: dict[str, Any],
    *,
    now: dt.datetime,
    window_hours: float = 48.0,
    half_life_hours: float = 24.0,
) -> float:
    """Compute event heat by unique independent sources in 48h with 24h half-life decay.

    One source publishing 10 articles counts strictly once (using its freshest item in window).
    """
    per_source_age: dict[str, float] = {}
    for item in event.get("items", []):
        if item.get("withdrawn"):
            continue
        sid = str(item.get("source_id") or item.get("source_name") or item.get("id"))
        # Fall back to ingested_at ONLY for heat activity when published_at is absent
        # (never mutates published_at; undated items still require primary-source verification).
        pub_raw = item.get("published_at") or item.get("ingested_at")
        if not pub_raw:
            continue
        try:
            age_h = max(0.0, (now - _parse_iso(str(pub_raw))).total_seconds() / 3600.0)
        except ValueError:
            continue
        if age_h > window_hours:
            continue
        if sid not in per_source_age or age_h < per_source_age[sid]:
            per_source_age[sid] = age_h

    heat = 0.0
    for age_h in per_source_age.values():
        heat += math.pow(0.5, age_h / half_life_hours)
    return round(heat, 4)


@dataclass
class EventStore:
    """Rolling 14-day event state persisted atomically in a single JSON file."""

    path: Path
    events: dict[str, dict[str, Any]] = field(default_factory=dict)
    edition_history: list[dict[str, Any]] = field(default_factory=list)

    @classmethod
    def load(cls, path: Path) -> "EventStore":
        p = Path(path)
        if not p.exists():
            return cls(path=p)
        data = json.loads(p.read_text(encoding="utf-8"))
        schema = data.get("schema_version")
        if schema is not None and schema != 1:
            raise ValueError(f"Unsupported EventStore schema_version: {schema!r}")
        return cls(
            path=p,
            events=dict(data.get("events") or {}),
            edition_history=list(data.get("edition_history") or []),
        )

    def save(self) -> None:
        _atomic_write_json(
            self.path,
            {"schema_version": 1, "events": self.events, "edition_history": self.edition_history},
        )

    def prune_older_than(self, now: dt.datetime, days: int = 14) -> int:
        cutoff = now - dt.timedelta(days=days)
        removed = 0
        for eid in list(self.events.keys()):
            ev = self.events[eid]
            last_seen = _parse_iso(ev["last_seen_at"])
            if last_seen < cutoff:
                del self.events[eid]
                removed += 1
        return removed

    def ingest_item(
        self,
        item: dict[str, Any],
        *,
        now: dt.datetime,
        pair_judge: Callable[[dict[str, Any], dict[str, Any]], dict[str, Any]] = default_pair_judge,
        recall_threshold: float = 0.18,
        min_confidence: float = 0.70,
    ) -> dict[str, Any]:
        """Assign an item to an existing event or create a new event.

        Returns {"event_id", "relation", "has_new_info", "admitted_to_curated", "attached_as_roundup"}.
        """
        item_id = str(item.get("id") or item.get("candidate_id") or "").strip()
        if not item_id:
            raise ValueError("Item must include a non-empty 'id' or 'candidate_id'")
        normalized_item = dict(item)
        normalized_item["id"] = item_id
        now_iso = now.astimezone(dt.timezone.utc).isoformat().replace("+00:00", "Z")

        # Idempotent retry guard: if this exact item id is already stored in an event,
        # update mutable metadata in place and return its original deterministic classification.
        for eid, ev in self.events.items():
            for idx, existing_item in enumerate(ev.get("items", [])):
                if str(existing_item.get("id") or "") == item_id:
                    updated = dict(existing_item)
                    for k, v in normalized_item.items():
                        if k not in ("relation_to_event", "has_new_info", "ingested_at"):
                            updated[k] = v
                    ev["items"][idx] = updated
                    active_items = [x for x in ev["items"] if not x.get("withdrawn")]
                    if active_items:
                        ev["representative_id"] = elect_representative(active_items)["id"]
                    ev["heat"] = compute_event_heat(ev, now=now)
                    orig_rel = str(updated.get("relation_to_event") or "UNRELATED")
                    orig_new = bool(updated.get("has_new_info", True))
                    admitted = (
                        orig_rel == "UNRELATED"
                        or orig_new
                        or (orig_rel == "SAME_OCCURRENCE" and updated.get("source_tier") == "T1")
                    )
                    return {
                        "event_id": eid,
                        "relation": orig_rel if orig_rel != "UNRELATED" else "NEW_EVENT",
                        "has_new_info": orig_new,
                        "admitted_to_curated": admitted,
                        "attached_as_roundup": False,
                        "already_ingested": True,
                    }
            for r_item in ev.get("roundups", []):
                if str(r_item.get("id") or "") == item_id:
                    return {
                        "event_id": eid,
                        "relation": "ROUNDUP",
                        "has_new_info": False,
                        "admitted_to_curated": False,
                        "attached_as_roundup": True,
                        "already_ingested": True,
                    }

        cutoff = now - dt.timedelta(days=14)
        # Recall top candidates within 14-day window
        scored_candidates: list[tuple[float, str, dict[str, Any]]] = []
        for eid, ev in self.events.items():
            if _parse_iso(ev["last_seen_at"]) < cutoff:
                continue
            active_items = [x for x in ev["items"] if not x.get("withdrawn")]
            if not active_items:
                continue
            rep = elect_representative(active_items)
            sim = lexical_similarity(normalized_item, rep)
            if sim >= recall_threshold:
                scored_candidates.append((sim, eid, rep))

        scored_candidates.sort(key=lambda t: t[0], reverse=True)

        matched_eid: Optional[str] = None
        matched_rel = "UNRELATED"
        has_new_info = True

        for _sim, eid, rep in scored_candidates[:5]:
            verdict = pair_judge(normalized_item, rep)
            rel = str(verdict.get("relation") or "UNRELATED")
            conf = float(verdict.get("confidence") or 0.0)
            if rel not in RELATIONS:
                continue
            if rel == "ROUNDUP" and conf >= min_confidence:
                # Roundups never form standalone events; attach as secondary reference only.
                self.events[eid].setdefault("roundups", []).append(normalized_item)
                return {
                    "event_id": eid,
                    "relation": "ROUNDUP",
                    "has_new_info": bool(verdict.get("has_new_info", False)),
                    "admitted_to_curated": bool(verdict.get("has_new_info", False)),
                    "attached_as_roundup": True,
                }
            if rel in ("SAME_OCCURRENCE", "SAME_STORY") and conf >= min_confidence:
                matched_eid = eid
                matched_rel = rel
                has_new_info = bool(verdict.get("has_new_info", rel == "SAME_STORY"))
                break

        item_record = dict(normalized_item)
        item_record["relation_to_event"] = matched_rel
        item_record["has_new_info"] = has_new_info
        item_record["ingested_at"] = now_iso

        if matched_eid is not None:
            ev = self.events[matched_eid]
            ev["items"].append(item_record)
            ev["last_seen_at"] = now_iso
            ev["representative_id"] = elect_representative([x for x in ev["items"] if not x.get("withdrawn")])["id"]
            ev["heat"] = compute_event_heat(ev, now=now)
            # Duplicate restatement without new info stays in event group, not re-admitted as new curated headline
            admitted = has_new_info or (matched_rel == "SAME_OCCURRENCE" and normalized_item.get("source_tier") == "T1")
            return {
                "event_id": matched_eid,
                "relation": matched_rel,
                "has_new_info": has_new_info,
                "admitted_to_curated": admitted,
                "attached_as_roundup": False,
            }

        # Create new standalone event
        seed = f"{item_record.get('id')}|{item_record.get('title')}|{now_iso}".encode("utf-8")
        eid = "evt_" + hashlib.sha256(seed).hexdigest()[:12]
        ev = {
            "event_id": eid,
            "created_at": now_iso,
            "last_seen_at": now_iso,
            "items": [item_record],
            "roundups": [],
            "representative_id": item_record["id"],
            "heat": 0.0,
        }
        ev["heat"] = compute_event_heat(ev, now=now)
        self.events[eid] = ev
        return {
            "event_id": eid,
            "relation": "NEW_EVENT",
            "has_new_info": True,
            "admitted_to_curated": True,
            "attached_as_roundup": False,
        }

    def compose_daily_edition(
        self,
        *,
        edition_date: str,
        now: dt.datetime,
        max_main: int = 12,
        max_briefs: int = 10,
        max_per_source: int = 2,
        cooldown_editions: int = 7,
        window_hours: float = 48.0,
        record_history: bool = True,
    ) -> dict[str, Any]:
        """Deterministically compose today's edition with 7-day cooldown and max-2-per-source cap."""
        prior_editions = sorted(
            (ed for ed in self.edition_history if ed.get("edition_date") != edition_date),
            key=lambda ed: str(ed.get("edition_date") or ""),
        )
        recent_editions = prior_editions[-cooldown_editions:] if cooldown_editions > 0 else []
        previously_reported: set[str] = set()
        for ed in recent_editions:
            previously_reported.update(ed.get("event_ids") or [])

        candidates: list[dict[str, Any]] = []
        brief_candidates: list[dict[str, Any]] = []
        suppressed_by_cooldown: list[dict[str, Any]] = []

        for eid, ev in self.events.items():
            active = [x for x in ev["items"] if not x.get("withdrawn")]
            if not active:
                continue
            rep = elect_representative(active)
            heat = compute_event_heat(ev, now=now, window_hours=window_hours)
            # Only consider events active in the configured heat window
            if heat <= 0.0:
                continue
            distinct_sources = {str(x.get("source_id") or x.get("id")) for x in active}
            max_score = max(int(x.get("avg_score") or 0) for x in active)
            has_official = any(x.get("source_tier") == "T1" for x in active)
            new_developments = [
                x for x in active
                if x.get("relation_to_event") == "SAME_STORY" and x.get("has_new_info")
            ]
            first_party_action = any(
                x.get("source_tier") == "T1" and x.get("content_type") != "opinion_analysis"
                for x in new_developments
            )

            is_followup = eid in previously_reported
            rank_score = (
                max_score
                + len(distinct_sources) * 8
                + (10 if has_official else 0)
                + heat * 5
                - (15 if is_followup else 0)
            )
            entry = {
                "event_id": eid,
                "representative": rep,
                "source_id": str(rep.get("source_id") or ""),
                "distinct_source_count": len(distinct_sources),
                "max_score": max_score,
                "heat": heat,
                "is_followup": is_followup,
                "rank_score": round(rank_score, 2),
                "supporting_count": len(active),
            }

            if is_followup:
                # 7-day cooldown rule: re-enter main ONLY on first-party non-commentary action OR >=4 independent sources
                if first_party_action or (new_developments and len(distinct_sources) >= 4):
                    candidates.append(entry)
                elif new_developments:
                    brief_candidates.append(entry)
                else:
                    # Already reported with no new development -> skip and record transparently
                    suppressed_by_cooldown.append(entry)
            else:
                candidates.append(entry)

        candidates.sort(key=lambda e: (-e["rank_score"], e["event_id"]))
        brief_candidates.sort(key=lambda e: (-e["rank_score"], e["event_id"]))
        suppressed_by_cooldown.sort(key=lambda e: (-e["rank_score"], e["event_id"]))

        main_stories: list[dict[str, Any]] = []
        overflow_briefs: list[dict[str, Any]] = []
        source_counts: dict[str, int] = {}

        for entry in candidates:
            sid = entry["source_id"]
            if len(main_stories) < max_main and source_counts.get(sid, 0) < max_per_source:
                main_stories.append(entry)
                source_counts[sid] = source_counts.get(sid, 0) + 1
            else:
                overflow_briefs.append(entry)

        briefs = (overflow_briefs + brief_candidates)[:max_briefs]

        main_event_ids = [e["event_id"] for e in main_stories]
        brief_event_ids = [e["event_id"] for e in briefs]
        all_event_ids = list(dict.fromkeys(main_event_ids + brief_event_ids))

        edition = {
            "edition_date": edition_date,
            "headline": main_stories[0] if main_stories else None,
            "highlights": main_stories[1:4],
            "main_stories": main_stories,
            "briefs": briefs,
            "main_event_ids": main_event_ids,
            "brief_event_ids": brief_event_ids,
            "event_ids": all_event_ids,
            "suppressed_by_cooldown": suppressed_by_cooldown,
        }
        if record_history:
            self.record_delivered_edition(edition_date, all_event_ids, replace=True)
        return edition

    def record_delivered_edition(
        self,
        edition_date: str,
        event_ids: list[str],
        *,
        replace: bool = False,
    ) -> list[str]:
        """Idempotently record verified delivered event_ids (unioning by default) sorted by edition_date."""
        incoming = [str(eid).strip() for eid in event_ids if str(eid).strip()]
        existing: list[str] = []
        if not replace:
            for ed in self.edition_history:
                if ed.get("edition_date") == edition_date:
                    existing.extend(str(eid).strip() for eid in (ed.get("event_ids") or []) if str(eid).strip())
        merged = list(dict.fromkeys(existing + incoming))
        updated = [ed for ed in self.edition_history if ed.get("edition_date") != edition_date]
        updated.append({"edition_date": edition_date, "event_ids": merged})
        updated.sort(key=lambda ed: str(ed.get("edition_date") or ""))
        self.edition_history = updated
        return merged
