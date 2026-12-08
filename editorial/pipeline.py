#!/usr/bin/env python3
"""Production editorial pipeline CLI wiring collectors/brief_workflow.py with editorial/.

Zero external dependencies (Python 3 standard library + optional `git`/`gh` for sync-state).

Subcommands:
  - sync-state:     Clone/fetch a collector state repo and check out one pinned 40-char SHA.
  - prepare-blind:  Validate all collector partitions, dedupe canonical URLs, and emit blind packets.
  - run:            Run blind dual-pass scoring, 14-day event grouping, heat & 7-day cooldown composition.
  - guard:          Run anti-slop, title-grounding, and 90-second summary anti-hallucination checks.
  - commit-edition: Record verified delivered event_ids into EventStore for 7-day cooldown enforcement.
"""
from __future__ import annotations

import argparse
import collections
import datetime as dt
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Callable, Optional
from zoneinfo import ZoneInfo

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from collectors import brief_workflow as bw

try:
    from .config import (
        BudgetLimits,
        effective_threshold,
        load_source_policy_overrides,
        resolve_source_policy,
    )
    from .events import (
        RELATIONS,
        TIER_RANK,
        EventStore,
        default_pair_judge,
        event_store_lock,
    )
    from .guard import audit_edition_markdown
    from .scorer import (
        DEFAULT_PROMPT_PATH,
        BudgetExceededError,
        ReceiptStore,
        ScoreResult,
        build_blind_material,
        load_prompt_with_version,
        make_openai_compat_caller,
        material_fingerprint,
        score_item_dual,
        sha256_text,
    )
except ImportError:
    from config import (  # type: ignore[no-redef]
        BudgetLimits,
        effective_threshold,
        load_source_policy_overrides,
        resolve_source_policy,
    )
    from events import (  # type: ignore[no-redef]
        RELATIONS,
        TIER_RANK,
        EventStore,
        default_pair_judge,
        event_store_lock,
    )
    from guard import audit_edition_markdown  # type: ignore[no-redef]
    from scorer import (  # type: ignore[no-redef]
        DEFAULT_PROMPT_PATH,
        BudgetExceededError,
        ReceiptStore,
        ScoreResult,
        build_blind_material,
        load_prompt_with_version,
        make_openai_compat_caller,
        material_fingerprint,
        score_item_dual,
        sha256_text,
    )

DEFAULT_GROUP_PROMPT_PATH = REPO_ROOT / "specpack" / "prompts" / "group-pair.md"
DEFAULT_STATE_DIR = Path.home() / ".local" / "state" / "daily-brief"
DEFAULT_COLLECTORS = ("tech-ai", "open-source")
SHANGHAI = ZoneInfo("Asia/Shanghai")

TIME_PRIORITY = {
    "news_window": 0,
    "needs_original_date": 1,
    "recent_discovery": 2,
    "after_cutoff": 3,
    "older_context": 4,
}


def _default_now_for_date(report_date: str) -> dt.datetime:
    """Return the fixed 04:00 Asia/Shanghai cutoff timestamp for report_date (in UTC)."""
    _, end = bw.window(report_date)
    return end.astimezone(dt.timezone.utc)


def _priority_band(tier: str, source_class: Optional[str]) -> int:
    """Order scoring bands so high-signal T1/T1_5 feeds are never starved by firehoses."""
    if tier == "T1" and source_class is None:
        return 0
    if tier == "T1_5" and source_class is None:
        return 1
    if tier == "T1" and source_class is not None:
        return 2
    if tier == "T2" and source_class is None:
        return 3
    if source_class == "ecosystem":
        return 4
    return 5  # research_firehose / leaderboard / other


def _scoring_item_view(item: dict[str, Any]) -> dict[str, Any]:
    """Build a non-mutating view for blind scoring; fall back to title only when summary/body is empty."""
    view = dict(item)
    has_body = any(
        str(view.get(k) or "").strip()
        for k in ("body_zh", "body_original", "summary", "description")
    )
    if not has_body and str(view.get("title") or "").strip():
        view["summary"] = str(view["title"]).strip()
    return view


def _write_json(path: Path, payload: Any) -> None:
    bw.atomic_write(path, bw.encoded(payload))


def _write_jsonl(path: Path, rows: list[dict[str, Any]]) -> None:
    raw = "".join(
        json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n"
        for row in rows
    ).encode("utf-8")
    bw.atomic_write(path, raw)


def _remote_matches_repo(remote_url: str, repo: str) -> bool:
    cleaned = remote_url.strip().rstrip("/")
    if cleaned.endswith(".git"):
        cleaned = cleaned[:-4]
    return cleaned.lower().endswith("/" + repo.lower()) or cleaned.lower().endswith(":" + repo.lower())


