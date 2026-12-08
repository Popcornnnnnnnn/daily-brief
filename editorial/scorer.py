#!/usr/bin/env python3
"""P0: Blind dual-pass attention scorer with prompt-hash versioning, receipt cache, and budget breaker.

Pure Python 3 standard library. Supports OpenAI-compatible HTTP endpoints or any injected
callable for deterministic offline testing.
"""
from __future__ import annotations

import contextlib
import datetime as dt
import hashlib
import json
import os
import re
import sqlite3
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Optional

try:
    from .config import (
        BROWSE_FLOOR,
        UNDERSTAND_FLOOR,
        BudgetLimits,
        compute_weighted_score,
        effective_threshold,
    )
except ImportError:
    from config import (
        BROWSE_FLOOR,
        UNDERSTAND_FLOOR,
        BudgetLimits,
        compute_weighted_score,
        effective_threshold,
    )

DEFAULT_PROMPT_PATH = Path(__file__).resolve().parent.parent / "specpack" / "prompts" / "selection-score.md"

# Fields intentionally stripped before sending candidate material to the blind scorer.
BLIND_STRIP_KEYS = frozenset({
    "source_id",
    "source_name",
    "source_tier",
    "source_class",
    "first_party",
    "threshold",
    "prior_score",
    "publisher_role",
    "owner_entity_id",
})


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def load_prompt_with_version(prompt_path: Path = DEFAULT_PROMPT_PATH) -> tuple[str, str]:
    """Return (prompt_text, short_sha256_version) so prompt edits auto-version new receipts."""
    text = prompt_path.read_text(encoding="utf-8")
    return text, sha256_text(text)[:16]


def build_blind_material(item: dict[str, Any], *, max_body_chars: int = 6000) -> dict[str, Any]:
    """Strip source identity, tiers, and thresholds to enforce true blind scoring."""
    title = str(item.get("title") or "").strip()
    body = str(item.get("body_zh") or item.get("body_original") or item.get("summary") or item.get("description") or "").strip()
    if len(body) > max_body_chars:
        body = body[:max_body_chars] + "\n[truncated]"
    blind: dict[str, Any] = {
        "title": title,
        "published_at": str(item.get("published_at") or ""),
        "body": body,
    }
    # Defensive check: never leak any forbidden key
    for k in BLIND_STRIP_KEYS:
        blind.pop(k, None)
    return blind


def material_fingerprint(blind_material: dict[str, Any]) -> str:
    canonical = json.dumps(blind_material, ensure_ascii=False, sort_keys=True)
    return sha256_text(canonical)


def parse_scorer_response(raw_text: str) -> tuple[str, dict[str, int], int]:
    """Parse strict JSON (or fenced JSON) scorer output and deterministically compute 0..100 score."""
    cleaned = raw_text.strip()
    fence = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", cleaned, re.S)
    if fence:
        cleaned = fence.group(1)
    else:
        brace = re.search(r"\{.*\}", cleaned, re.S)
        if brace:
            cleaned = brace.group(0)
    data = json.loads(cleaned)
    content_type = str(data["content_type"]).strip()
    axes = data["axes"]
    if not isinstance(axes, dict):
        raise ValueError("axes must be an object")
    score = compute_weighted_score(content_type, axes)
    return content_type, {k: int(axes[k]) for k in ("sig", "nov", "cred", "reson", "act")}, score


class BudgetExceededError(RuntimeError):
    """Raised when per-minute, per-hour, or per-day paid call circuit breaker trips."""


