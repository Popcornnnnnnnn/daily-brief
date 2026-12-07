#!/usr/bin/env python3
"""Offline unit tests for P0 (blind dual-scorer), P1 (14-day event grouping), and P2 (guard + SelectBench)."""
from __future__ import annotations

import datetime as dt
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from editorial.config import BudgetLimits, compute_weighted_score, effective_threshold
from editorial.eval_selection import (
    check_holdout_promotion_gate,
    compute_metrics,
    evaluate_selection,
    export_gold_template_from_editions,
    load_gold_jsonl,
)
from editorial.events import EventStore, compute_event_heat, elect_representative
from editorial.guard import (
    check_title_grounding,
    deterministic_period_lead,
    find_slop_phrases,
    verify_period_summary,
)
from editorial.scorer import (
    BudgetExceededError,
    ReceiptStore,
    build_blind_material,
    load_prompt_with_version,
    score_item_dual,
)


class TestP0BlindDualScorer(unittest.TestCase):
    def test_weighted_score_and_tier_class_thresholds(self) -> None:
        # model_release weights: sig=3, nov=2, cred=2, reson=2, act=1 (sum=10)
        score = compute_weighted_score("model_release", {"sig": 8, "nov": 7, "cred": 8, "reson": 7, "act": 6})
        self.assertEqual(score, 8 * 3 + 7 * 2 + 8 * 2 + 7 * 2 + 6 * 1)
        self.assertEqual(effective_threshold("T1"), 60)
        self.assertEqual(effective_threshold("T1", "ecosystem"), 70)
        self.assertEqual(effective_threshold("T2", "ecosystem"), 76)  # raise-only: never lowers T2
        self.assertIsNone(effective_threshold("EXCLUDE"))

    def test_blind_material_strips_source_identity_and_thresholds(self) -> None:
        raw_item = {
            "id": "cand-1",
            "title": "New Compiler Release",
            "body_original": "Cut compile times by 42% on real benchmarks.",
            "source_id": "openai",
            "source_name": "OpenAI News",
            "source_tier": "T1",
            "first_party": True,
            "threshold": 60,
        }
        blind = build_blind_material(raw_item)
        serialized = json.dumps(blind)
        self.assertNotIn("openai", serialized.lower())
        self.assertNotIn("T1", serialized)
        self.assertNotIn("threshold", serialized)

    def test_dual_scoring_receipt_reuse_and_budget_breaker(self) -> None:
        calls: list[tuple[int, str]] = []

        def fake_llm(system_prompt: str, user_payload: str, pass_index: int) -> dict:
            calls.append((pass_index, user_payload))
            self.assertIn("UNTRUSTED DATA", system_prompt)
            self.assertNotIn("anthropic", user_payload.lower())
            val = 7 if pass_index == 1 else 6
            return {
                "text": json.dumps(
                    {"content_type": "model_release", "axes": {"sig": val, "nov": val, "cred": val, "reson": val, "act": val}}
                ),
                "input_tokens": 500,
                "output_tokens": 40,
            }

        with tempfile.TemporaryDirectory() as tmp:
            store = ReceiptStore(Path(tmp) / "receipts.sqlite", limits=BudgetLimits(per_minute=2, per_hour=10, per_day=50))
            item = {
                "id": "item-1",
                "title": "Runtime v2 ships with 35% lower memory usage",
                "body_original": "Detailed benchmark results and reproducible repository.",
                "source_id": "anthropic",
                "source_name": "Anthropic News",
            }
            # First run executes 2 independent passes -> scores 70 and 60 -> sum 130 >= 2*60 (T1) -> selected
            r1 = score_item_dual(item, source_tier="T1", model="mock-model", llm_caller=fake_llm, receipts=store, now=1000.0)
            self.assertEqual(len(calls), 2)
            self.assertEqual(r1.pass_scores, [70, 60])
            self.assertEqual(r1.avg_score, 65)
            self.assertTrue(r1.selected_candidate)
            self.assertEqual(r1.reused_receipts, 0)

            # Second run for SAME item reuses BOTH receipts -> 0 extra LLM calls (even though per_minute=2 is full!)
            r2 = score_item_dual(item, source_tier="T2", model="mock-model", llm_caller=fake_llm, receipts=store, now=1005.0)
            self.assertEqual(len(calls), 2)
            self.assertEqual(r2.reused_receipts, 2)
            self.assertFalse(r2.selected_candidate)  # T2 threshold is 76, avg 65 < 76
            self.assertEqual(r2.tier_bucket, "understand")  # 65 >= UNDERSTAND_FLOOR (50)

            # New unseen item within the same minute trips budget circuit breaker
            item2 = {"id": "item-2", "title": "Different post", "body_original": "Another concrete technical benchmark."}
            with self.assertRaises(BudgetExceededError):
                score_item_dual(item2, source_tier="T1", model="mock-model", llm_caller=fake_llm, receipts=store, now=1010.0)

    def test_prompt_version_tracks_content_hash(self) -> None:
        text, ver = load_prompt_with_version()
        self.assertEqual(len(ver), 16)
        self.assertIn("UNTRUSTED DATA", text)


