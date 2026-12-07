#!/usr/bin/env python3
"""P2: Offline SelectBench evaluator (Complete Accuracy, Coverage, F1, threshold sweep, 20-example holdout gate)."""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any, Callable, Optional

try:
    from .config import effective_threshold
    from .scorer import DEFAULT_PROMPT_PATH, ReceiptStore, score_item_dual
except ImportError:
    from config import effective_threshold
    from scorer import DEFAULT_PROMPT_PATH, ReceiptStore, score_item_dual

VALID_GOLD = frozenset({"select", "reject", "either"})


def load_gold_jsonl(path: Path, *, split: Optional[str] = None) -> list[dict[str, Any]]:
    """Load gold selection benchmark cases from JSONL with optional split filter (development/holdout)."""
    cases: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for lineno, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        line = raw.strip()
        if not line:
            continue
        obj = json.loads(line)
        cid = str(obj.get("caseId") or "").strip()
        if not cid:
            raise ValueError(f"{path}:{lineno}: missing caseId")
        if cid in seen_ids:
            raise ValueError(f"{path}:{lineno}: duplicate caseId {cid!r}")
        seen_ids.add(cid)
        decision = str((obj.get("gold") or {}).get("decision") or "").strip()
        if decision not in VALID_GOLD:
            raise ValueError(f"{path}:{lineno}: invalid gold.decision {decision!r}")
        case_split = str((obj.get("samplingContext") or {}).get("benchmarkSplit") or "all")
        if split and split != "all" and case_split != split:
            continue
        cases.append(obj)
    return cases


def compute_metrics(evaluated_cases: list[dict[str, Any]], *, override_threshold: Optional[int] = None) -> dict[str, Any]:
    """Compute effective accuracy/precision/recall/F1, coverage, and Complete Accuracy.

    `either` cases never enter quality denominators.
    `complete_accuracy` keeps failed/malformed cases in the denominator so unstable models
    cannot inflate accuracy by erroring out on hard cases.
    """
    decisive_total = 0
    decisive_completed = 0
    decisive_failed = 0
    either_failed = 0
    tp = fp = tn = fn = 0
    gold_select_total = 0

    for row in evaluated_cases:
        gold = row["gold_decision"]
        if gold == "either":
            if not row["completed"]:
                either_failed += 1
            continue
        decisive_total += 1
        if gold == "select":
            gold_select_total += 1
        if not row["completed"]:
            decisive_failed += 1
            continue
        decisive_completed += 1
        if override_threshold is not None:
            passes = row["pass_scores"]
            pred_select = sum(passes) >= len(passes) * override_threshold
        else:
            pred_select = bool(row["predicted_select"])

        if gold == "select" and pred_select:
            tp += 1
        elif gold == "reject" and pred_select:
            fp += 1
        elif gold == "reject" and not pred_select:
            tn += 1
        else:
            fn += 1

    coverage = (decisive_completed / decisive_total) if decisive_total else 0.0
    eff_acc = ((tp + tn) / decisive_completed) if decisive_completed else 0.0
    complete_acc = ((tp + tn) / decisive_total) if decisive_total else 0.0
    precision = (tp / (tp + fp)) if (tp + fp) else 0.0
    recall = (tp / (tp + fn)) if (tp + fn) else 0.0
    f1 = (2 * precision * recall / (precision + recall)) if (precision + recall) else 0.0

    return {
        "decisive_total": decisive_total,
        "decisive_completed": decisive_completed,
        "decisive_failed": decisive_failed,
        "either_failed": either_failed,
        "gold_select_rate": round(gold_select_total / decisive_total, 4) if decisive_total else 0.0,
        "coverage": round(coverage, 4),
        "effective_accuracy": round(eff_acc, 4),
        "complete_accuracy": round(complete_acc, 4),
        "precision": round(precision, 4),
        "recall": round(recall, 4),
        "f1": round(f1, 4),
        "confusion": {"tp": tp, "fp": fp, "tn": tn, "fn": fn},
    }


def evaluate_selection(
    cases: list[dict[str, Any]],
    *,
    model: str,
    llm_caller: Callable[[str, str, int], dict[str, Any]],
    receipts: Optional[ReceiptStore] = None,
    prompt_path: Path = DEFAULT_PROMPT_PATH,
    sweep_range: tuple[int, int, int] = (40, 90, 2),
) -> dict[str, Any]:
    """Run blind dual-pass scoring over gold cases and emit metrics + threshold sweep."""
    rows: list[dict[str, Any]] = []
    for case in cases:
        mat = case.get("material") or {}
        sf = case.get("sourceFacts") or {}
        tier = str(sf.get("sourceTier") or "T2")
        sclass = sf.get("sourceClass")
        item = {
            "id": case["caseId"],
            "title": mat.get("title") or "",
            "published_at": mat.get("publishedAt") or "",
            "body_zh": mat.get("bodyZh") or "",
            "body_original": mat.get("bodyOriginal") or "",
            "source_name": mat.get("sourceName") or "",
        }
        res = score_item_dual(
            item,
            source_tier=tier,
            source_class=sclass,
            model=model,
            llm_caller=llm_caller,
            receipts=receipts,
            prompt_path=prompt_path,
        )
        rows.append(
            {
                "caseId": case["caseId"],
                "gold_decision": case["gold"]["decision"],
                "source_tier": tier,
                "threshold": res.threshold,
                "completed": res.tier_bucket != "failed" and res.avg_score is not None,
                "pass_scores": res.pass_scores,
                "avg_score": res.avg_score,
                "predicted_select": res.selected_candidate,
                "reused_receipts": res.reused_receipts,
                "error": res.error,
            }
        )

    summary = compute_metrics(rows)
    start, end, step = sweep_range
    sweep = []
    for th in range(start, end + 1, step):
        m = compute_metrics(rows, override_threshold=th)
        sweep.append(
            {
                "threshold": th,
                "f1": m["f1"],
                "precision": m["precision"],
                "recall": m["recall"],
                "effective_accuracy": m["effective_accuracy"],
                "complete_accuracy": m["complete_accuracy"],
                "coverage": m["coverage"],
            }
        )
    return {
        "model": model,
        "summary": summary,
        "threshold_sweep": sweep,
        "cases": rows,
    }