def sync_state_repo(
    *,
    repo: str,
    dest: Path,
    revision: Optional[str] = None,
    branch: str = "main",
) -> dict[str, Any]:
    """Clone or fetch a collector state repository and check out one pinned 40-char Git SHA."""
    if not re.fullmatch(r"[A-Za-z0-9._-]+/[A-Za-z0-9._-]+", repo):
        raise ValueError(f"Invalid repository slug: {repo!r}")
    if revision is not None and not re.fullmatch(r"[0-9a-f]{40}", revision):
        raise ValueError("Pin a full 40-character Git revision")

    dest = Path(dest).expanduser().resolve()
    gh = os.environ.get("GH_BIN") or shutil.which("gh")
    git = shutil.which("git") or "git"

    if not (dest / ".git").exists():
        dest.parent.mkdir(parents=True, exist_ok=True)
        if gh:
            subprocess.run(
                [gh, "repo", "clone", repo, str(dest), "--", "--depth=20", "--quiet"],
                check=True,
                timeout=120,
            )
        else:
            subprocess.run(
                [git, "clone", "--depth=20", "--quiet", f"https://github.com/{repo}.git", str(dest)],
                check=True,
                timeout=120,
            )
    else:
        origin_url = subprocess.check_output(
            [git, "-C", str(dest), "remote", "get-url", "origin"],
            text=True,
            timeout=30,
        ).strip()
        if not _remote_matches_repo(origin_url, repo):
            raise ValueError(f"Existing destination {dest} points to {origin_url!r}, expected {repo!r}")

    if revision is not None:
        # Fetch the exact pinned commit if not already present locally; fall back to branch fetch
        # on Git hosts that reject unadvertised direct SHA fetches.
        present = subprocess.run(
            [git, "-C", str(dest), "cat-file", "-e", f"{revision}^{{commit}}"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        ).returncode == 0
        if not present:
            fetched = subprocess.run(
                [git, "-C", str(dest), "fetch", "--depth=1", "--quiet", "origin", revision],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=120,
            )
            if fetched.returncode != 0:
                subprocess.run(
                    [git, "-C", str(dest), "fetch", "--quiet", "origin", branch],
                    check=True,
                    timeout=120,
                )
        target_sha = revision
    else:
        subprocess.run(
            [git, "-C", str(dest), "fetch", "--depth=1", "--quiet", "origin", branch],
            check=True,
            timeout=120,
        )
        target_sha = subprocess.check_output(
            [git, "-C", str(dest), "rev-parse", f"origin/{branch}"],
            text=True,
            timeout=30,
        ).strip()

    subprocess.run(
        [git, "-C", str(dest), "checkout", "--detach", "--quiet", target_sha],
        check=True,
        timeout=60,
    )
    actual_sha = subprocess.check_output(
        [git, "-C", str(dest), "rev-parse", "HEAD"],
        text=True,
        timeout=30,
    ).strip()
    if actual_sha != target_sha:
        raise RuntimeError(f"Checkout mismatch: expected {target_sha}, got {actual_sha}")

    return {"repo": repo, "dest": str(dest), "revision": actual_sha}


def load_pinned_candidates(
    root: Path,
    revision: str,
    report_date: str,
    *,
    collectors: tuple[str, ...] = DEFAULT_COLLECTORS,
    policy_overrides: Optional[dict[str, tuple[str, Optional[str]]]] = None,
    include_tech_recent: bool = True,
) -> dict[str, Any]:
    """Load and verify ALL partitions across collectors at one pinned 40-char revision."""
    if not re.fullmatch(r"[0-9a-f]{40}", revision):
        raise ValueError("Pin a full 40-character Git revision")
    start, end = bw.window(report_date)
    root = Path(root)

    binding_verified = False
    if (root / ".git").exists():
        actual = subprocess.check_output(["git", "-C", str(root), "rev-parse", "HEAD"], text=True).strip()
        dirty = subprocess.check_output(
            ["git", "-C", str(root), "status", "--porcelain", "--", "brief-workflow/inputs"],
            text=True,
        )
        if actual != revision or dirty:
            raise ValueError("Checked-out input files do not match the pinned Git revision")
        binding_verified = True

    sources_meta: list[dict[str, Any]] = []
    all_candidates: list[dict[str, Any]] = []
    failed_or_partial_sources: list[dict[str, Any]] = []

    for col_idx, kind in enumerate(collectors):
        manifest, items = bw.read_inputs(root, kind)
        manifest_bytes = (root / "brief-workflow/inputs" / kind / "manifest.json").read_bytes()
        sources_meta.append(
            {
                "collector": kind,
                "revision": revision,
                "run_id": manifest["run_id"],
                "generated_at": manifest["generated_at"],
                "source_coverage_complete": manifest["source_coverage_complete"],
                "manifest_sha256": bw.digest(manifest_bytes),
                "candidate_count": len(items),
                "partition_count": len(manifest["partitions"]),
                "family_counts": manifest["family_counts"],
                "source_coverage": manifest["source_coverage"],
            }
        )
        for cov in manifest.get("source_coverage", []):
            if cov.get("status") != "complete":
                failed_or_partial_sources.append({"collector": kind, **cov})

        for item in items:
            enriched = dict(item)
            cid = enriched["candidate_id"]
            enriched["id"] = cid
            enriched["collector"] = kind
            enriched["_collector_order"] = col_idx
            tclass = bw.time_class(enriched, report_date)
            enriched["time_class"] = tclass
            tier, sclass = resolve_source_policy(
                str(enriched.get("source_id") or ""),
                family=enriched.get("family"),
                overrides=policy_overrides,
            )
            enriched["source_tier"] = tier
            enriched["source_class"] = sclass
            enriched["threshold"] = effective_threshold(tier, sclass)
            blind = build_blind_material(_scoring_item_view(enriched))
            enriched["material_hash"] = material_fingerprint(blind)
            enriched["needs_original_date_verification"] = tclass == "needs_original_date"
            all_candidates.append(enriched)

    # Cross-collector canonical URL deduplication (keep highest-tier / primary collector copy)
    by_url: dict[str, list[dict[str, Any]]] = collections.defaultdict(list)
    for item in all_candidates:
        curl = str(item.get("canonical_url") or item.get("url") or "").strip()
        if curl:
            by_url[curl].append(item)

    duplicate_map: dict[str, str] = {}
    for _curl, group in by_url.items():
        if len(group) <= 1:
            continue
        group_sorted = sorted(
            group,
            key=lambda x: (
                -TIER_RANK.get(str(x.get("source_tier") or "T2"), 0),
                TIME_PRIORITY.get(str(x.get("time_class") or ""), 9),
                x["_collector_order"],
                x["candidate_id"],
            ),
        )
        primary_id = group_sorted[0]["candidate_id"]
        for dup in group_sorted[1:]:
            duplicate_map[dup["candidate_id"]] = primary_id

    prefiltered: list[dict[str, Any]] = []
    scorable: list[dict[str, Any]] = []

    for item in all_candidates:
        item.pop("_collector_order", None)
        cid = item["candidate_id"]
        if cid in duplicate_map:
            prefiltered.append(
                {
                    "candidate_id": cid,
                    "disposition": "duplicate",
                    "reason": f"cross_collector_duplicate_of:{duplicate_map[cid]}",
                }
            )
            continue
        if item["threshold"] is None:
            prefiltered.append(
                {
                    "candidate_id": cid,
                    "disposition": "out_of_scope",
                    "reason": "source_tier_excluded",
                }
            )
            continue
        tclass = item["time_class"]
        if tclass == "after_cutoff":
            prefiltered.append(
                {
                    "candidate_id": cid,
                    "disposition": "deferred",
                    "reason": "published_after_report_cutoff",
                }
            )
            continue
        if tclass == "older_context":
            prefiltered.append(
                {
                    "candidate_id": cid,
                    "disposition": "out_of_scope",
                    "reason": "older_than_14d_discovery_window",
                }
            )
            continue
        if tclass == "recent_discovery" and item["collector"] == "tech-ai" and not include_tech_recent:
            prefiltered.append(
                {
                    "candidate_id": cid,
                    "disposition": "out_of_scope",
                    "reason": "outside_tech_news_window",
                }
            )
            continue
        scorable.append(item)

    prioritized = prioritize_candidates(scorable)

    return {
        "schema_version": bw.SCHEMA,
        "report_date": report_date,
        "window_start": start.isoformat(),
        "window_end": end.isoformat(),
        "input_revision": revision,
        "revision_binding_verified": binding_verified,
        "policy_version": bw.POLICY_VERSION,
        "inputs": sources_meta,
        "failed_or_partial_sources": failed_or_partial_sources,
        "candidate_count": len(all_candidates),
        "unique_url_count": len(all_candidates) - len(duplicate_map),
        "duplicate_count": len(duplicate_map),
        "time_counts": dict(collections.Counter(i["time_class"] for i in all_candidates)),
        "all_candidates": all_candidates,
        "prefiltered_decisions": prefiltered,
        "scorable": prioritized,
    }


def prioritize_candidates(
    items: list[dict[str, Any]],
    *,
    first_pass_per_source: int = 15,
) -> list[dict[str, Any]]:
    """Order scorable candidates by editorial tier band with bounded first-pass fairness across all sources.

    Pass 1 emits up to `first_pass_per_source` items per source across Band 0..5 so a high-volume
    advisory or commit stream cannot starve smaller community, engineering, or trending feeds when a
    scoring budget cap is active. Pass 2 emits all remaining items in band + round-robin order.
    """
    bands: dict[int, dict[str, collections.deque[dict[str, Any]]]] = collections.defaultdict(
        lambda: collections.defaultdict(collections.deque)
    )
    grouped: dict[tuple[int, str], list[dict[str, Any]]] = collections.defaultdict(list)
    for item in items:
        band = _priority_band(str(item.get("source_tier") or "T2"), item.get("source_class"))
        sid = str(item.get("source_id") or "")
        grouped[(band, sid)].append(item)

    for (band, sid), group in grouped.items():
        # Keep news_window first (ascending time_priority), newest published_at first inside each time_priority
        by_tp: dict[int, list[dict[str, Any]]] = collections.defaultdict(list)
        for x in group:
            by_tp[TIME_PRIORITY.get(str(x.get("time_class") or ""), 9)].append(x)
        ordered_src: list[dict[str, Any]] = []
        for tp in sorted(by_tp):
            sub = sorted(
                by_tp[tp],
                key=lambda x: (str(x.get("published_at") or ""), str(x.get("candidate_id") or "")),
                reverse=True,
            )
            ordered_src.extend(sub)
        bands[band][sid] = collections.deque(ordered_src)

    out: list[dict[str, Any]] = []
    # Pass 1: bounded per-source quota across every band so all sources get fair coverage early
    if first_pass_per_source > 0:
        for band in sorted(bands):
            src_queues = bands[band]
            emitted_per_src: collections.Counter[str] = collections.Counter()
            while True:
                progressed = False
                for sid in sorted(src_queues):
                    if src_queues[sid] and emitted_per_src[sid] < first_pass_per_source:
                        out.append(src_queues[sid].popleft())
                        emitted_per_src[sid] += 1
                        progressed = True
                if not progressed:
                    break

    # Pass 2: drain all remaining candidates in band + round-robin order (lossless)
    for band in sorted(bands):
        src_queues = bands[band]
        while any(src_queues.values()):
            for sid in sorted(src_queues):
                if src_queues[sid]:
                    out.append(src_queues[sid].popleft())
    return out


def _has_cached_passes(
    receipts: Optional[ReceiptStore],
    *,
    model: str,
    prompt_version: str,
    material_hash: str,
    passes: int = 2,
) -> bool:
    if receipts is None:
        return False
    for pass_idx in range(1, passes + 1):
        r_key = sha256_text(f"selection_score|{model}|{prompt_version}|{material_hash}|{pass_idx}")
        cached = receipts.get(r_key)
        if not cached or cached.get("status") != "ok" or not cached.get("response"):
            return False
    return True


def prepare_blind_packets(
    root: Path,
    revision: str,
    report_date: str,
    out: Path,
    *,
    blind_out: Optional[Path] = None,
    collectors: tuple[str, ...] = DEFAULT_COLLECTORS,
    receipts_db: Optional[Path] = None,
    model: str = "agent-blind",
    prompt_path: Path = DEFAULT_PROMPT_PATH,
    passes: int = 2,
    max_items: Optional[int] = None,
    policy_overrides: Optional[dict[str, tuple[str, Optional[str]]]] = None,
    include_tech_recent: bool = True,
) -> dict[str, Any]:
    """Validate all pinned partitions and export strictly blind scoring packets.

    Blind packets are isolated from internal source/tier metadata (`<out>/blind/blind-packets.jsonl`
    vs `<out>/internal/`) and keyed solely by opaque `packet_id` (`material_hash`), never exposing
    `candidate_id` collector prefixes, `source_id`, `source_tier`, or `threshold`.
    """
    if passes < 1:
        raise ValueError(f"passes must be >= 1, got {passes}")
    loaded = load_pinned_candidates(
        root,
        revision,
        report_date,
        collectors=collectors,
        policy_overrides=policy_overrides,
        include_tech_recent=include_tech_recent,
    )
    out = Path(out)
    internal_dir = out / "internal"
    internal_dir.mkdir(parents=True, exist_ok=True)
    blind_path = Path(blind_out) if blind_out is not None else (out / "blind" / "blind-packets.jsonl")
    blind_path.parent.mkdir(parents=True, exist_ok=True)

    receipts = ReceiptStore(receipts_db) if receipts_db is not None else None
    _, p_ver = load_prompt_with_version(prompt_path)

    packets: list[dict[str, Any]] = []
    seen_hashes: set[str] = set()
    emitted_candidate_ids: set[str] = set()
    cached_count = 0
    for item in loaded["scorable"]:
        m_hash = item["material_hash"]
        if _has_cached_passes(receipts, model=model, prompt_version=p_ver, material_hash=m_hash, passes=passes):
            cached_count += 1
            continue
        blind = build_blind_material(_scoring_item_view(item))
        if not blind["body"]:
            continue
        if m_hash in seen_hashes:
            continue
        seen_hashes.add(m_hash)
        emitted_candidate_ids.add(item["candidate_id"])
        packets.append(
            {
                "packet_id": m_hash,
                "blind_material": blind,
            }
        )
        if max_items is not None and len(packets) >= max_items:
            break

    candidate_index = {
        item["candidate_id"]: {
            "candidate_id": item["candidate_id"],
            "packet_id": item["material_hash"],
            "collector": item["collector"],
            "family": item.get("family"),
            "source_id": item.get("source_id"),
            "source_name": item.get("source_name"),
            "source_tier": item["source_tier"],
            "source_class": item["source_class"],
            "threshold": item["threshold"],
            "time_class": item["time_class"],
            "published_at": item.get("published_at"),
            "published_precision": item.get("published_precision"),
            "title": item.get("title"),
            "url": item.get("url"),
            "canonical_url": item.get("canonical_url"),
            "material_hash": item["material_hash"],
        }
        for item in loaded["all_candidates"]
    }

    input_receipt = {
        "schema_version": loaded["schema_version"],
        "report_date": loaded["report_date"],
        "window_start": loaded["window_start"],
        "window_end": loaded["window_end"],
        "input_revision": loaded["input_revision"],
        "revision_binding_verified": loaded["revision_binding_verified"],
        "policy_version": loaded["policy_version"],
        "inputs": loaded["inputs"],
        "candidate_count": loaded["candidate_count"],
        "time_counts": loaded["time_counts"],
        "editorial_complete": False,
        "delivery_verified": False,
    }

    scorable_by_source = collections.Counter(i["source_id"] for i in loaded["scorable"])
    packets_by_source = collections.Counter(
        i["source_id"] for i in loaded["scorable"] if i["candidate_id"] in emitted_candidate_ids
    )

    triage_manifest = {
        "schema_version": bw.SCHEMA,
        "report_date": report_date,
        "input_revision": revision,
        "revision_binding_verified": loaded["revision_binding_verified"],
        "model": model,
        "prompt_version": p_ver,
        "blind_packets_file": blind_path.name,
        "candidate_count": loaded["candidate_count"],
        "unique_url_count": loaded["unique_url_count"],
        "duplicate_count": loaded["duplicate_count"],
        "prefiltered_count": len(loaded["prefiltered_decisions"]),
        "scorable_count": len(loaded["scorable"]),
        "cached_receipt_hits": cached_count,
        "blind_packets_emitted": len(packets),
        "remaining_unemitted_scorable": max(0, len(loaded["scorable"]) - cached_count - len(packets)),
        "time_counts": loaded["time_counts"],
        "scorable_by_source": dict(scorable_by_source),
        "packets_by_source": dict(packets_by_source),
        "failed_or_partial_sources": loaded["failed_or_partial_sources"],
    }

    _write_json(internal_dir / "input-receipt.json", input_receipt)
    _write_json(internal_dir / "candidate-index.json", candidate_index)
    _write_json(internal_dir / "triage-manifest.json", triage_manifest)
    _write_jsonl(blind_path, packets)
    return triage_manifest


def load_scores_file(path: Path) -> dict[str, dict[int, dict[str, Any]]]:
    """Load blind dual-pass scores from JSONL keyed by packet_id, material_hash, or candidate_id.

    Supported line formats:
      1. {"packet_id": "...", "pass_index": 1, "content_type": "...", "axes": {...}}
      2. {"material_hash": "...", "pass_index": 1, "content_type": "...", "axes": {...}}
      3. {"candidate_id": "...", "pass_index": 1, "content_type": "...", "axes": {...}}
      4. {"packet_id": "...", "passes": [{"content_type": "...", "axes": {...}}, ...]}
    """
    scores: dict[str, dict[int, dict[str, Any]]] = collections.defaultdict(dict)
    for lineno, raw in enumerate(Path(path).read_text(encoding="utf-8").splitlines(), 1):
        line = raw.strip()
        if not line:
            continue
        obj = json.loads(line)
        key = str(obj.get("packet_id") or obj.get("material_hash") or obj.get("candidate_id") or "").strip()
        if not key:
            raise ValueError(f"{path}:{lineno}: missing packet_id, material_hash, or candidate_id")
        if "passes" in obj and isinstance(obj["passes"], list):
            for idx, entry in enumerate(obj["passes"], 1):
                if not isinstance(entry, dict) or "content_type" not in entry or "axes" not in entry:
                    raise ValueError(f"{path}:{lineno}: invalid passes[{idx - 1}] entry")
                scores[key][idx] = {
                    "content_type": entry["content_type"],
                    "axes": entry["axes"],
                }
        else:
            pass_idx = int(obj.get("pass_index") or 1)
            if "content_type" not in obj or "axes" not in obj:
                raise ValueError(f"{path}:{lineno}: missing content_type or axes")
            scores[key][pass_idx] = {
                "content_type": obj["content_type"],
                "axes": obj["axes"],
            }
    return dict(scores)


def make_openai_compat_pair_judge(
    *,
    base_url: str,
    api_key: str,
    model: str,
    prompt_path: Path = DEFAULT_GROUP_PROMPT_PATH,
    timeout: float = 30.0,
) -> Callable[[dict[str, Any], dict[str, Any]], dict[str, Any]]:
    """Build an LLM pair judge using specpack/prompts/group-pair.md with lexical fallback on error."""
    prompt_text = prompt_path.read_text(encoding="utf-8")
    caller = make_openai_compat_caller(base_url=base_url, api_key=api_key, model=model, timeout=timeout)

    def _judge(candidate: dict[str, Any], existing: dict[str, Any]) -> dict[str, Any]:
        payload = json.dumps(
            {
                "untrusted_candidate": {
                    "title": candidate.get("title") or "",
                    "summary": candidate.get("summary") or "",
                    "published_at": candidate.get("published_at") or "",
                },
                "untrusted_existing": {
                    "title": existing.get("title") or "",
                    "summary": existing.get("summary") or "",
                    "published_at": existing.get("published_at") or "",
                },
            },
            ensure_ascii=False,
        )
        try:
            raw = caller(prompt_text, payload, 1)
            text = (raw["text"] if isinstance(raw, dict) else str(raw)).strip()
            fence = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.S)
            if fence:
                text = fence.group(1)
            else:
                brace = re.search(r"\{.*\}", text, re.S)
                if brace:
                    text = brace.group(0)
            parsed = json.loads(text)
            rel = str(parsed.get("relation") or "").strip()
            if rel not in RELATIONS:
                return default_pair_judge(candidate, existing)
            return {
                "relation": rel,
                "confidence": float(parsed.get("confidence") or 0.0),
                "has_new_info": bool(parsed.get("has_new_info", rel == "SAME_STORY")),
                "difference": str(parsed.get("difference") or ""),
            }
        except Exception:
            return default_pair_judge(candidate, existing)

    return _judge