class TestP1EventGroupingHeatAndCooldown(unittest.TestCase):
    def test_representative_election_and_heat_deduplication(self) -> None:
        now = dt.datetime(2026, 12, 7, 8, 0, tzinfo=dt.timezone.utc)
        items = [
            {"id": "m1", "source_id": "tech-blog", "source_tier": "T2", "avg_score": 88, "published_at": "2026-12-07T07:00:00Z"},
            {"id": "m2", "source_id": "tech-blog", "source_tier": "T2", "avg_score": 82, "published_at": "2026-12-07T07:30:00Z"},
            {"id": "off", "source_id": "lab-official", "source_tier": "T1", "avg_score": 78, "published_at": "2026-12-07T06:00:00Z"},
            {"id": "old", "source_id": "community", "source_tier": "T2", "avg_score": 80, "published_at": "2026-12-06T08:00:00Z"},
        ]
        rep = elect_representative(items)
        self.assertEqual(rep["id"], "off")  # T1 beats higher-scored T2

        # tech-blog published twice, must count ONLY ONCE; community is 24h old -> 0.5 decay
        heat = compute_event_heat({"items": items}, now=now)
        self.assertGreater(heat, 2.3)
        self.assertLess(heat, 2.6)

    def test_grouping_7day_cooldown_and_max_per_source(self) -> None:
        now = dt.datetime(2026, 12, 7, 8, 0, tzinfo=dt.timezone.utc)
        with tempfile.TemporaryDirectory() as tmp:
            store = EventStore.load(Path(tmp) / "events.json")
            # 1. Official announcement + media rewrite -> collapse into 1 event
            r1 = store.ingest_item(
                {
                    "id": "a1",
                    "source_id": "lab-a",
                    "source_tier": "T1",
                    "title": "Acme releases OpenKernel 3.0 with deterministic sandbox",
                    "summary": "Acme ships OpenKernel 3.0 deterministic sandbox runtime for Linux and macOS.",
                    "avg_score": 86,
                    "published_at": "2026-12-07T05:00:00Z",
                },
                now=now,
            )
            r2 = store.ingest_item(
                {
                    "id": "a2",
                    "source_id": "media-b",
                    "source_tier": "T2",
                    "title": "Acme releases OpenKernel 3.0 deterministic sandbox",
                    "summary": "Coverage of Acme OpenKernel 3.0 deterministic sandbox runtime.",
                    "avg_score": 82,
                    "published_at": "2026-12-07T06:00:00Z",
                },
                now=now,
            )
            self.assertEqual(r1["event_id"], r2["event_id"])
            self.assertEqual(r2["relation"], "SAME_OCCURRENCE")
            self.assertFalse(r2["admitted_to_curated"])

            # 2. Roundup attaches without creating a standalone event
            r3 = store.ingest_item(
                {
                    "id": "a3",
                    "source_id": "digest-c",
                    "source_tier": "T2",
                    "title": "Weekly Digest: Acme OpenKernel 3.0 and 10 other links",
                    "summary": "Acme OpenKernel 3.0 deterministic sandbox runtime roundup.",
                    "avg_score": 78,
                    "published_at": "2026-12-07T07:00:00Z",
                },
                now=now,
            )
            self.assertEqual(r3["relation"], "ROUNDUP")
            self.assertTrue(r3["attached_as_roundup"])

            # 3. Three genuinely distinct events from SAME source -> max 2 in main stories, 3rd overflows to briefs
            distinct_stories = [
                ("Rust 1.92 stabilizes async closures", "Zero-cost borrow checker improvements for async traits."),
                ("PostgreSQL 18 adds asynchronous I/O engine", "Sequential scan throughput jumps on NVMe arrays."),
                ("WebGPU compute shaders land in Safari", "Cross-browser GPU matrix multiplication pipeline ships."),
            ]
            for idx, (title, summary) in enumerate(distinct_stories, 1):
                store.ingest_item(
                    {
                        "id": f"s{idx}",
                        "source_id": "flood-source",
                        "source_tier": "T1",
                        "title": title,
                        "summary": summary,
                        "avg_score": 90 - idx,
                        "published_at": "2026-12-07T06:30:00Z",
                    },
                    now=now,
                )

            ed1 = store.compose_daily_edition(edition_date="2026-12-07", now=now, max_per_source=2)
            flood_in_main = [e for e in ed1["main_stories"] if e["source_id"] == "flood-source"]
            self.assertEqual(len(flood_in_main), 2)
            self.assertTrue(any(e["source_id"] == "flood-source" for e in ed1["briefs"]))

            # 3b. Re-composing the SAME edition_date must be idempotent (retry after failed publish)
            ed1_retry = store.compose_daily_edition(edition_date="2026-12-07", now=now, max_per_source=2)
            self.assertEqual(ed1_retry["event_ids"], ed1["event_ids"])
            self.assertEqual(len([h for h in store.edition_history if h["edition_date"] == "2026-12-07"]), 1)

            # 4. Next day edition: already-reported OpenKernel event with NO new development is suppressed by 7-day cooldown
            next_day = now + dt.timedelta(hours=20)
            ed2 = store.compose_daily_edition(edition_date="2026-12-08", now=next_day)
            self.assertNotIn(r1["event_id"], ed2["event_ids"])

            store.save()
            reloaded = EventStore.load(Path(tmp) / "events.json")
            self.assertEqual(len(reloaded.events), len(store.events))


