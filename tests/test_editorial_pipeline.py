#!/usr/bin/env python3
"""Offline unit tests for P0 (blind dual-scorer), P1 (14-day event grouping), and P2 (guard + SelectBench)."""
from __future__ import annotations

import datetime as dt
import io
import json
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from collectors import brief_workflow as bw
from editorial.config import (
    BudgetLimits,
    compute_weighted_score,
    effective_threshold,
    load_source_policy_overrides,
    resolve_source_policy,
)
from editorial.eval_selection import (
    check_holdout_promotion_gate,
    compute_metrics,
    evaluate_selection,
    export_gold_template_from_editions,
    load_gold_jsonl,
)
from editorial.events import EventStore, compute_event_heat, elect_representative
from editorial.guard import (
    audit_edition_markdown,
    check_title_grounding,
    deterministic_period_lead,
    find_slop_phrases,
    verify_period_summary,
)
from editorial.pipeline import (
    build_receipt_decisions,
    commit_delivered_edition,
    extract_plan_source_entries,
    main as pipeline_main,
    prepare_blind_packets,
    run_pipeline,
    sync_state_repo,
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


def _init_pinned_state_repo(repo_dir: Path, tech_items: list[dict], oss_items: list[dict]) -> str:
    """Create a real local Git repo with hash-verified multi-partition collector manifests."""
    repo_dir.mkdir(parents=True, exist_ok=True)
    dummy_script = repo_dir / "collector.py"
    dummy_script.write_text("# test collector\n", encoding="utf-8")
    tech_cov = [
        {"source_id": sid, "method": "feed", "status": "complete", "count": sum(1 for i in tech_items if i["source_id"] == sid)}
        for sid in sorted({i["source_id"] for i in tech_items})
    ]
    oss_cov = [
        {"source_id": sid, "method": "github_api", "status": "complete", "count": sum(1 for i in oss_items if i["source_id"] == sid)}
        for sid in sorted({i["source_id"] for i in oss_items})
    ]
    bw.write_input_manifest(
        repo_dir,
        "tech-ai",
        {
            "run_id": "20261208T035000+0800",
            "generated_at": "2026-12-07T19:50:00Z",
            "collection_lookback_hours": 72,
            "export_hours": 48,
            "coverage": tech_cov,
            "items": [dict(i) for i in tech_items],
        },
        {"workflow_export_mode": "collection"},
        dummy_script,
    )
    bw.write_input_manifest(
        repo_dir,
        "open-source",
        {
            "run_id": "20261208T035200+0800",
            "generated_at": "2026-12-07T19:52:00Z",
            "collection_lookback_hours": 168,
            "export_hours": 72,
            "coverage": oss_cov,
            "items": [dict(i) for i in oss_items],
        },
        {"workflow_export_mode": "collection"},
        dummy_script,
    )
    dummy_script.unlink()
    subprocess.run(["git", "-C", str(repo_dir), "init", "-q"], check=True)
    subprocess.run(["git", "-C", str(repo_dir), "config", "user.name", "Test"], check=True)
    subprocess.run(["git", "-C", str(repo_dir), "config", "user.email", "test@example.com"], check=True)
    subprocess.run(["git", "-C", str(repo_dir), "add", "."], check=True)
    subprocess.run(["git", "-C", str(repo_dir), "commit", "-q", "-m", "fixture inputs"], check=True)
    return subprocess.check_output(["git", "-C", str(repo_dir), "rev-parse", "HEAD"], text=True).strip()


def _make_item(
    *,
    source_id: str,
    source_name: str,
    family: str,
    item_id: str,
    url: str,
    title: str,
    summary: str = "Concrete technical release details with reproducible benchmarks.",
    published_at: str = "2026-12-07T10:00:00Z",
    published_precision: str = "datetime",
) -> dict:
    return {
        "source_id": source_id,
        "source_name": source_name,
        "family": family,
        "source_item_id": item_id,
        "url": url,
        "canonical_url": url,
        "title": title,
        "summary": summary,
        "published_at": published_at,
        "published_precision": published_precision,
        "first_seen_at": "2026-12-07T12:00:00Z",
        "last_seen_at": "2026-12-07T12:00:00Z",
        "raw_run_id": "20261208T035000+0800",
    }


class TestEditorialPipelineWiring(unittest.TestCase):
    def test_resolve_source_policy_and_overrides(self) -> None:
        self.assertEqual(resolve_source_policy("anthropic"), ("T1", None))
        self.assertEqual(resolve_source_policy("watched-some-cli"), ("T1_5", "ecosystem"))
        self.assertEqual(resolve_source_policy("arxiv-cs"), ("T2", "research_firehose"))
        self.assertEqual(resolve_source_policy("custom-lab", family="ai-labs"), ("T1", None))
        self.assertEqual(resolve_source_policy("unknown-blog"), ("T2", None))

        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "policy.json"
            p.write_text(json.dumps({"noisy-feed": {"tier": "EXCLUDE"}, "my-lab": ["T1", "ecosystem"]}), encoding="utf-8")
            overrides = load_source_policy_overrides(p)
            self.assertEqual(resolve_source_policy("noisy-feed", overrides=overrides), ("EXCLUDE", None))
            self.assertEqual(resolve_source_policy("my-lab", overrides=overrides), ("T1", "ecosystem"))

    def test_events_undated_activity_and_idempotent_reingest(self) -> None:
        now = dt.datetime(2026, 12, 8, 0, 0, tzinfo=dt.timezone.utc)
        with tempfile.TemporaryDirectory() as tmp:
            store = EventStore.load(Path(tmp) / "events.json")
            item = {
                "candidate_id": "open-source:undated-1",
                "source_id": "github-trending-daily",
                "source_tier": "T2",
                "title": "FastKernel ships zero-copy RPC transport",
                "summary": "Zero-copy RPC transport with 40% lower latency.",
                "published_at": "",
                "avg_score": 84,
            }
            r1 = store.ingest_item(item, now=now)
            self.assertEqual(r1["relation"], "NEW_EVENT")
            ev = store.events[r1["event_id"]]
            self.assertEqual(ev["items"][0]["published_at"], "")  # never fabricated!
            self.assertGreater(ev["heat"], 0.9)

            # Re-ingesting the same candidate_id is idempotent (no duplicate entry) and keeps original relation
            r2 = store.ingest_item({**item, "avg_score": 86}, now=now)
            self.assertEqual(r2["event_id"], r1["event_id"])
            self.assertEqual(r2["relation"], "NEW_EVENT")
            self.assertTrue(r2["already_ingested"])
            self.assertEqual(len(store.events[r1["event_id"]]["items"]), 1)
            self.assertEqual(store.events[r1["event_id"]]["items"][0]["avg_score"], 86)

    def test_prepare_blind_verifies_all_partitions_dedupes_and_strips_identity(self) -> None:
        # Build > 25 arxiv items so tech-ai spans multiple partitions (0001 and 0002+)
        tech_items = [
            _make_item(
                source_id="anthropic",
                source_name="Anthropic News",
                family="ai-labs",
                item_id="a1",
                url="https://example.org/anthropic-release",
                title="Acme releases OpenKernel 4.0 deterministic sandbox",
            ),
            _make_item(
                source_id="hf-blog",
                source_name="Hugging Face Blog",
                family="ai-labs",
                item_id="hf1",
                url="https://example.org/hf-title-only",
                title="Harness Adapters for All, Now!",
                summary="",  # real-world empty summary on T1 blog
            ),
            _make_item(
                source_id="github-advisories",
                source_name="GitHub Security Advisories",
                family="security",
                item_id="adv1",
                url="https://example.org/advisory/ghsa-0001",
                title="Critical RCE in ExampleServer 2.1",
            ),
            _make_item(
                source_id="hacker-news",
                source_name="Hacker News",
                family="community",
                item_id="after1",
                url="https://example.org/after-cutoff",
                title="Post-cutoff announcement",
                published_at="2026-12-08T05:00:00+08:00",  # after 04:00 Shanghai cutoff
            ),
            _make_item(
                source_id="hacker-news",
                source_name="Hacker News",
                family="community",
                item_id="old1",
                url="https://example.org/too-old",
                title="Very old post",
                published_at="2026-10-01T10:00:00Z",  # older than 14d
            ),
        ]
        for idx in range(30):
            tech_items.append(
                _make_item(
                    source_id="arxiv",
                    source_name="arXiv",
                    family="research",
                    item_id=f"arx-{idx:03d}",
                    url=f"https://arxiv.org/abs/2612.{idx:05d}",
                    title=f"Preprint {idx} on Sparse Attention",
                    published_precision="date",
                )
            )
        oss_items = [
            # Exact cross-collector canonical URL duplicate of github-advisories
            _make_item(
                source_id="github-advisories",
                source_name="GitHub Security Advisories",
                family="security",
                item_id="adv1-oss",
                url="https://example.org/advisory/ghsa-0001",
                title="Critical RCE in ExampleServer 2.1",
            ),
            _make_item(
                source_id="new-repositories",
                source_name="New Repositories",
                family="new-repositories",
                item_id="repo1",
                url="https://github.com/example/fast-kv",
                title="example/fast-kv",
                summary="SSD-backed sparse attention KV cache in C++17.",
            ),
        ]

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            state_dir = tmp_path / "state"
            out_dir = tmp_path / "work"
            sha = _init_pinned_state_repo(state_dir, tech_items, oss_items)

            # Confirm tech-ai actually produced >= 2 research partitions
            manifest = json.loads((state_dir / "brief-workflow/inputs/tech-ai/manifest.json").read_text(encoding="utf-8"))
            self.assertGreaterEqual(len([p for p in manifest["partitions"] if p["family"] == "research"]), 2)

            triage = prepare_blind_packets(state_dir, sha, "2026-12-08", out_dir)
            self.assertTrue(triage["revision_binding_verified"])
            self.assertEqual(triage["candidate_count"], len(tech_items) + len(oss_items))
            self.assertEqual(triage["duplicate_count"], 1)
            self.assertEqual(triage["prefiltered_count"], 3)  # 1 duplicate + 1 after_cutoff + 1 older_context
            self.assertEqual(triage["blind_packets_emitted"], triage["scorable_count"])

            # Blind directory must be strictly isolated from internal source/tier metadata
            blind_dir = out_dir / "blind"
            self.assertEqual([p.name for p in blind_dir.iterdir()], ["blind-packets.jsonl"])
            self.assertTrue((out_dir / "internal" / "candidate-index.json").exists())

            packets = [
                json.loads(line)
                for line in (blind_dir / "blind-packets.jsonl").read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            # First packet must be T1 ai-labs (anthropic), NOT arxiv firehose; hf-blog title-only must be included
            titles = [p["blind_material"]["title"] for p in packets]
            self.assertEqual(titles[0], "Acme releases OpenKernel 4.0 deterministic sandbox")
            self.assertIn("Harness Adapters for All, Now!", titles)
            self.assertEqual(titles[-1][:8], "Preprint")
            # Strict blind contract: opaque packet_id only, zero source/collector metadata leaked
            for pkt in packets:
                self.assertEqual(set(pkt.keys()), {"packet_id", "blind_material"})
                self.assertNotIn("tech-ai:", pkt["packet_id"])
                self.assertNotIn("open-source:", pkt["packet_id"])
                bm = pkt["blind_material"]
                self.assertEqual(set(bm.keys()), {"title", "published_at", "body"})
                self.assertNotIn("source_tier", pkt)
                self.assertNotIn("source_id", pkt)

            # Wrong SHA fails closed
            with self.assertRaises(ValueError):
                prepare_blind_packets(state_dir, "0" * 40, "2026-12-08", out_dir)

    def test_pipeline_end_to_end_scores_file_grouping_cooldown_and_receipt(self) -> None:
        tech_items = [
            _make_item(
                source_id="anthropic",
                source_name="Anthropic News",
                family="ai-labs",
                item_id="t1-openkernel",
                url="https://example.org/openkernel-4",
                title="Acme releases OpenKernel 4.0 deterministic sandbox",
                summary="Acme ships OpenKernel 4.0 deterministic sandbox runtime with 42% lower latency.",
            ),
            _make_item(
                source_id="hacker-news",
                source_name="Hacker News",
                family="community",
                item_id="t2-rewrite",
                url="https://news.example.org/openkernel-4-coverage",
                title="Acme releases OpenKernel 4.0 deterministic sandbox runtime",
                summary="Coverage of Acme OpenKernel 4.0 deterministic sandbox runtime with 42% lower latency.",
            ),
            _make_item(
                source_id="hacker-news",
                source_name="Hacker News",
                family="community",
                item_id="t2-roundup",
                url="https://news.example.org/weekly-digest",
                title="Weekly Digest: Acme OpenKernel 4.0 deterministic sandbox and 9 other links",
                summary="Acme OpenKernel 4.0 deterministic sandbox runtime roundup.",
            ),
            _make_item(
                source_id="hacker-news",
                source_name="Hacker News",
                family="community",
                item_id="t2-low",
                url="https://news.example.org/routine-post",
                title="Minor CSS button tweak",
                summary="Adjusted padding on one modal dialog.",
            ),
        ]
        oss_items = [
            _make_item(
                source_id="new-repositories",
                source_name="New Repositories",
                family="new-repositories",
                item_id="oss-1",
                url="https://github.com/example/mflashkv",
                title="MiniMax-AI/MFlashKV",
                summary="SSD-backed sparse attention KV cache transport in C++17.",
            ),
        ]

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            state_dir = tmp_path / "state"
            out_day1 = tmp_path / "day1"
            out_day2 = tmp_path / "day2"
            events_path = tmp_path / "events.json"
            receipts_path = tmp_path / "receipts.sqlite"
            sha = _init_pinned_state_repo(state_dir, tech_items, oss_items)

            # Prepare blind packets and write a mixed-format scores JSONL (packet_id + candidate_id)
            prepare_blind_packets(state_dir, sha, "2026-12-08", out_day1)
            index = json.loads((out_day1 / "internal" / "candidate-index.json").read_text(encoding="utf-8"))
            by_title = {v["title"]: v for v in index.values()}

            scores_path = tmp_path / "scores.jsonl"
            score_rows = [
                # Both passes in one line keyed by opaque blind packet_id for T1 OpenKernel (avg 80 >= 60 -> selected)
                {
                    "packet_id": by_title["Acme releases OpenKernel 4.0 deterministic sandbox"]["packet_id"],
                    "passes": [
                        {"content_type": "product_launch", "axes": {"sig": 8, "nov": 8, "cred": 8, "reson": 8, "act": 8}},
                        {"content_type": "product_launch", "axes": {"sig": 8, "nov": 8, "cred": 8, "reson": 8, "act": 8}},
                    ],
                },
                # Separate pass_index lines for T2 rewrite (avg 80 >= 76 -> selected, collapses into T1 event!)
                {
                    "packet_id": by_title["Acme releases OpenKernel 4.0 deterministic sandbox runtime"]["packet_id"],
                    "pass_index": 1,
                    "content_type": "product_launch",
                    "axes": {"sig": 8, "nov": 8, "cred": 8, "reson": 8, "act": 8},
                },
                {
                    "packet_id": by_title["Acme releases OpenKernel 4.0 deterministic sandbox runtime"]["packet_id"],
                    "pass_index": 2,
                    "content_type": "product_launch",
                    "axes": {"sig": 8, "nov": 8, "cred": 8, "reson": 8, "act": 8},
                },
                # Roundup (avg 80 >= 76 -> attached as roundup, NOT standalone event)
                {
                    "candidate_id": by_title["Weekly Digest: Acme OpenKernel 4.0 deterministic sandbox and 9 other links"]["candidate_id"],
                    "passes": [
                        {"content_type": "industry_event", "axes": {"sig": 8, "nov": 8, "cred": 8, "reson": 8, "act": 8}},
                        {"content_type": "industry_event", "axes": {"sig": 8, "nov": 8, "cred": 8, "reson": 8, "act": 8}},
                    ],
                },
                # Low-scoring T2 item (avg 60 < 76 -> understand tier -> no_material_change)
                {
                    "packet_id": by_title["Minor CSS button tweak"]["packet_id"],
                    "passes": [
                        {"content_type": "tool_or_prompt", "axes": {"sig": 6, "nov": 6, "cred": 6, "reson": 6, "act": 6}},
                        {"content_type": "tool_or_prompt", "axes": {"sig": 6, "nov": 6, "cred": 6, "reson": 6, "act": 6}},
                    ],
                },
                # OSS MFlashKV (avg 80 >= 76 -> selected)
                {
                    "packet_id": by_title["MiniMax-AI/MFlashKV"]["packet_id"],
                    "passes": [
                        {"content_type": "tool_or_prompt", "axes": {"sig": 8, "nov": 8, "cred": 8, "reson": 8, "act": 8}},
                        {"content_type": "tool_or_prompt", "axes": {"sig": 8, "nov": 8, "cred": 8, "reson": 8, "act": 8}},
                    ],
                },
            ]
            scores_path.write_text("\n".join(json.dumps(r) for r in score_rows) + "\n", encoding="utf-8")

            plan = run_pipeline(
                root=state_dir,
                revision=sha,
                report_date="2026-12-08",
                out=out_day1,
                events_store_path=events_path,
                receipts_db=receipts_path,
                scorer_mode="scores-file",
                scores_file=scores_path,
            )

            # T1 OpenKernel + T2 rewrite + roundup collapse into 1 OpenKernel event; MFlashKV is event #2
            main_stories = plan["edition"]["main_stories"]
            self.assertEqual(len(main_stories), 2)
            reps = {e["representative"]["source_id"]: e for e in main_stories}
            self.assertIn("anthropic", reps)
            self.assertIn("new-repositories", reps)
            self.assertEqual(reps["anthropic"]["distinct_source_count"], 2)  # T1 + T2 rewrite
            self.assertEqual(plan["totals"]["unscored_count"], 0)
            self.assertEqual(plan["totals"]["pending_verification_count"], 2)
            self.assertEqual(plan["totals"]["unreviewed_count"], 2)
            self.assertTrue((out_day1 / "editorial-brief-plan.md").exists())
            self.assertNotIn("/", plan["events_store_name"])

            # Merging verified selections via build_receipt_decisions reconciles 100% with validate_record()
            verified_selections = [
                {
                    "candidate_id": tpl["candidate_id"],
                    "disposition": "selected",
                    "event_id": tpl["event_id"],
                    "evidence_urls": tpl["evidence_urls"],
                    "reported_url": tpl["reported_url"],
                    "reason": "Primary source verified.",
                }
                for tpl in plan["shortlisted_decisions_template"]
            ]
            reconciled = build_receipt_decisions(plan, verified_selections)
            self.assertEqual(reconciled["unreviewed_count"], 0)
            self.assertTrue(reconciled["editorial_complete"])
            receipt = {
                "schema_version": 1,
                "run_id": "daily_20261208_0400",
                "report_date": "2026-12-08",
                "window_start": plan["window_start"],
                "window_end": plan["window_end"],
                "policy_version": bw.POLICY_VERSION,
                "strategy_version": "editorial-v1",
                "input_revision": sha,
                "candidate_count": plan["totals"]["candidate_count"],
                "decisions": reconciled["decisions"],
                "unreviewed_count": reconciled["unreviewed_count"],
                "editorial_complete": reconciled["editorial_complete"],
                "delivery_verified": False,
            }
            bw.validate_record(receipt, known_ids=set(index.keys()))

            # Re-running same day with --scorer none reuses cached receipts AND preserves exact decisions_draft + unreviewed_count
            plan_retry = run_pipeline(
                root=state_dir,
                revision=sha,
                report_date="2026-12-08",
                out=out_day1,
                events_store_path=events_path,
                receipts_db=receipts_path,
                scorer_mode="none",
            )
            self.assertEqual(plan_retry["totals"]["reused_receipts"], 10)
            self.assertEqual(plan_retry["edition"]["event_ids"], plan["edition"]["event_ids"])
            self.assertEqual(plan_retry["decisions_draft"], plan["decisions_draft"])
            self.assertEqual(plan_retry["totals"]["unreviewed_count"], plan["totals"]["unreviewed_count"])

            # Default record_history=False did NOT suppress events yet; commit-edition records delivery!
            commit_delivered_edition(
                events_store_path=events_path,
                edition_date="2026-12-08",
                event_ids=plan["edition"]["event_ids"],
            )

            # Next day: same already-delivered events with no new development are suppressed by 7-day cooldown
            plan_day2 = run_pipeline(
                root=state_dir,
                revision=sha,
                report_date="2026-12-09",
                out=out_day2,
                events_store_path=events_path,
                receipts_db=receipts_path,
                scorer_mode="none",
                window_hours=72.0,
            )
            self.assertEqual(plan_day2["edition"]["main_stories"], [])
            self.assertEqual(len(plan_day2["edition"]["suppressed_by_cooldown"]), 2)
            self.assertTrue(
                all(d["disposition"] == "no_material_change" for d in plan_day2["decisions_draft"] if "event_cooldown_suppressed" in d["reason"])
            )

    def test_pipeline_budget_breaker_preserves_unreviewed_accounting(self) -> None:
        tech_items = [
            _make_item(
                source_id="anthropic",
                source_name="Anthropic News",
                family="ai-labs",
                item_id=f"item-{i}",
                url=f"https://example.org/release-{i}",
                title=f"Release {i}: Deterministic Kernel {i}.0",
                summary=f"Concrete benchmark numbers for release {i}.",
            )
            for i in range(3)
        ]
        oss_items = [
            _make_item(
                source_id="new-repositories",
                source_name="New Repositories",
                family="new-repositories",
                item_id="oss-1",
                url="https://github.com/example/tool-1",
                title="example/tool-1",
                summary="Fast CLI tool for local builds.",
            )
        ]

        def fake_llm(_sys: str, _user: str, _pass_idx: int) -> dict:
            return {"text": json.dumps({"content_type": "product_launch", "axes": {"sig": 8, "nov": 8, "cred": 8, "reson": 8, "act": 8}})}

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            state_dir = tmp_path / "state"
            out_dir = tmp_path / "out"
            sha = _init_pinned_state_repo(state_dir, tech_items, oss_items)

            plan = run_pipeline(
                root=state_dir,
                revision=sha,
                report_date="2026-12-08",
                out=out_dir,
                events_store_path=tmp_path / "events.json",
                receipts_db=tmp_path / "receipts.sqlite",
                scorer_mode="openai-compat",
                model="mock-llm",
                llm_caller=fake_llm,
                budget_limits=BudgetLimits(per_minute=2, per_hour=10, per_day=50),
            )
            self.assertTrue(plan["totals"]["budget_stopped"])
            self.assertEqual(plan["totals"]["scored_count"], 1)
            self.assertEqual(len(plan["edition"]["main_stories"]), 1)
            # 1 scored + selected (awaiting verification) + 3 unscored = 4 unreviewed in draft
            self.assertEqual(plan["totals"]["unreviewed_count"], 4)

    def test_guard_cli_and_audit_edition_markdown(self) -> None:
        clean_md = """---
date: "2026-12-08"
title: "Acme OpenKernel 4.0 and MFlashKV"
---

## Today in 90 seconds

- **Acme shipped OpenKernel 4.0 with 42% lower latency.** The deterministic sandbox runtime now supports Linux and macOS.
- **MiniMax open-sourced MFlashKV for SSD-backed sparse attention.** The C++17 transport cuts KV cache memory cost.

## Tech & AI

### Acme ships OpenKernel 4.0 deterministic sandbox with 42% lower latency

Acme released OpenKernel 4.0 for Linux and macOS, cutting sandbox startup latency by 42%.

## Open source and developer tools

### MiniMax open-sources MFlashKV for SSD-backed sparse attention

MiniMax released MFlashKV, a C++17 SSD-backed sparse attention KV cache transport.
"""
        hallucinated_md = clean_md.replace(
            "The deterministic sandbox runtime now supports Linux and macOS.",
            "This game-changer runtime also adds NVIDIA Blackwell support with 99% faster throughput.",
        )

        clean_res = audit_edition_markdown(clean_md)
        self.assertTrue(clean_res["passed"], msg=json.dumps(clean_res, indent=2))
        self.assertEqual(clean_res["slop_phrases"], [])
        self.assertEqual(clean_res["failed_titles"], [])

        bad_res = audit_edition_markdown(hallucinated_md, known_entities=["NVIDIA"])
        self.assertFalse(bad_res["passed"])
        self.assertIn("game-changer", bad_res["slop_phrases"])
        self.assertTrue(bad_res["summary_check"]["used_fallback"])
        self.assertTrue(any("NVIDIA" in v for v in bad_res["summary_check"]["violations"]))
        self.assertTrue(any("99%" in v for v in bad_res["summary_check"]["violations"]))

        with tempfile.TemporaryDirectory() as tmp:
            clean_path = Path(tmp) / "clean.md"
            bad_path = Path(tmp) / "bad.md"
            clean_path.write_text(clean_md, encoding="utf-8")
            bad_path.write_text(hallucinated_md, encoding="utf-8")

            buf_ok = io.StringIO()
            with redirect_stdout(buf_ok):
                rc_ok = pipeline_main(["guard", "--draft", str(clean_path), "--strict"])
            self.assertEqual(rc_ok, 0)
            self.assertTrue(json.loads(buf_ok.getvalue())["passed"])

            buf_bad = io.StringIO()
            with redirect_stdout(buf_bad):
                rc_bad = pipeline_main(["guard", "--draft", str(bad_path), "--strict"])
            self.assertEqual(rc_bad, 1)
            self.assertFalse(json.loads(buf_bad.getvalue())["passed"])

    def test_sync_state_repo_validation_and_pinned_checkout(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "state"
            with self.assertRaises(ValueError):
                sync_state_repo(repo="invalid slug with spaces", dest=dest)
            with self.assertRaises(ValueError):
                sync_state_repo(repo="owner/repo", dest=dest, revision="shortsha")

            # Simulate already-cloned repo with mocked git calls to verify exact SHA pin & remote matching
            (dest / ".git").mkdir(parents=True)
            sha = "a" * 40
            with mock.patch("editorial.pipeline.subprocess.run") as m_run, mock.patch(
                "editorial.pipeline.subprocess.check_output",
                side_effect=["https://github.com/owner/state-repo.git\n", sha + "\n"],
            ):
                m_run.return_value = subprocess.CompletedProcess(args=[], returncode=0)
                res = sync_state_repo(repo="owner/state-repo", dest=dest, revision=sha)
            self.assertEqual(res["revision"], sha)
            self.assertEqual(res["repo"], "owner/state-repo")

            # Mismatched origin URL must fail closed
            with mock.patch(
                "editorial.pipeline.subprocess.check_output",
                return_value="https://github.com/someone-else/other-repo.git\n",
            ):
                with self.assertRaises(ValueError):
                    sync_state_repo(repo="owner/state-repo", dest=dest, revision=sha)

    def test_brief_cooldown_union_commit_and_date_sorted_history(self) -> None:
        now = dt.datetime(2026, 12, 8, 0, 0, tzinfo=dt.timezone.utc)
        with tempfile.TemporaryDirectory() as tmp:
            events_path = Path(tmp) / "events.json"
            store = EventStore.load(events_path)
            stories = [
                ("e1", "Rust 1.93 ships async iterators", "Zero-cost async iterators in std."),
                ("e2", "PostgreSQL 19 adds parallel vacuum", "Faster NVMe vacuuming."),
                ("e3", "WebGPU compute ships in Safari 20", "Cross-browser GPU shaders."),
            ]
            for sid, title, summary in stories:
                store.ingest_item(
                    {
                        "id": sid,
                        "source_id": f"src-{sid}",
                        "source_tier": "T1",
                        "title": title,
                        "summary": summary,
                        "avg_score": 85,
                        "published_at": "2026-12-07T18:00:00Z",
                    },
                    now=now,
                )
            ed1 = store.compose_daily_edition(edition_date="2026-12-08", now=now, max_main=1, max_briefs=2, record_history=False)
            self.assertEqual(len(ed1["main_stories"]), 1)
            self.assertEqual(len(ed1["briefs"]), 2)
            # event_ids includes BOTH main stories and briefs so delivered briefs enter cooldown!
            self.assertEqual(len(ed1["event_ids"]), 3)
            store.save()

            # Bare commit-edition with empty event_ids must fail closed (never wipe history)
            with self.assertRaises(ValueError):
                commit_delivered_edition(events_store_path=events_path, edition_date="2026-12-08", event_ids=[])

            # Commit main first, then union brief ids incrementally (must NOT overwrite main)
            commit_delivered_edition(events_store_path=events_path, edition_date="2026-12-08", event_ids=ed1["main_event_ids"])
            merged = commit_delivered_edition(events_store_path=events_path, edition_date="2026-12-08", event_ids=ed1["brief_event_ids"])
            self.assertEqual(set(merged["recorded_event_ids"]), set(ed1["event_ids"]))

            # Backfilling an older edition must NOT distort date-sorted cooldown window
            commit_delivered_edition(events_store_path=events_path, edition_date="2026-11-01", event_ids=["evt_ancient"])

            reloaded = EventStore.load(events_path)
            self.assertEqual([h["edition_date"] for h in reloaded.edition_history], ["2026-11-01", "2026-12-08"])
            ed2 = reloaded.compose_daily_edition(
                edition_date="2026-12-09",
                now=now + dt.timedelta(hours=24),
                cooldown_editions=1,
                window_hours=72.0,
                record_history=False,
            )
            self.assertEqual(ed2["main_stories"], [])
            self.assertEqual(len(ed2["suppressed_by_cooldown"]), 3)

    def test_guard_authoritative_plan_catches_laundered_hallucination_and_bad_headings(self) -> None:
        plan = {
            "edition": {
                "main_stories": [
                    {
                        "representative": {
                            "title": "Acme releases OpenKernel 4.0 deterministic sandbox",
                            "summary": "Acme ships OpenKernel 4.0 for Linux and macOS with 42% lower latency.",
                            "source_name": "Acme Blog",
                        }
                    }
                ],
                "briefs": [],
            }
        }
        # LLM hallucinates "NVIDIA Blackwell" in BOTH the summary AND the story body!
        laundered_md = """## Today in 90 seconds

- **Acme shipped OpenKernel 4.0 with NVIDIA Blackwell support.** Latency dropped 42% on Linux and macOS.

## Tech & AI

### Acme ships OpenKernel 4.0 with NVIDIA Blackwell support

Acme released OpenKernel 4.0 for Linux and macOS, cutting latency 42% and adding NVIDIA Blackwell support.
"""
        plan_sources = extract_plan_source_entries(plan)
        # Authoritative plan grounding MUST catch NVIDIA/Blackwell even though body repeated it!
        res = audit_edition_markdown(laundered_md, source_entries=plan_sources)
        self.assertFalse(res["passed"])
        self.assertTrue(res["authoritative_source_grounding"])
        self.assertTrue(res["summary_check"]["used_fallback"])
        self.assertTrue(any("NVIDIA" in v for v in res["summary_check"]["violations"]))
        self.assertEqual(len(res["failed_titles"]), 1)
        self.assertIn("NVIDIA", res["failed_titles"][0]["ungrounded_entities"])

        # Formatting bypass (stories rendered as ## instead of ###) must fail closed
        no_h3_md = "## Story One\n\nSome text without any h3 story headings.\n"
        bad_struct = audit_edition_markdown(no_h3_md)
        self.assertFalse(bad_struct["passed"])
        self.assertIn("no_story_headings_found:expected_h3_stories", bad_struct["structural_errors"])

        # Empty plan passed to guard --plan MUST remain authoritative (never degrade to body grounding!)
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            empty_plan = tmp_path / "empty-plan.json"
            draft_path = tmp_path / "draft.md"
            no_summary_path = tmp_path / "no-summary.md"
            empty_plan.write_text(json.dumps({"edition": {"main_stories": [], "briefs": []}}), encoding="utf-8")
            draft_path.write_text(laundered_md, encoding="utf-8")
            no_summary_path.write_text("## Tech & AI\n\n### Acme ships OpenKernel 4.0\n\nAcme ships OpenKernel 4.0.\n", encoding="utf-8")

            buf_empty = io.StringIO()
            with redirect_stdout(buf_empty):
                rc_empty = pipeline_main(["guard", "--draft", str(draft_path), "--plan", str(empty_plan), "--strict"])
            self.assertEqual(rc_empty, 1)
            empty_res = json.loads(buf_empty.getvalue())
            self.assertTrue(empty_res["authoritative_source_grounding"])
            self.assertFalse(empty_res["passed"])

            buf_nosum = io.StringIO()
            with redirect_stdout(buf_nosum):
                rc_nosum = pipeline_main(["guard", "--draft", str(no_summary_path), "--require-summary", "--strict"])
            self.assertEqual(rc_nosum, 1)
            self.assertIn("missing_summary_section:expected_today_in_90_seconds", json.loads(buf_nosum.getvalue())["structural_errors"])

    def test_receipt_decisions_cli_and_receipt_driven_commit_edition(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            events_path = tmp_path / "events.json"
            plan_path = tmp_path / "plan.json"
            verified_path = tmp_path / "verified.json"
            reconciled_path = tmp_path / "reconciled.json"

            now = dt.datetime(2026, 12, 8, 0, 0, tzinfo=dt.timezone.utc)
            store = EventStore.load(events_path)
            r1 = store.ingest_item(
                {"id": "c1", "source_id": "s1", "source_tier": "T1", "title": "Rust 1.94 stabilizes async closures", "summary": "Borrow checker improvements for async traits.", "avg_score": 88, "published_at": "2026-12-07T18:00:00Z"},
                now=now,
            )
            r2 = store.ingest_item(
                {"id": "c2", "source_id": "s2", "source_tier": "T1", "title": "PostgreSQL 19 adds parallel vacuum", "summary": "NVMe sequential scan throughput jumps.", "avg_score": 82, "published_at": "2026-12-07T18:00:00Z"},
                now=now,
            )
            self.assertNotEqual(r1["event_id"], r2["event_id"])
            store.save()

            plan_obj = {
                "totals": {"candidate_count": 3},
                "decisions_draft": [
                    {"candidate_id": "c3", "disposition": "no_material_change", "reason": "blind_score_below_threshold:avg=40,threshold=76,bucket=browse"}
                ],
                "edition": {"event_ids": [r1["event_id"], r2["event_id"]]},
            }
            plan_path.write_text(json.dumps(plan_obj), encoding="utf-8")
            # Editor verifies and publishes ONLY c1, dropping c2 as out_of_scope
            verified_obj = [
                {
                    "candidate_id": "c1",
                    "disposition": "selected",
                    "event_id": r1["event_id"],
                    "evidence_urls": ["https://example.org/story-1"],
                    "reported_url": "https://example.org/story-1",
                    "reason": "Verified primary source.",
                },
                {
                    "candidate_id": "c2",
                    "disposition": "out_of_scope",
                    "event_id": r2["event_id"],
                    "reason": "Dropped after primary-source verification.",
                },
            ]
            verified_path.write_text(json.dumps(verified_obj), encoding="utf-8")

            buf_rec = io.StringIO()
            with redirect_stdout(buf_rec):
                rc_rec = pipeline_main(
                    ["receipt-decisions", "--plan", str(plan_path), "--verified", str(verified_path), "--out", str(reconciled_path)]
                )
            self.assertEqual(rc_rec, 0)
            rec_out = json.loads(buf_rec.getvalue())
            self.assertEqual(rec_out["unreviewed_count"], 0)
            self.assertTrue(rec_out["editorial_complete"])
            self.assertEqual(rec_out["selected_event_ids"], [r1["event_id"]])

            # commit-edition --receipt commits ONLY r1 (published), NOT dropped r2!
            buf_com = io.StringIO()
            with redirect_stdout(buf_com):
                rc_com = pipeline_main(
                    ["commit-edition", "--events-store", str(events_path), "--date", "2026-12-08", "--receipt", str(reconciled_path)]
                )
            self.assertEqual(rc_com, 0)
            com_out = json.loads(buf_com.getvalue())
            self.assertEqual(com_out["recorded_event_ids"], [r1["event_id"]])
            self.assertNotIn(r2["event_id"], com_out["recorded_event_ids"])

    def test_cli_validates_passes_and_llm_pair_judge(self) -> None:
        with self.assertRaises(SystemExit):
            pipeline_main(
                [
                    "run",
                    "--root", ".",
                    "--revision", "a" * 40,
                    "--date", "2026-12-08",
                    "--out", "/tmp/unused",
                    "--scorer", "none",
                    "--passes", "0",
                ]
            )
        with self.assertRaises(SystemExit):
            pipeline_main(
                [
                    "run",
                    "--root", ".",
                    "--revision", "a" * 40,
                    "--date", "2026-12-08",
                    "--out", "/tmp/unused",
                    "--scorer", "none",
                    "--llm-pair-judge",
                ]
            )


if __name__ == "__main__":
    unittest.main()