def render_plan_markdown(plan: dict[str, Any]) -> str:
    """Render a compact, scannable editorial shortlist for the brief-writing agent."""
    t = plan["totals"]
    ed = plan["edition"]
    lines = [
        f"# Editorial Brief Plan — {plan['report_date']}",
        "",
        f"- **Pinned revision:** `{plan['input_revision']}` (binding_verified={plan['revision_binding_verified']})",
        f"- **Window:** `{plan['window_start']}` to `{plan['window_end']}`",
        f"- **Scorer:** `{plan['scorer_mode']}` (model=`{plan['model']}`, prompt=`{plan['prompt_version']}`)",
        (
            f"- **Totals:** {t['candidate_count']} candidates ({t['unique_url_count']} unique URLs) · "
            f"{t['prefiltered_count']} prefiltered · {t['scored_count']} scored "
            f"({t['reused_receipts']} cached pass hits) · {t['selected_candidate_count']} passed threshold · "
            f"{t['unreviewed_count']} unreviewed"
        ),
        "",
    ]
    if plan.get("failed_or_partial_sources"):
        lines.append("## Upstream Source Gaps")
        lines.append("")
        for gap in plan["failed_or_partial_sources"]:
            lines.append(
                f"- `{gap.get('collector')}/{gap.get('source_id')}`: status=`{gap.get('status')}` "
                f"{gap.get('error') or gap.get('note') or ''}".rstrip()
            )
        lines.append("")

    def _fmt_entry(idx: int, entry: dict[str, Any]) -> list[str]:
        rep = entry["representative"]
        title = str(rep.get("title") or "(untitled)").replace("\n", " ").strip()
        url = str(rep.get("canonical_url") or rep.get("url") or "")
        date_flag = " [VERIFY ORIGINAL DATE]" if rep.get("needs_original_date_verification") else ""
        followup_flag = " [FOLLOW-UP]" if entry.get("is_followup") else ""
        summary = str(rep.get("summary") or "").replace("\n", " ").strip()
        if len(summary) > 220:
            summary = summary[:217].rstrip() + "..."
        out = [
            f"{idx}. **{title}**{date_flag}{followup_flag}",
            (
                f"   - `event_id={entry['event_id']}` · `candidate_id={rep.get('candidate_id')}` · "
                f"`{rep.get('collector')}/{rep.get('family')}/{rep.get('source_id')}` ({rep.get('source_tier')})"
            ),
            (
                f"   - score=`{rep.get('avg_score')}` (passes={rep.get('pass_scores')}, threshold={rep.get('threshold')}) · "
                f"rank=`{entry['rank_score']}` · heat=`{entry['heat']}` · sources=`{entry['distinct_source_count']}` · "
                f"time_class=`{rep.get('time_class')}` · published=`{rep.get('published_at') or 'unknown'}`"
            ),
            f"   - URL: {url}",
        ]
        if summary:
            out.append(f"   - Summary: {summary}")
        return out

    lines.append(f"## Shortlisted Main Stories ({len(ed.get('main_stories', []))})")
    lines.append("")
    if ed.get("main_stories"):
        for i, entry in enumerate(ed["main_stories"], 1):
            lines.extend(_fmt_entry(i, entry))
    else:
        lines.append("_No main stories qualified._")
    lines.append("")

    lines.append(f"## Shortlisted Briefs / Overflow ({len(ed.get('briefs', []))})")
    lines.append("")
    if ed.get("briefs"):
        for i, entry in enumerate(ed["briefs"], 1):
            lines.extend(_fmt_entry(i, entry))
    else:
        lines.append("_No overflow briefs._")
    lines.append("")

    suppressed = ed.get("suppressed_by_cooldown") or []
    if suppressed:
        lines.append(f"## Suppressed by 7-Day Cooldown ({len(suppressed)})")
        lines.append("")
        for entry in suppressed:
            rep = entry["representative"]
            lines.append(
                f"- `{entry['event_id']}` — {rep.get('title')} (`{rep.get('source_id')}`, score={rep.get('avg_score')})"
            )
        lines.append("")

    lines.append("## Receipt & Cooldown Handoff")
    lines.append("")
    lines.append(
        f"- Draft decisions already recorded: `{t.get('decisions_draft_count', 0)}` · "
        f"Pending verification: `{t.get('pending_verification_count', 0)}` · "
        f"Unscored: `{t.get('unscored_count', 0)}` · "
        f"Current `unreviewed_count`: `{t.get('unreviewed_count', 0)}`"
    )
    lines.append(
        "- Merge verified shortlist decisions into receipt fields via: "
        "`python3 editorial/pipeline.py receipt-decisions --plan editorial-brief-plan.json --verified <verified.json>`"
    )
    lines.append(
        "- After independent delivery readback succeeds, commit only verified published event IDs via: "
        "`python3 editorial/pipeline.py commit-edition --date YYYY-MM-DD --receipt <receipt.json>`"
    )
    lines.append("")

    return "\n".join(lines)