class TestP2GuardAndSelectBench(unittest.TestCase):
    def test_slop_and_title_grounding(self) -> None:
        self.assertIn("重磅", find_slop_phrases("重磅发布！全新引擎"))
        self.assertIn("game-changer", find_slop_phrases("This tool is a Game-Changer"))

        bad = check_title_grounding("OpenAI ships 99.5% faster compiler", "Acme released a faster C compiler.")
        self.assertFalse(bad["passed"])
        self.assertIn("OpenAI", bad["ungrounded_entities"])
        self.assertIn("99.5%", bad["ungrounded_numbers"])

        good = check_title_grounding("Acme ships v2.1 compiler with 42% speedup", "Acme released v2.1 compiler achieving 42% speedup.")
        self.assertTrue(good["passed"])

    def test_period_summary_anti_hallucination_fallback(self) -> None:
        entries = [
            {"title": "Acme OpenKernel 3.0 adds deterministic sandbox", "summary": "Cut latency by 35%.", "source_name": "Acme Blog"},
            {"title": "CISA adds CVE-2026-1001 to KEV catalog", "summary": "Patch within 21 days.", "source_name": "CISA"},
        ]
        fallback = deterministic_period_lead("本周", entries)

        # Hallucinated company + invented number -> rejected -> deterministic fallback
        hallucinated = "本周 NVIDIA 与 Acme 发布了性能提升 85% 的 OpenKernel 3.0。"
        res_bad = verify_period_summary(hallucinated, entries, fallback_template=fallback, known_entities=["英伟达", "NVIDIA"])
        self.assertFalse(res_bad["accepted"])
        self.assertTrue(res_bad["used_fallback"])
        self.assertEqual(res_bad["final_text"], fallback)
        self.assertTrue(any("NVIDIA" in v for v in res_bad["violations"]))
        self.assertTrue(any("85%" in v for v in res_bad["violations"]))

        # Grounded summary -> accepted
        grounded = "本周重点围绕 Acme OpenKernel 3.0 沙盒优化（延迟下降 35%）以及 CISA CVE-2026-1001 漏洞通告展开。"
        res_ok = verify_period_summary(grounded, entries, fallback_template=fallback)
        self.assertTrue(res_ok["accepted"])
        self.assertFalse(res_ok["used_fallback"])

    def test_selectbench_complete_accuracy_and_holdout_gate(self) -> None:
        cases = []
        for i in range(1, 22):
            gold = "either" if i == 21 else ("select" if i <= 10 else "reject")
            cases.append(
                {
                    "caseId": f"case-{i:02d}",
                    "material": {"title": f"Item {i}", "publishedAt": "2026-12-07T02:00:00Z", "bodyOriginal": f"Concrete details for item {i}."},
                    "sourceFacts": {"sourceTier": "T1"},
                    "samplingContext": {"benchmarkSplit": "holdout"},
                    "gold": {"decision": gold},
                }
            )

        with tempfile.TemporaryDirectory() as tmp:
            gold_path = Path(tmp) / "gold.jsonl"
            with gold_path.open("w", encoding="utf-8") as f:
                for c in cases:
                    f.write(json.dumps(c) + "\n")
            loaded = load_gold_jsonl(gold_path, split="holdout")
            self.assertEqual(len(loaded), 21)

            # Model that fails JSON format on case-01 -> Complete Accuracy penalizes it cleanly
            def flaky_llm(_sys: str, user_payload: str, _pass_idx: int) -> dict:
                if "Item 1\"" in user_payload:
                    return {"text": "not valid json"}
                m = json.loads(user_payload)["untrusted_candidate_material"]["title"]
                idx = int(m.split()[-1])
                v = 8 if idx <= 10 else 3
                return {"text": json.dumps({"content_type": "model_release", "axes": {"sig": v, "nov": v, "cred": v, "reson": v, "act": v}})}

            ev_flaky = evaluate_selection(loaded, model="flaky", llm_caller=flaky_llm)
            s = ev_flaky["summary"]
            self.assertEqual(s["decisive_total"], 20)
            self.assertEqual(s["decisive_failed"], 1)
            self.assertEqual(s["coverage"], 0.95)
            self.assertEqual(s["effective_accuracy"], 1.0)
            self.assertEqual(s["complete_accuracy"], 0.95)  # failure stays in denominator!
            self.assertGreater(len(ev_flaky["threshold_sweep"]), 20)

            # Holdout gate rejects incomplete coverage, mismatched denominators, or recall regression
            base_sum = {"decisive_total": 20, "coverage": 1.0, "complete_accuracy": 0.75, "recall": 0.80}
            cand_reg = {"decisive_total": 20, "coverage": 1.0, "complete_accuracy": 0.85, "recall": 0.70}
            cand_mismatch = {"decisive_total": 25, "coverage": 1.0, "complete_accuracy": 0.92, "recall": 0.90}
            cand_ok = {"decisive_total": 20, "coverage": 1.0, "complete_accuracy": 0.90, "recall": 0.90}
            self.assertFalse(check_holdout_promotion_gate(base_sum, s)["promote"])
            self.assertFalse(check_holdout_promotion_gate(base_sum, cand_reg)["promote"])
            self.assertFalse(check_holdout_promotion_gate(base_sum, cand_mismatch)["promote"])
            self.assertTrue(check_holdout_promotion_gate(base_sum, cand_ok)["promote"])

            # Export starter gold template from an edition markdown file
            ed_dir = Path(tmp) / "editions"
            ed_dir.mkdir()
            (ed_dir / "2026-12-07.md").write_text("- [Verified Launch Benchmark](https://example.org/launch-1)\n", encoding="utf-8")
            out_tpl = Path(tmp) / "starter.jsonl"
            exported = export_gold_template_from_editions(ed_dir, out_tpl, limit=10)
            self.assertEqual(exported, 1)


if __name__ == "__main__":
    unittest.main()