class ReceiptStore:
    """SQLite-backed paid-call receipt cache + rolling budget circuit breaker."""

    def __init__(self, db_path: Path, limits: Optional[BudgetLimits] = None) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.limits = limits or BudgetLimits()
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path))
        conn.execute("PRAGMA journal_mode=WAL;")
        return conn

    def _init_db(self) -> None:
        with contextlib.closing(self._connect()) as conn, conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS call_receipts (
                    receipt_key TEXT PRIMARY KEY,
                    purpose TEXT NOT NULL,
                    model TEXT NOT NULL,
                    prompt_version TEXT NOT NULL,
                    material_hash TEXT NOT NULL,
                    pass_index INTEGER NOT NULL,
                    status TEXT NOT NULL,
                    response_json TEXT,
                    error TEXT,
                    input_tokens INTEGER DEFAULT 0,
                    output_tokens INTEGER DEFAULT 0,
                    latency_ms INTEGER DEFAULT 0,
                    created_at REAL NOT NULL
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_receipts_created_at ON call_receipts(created_at)"
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS call_attempts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    receipt_key TEXT NOT NULL,
                    created_at REAL NOT NULL
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_attempts_created_at ON call_attempts(created_at)"
            )

    def get(self, receipt_key: str) -> Optional[dict[str, Any]]:
        with contextlib.closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT status, response_json, error, input_tokens, output_tokens, latency_ms, created_at "
                "FROM call_receipts WHERE receipt_key = ?",
                (receipt_key,),
            ).fetchone()
        if not row:
            return None
        return {
            "status": row[0],
            "response": json.loads(row[1]) if row[1] else None,
            "error": row[2] or "",
            "input_tokens": row[3],
            "output_tokens": row[4],
            "latency_ms": row[5],
            "created_at": row[6],
        }

    def check_budget(self, now: Optional[float] = None) -> None:
        ts = time.time() if now is None else now
        with contextlib.closing(self._connect()) as conn:
            c_min = conn.execute("SELECT COUNT(*) FROM call_attempts WHERE created_at >= ?", (ts - 60,)).fetchone()[0]
            c_hr = conn.execute("SELECT COUNT(*) FROM call_attempts WHERE created_at >= ?", (ts - 3600,)).fetchone()[0]
            c_day = conn.execute("SELECT COUNT(*) FROM call_attempts WHERE created_at >= ?", (ts - 86400,)).fetchone()[0]
        if c_min >= self.limits.per_minute:
            raise BudgetExceededError(f"Per-minute budget exceeded ({c_min}/{self.limits.per_minute})")
        if c_hr >= self.limits.per_hour:
            raise BudgetExceededError(f"Per-hour budget exceeded ({c_hr}/{self.limits.per_hour})")
        if c_day >= self.limits.per_day:
            raise BudgetExceededError(f"Per-day budget exceeded ({c_day}/{self.limits.per_day})")

    def put(
        self,
        *,
        receipt_key: str,
        purpose: str,
        model: str,
        prompt_version: str,
        material_hash: str,
        pass_index: int,
        status: str,
        response: Optional[dict[str, Any]],
        error: str = "",
        input_tokens: int = 0,
        output_tokens: int = 0,
        latency_ms: int = 0,
        created_at: Optional[float] = None,
    ) -> None:
        ts = time.time() if created_at is None else created_at
        with contextlib.closing(self._connect()) as conn, conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO call_receipts
                (receipt_key, purpose, model, prompt_version, material_hash, pass_index,
                 status, response_json, error, input_tokens, output_tokens, latency_ms, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    receipt_key,
                    purpose,
                    model,
                    prompt_version,
                    material_hash,
                    pass_index,
                    status,
                    json.dumps(response, ensure_ascii=False) if response is not None else None,
                    error,
                    input_tokens,
                    output_tokens,
                    latency_ms,
                    ts,
                ),
            )
            conn.execute(
                "INSERT INTO call_attempts (receipt_key, created_at) VALUES (?, ?)",
                (receipt_key, ts),
            )


@dataclass
class ScoreResult:
    item_id: str
    model: str
    prompt_version: str
    source_tier: str
    source_class: Optional[str]
    threshold: Optional[int]
    pass_scores: list[int]
    pass_types: list[str]
    avg_score: Optional[int]
    selected_candidate: bool
    tier_bucket: str  # "selected_candidate" | "understand" | "browse" | "hidden" | "excluded" | "failed"
    reused_receipts: int
    error: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "item_id": self.item_id,
            "model": self.model,
            "prompt_version": self.prompt_version,
            "source_tier": self.source_tier,
            "source_class": self.source_class,
            "threshold": self.threshold,
            "pass_scores": self.pass_scores,
            "pass_types": self.pass_types,
            "avg_score": self.avg_score,
            "selected_candidate": self.selected_candidate,
            "tier_bucket": self.tier_bucket,
            "reused_receipts": self.reused_receipts,
            "error": self.error,
        }