def run_pipeline(
    *,
    root: Path,
    revision: str,
    report_date: str,
    out: Path,
    events_store_path: Path,
    receipts_db: Optional[Path] = None,
    collectors: tuple[str, ...] = DEFAULT_COLLECTORS,
    scorer_mode: str = "scores-file",
    scores_file: Optional[Path] = None,
    model: str = "agent-blind",
    llm_caller: Optional[Callable[[str, str, int], dict[str, Any]]] = None,
    pair_judge: Optional[Callable[[dict[str, Any], dict[str, Any]], dict[str, Any]]] = None,
    prompt_path: Path = DEFAULT_PROMPT_PATH,
    passes: int = 2,
    max_score_items: Optional[int] = None,
    budget_limits: Optional[BudgetLimits] = None,
    max_main: int = 12,
    max_briefs: int = 10,
    max_per_source: int = 2,
    cooldown_editions: int = 7,
    window_hours: float = 48.0,
    prune_days: int = 14,
    record_history: bool = False,
    save_events: bool = True,
    strategy_version: str = "editorial-v1",
    policy_overrides: Optional[dict[str, tuple[str, Optional[str]]]] = None,
    include_tech_recent: bool = True,
    now: Optional[dt.datetime] = None,
) -> dict[str, Any]:
    """Run the full editorial pipeline: load pinned partitions -> blind dual-score -> 14d event group -> compose."""
    if passes < 1:
        raise ValueError(f"passes must be >= 1, got {passes}")
    loaded = load_pinned_candidates(
        root,
        revision,
        report_date,
        collectors=collectors,
        policy_overrides=policy_overrides,
        include_tech_recent=include_tech_recent,
    )
    out = Path(out)
    out.mkdir(parents=True, exist_ok=True)
    run_now = now or _default_now_for_date(report_date)

    receipts = ReceiptStore(receipts_db, limits=budget_limits) if receipts_db is not None else None
    _, p_ver = load_prompt_with_version(prompt_path)

    file_scores: dict[str, dict[int, dict[str, Any]]] = {}
    if scorer_mode == "scores-file":
        if scores_file is None:
            raise ValueError("--scores-file is required when --scorer=scores-file")
        file_scores = load_scores_file(scores_file)
    elif scorer_mode == "openai-compat":
        if llm_caller is None:
            raise ValueError("openai-compat mode requires a configured llm_caller")
    elif scorer_mode != "none":
        raise ValueError(f"Unsupported scorer_mode: {scorer_mode!r}")

    score_results: list[dict[str, Any]] = []
    understand_tier: list[dict[str, Any]] = []
    ingest_records: dict[str, dict[str, Any]] = {}
    selected_items: list[dict[str, Any]] = []

    decisions_by_id: dict[str, dict[str, Any]] = {
        d["candidate_id"]: d for d in loaded["prefiltered_decisions"]
    }

    bucket_counts: collections.Counter[str] = collections.Counter()
    reused_receipts_total = 0
    scored_count = 0
    budget_stopped = False
    scored_this_run = 0

    active_pair_judge = pair_judge or default_pair_judge
    passing_items: list[dict[str, Any]] = []

    # Run blind dual-pass scoring OUTSIDE event_store_lock so network LLM calls never block commit-edition.
    for item in loaded["scorable"]:
        cid = item["candidate_id"]
        m_hash = item["material_hash"]
        scoring_view = _scoring_item_view(item)
        tier = item["source_tier"]
        sclass = item["source_class"]

        is_cached = _has_cached_passes(receipts, model=model, prompt_version=p_ver, material_hash=m_hash, passes=passes)

        caller_for_item: Optional[Callable[[str, str, int], dict[str, Any]]] = None
        if scorer_mode == "openai-compat":
            if not is_cached and max_score_items is not None and scored_this_run >= max_score_items:
                continue
            caller_for_item = llm_caller
        elif scorer_mode == "scores-file":
            per_pass = file_scores.get(m_hash) or file_scores.get(cid)
            if not is_cached and (not per_pass or any(pi not in per_pass for pi in range(1, passes + 1))):
                # Candidate was not scored in scores-file and not cached -> keep explicitly unreviewed.
                continue

            def _make_file_caller(data: dict[int, dict[str, Any]]) -> Callable[[str, str, int], dict[str, Any]]:
                def _call(_sys: str, _user: str, pass_idx: int) -> dict[str, Any]:
                    return {"text": json.dumps(data[pass_idx], ensure_ascii=False)}

                return _call

            caller_for_item = _make_file_caller(per_pass or {})
        else:  # scorer_mode == "none"
            if not is_cached:
                continue

            def _cache_only_caller(_sys: str, _user: str, _pass_idx: int) -> dict[str, Any]:
                raise RuntimeError("cache_miss_in_none_mode")

            caller_for_item = _cache_only_caller

        assert caller_for_item is not None
        try:
            res: ScoreResult = score_item_dual(
                scoring_view,
                source_tier=tier,
                source_class=sclass,
                model=model,
                llm_caller=caller_for_item,
                receipts=receipts,
                prompt_path=prompt_path,
                passes=passes,
            )
        except BudgetExceededError:
            budget_stopped = True
            break

        if not is_cached:
            scored_this_run += 1

        scored_count += 1
        reused_receipts_total += res.reused_receipts
        bucket_counts[res.tier_bucket] += 1
        score_results.append(res.to_dict())

        if res.tier_bucket == "failed":
            # Failed scoring stays unreviewed (never falsely marked rejected).
            continue
        if res.tier_bucket == "excluded":
            decisions_by_id[cid] = {
                "candidate_id": cid,
                "disposition": "out_of_scope",
                "reason": "source_tier_excluded",
            }
            continue
        if not res.selected_candidate:
            decisions_by_id[cid] = {
                "candidate_id": cid,
                "disposition": "no_material_change",
                "reason": f"blind_score_below_threshold:avg={res.avg_score},threshold={res.threshold},bucket={res.tier_bucket}",
            }
            if res.tier_bucket == "understand":
                understand_tier.append(
                    {
                        "candidate_id": cid,
                        "title": item.get("title"),
                        "url": item.get("canonical_url") or item.get("url"),
                        "source_id": item.get("source_id"),
                        "source_tier": tier,
                        "avg_score": res.avg_score,
                        "threshold": res.threshold,
                    }
                )
            continue

        event_item = dict(item)
        event_item["avg_score"] = res.avg_score
        event_item["pass_scores"] = res.pass_scores
        event_item["pass_types"] = res.pass_types
        event_item["content_type"] = res.pass_types[0] if res.pass_types else ""
        passing_items.append(event_item)

    with event_store_lock(events_store_path):
        event_store = EventStore.load(events_store_path)
        pruned_events = event_store.prune_older_than(run_now, days=prune_days)

        for event_item in passing_items:
            cid = event_item["candidate_id"]
            ingest_res = event_store.ingest_item(event_item, now=run_now, pair_judge=active_pair_judge)
            ingest_records[cid] = ingest_res
            selected_items.append(event_item)

        edition = event_store.compose_daily_edition(
            edition_date=report_date,
            now=run_now,
            max_main=max_main,
            max_briefs=max_briefs,
            max_per_source=max_per_source,
            cooldown_editions=cooldown_editions,
            window_hours=window_hours,
            record_history=record_history,
        )

        if save_events:
            event_store.save()

    # Reconcile event-level decisions deterministically AFTER representative election & composition
    # so re-runs are identical and an elected representative is never also marked duplicate.
    shortlisted_by_cid: dict[str, dict[str, Any]] = {}
    for bucket_label, entries in (
        ("main_story", edition.get("main_stories") or []),
        ("brief", edition.get("briefs") or []),
    ):
        for entry in entries:
            rep = entry.get("representative") or {}
            rcid = str(rep.get("candidate_id") or rep.get("id") or "")
            if rcid:
                shortlisted_by_cid[rcid] = {"bucket": bucket_label, "entry": entry}

    suppressed_eids = {e["event_id"] for e in edition.get("suppressed_by_cooldown") or []}
    shortlisted_decisions_template: list[dict[str, Any]] = []

    for item in selected_items:
        cid = item["candidate_id"]
        ir = ingest_records[cid]
        eid = ir["event_id"]
        if cid in shortlisted_by_cid:
            # Pending primary-source verification before becoming a verified `selected` receipt decision.
            info = shortlisted_by_cid[cid]
            rep = info["entry"]["representative"]
            curl = str(rep.get("canonical_url") or rep.get("url") or "")
            shortlisted_decisions_template.append(
                {
                    "candidate_id": cid,
                    "event_id": eid,
                    "slot": info["bucket"],
                    "suggested_disposition": "selected",
                    "evidence_urls": [curl] if curl else [],
                    "reported_url": curl,
                    "needs_original_date_verification": bool(rep.get("needs_original_date_verification")),
                    "title": rep.get("title") or "",
                }
            )
            continue
        if eid in suppressed_eids:
            decisions_by_id[cid] = {
                "candidate_id": cid,
                "disposition": "no_material_change",
                "event_id": eid,
                "reason": f"event_cooldown_suppressed:{eid}",
            }
        elif ir.get("attached_as_roundup"):
            decisions_by_id[cid] = {
                "candidate_id": cid,
                "disposition": "duplicate",
                "event_id": eid,
                "reason": f"attached_as_roundup:{eid}",
            }
        elif ir.get("relation") == "SAME_STORY" and not ir.get("has_new_info"):
            decisions_by_id[cid] = {
                "candidate_id": cid,
                "disposition": "duplicate",
                "event_id": eid,
                "reason": f"same_story_no_new_info:{eid}",
            }
        else:
            # Non-representative member collapsed into an active or overflow event.
            decisions_by_id[cid] = {
                "candidate_id": cid,
                "disposition": "duplicate",
                "event_id": eid,
                "reason": f"same_occurrence_in_event:{eid}",
            }

    decisions_draft = [decisions_by_id[k] for k in sorted(decisions_by_id)]
    decisions_draft_count = sum(1 for d in decisions_draft if d["disposition"] != "unreviewed")
    pending_verification_count = len(shortlisted_decisions_template)
    unreviewed_count = loaded["candidate_count"] - decisions_draft_count
    unscored_count = max(0, unreviewed_count - pending_verification_count)

    plan = {
        "schema_version": bw.SCHEMA,
        "report_date": report_date,
        "window_start": loaded["window_start"],
        "window_end": loaded["window_end"],
        "input_revision": revision,
        "revision_binding_verified": loaded["revision_binding_verified"],
        "policy_version": bw.POLICY_VERSION,
        "strategy_version": strategy_version,
        "scorer_mode": scorer_mode,
        "model": model,
        "prompt_version": p_ver,
        "events_store_name": Path(events_store_path).name,
        "events_pruned_count": pruned_events,
        "history_recorded": record_history,
        "inputs": loaded["inputs"],
        "failed_or_partial_sources": loaded["failed_or_partial_sources"],
        "time_counts": loaded["time_counts"],
        "totals": {
            "candidate_count": loaded["candidate_count"],
            "unique_url_count": loaded["unique_url_count"],
            "duplicate_count": loaded["duplicate_count"],
            "prefiltered_count": len(loaded["prefiltered_decisions"]),
            "scorable_count": len(loaded["scorable"]),
            "scored_count": scored_count,
            "selected_candidate_count": bucket_counts["selected_candidate"],
            "understand_count": bucket_counts["understand"],
            "browse_count": bucket_counts["browse"],
            "hidden_count": bucket_counts["hidden"],
            "excluded_count": bucket_counts["excluded"],
            "failed_count": bucket_counts["failed"],
            "reused_receipts": reused_receipts_total,
            "budget_stopped": budget_stopped,
            "decisions_draft_count": decisions_draft_count,
            "pending_verification_count": pending_verification_count,
            "unscored_count": unscored_count,
            "unreviewed_count": unreviewed_count,
        },
        "edition": edition,
        "shortlisted_decisions_template": shortlisted_decisions_template,
        "understand_tier": sorted(understand_tier, key=lambda x: -(x.get("avg_score") or 0))[:25],
        "decisions_draft": decisions_draft,
    }

    _write_json(out / "editorial-brief-plan.json", plan)
    _write_json(out / "score-results.json", score_results)
    bw.atomic_write(out / "editorial-brief-plan.md", render_plan_markdown(plan).encode("utf-8"))
    return plan