def check_holdout_promotion_gate(
    baseline_summary: dict[str, Any],
    candidate_summary: dict[str, Any],
    *,
    min_examples: int = 20,
) -> dict[str, Any]:
    """Enforce Daily Brief SpecPack [4.2] holdout promotion gate.

    Requires:
      - >= 20 decisive holdout examples
      - complete evaluation coverage (1.0) on both baseline and candidate
      - candidate complete_accuracy > baseline complete_accuracy
      - zero recall regression (candidate recall >= baseline recall)
    """
    reasons: list[str] = []
    n_base = int(baseline_summary.get("decisive_total") or 0)
    n = int(candidate_summary.get("decisive_total") or 0)
    if n_base != n:
        reasons.append(f"mismatched_holdout_denominators:baseline={n_base},candidate={n}")
    if n < min_examples:
        reasons.append(f"insufficient_holdout_examples:{n}<{min_examples}")
    if float(candidate_summary.get("coverage") or 0.0) < 1.0:
        reasons.append(f"incomplete_candidate_coverage:{candidate_summary.get('coverage')}")
    if float(baseline_summary.get("coverage") or 0.0) < 1.0:
        reasons.append(f"incomplete_baseline_coverage:{baseline_summary.get('coverage')}")
    c_acc = float(candidate_summary.get("complete_accuracy") or 0.0)
    b_acc = float(baseline_summary.get("complete_accuracy") or 0.0)
    if c_acc <= b_acc:
        reasons.append(f"no_accuracy_gain:{c_acc}<={b_acc}")
    c_rec = float(candidate_summary.get("recall") or 0.0)
    b_rec = float(baseline_summary.get("recall") or 0.0)
    if c_rec < b_rec:
        reasons.append(f"recall_regression:{c_rec}<{b_rec}")
    return {
        "promote": len(reasons) == 0,
        "reasons": reasons,
        "holdout_count": n,
        "baseline_complete_accuracy": b_acc,
        "candidate_complete_accuracy": c_acc,
        "baseline_recall": b_rec,
        "candidate_recall": c_rec,
    }


def export_gold_template_from_editions(editions_dir: Path, out_jsonl: Path, *, limit: int = 50) -> int:
    """Export starter gold JSONL rows from existing published editions/*.md for human labeling."""
    link_re = re.compile(r"\[([^\]]{8,140})\]\((https?://[^)\s]+)\)")
    rows: list[dict[str, Any]] = []
    seen_urls: set[str] = set()
    for md in sorted(editions_dir.glob("*.md"), reverse=True):
        date_str = md.stem
        text = md.read_text(encoding="utf-8", errors="ignore")
        for idx, m in enumerate(link_re.finditer(text), 1):
            title, url = m.group(1).strip(), m.group(2).strip()
            if url in seen_urls:
                continue
            seen_urls.add(url)
            rows.append(
                {
                    "caseId": f"{date_str}-{idx:03d}",
                    "material": {
                        "title": title,
                        "publishedAt": f"{date_str}T04:00:00+08:00",
                        "sourceName": "",
                        "bodyZh": title,
                        "bodyOriginal": "",
                        "url": url,
                    },
                    "sourceFacts": {"sourceKind": "rss", "sourceTier": "T2", "firstParty": False, "language": "zh"},
                    "samplingContext": {
                        "benchmarkSplit": "holdout" if len(rows) % 5 == 0 else "development",
                        "samplingStratum": "edition-export",
                    },
                    "gold": {"decision": "select"},
                }
            )
            if len(rows) >= limit:
                break
        if len(rows) >= limit:
            break
    out_jsonl.parent.mkdir(parents=True, exist_ok=True)
    with out_jsonl.open("w", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
    return len(rows)


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Offline SelectBench tooling for Daily Brief.")
    sub = parser.add_subparsers(dest="cmd", required=True)
    exp = sub.add_parser("export-template", help="Export starter gold JSONL cases from editions/*.md.")
    exp.add_argument("--editions", type=Path, required=True)
    exp.add_argument("--out", type=Path, required=True)
    exp.add_argument("--limit", type=int, default=50)
    args = parser.parse_args(argv)
    if args.cmd == "export-template":
        n = export_gold_template_from_editions(args.editions, args.out, limit=args.limit)
        print(f"Exported {n} starter gold cases to {args.out}")
        return 0
    return 1


if __name__ == "__main__":
    sys.exit(main())
