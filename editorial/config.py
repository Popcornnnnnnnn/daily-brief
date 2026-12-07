"""Selection thresholds, source tiers, content-type weights, and plain-term allowlists."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

# Source tier base thresholds (average of 2 independent blind 0-100 scores).
# T1: Official first-party labs / maintainers / advisories
# T1_5: Verified official/quasi-official engineering channels
# T2: Media, aggregators, community, individuals
# EXCLUDE: Never enters curated selection (stays in raw/all feed only)
TIER_THRESHOLDS: dict[str, Optional[int]] = {
    "T1": 60,
    "T1_5": 65,
    "T2": 76,
    "EXCLUDE": None,
}

# Source class floor overrides (raise-only: never lowers a tier's base threshold).
CLASS_FLOORS: dict[str, int] = {
    "ecosystem": 70,         # Cloud, chips, frameworks, SDKs, routine infra blogs
    "leaderboard": 76,       # Benchmark / eval leaderboards
    "research_firehose": 74, # High-volume preprint streams (e.g. arXiv firehose)
}

# Score floors for secondary presentation and browse filtering.
UNDERSTAND_FLOOR = 50  # Non-selected items >= 50 still get full answer-first summary
BROWSE_FLOOR = 40      # Items < 40 hidden from default browse list (still searchable)

# 7 content types x 5 orthogonal axes (sig, nov, cred, reson, act), each row sums to 10 -> 0..100.
AXES = ("sig", "nov", "cred", "reson", "act")
TYPE_WEIGHTS: dict[str, dict[str, int]] = {
    "model_release":     {"sig": 3, "nov": 2, "cred": 2, "reson": 2, "act": 1},
    "product_launch":    {"sig": 2, "nov": 2, "cred": 1, "reson": 2, "act": 3},
    "tool_or_prompt":    {"sig": 1, "nov": 2, "cred": 1, "reson": 2, "act": 4},
    "research_paper":    {"sig": 5, "nov": 3, "cred": 1, "reson": 0, "act": 1},
    "industry_event":    {"sig": 3, "nov": 1, "cred": 2, "reson": 4, "act": 0},
    "opinion_analysis":  {"sig": 1, "nov": 3, "cred": 1, "reson": 4, "act": 1},
    "tutorial_explainer":{"sig": 1, "nov": 1, "cred": 1, "reson": 3, "act": 4},
}

# Default tier/class hints for built-in collector sources.
DEFAULT_SOURCE_POLICY: dict[str, tuple[str, Optional[str]]] = {
    "anthropic": ("T1", None),
    "deepmind": ("T1", None),
    "openai": ("T1", None),
    "hf-blog": ("T1", "ecosystem"),
    "cisa-kev": ("T1", None),
    "github-advisories": ("T1", "ecosystem"),
    "simon-willison": ("T1_5", None),
    "lwn": ("T1_5", None),
    "hf-daily-papers": ("T1_5", "research_firehose"),
    "arxiv-cs": ("T2", "research_firehose"),
    "hacker-news": ("T2", None),
    "lobsters": ("T2", None),
    "github-trending-daily": ("T2", "ecosystem"),
    "github-trending-weekly": ("T2", "ecosystem"),
    "product-hunt": ("T2", None),
}

# Generic domain acronyms allowed in period summaries without triggering ungrounded-entity rejection.
PLAIN_TERMS: frozenset[str] = frozenset({
    "ai", "llm", "llms", "api", "apis", "sdk", "cli", "mcp", "rss", "json", "html",
    "css", "sql", "gpu", "gpus", "cpu", "tpu", "oss", "cve", "cvss", "rag", "sft",
    "rlhf", "eval", "evals", "agent", "agents", "web", "app", "apps", "code", "git",
    "github", "linux", "macos", "windows", "docker", "python", "rust", "typescript",
    "daily", "brief", "weekly", "monthly", "top", "new", "open", "source", "model",
    "models", "security", "research", "release", "update", "benchmark", "benchmarks",
})

# AI-slop / clickbait phrasing flagged by wording guard.
SLOP_PHRASES_ZH: tuple[str, ...] = (
    "重磅", "炸裂", "颠覆", "史诗级", "全面超越", "引爆全网", "彻底改变",
    "划时代", "杀疯了", "吊打", "遥遥领先", "全网刷屏", "必看", "速看",
    "震撼发布", "降维打击",
)
SLOP_PHRASES_EN: tuple[str, ...] = (
    "game-changer", "game changer", "revolutionary", "groundbreaking",
    "mind-blowing", "jaw-dropping", "disrupts everything", "changes everything",
    "paradigm shift", "unprecedented breakthrough",
)


@dataclass(frozen=True)
class BudgetLimits:
    per_minute: int = 30
    per_hour: int = 300
    per_day: int = 2000


def effective_threshold(source_tier: str, source_class: Optional[str] = None) -> Optional[int]:
    """Return effective selection threshold; source_class only raises, never lowers."""
    base = TIER_THRESHOLDS.get(source_tier)
    if base is None:
        return None
    if source_class and source_class in CLASS_FLOORS:
        return max(base, CLASS_FLOORS[source_class])
    return base


def compute_weighted_score(content_type: str, axes: dict[str, int]) -> int:
    """Deterministically compute 0-100 score from content_type and 5 integer axes (0-10)."""
    if content_type not in TYPE_WEIGHTS:
        raise ValueError(f"Unknown content_type: {content_type!r}")
    weights = TYPE_WEIGHTS[content_type]
    total = 0
    for axis in AXES:
        if axis not in axes:
            raise ValueError(f"Missing axis {axis!r}")
        val = int(axes[axis])
        if val < 0 or val > 10:
            raise ValueError(f"Axis {axis!r} out of range 0..10: {val}")
        total += val * weights[axis]
    return total