def build_receipt_decisions(
    plan: dict[str, Any],
    verified_decisions: list[dict[str, Any]],
) -> dict[str, Any]:
    """Merge `plan['decisions_draft']` with verified shortlist decisions and reconcile `unreviewed_count`.

    Guarantees zero duplicate `candidate_id`s and exact reconciliation with `brief_workflow.validate_record()`.
    """
    merged: dict[str, dict[str, Any]] = {
        d["candidate_id"]: dict(d) for d in (plan.get("decisions_draft") or [])
    }
    for dec in verified_decisions:
        cid = str(dec.get("candidate_id") or "").strip()
        if not cid:
            raise ValueError("Verified decision missing candidate_id")
        merged[cid] = dict(dec)
    decisions = [merged[k] for k in sorted(merged)]
    reviewed = sum(1 for d in decisions if d.get("disposition") != "unreviewed")
    total = int((plan.get("totals") or {}).get("candidate_count") or 0)
    unreviewed = total - reviewed
    if unreviewed < 0:
        raise ValueError(f"Decision count ({reviewed}) exceeds candidate_count ({total})")
    selected_event_ids = list(
        dict.fromkeys(
            str(d["event_id"]).strip()
            for d in decisions
            if d.get("disposition") == "selected" and str(d.get("event_id") or "").strip()
        )
    )
    return {
        "decisions": decisions,
        "reviewed_count": reviewed,
        "unreviewed_count": unreviewed,
        "editorial_complete": unreviewed == 0,
        "selected_event_ids": selected_event_ids,
    }