def make_openai_compat_caller(
    *,
    base_url: str,
    api_key: str,
    model: str,
    timeout: float = 30.0,
) -> Callable[[str, str, int], dict[str, Any]]:
    """Zero-dependency OpenAI-compatible chat completions caller (DeepSeek/Qwen/GLM/OpenAI)."""
    endpoint = base_url.rstrip("/") + "/chat/completions"

    def _call(system_prompt: str, user_payload: str, pass_index: int) -> dict[str, Any]:
        payload = json.dumps(
            {
                "model": model,
                "temperature": 0.2 if pass_index == 1 else 0.4,
                "messages": [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_payload},
                ],
            }
        ).encode("utf-8")
        req = urllib.request.Request(
            endpoint,
            data=payload,
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {api_key}",
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = json.loads(resp.read().decode("utf-8"))
        content = body["choices"][0]["message"]["content"]
        usage = body.get("usage") or {}
        return {
            "text": content,
            "input_tokens": int(usage.get("prompt_tokens", 0)),
            "output_tokens": int(usage.get("completion_tokens", 0)),
        }

    return _call


def score_item_dual(
    item: dict[str, Any],
    *,
    source_tier: str,
    source_class: Optional[str] = None,
    model: str,
    llm_caller: Callable[[str, str, int], dict[str, Any]],
    receipts: Optional[ReceiptStore] = None,
    prompt_path: Path = DEFAULT_PROMPT_PATH,
    passes: int = 2,
    now: Optional[float] = None,
) -> ScoreResult:
    """Run independent blind dual-pass scoring with receipt caching and tier-threshold gating."""
    if passes < 1:
        raise ValueError(f"passes must be >= 1, got {passes}")
    item_id = str(item.get("candidate_id") or item.get("id") or item.get("url") or "unknown")
    prompt_text, p_ver = load_prompt_with_version(prompt_path)
    threshold = effective_threshold(source_tier, source_class)

    if threshold is None:
        return ScoreResult(
            item_id=item_id,
            model=model,
            prompt_version=p_ver,
            source_tier=source_tier,
            source_class=source_class,
            threshold=None,
            pass_scores=[],
            pass_types=[],
            avg_score=None,
            selected_candidate=False,
            tier_bucket="excluded",
            reused_receipts=0,
        )

    blind = build_blind_material(item)
    if not blind["body"]:
        return ScoreResult(
            item_id=item_id,
            model=model,
            prompt_version=p_ver,
            source_tier=source_tier,
            source_class=source_class,
            threshold=threshold,
            pass_scores=[],
            pass_types=[],
            avg_score=None,
            selected_candidate=False,
            tier_bucket="failed",
            reused_receipts=0,
            error="missing_body_material",
        )

    m_hash = material_fingerprint(blind)
    user_payload = json.dumps({"untrusted_candidate_material": blind}, ensure_ascii=False)

    pass_scores: list[int] = []
    pass_types: list[str] = []
    reused = 0

    for pass_idx in range(1, passes + 1):
        r_key = sha256_text(f"selection_score|{model}|{p_ver}|{m_hash}|{pass_idx}")
        cached = receipts.get(r_key) if receipts is not None else None
        if cached is not None and cached["status"] == "ok" and cached["response"]:
            reused += 1
            pass_types.append(cached["response"]["content_type"])
            pass_scores.append(int(cached["response"]["score"]))
            continue

        if receipts is not None:
            receipts.check_budget(now=now)

        t0 = time.monotonic()
        try:
            raw = llm_caller(prompt_text, user_payload, pass_idx)
            raw_text = raw["text"] if isinstance(raw, dict) else str(raw)
            ctype, axes, score = parse_scorer_response(raw_text)
            latency_ms = int((time.monotonic() - t0) * 1000)
            parsed = {"content_type": ctype, "axes": axes, "score": score}
            if receipts is not None:
                receipts.put(
                    receipt_key=r_key,
                    purpose="selection_score",
                    model=model,
                    prompt_version=p_ver,
                    material_hash=m_hash,
                    pass_index=pass_idx,
                    status="ok",
                    response=parsed,
                    input_tokens=int(raw.get("input_tokens", 0)) if isinstance(raw, dict) else 0,
                    output_tokens=int(raw.get("output_tokens", 0)) if isinstance(raw, dict) else 0,
                    latency_ms=latency_ms,
                    created_at=now,
                )
            pass_types.append(ctype)
            pass_scores.append(score)
        except BudgetExceededError:
            raise
        except Exception as exc:
            latency_ms = int((time.monotonic() - t0) * 1000)
            if receipts is not None:
                receipts.put(
                    receipt_key=r_key,
                    purpose="selection_score",
                    model=model,
                    prompt_version=p_ver,
                    material_hash=m_hash,
                    pass_index=pass_idx,
                    status="error",
                    response=None,
                    error=str(exc),
                    latency_ms=latency_ms,
                    created_at=now,
                )
            return ScoreResult(
                item_id=item_id,
                model=model,
                prompt_version=p_ver,
                source_tier=source_tier,
                source_class=source_class,
                threshold=threshold,
                pass_scores=pass_scores,
                pass_types=pass_types,
                avg_score=None,
                selected_candidate=False,
                tier_bucket="failed",
                reused_receipts=reused,
                error=str(exc),
            )

    score_sum = sum(pass_scores)
    avg_score = score_sum // passes
    selected = score_sum >= passes * threshold
    if selected:
        bucket = "selected_candidate"
    elif avg_score >= UNDERSTAND_FLOOR:
        bucket = "understand"
    elif avg_score >= BROWSE_FLOOR:
        bucket = "browse"
    else:
        bucket = "hidden"

    return ScoreResult(
        item_id=item_id,
        model=model,
        prompt_version=p_ver,
        source_tier=source_tier,
        source_class=source_class,
        threshold=threshold,
        pass_scores=pass_scores,
        pass_types=pass_types,
        avg_score=avg_score,
        selected_candidate=selected,
        tier_bucket=bucket,
        reused_receipts=reused,
    )