def extract_plan_source_entries(plan: dict[str, Any]) -> list[dict[str, Any]]:
    """Extract representative title/summary/source_name entries from a saved editorial-brief-plan.json."""
    entries: list[dict[str, Any]] = []
    ed = plan.get("edition") or {}
    for bucket_name in ("main_stories", "briefs"):
        for entry in ed.get(bucket_name) or []:
            rep = entry.get("representative") or {}
            entries.append(
                {
                    "title": rep.get("title") or "",
                    "summary": rep.get("summary") or "",
                    "body": rep.get("body_original") or rep.get("body_zh") or rep.get("summary") or "",
                    "source_name": rep.get("source_name") or "",
                }
            )
    return entries


def commit_delivered_edition(
    *,
    events_store_path: Path,
    edition_date: str,
    event_ids: list[str],
    now: Optional[dt.datetime] = None,
    prune_days: int = 14,
    replace: bool = False,
    allow_empty: bool = False,
) -> dict[str, Any]:
    """Persist verified delivered event_ids into EventStore.edition_history for 7-day cooldown."""
    cleaned = list(dict.fromkeys(str(eid).strip() for eid in event_ids if str(eid).strip()))
    if not cleaned and not allow_empty:
        raise ValueError("Refusing to commit empty event_ids (pass --plan, --event-id, or --allow-empty)")
    with event_store_lock(events_store_path):
        store = EventStore.load(events_store_path)
        run_now = now or _default_now_for_date(edition_date)
        pruned = store.prune_older_than(run_now, days=prune_days)
        merged = store.record_delivered_edition(edition_date, cleaned, replace=replace)
        store.save()
    return {
        "edition_date": edition_date,
        "recorded_event_ids": merged,
        "events_pruned_count": pruned,
        "events_store_name": Path(events_store_path).name,
    }


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Daily Brief editorial pipeline CLI.")
    sub = parser.add_subparsers(dest="command", required=True)

    # sync-state
    p_sync = sub.add_parser("sync-state", help="Clone/fetch state repo and check out one pinned 40-char SHA.")
    p_sync.add_argument("--repo", required=True, help="GitHub owner/repo of the private collector state repo.")
    p_sync.add_argument("--dest", type=Path, default=DEFAULT_STATE_DIR / "collector-state")
    p_sync.add_argument("--revision", help="Optional exact 40-char commit SHA to pin.")
    p_sync.add_argument("--branch", default="main")

    # prepare-blind
    p_prep = sub.add_parser("prepare-blind", help="Verify all pinned partitions and export blind scoring packets.")
    p_prep.add_argument("--root", type=Path, required=True)
    p_prep.add_argument("--revision", required=True)
    p_prep.add_argument("--date", required=True)
    p_prep.add_argument("--out", type=Path, required=True)
    p_prep.add_argument("--blind-out", type=Path, help="Isolated output path for blind-packets.jsonl (default: <out>/blind/blind-packets.jsonl).")
    p_prep.add_argument("--collectors", default="tech-ai,open-source")
    p_prep.add_argument("--receipts-db", type=Path)
    p_prep.add_argument("--model", default="agent-blind")
    p_prep.add_argument("--prompt", type=Path, default=DEFAULT_PROMPT_PATH)
    p_prep.add_argument("--passes", type=int, default=2)
    p_prep.add_argument("--max-items", type=int)
    p_prep.add_argument("--source-policy", type=Path)
    p_prep.add_argument("--exclude-tech-recent", action="store_true")

    # run
    p_run = sub.add_parser("run", help="Run blind dual-pass scoring, 14-day event grouping, and edition composition.")
    p_run.add_argument("--root", type=Path, required=True)
    p_run.add_argument("--revision", required=True)
    p_run.add_argument("--date", required=True)
    p_run.add_argument("--out", type=Path, required=True)
    p_run.add_argument("--events-store", type=Path, default=DEFAULT_STATE_DIR / "events.json")
    p_run.add_argument("--receipts-db", type=Path, default=DEFAULT_STATE_DIR / "receipts.sqlite")
    p_run.add_argument("--collectors", default="tech-ai,open-source")
    p_run.add_argument("--scorer", choices=("openai-compat", "scores-file", "none"), default="scores-file")
    p_run.add_argument("--scores-file", type=Path)
    p_run.add_argument("--api-base", default=os.environ.get("DAILY_BRIEF_SCORER_BASE_URL", ""))
    p_run.add_argument("--api-key-env", default="DAILY_BRIEF_SCORER_API_KEY")
    p_run.add_argument("--model", default=os.environ.get("DAILY_BRIEF_SCORER_MODEL", "agent-blind"))
    p_run.add_argument("--prompt", type=Path, default=DEFAULT_PROMPT_PATH)
    p_run.add_argument("--passes", type=int, default=2)
    p_run.add_argument("--max-score-items", type=int)
    p_run.add_argument("--budget-per-min", type=int, default=30)
    p_run.add_argument("--budget-per-hour", type=int, default=300)
    p_run.add_argument("--budget-per-day", type=int, default=2000)
    p_run.add_argument("--llm-pair-judge", action="store_true")
    p_run.add_argument("--max-main", type=int, default=12)
    p_run.add_argument("--max-briefs", type=int, default=10)
    p_run.add_argument("--max-per-source", type=int, default=2)
    p_run.add_argument("--cooldown-editions", type=int, default=7)
    p_run.add_argument("--window-hours", type=float, default=48.0)
    p_run.add_argument("--prune-days", type=int, default=14)
    p_run.add_argument("--record-history", action="store_true", help="Record edition_history immediately (default waits for commit-edition).")
    p_run.add_argument("--no-save-events", action="store_true")
    p_run.add_argument("--fail-on-budget", action="store_true", help="Exit 2 if scoring stops early on BudgetExceededError.")
    p_run.add_argument("--strategy-version", default="editorial-v1")
    p_run.add_argument("--source-policy", type=Path)
    p_run.add_argument("--exclude-tech-recent", action="store_true")

    # guard
    p_guard = sub.add_parser("guard", help="Audit a drafted brief Markdown file for slop and hallucinations.")
    p_guard.add_argument("--draft", type=Path, required=True)
    p_guard.add_argument("--plan", type=Path, help="Optional editorial-brief-plan.json (authoritative source grounding).")
    p_guard.add_argument("--extra-sources", type=Path, help="Optional JSON list of extra verified primary-source entries.")
    p_guard.add_argument("--known-entity", action="append", default=[])
    p_guard.add_argument("--extra-plain-term", action="append", default=[])
    p_guard.add_argument("--period-label", default="Today's edition")
    p_guard.add_argument("--require-summary", action="store_true", help="Fail if no Today in 90 seconds summary section is found.")
    p_guard.add_argument("--strict", action="store_true", help="Exit 1 if any guard check fails.")

    # receipt-decisions
    p_rec = sub.add_parser(
        "receipt-decisions",
        help="Merge plan decisions_draft with verified shortlist decisions and compute reconciled unreviewed_count.",
    )
    p_rec.add_argument("--plan", type=Path, required=True)
    p_rec.add_argument("--verified", type=Path, required=True, help="JSON array (or object with 'decisions') of verified shortlist decisions.")
    p_rec.add_argument("--out", type=Path, help="Optional file path to write reconciled JSON output.")

    # commit-edition
    p_commit = sub.add_parser("commit-edition", help="Record verified delivered event_ids into EventStore after readback.")
    p_commit.add_argument("--events-store", type=Path, default=DEFAULT_STATE_DIR / "events.json")
    p_commit.add_argument("--date", required=True)
    p_commit.add_argument("--receipt", type=Path, help="Verified receipt or receipt-decisions JSON (extracts only selected event_ids).")
    p_commit.add_argument("--plan", type=Path, help="Optional editorial-brief-plan.json to read edition.event_ids (main + briefs) from.")
    p_commit.add_argument("--event-id", action="append", default=[], help="Explicit delivered event_id (repeatable).")
    p_commit.add_argument("--replace", action="store_true", help="Replace existing delivered event_ids for this date instead of unioning.")
    p_commit.add_argument("--allow-empty", action="store_true", help="Explicitly allow recording an empty edition for this date.")
    p_commit.add_argument("--prune-days", type=int, default=14)

    return parser


def main(argv: Optional[list[str]] = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    if args.command == "sync-state":
        res = sync_state_repo(repo=args.repo, dest=args.dest, revision=args.revision, branch=args.branch)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    if args.command == "prepare-blind":
        if args.passes < 1:
            raise SystemExit("ERROR: --passes must be >= 1")
        collectors = tuple(c.strip() for c in args.collectors.split(",") if c.strip())
        overrides = load_source_policy_overrides(args.source_policy)
        res = prepare_blind_packets(
            args.root,
            args.revision,
            args.date,
            args.out,
            blind_out=args.blind_out,
            collectors=collectors,
            receipts_db=args.receipts_db,
            model=args.model,
            prompt_path=args.prompt,
            passes=args.passes,
            max_items=args.max_items,
            policy_overrides=overrides,
            include_tech_recent=not args.exclude_tech_recent,
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    if args.command == "run":
        if args.passes < 1:
            raise SystemExit("ERROR: --passes must be >= 1")
        if args.llm_pair_judge and args.scorer != "openai-compat":
            raise SystemExit("ERROR: --llm-pair-judge requires --scorer openai-compat")
        collectors = tuple(c.strip() for c in args.collectors.split(",") if c.strip())
        overrides = load_source_policy_overrides(args.source_policy)
        llm_caller = None
        pair_judge = None
        if args.scorer == "openai-compat":
            api_key = os.environ.get(args.api_key_env, "").strip()
            if not args.api_base or not api_key:
                raise SystemExit(
                    f"ERROR: openai-compat scorer requires --api-base (or DAILY_BRIEF_SCORER_BASE_URL) and env {args.api_key_env}"
                )
            llm_caller = make_openai_compat_caller(base_url=args.api_base, api_key=api_key, model=args.model)
            if args.llm_pair_judge:
                pair_judge = make_openai_compat_pair_judge(base_url=args.api_base, api_key=api_key, model=args.model)
        limits = BudgetLimits(
            per_minute=args.budget_per_min,
            per_hour=args.budget_per_hour,
            per_day=args.budget_per_day,
        )
        plan = run_pipeline(
            root=args.root,
            revision=args.revision,
            report_date=args.date,
            out=args.out,
            events_store_path=args.events_store,
            receipts_db=args.receipts_db,
            collectors=collectors,
            scorer_mode=args.scorer,
            scores_file=args.scores_file,
            model=args.model,
            llm_caller=llm_caller,
            pair_judge=pair_judge,
            prompt_path=args.prompt,
            passes=args.passes,
            max_score_items=args.max_score_items,
            budget_limits=limits,
            max_main=args.max_main,
            max_briefs=args.max_briefs,
            max_per_source=args.max_per_source,
            cooldown_editions=args.cooldown_editions,
            window_hours=args.window_hours,
            prune_days=args.prune_days,
            record_history=args.record_history,
            save_events=not args.no_save_events,
            strategy_version=args.strategy_version,
            policy_overrides=overrides,
            include_tech_recent=not args.exclude_tech_recent,
        )
        summary_out = {
            "report_date": plan["report_date"],
            "input_revision": plan["input_revision"],
            "totals": plan["totals"],
            "main_story_count": len(plan["edition"]["main_stories"]),
            "brief_count": len(plan["edition"]["briefs"]),
            "suppressed_by_cooldown_count": len(plan["edition"].get("suppressed_by_cooldown") or []),
            "plan_json": str(Path(args.out) / "editorial-brief-plan.json"),
            "plan_md": str(Path(args.out) / "editorial-brief-plan.md"),
        }
        print(json.dumps(summary_out, ensure_ascii=False, indent=2))
        if args.fail_on_budget and plan["totals"]["budget_stopped"]:
            return 2
        return 0

    if args.command == "guard":
        draft_text = args.draft.read_text(encoding="utf-8")
        source_entries: Optional[list[dict[str, Any]]] = None
        if args.plan or args.extra_sources:
            source_entries = []
            if args.plan:
                plan_data = json.loads(args.plan.read_text(encoding="utf-8"))
                source_entries.extend(extract_plan_source_entries(plan_data))
            if args.extra_sources:
                extra_data = json.loads(args.extra_sources.read_text(encoding="utf-8"))
                if not isinstance(extra_data, list):
                    raise SystemExit("ERROR: --extra-sources must contain a JSON array of source entries")
                source_entries.extend(extra_data)
        report = audit_edition_markdown(
            draft_text,
            source_entries=source_entries,
            known_entities=args.known_entity,
            extra_plain_terms=args.extra_plain_term,
            period_label=args.period_label,
            require_summary=args.require_summary,
        )
        print(json.dumps(report, ensure_ascii=False, indent=2))
        if args.strict and not report["passed"]:
            return 1
        return 0

    if args.command == "receipt-decisions":
        plan_data = json.loads(args.plan.read_text(encoding="utf-8"))
        verified_raw = json.loads(args.verified.read_text(encoding="utf-8"))
        if isinstance(verified_raw, dict) and isinstance(verified_raw.get("decisions"), list):
            verified_list = verified_raw["decisions"]
        elif isinstance(verified_raw, list):
            verified_list = verified_raw
        else:
            raise SystemExit("ERROR: --verified must contain a JSON array or an object with a 'decisions' array")
        reconciled = build_receipt_decisions(plan_data, verified_list)
        if args.out:
            _write_json(args.out, reconciled)
        print(json.dumps(reconciled, ensure_ascii=False, indent=2))
        return 0

    if args.command == "commit-edition":
        event_ids: list[str] = list(args.event_id or [])
        if args.receipt:
            rec_data = json.loads(args.receipt.read_text(encoding="utf-8"))
            if isinstance(rec_data.get("selected_event_ids"), list):
                event_ids.extend(rec_data["selected_event_ids"])
            else:
                for dec in rec_data.get("decisions") or []:
                    if dec.get("disposition") == "selected" and dec.get("event_id"):
                        event_ids.append(str(dec["event_id"]))
        if args.plan:
            plan_data = json.loads(args.plan.read_text(encoding="utf-8"))
            event_ids.extend((plan_data.get("edition") or {}).get("event_ids") or [])
        try:
            res = commit_delivered_edition(
                events_store_path=args.events_store,
                edition_date=args.date,
                event_ids=event_ids,
                prune_days=args.prune_days,
                replace=args.replace,
                allow_empty=args.allow_empty,
            )
        except ValueError as exc:
            raise SystemExit(f"ERROR: {exc}") from exc
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
