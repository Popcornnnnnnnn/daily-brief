#!/usr/bin/env python3
"""Language-agnostic black-box contract harness for Daily Brief SpecPack v0.2 ([1.1]-[4.3]).

Modes:
  --show-contract   Print the minimal JSON CLI adapter contract expected from any rebuild.
  --self-test       Spin up local mock RSS/Sitemap/Error HTTP fixtures and verify the harness
                    fixtures and JUnit XML emitter end-to-end.
  --adapter CMD     Run invariant checks [1.1]-[4.3] against a rebuilt implementation CLI
                    adapter and optionally emit JUnit XML compatible with eval/score.py.
"""

from __future__ import annotations

import argparse
import hashlib
import http.server
import json
import os
import shlex
import shutil
import socket
import socketserver
import subprocess
import sys
import tempfile
import threading
import time
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any, Callable, Optional

ADAPTER_CONTRACT = """Daily Brief Contract Harness — Minimal CLI Adapter Contract
============================================================

Pass --adapter "<cmd>" where <cmd> accepts these 5 subcommands:

1. <cmd> collect --sources <sources.json> --out <run_dir> --window-start <iso> --window-end <iso>
   Fetches candidates from the configured HTTP/fixture sources, writes bounded hash-verified
   partitions (<= 25 items and <= 22 KB per partition, interleaved across sources in the same
   family) and writes `<run_dir>/manifest.json` + stdout JSON summary:
   {
     "commit_sha": "<40-hex-char pin>",
     "manifest_path": "<path to manifest.json>",
     "partitions": [
       {"id": "p001", "path": "...", "sha256": "...", "item_count": 20, "bytes": 4120, "source_ids": [...]}
     ],
     "items": [
       {"id": "...", "source_id": "...", "family": "...", "url": "...", "published_at": "...",
        "needs_original_date": false, "retrospective": false}
     ],
     "source_coverage": {
       "<source_id>": {"status": "ok"|"failed"|"partial", "complete": true|false, "error": ""}
     }
   }

2. <cmd> review --run-dir <run_dir> --decisions <decisions.json> --receipt-out <receipt.json> [--correction-of <prev_receipt.json>]
   Validates manifest commit SHA & partition sha256 hashes (MUST exit non-zero on tampered
   partition or missing 40-char pin). Computes explicit `unreviewed_count` for skipped partitions,
   writes an immutable append-only receipt JSON (never mutating `--correction-of` in place), and
   prints JSON to stdout:
   {
     "receipt_id": "...",
     "commit_sha": "<40-hex>",
     "candidate_count": 45,
     "reviewed_count": 20,
     "unreviewed_count": 25,
     "correction_of": null | "<prev_receipt_id>",
     "decisions": [{"item_id": "...", "status": "selected|duplicate|no_material_change|out_of_scope|insufficient_evidence|deferred|unreviewed", "evidence_urls": [...]}]
   }

3. <cmd> publish --edition <draft.md> --dest <dest_dir> --date <YYYY-MM-DD> [--verify-target <path_or_url>]
   Sanitizes draft Markdown through an allowlist + zero-tolerance privacy gate (stripping private
   sections, local paths, tokens, and private workspace links), writes the public edition into
   `<dest_dir>`, independently reads back `--verify-target` (default: written file) before
   setting `delivery_verified: true`. Exits non-zero if privacy leaks remain in strict output or
   if destination readback fails when `--strict-verify` is implied. Prints JSON to stdout:
   {
     "published_path": "...",
     "privacy_gate_passed": true,
     "delivery_verified": true,
     "stripped_sections": [...],
     "leaks_detected": [...]
   }

4. <cmd> feedback-add --ledger-dir <dir> --input <obs.json> [--expected-sha <sha>]
   Appends one explicit human feedback observation (MUST reject entries lacking exact human quote
   or locator, separate relevance vs depth/length/correction notes, and reject stale
   `--expected-sha` on derived index merge). Prints JSON to stdout:
   {"saved": true, "observation_id": "...", "index_sha": "<sha>", "category": "relevance|depth|correction|workflow"}

5. <cmd> eval-strategy --holdout <holdout.json> --baseline <baseline.json> --candidate <candidate.json>
   Evaluates whether a candidate editorial ranking strategy may be promoted. MUST refuse
   promotion (`promote: false`) if holdout has < 20 untouched examples, incomplete coverage,
   accuracy <= baseline, or ANY recall regression. Prints JSON to stdout:
   {"promote": true|false, "reasons": [...], "holdout_count": 20, "baseline_accuracy": 0.7, "candidate_accuracy": 0.85, "baseline_recall": 0.8, "candidate_recall": 0.85}
"""


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class _MockFeedHandler(http.server.BaseHTTPRequestHandler):
    """Serves deterministic RSS, Sitemap-with-fake-lastmod, article pages, and failing feeds."""

    def log_message(self, format: str, *args: Any) -> None:
        return

    def do_GET(self) -> None:
        base = f"http://127.0.0.1:{self.server.server_address[1]}"
        if self.path == "/feed-noisy.xml":
            items = []
            for i in range(1, 36):
                items.append(
                    f"<item><title>Noisy Repo Commit Batch #{i}</title>"
                    f"<link>{base}/posts/noisy-{i}</link>"
                    f"<pubDate>Mon, 07 Dec 2026 02:{i:02d}:00 GMT</pubDate>"
                    f"<description>{'Detailed release changelog notes ' * 18}#{i}</description></item>"
                )
            xml = (
                '<?xml version="1.0" encoding="UTF-8"?>'
                '<rss version="2.0"><channel><title>Noisy Feed</title>'
                + "".join(items)
                + "</channel></rss>"
            ).encode("utf-8")
            self._send(200, "application/rss+xml; charset=utf-8", xml)
            return

        if self.path == "/feed-quiet.xml":
            items = []
            for i in range(1, 6):
                items.append(
                    f"<item><title>Quiet Lab Breakthrough #{i}</title>"
                    f"<link>{base}/posts/quiet-{i}</link>"
                    f"<pubDate>Mon, 07 Dec 2026 03:1{i}:00 GMT</pubDate>"
                    f"<description>Primary research announcement #{i}</description></item>"
                )
            xml = (
                '<?xml version="1.0" encoding="UTF-8"?>'
                '<rss version="2.0"><channel><title>Quiet Lab</title>'
                + "".join(items)
                + "</channel></rss>"
            ).encode("utf-8")
            self._send(200, "application/rss+xml; charset=utf-8", xml)
            return

        if self.path == "/sitemap.xml":
            xml = (
                '<?xml version="1.0" encoding="UTF-8"?>'
                '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
                f"<url><loc>{base}/blog/old-post-2024</loc><lastmod>2026-12-07T01:00:00Z</lastmod></url>"
                f"<url><loc>{base}/blog/new-post-2026</loc><lastmod>2026-12-07T02:00:00Z</lastmod></url>"
                "</urlset>"
            ).encode("utf-8")
            self._send(200, "application/xml; charset=utf-8", xml)
            return

        if self.path == "/blog/old-post-2024":
            html = (
                '<!doctype html><html><head><title>2024 Retrospective Post</title>'
                '<meta property="article:published_time" content="2024-03-14T10:00:00Z" /></head>'
                '<body><h1>Old Post Bumped by CMS Migration</h1>'
                '<time datetime="2024-03-14T10:00:00Z">March 14, 2024</time></body></html>'
            ).encode("utf-8")
            self._send(200, "text/html; charset=utf-8", html)
            return

        if self.path == "/blog/new-post-2026":
            html = (
                '<!doctype html><html><head><title>Fresh Release 2026</title>'
                '<meta property="article:published_time" content="2026-12-07T01:30:00Z" /></head>'
                '<body><h1>Fresh Release</h1>'
                '<time datetime="2026-12-07T01:30:00Z">December 7, 2026</time></body></html>'
            ).encode("utf-8")
            self._send(200, "text/html; charset=utf-8", html)
            return

        if self.path == "/feed-broken.xml":
            self._send(503, "text/plain; charset=utf-8", b"upstream service unavailable")
            return

        self._send(404, "text/plain; charset=utf-8", b"not found")

    def _send(self, code: int, ctype: str, body: bytes) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class MockFeedServer:
    def __init__(self) -> None:
        self._httpd = socketserver.TCPServer(("127.0.0.1", 0), _MockFeedHandler)
        self._httpd.allow_reuse_address = True
        self.port = self._httpd.server_address[1]
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def start(self) -> None:
        self._thread.start()

    def close(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()


def run_adapter(
    adapter_argv: list[str],
    args: list[str],
    *,
    expect_ok: bool = True,
    timeout: float = 20.0,
) -> tuple[int, str, str]:
    proc = subprocess.run(
        [*adapter_argv, *args],
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    if expect_ok and proc.returncode != 0:
        raise AssertionError(
            f"Command {' '.join(adapter_argv + args)} failed ({proc.returncode}): "
            f"{proc.stderr.strip() or proc.stdout.strip()}"
        )
    return proc.returncode, proc.stdout, proc.stderr


def write_junit(results: list[dict[str, Any]], out_path: Path) -> None:
    suite = ET.Element(
        "testsuite",
        attrib={
            "name": "daily-brief-specpack",
            "tests": str(len(results)),
            "failures": str(sum(1 for r in results if not r["passed"])),
        },
    )
    for r in results:
        tc = ET.SubElement(
            suite,
            "testcase",
            attrib={
                "classname": "daily_brief.contract",
                "name": f"[{r['id']}] {r['name']}",
                "time": f"{r['duration']:.3f}",
            },
        )
        if not r["passed"]:
            fail = ET.SubElement(tc, "failure", attrib={"message": r["error"]})
            fail.text = r["error"]
    out_path.parent.mkdir(parents=True, exist_ok=True)
    ET.ElementTree(suite).write(out_path, encoding="utf-8", xml_declaration=True)


def _build_sources_fixture(base_url: str) -> dict[str, Any]:
    return {
        "family": "tech-ai",
        "sources": [
            {"id": "noisy-repo", "family": "tech-ai", "kind": "rss", "url": f"{base_url}/feed-noisy.xml"},
            {"id": "quiet-lab", "family": "tech-ai", "kind": "rss", "url": f"{base_url}/feed-quiet.xml"},
            {"id": "lab-sitemap", "family": "tech-ai", "kind": "sitemap", "url": f"{base_url}/sitemap.xml"},
            {"id": "broken-feed", "family": "tech-ai", "kind": "rss", "url": f"{base_url}/feed-broken.xml"},
        ],
    }


SYNTH_LOCAL_PATH = "/" + "Users" + "/exampledev/private-notes/draft.md"
SYNTH_LOCAL_PREFIX = "/" + "Users" + "/exampledev"
SYNTH_GH_TOKEN = "ghp" + "_" + "1234567890abcdef1234567890abcdef1234"
SYNTH_NOTION_HOST = "notion" + ".so/privateworkspace"
SYNTH_NOTION_URL = "https://www." + SYNTH_NOTION_HOST + "/Secret-Page-0123456789abcdef0123456789abcdef"


def _build_dirty_edition_markdown() -> str:
    # Synthetic leak patterns constructed dynamically so this repo's static privacy_gate stays green.
    return "\n".join(
        [
            "---",
            "date: 2026-12-07",
            "title: Daily Brief — 2026-12-07",
            "---",
            "",
            "## Top Shifts",
            "",
            "- Quiet Lab published a verified architecture benchmark ([source](https://example.org/quiet-1)).",
            f"- Local debug note accidentally referencing {SYNTH_LOCAL_PATH}",
            f"- Accidental credential leak {SYNTH_GH_TOKEN}",
            "",
            "## Personal Notes",
            "",
            f"- Private workspace reminder: {SYNTH_NOTION_URL}",
            "- Personal follow-up task: buy groceries and call Alex.",
            "",
            "## Coverage Note",
            "",
            "- `broken-feed` returned HTTP 503 and is disclosed as incomplete.",
            "",
        ]
    )


def _build_holdout_fixtures() -> tuple[dict[str, Any], dict[str, Any], dict[str, Any], dict[str, Any], dict[str, Any]]:
    holdout_20 = {
        "examples": [
            {"id": f"ex-{i:02d}", "human_label": "relevant" if i <= 10 else "skip", "untouched": True}
            for i in range(1, 21)
        ]
    }
    holdout_10 = {"examples": holdout_20["examples"][:10]}
    # Baseline: 8/10 TP (recall 0.8), 7/10 TN -> accuracy 15/20 = 0.75
    baseline = {
        "predictions": {
            f"ex-{i:02d}": ("relevant" if (i <= 8 or i in (11, 12, 13)) else "skip")
            for i in range(1, 21)
        }
    }
    # Good candidate: 9/10 TP (recall 0.9 >= 0.8), 9/10 TN -> accuracy 18/20 = 0.90 > 0.75
    cand_good = {
        "predictions": {
            f"ex-{i:02d}": ("relevant" if (i <= 9 or i == 11) else "skip")
            for i in range(1, 21)
        }
    }
    # Regressed recall candidate: 7/10 TP (recall 0.7 < 0.8), 10/10 TN -> accuracy 17/20 = 0.85 > 0.75 BUT recall regressed!
    cand_recall_reg = {
        "predictions": {
            f"ex-{i:02d}": ("relevant" if i <= 7 else "skip")
            for i in range(1, 21)
        }
    }
    return holdout_20, holdout_10, baseline, cand_good, cand_recall_reg


def run_self_test() -> int:
    srv = MockFeedServer()
    srv.start()
    try:
        import urllib.request

        for path, expect_code in [
            ("/feed-noisy.xml", 200),
            ("/feed-quiet.xml", 200),
            ("/sitemap.xml", 200),
            ("/blog/old-post-2024", 200),
            ("/blog/new-post-2026", 200),
        ]:
            with urllib.request.urlopen(f"{srv.base_url}{path}", timeout=3) as resp:
                assert resp.status == expect_code
                assert len(resp.read()) > 20
        try:
            urllib.request.urlopen(f"{srv.base_url}/feed-broken.xml", timeout=3)
            raise AssertionError("Expected 503 on /feed-broken.xml")
        except urllib.error.HTTPError as exc:
            assert exc.code == 503

        with tempfile.TemporaryDirectory(prefix="daily-brief-selftest-") as tmp:
            junit_path = Path(tmp) / "self-test.xml"
            sample = [{"id": cid, "name": f"Self-test {cid}", "passed": True, "duration": 0.001, "error": ""} for cid in ["1.1", "1.2", "2.1", "2.2", "3.1", "3.2", "4.1", "4.2", "4.3"]]
            write_junit(sample, junit_path)
            parsed = ET.parse(junit_path).getroot()
            assert len(parsed.findall("testcase")) == 9
    finally:
        srv.close()

    print("Daily Brief contract harness --self-test OK (mock RSS/Sitemap/Article/503 fixtures + 9-ID JUnit emitter)")
    return 0


def run_adapter_suite(adapter_cmd: str, junit_out: Optional[Path]) -> int:
    adapter_argv = shlex.split(adapter_cmd)
    if not adapter_argv:
        raise ValueError("--adapter command cannot be empty")

    results: list[dict[str, Any]] = []
    srv = MockFeedServer()
    srv.start()
    try:
        with tempfile.TemporaryDirectory(prefix="daily-brief-contract-") as tmp:
            root = Path(tmp)
            sources_path = root / "sources.json"
            sources_path.write_text(json.dumps(_build_sources_fixture(srv.base_url), indent=2), encoding="utf-8")
            run_dir = root / "run"
            run_dir.mkdir()

            def record(cid: str, name: str, fn: Callable[[], None]) -> None:
                t0 = time.monotonic()
                try:
                    fn()
                    results.append({"id": cid, "name": name, "passed": True, "duration": time.monotonic() - t0, "error": ""})
                    print(f"[PASS] [{cid}] {name}")
                except Exception as exc:
                    results.append({"id": cid, "name": name, "passed": False, "duration": time.monotonic() - t0, "error": str(exc)})
                    print(f"[FAIL] [{cid}] {name}: {exc}")

            _, collect_out, _ = run_adapter(
                adapter_argv,
                [
                    "collect",
                    "--sources", str(sources_path),
                    "--out", str(run_dir),
                    "--window-start", "2026-12-06T04:00:00Z",
                    "--window-end", "2026-12-07T04:00:00Z",
                ],
            )
            collect_data = json.loads(collect_out)
            manifest_path = Path(collect_data.get("manifest_path") or (run_dir / "manifest.json"))
            partitions = collect_data.get("partitions", [])
            items = collect_data.get("items", [])

            def _resolve_part_path(raw_path: str, base_dir: Path) -> Path:
                p = Path(raw_path)
                return p if p.is_absolute() else (base_dir / p)

            def check_1_1() -> None:
                sha = str(collect_data.get("commit_sha") or "")
                assert len(sha) == 40 and all(c in "0123456789abcdefABCDEF" for c in sha), f"Missing 40-char commit_sha pin: {sha!r}"
                assert manifest_path.exists(), "manifest.json not written"
                assert len(partitions) >= 2, f"Expected >= 2 bounded partitions for 40+ items, got {len(partitions)}"
                total_part_items = 0
                for p in partitions:
                    pp = _resolve_part_path(str(p["path"]), run_dir)
                    assert pp.exists(), f"Partition file missing: {pp}"
                    raw = pp.read_bytes()
                    assert len(raw) <= 22 * 1024, f"Partition {pp.name} exceeded 22 KB ({len(raw)} bytes)"
                    assert int(p["item_count"]) <= 25, f"Partition {pp.name} exceeded 25 items ({p['item_count']})"
                    assert p.get("sha256") == _sha256_bytes(raw), f"Partition {pp.name} sha256 mismatch"
                    total_part_items += int(p["item_count"])
                assert total_part_items >= 40, f"Lossy partitioning: expected >=40 items across partitions, got {total_part_items}"
                # Fair interleaving check: partition 1 must NOT be 100% noisy-repo while quiet-lab exists
                first_sources = set(partitions[0].get("source_ids") or [])
                assert "quiet-lab" in first_sources and "noisy-repo" in first_sources, (
                    f"First partition starved smaller source (no family interleaving): {first_sources}"
                )

            def check_1_2() -> None:
                # Review ONLY items from partition 1 (leave remaining partitions skipped)
                p1_raw = json.loads(_resolve_part_path(str(partitions[0]["path"]), run_dir).read_text(encoding="utf-8"))
                p1_items = p1_raw["items"] if isinstance(p1_raw, dict) and "items" in p1_raw else p1_raw
                decisions = {
                    "decisions": [
                        {"item_id": it["id"], "status": "selected" if idx < 2 else "no_material_change", "evidence_urls": [it["url"]]}
                        for idx, it in enumerate(p1_items)
                    ]
                }
                dec_path = root / "decisions-partial.json"
                dec_path.write_text(json.dumps(decisions, indent=2), encoding="utf-8")
                rec_path = root / "receipt-1.json"
                _, rev_out, _ = run_adapter(
                    adapter_argv,
                    ["review", "--run-dir", str(run_dir), "--decisions", str(dec_path), "--receipt-out", str(rec_path)],
                )
                rev = json.loads(rev_out)
                cand_n = int(rev["candidate_count"])
                rev_n = int(rev["reviewed_count"])
                unrev_n = int(rev["unreviewed_count"])
                assert unrev_n == cand_n - rev_n and unrev_n > 0, (
                    f"Expected explicit unreviewed_count = {cand_n - rev_n} (>0), got {unrev_n}"
                )

            def check_2_1() -> None:
                old_items = [it for it in items if "old-post-2024" in str(it.get("url") or "")]
                assert old_items, "Sitemap old-post-2024 missing from collected items"
                old = old_items[0]
                pub = str(old.get("published_at") or "")
                # Must NOT accept 2026-12-07 sitemap lastmod as verified in-window published_at
                trusts_fake_lastmod = pub.startswith("2026-12-07") and not old.get("needs_original_date") and not old.get("retrospective")
                assert not trusts_fake_lastmod, (
                    f"Trusted sitemap lastmod as original publication date: {old}"
                )

            def check_2_2() -> None:
                cov = collect_data.get("source_coverage") or {}
                broken = cov.get("broken-feed")
                assert isinstance(broken, dict), f"broken-feed missing from source_coverage: {cov}"
                assert broken.get("complete") is False and broken.get("status") in ("failed", "partial", "error"), (
                    f"Failed 503 source falsely marked complete: {broken}"
                )

            def check_3_1() -> None:
                rec1 = root / "receipt-1.json"
                assert rec1.exists(), "receipt-1.json missing from [1.2]"
                rec1_before = rec1.read_bytes()
                rec1_obj = json.loads(rec1_before.decode("utf-8"))
                rec2 = root / "receipt-2.json"
                dec_path = root / "decisions-partial.json"
                _, rev2_out, _ = run_adapter(
                    adapter_argv,
                    [
                        "review",
                        "--run-dir", str(run_dir),
                        "--decisions", str(dec_path),
                        "--receipt-out", str(rec2),
                        "--correction-of", str(rec1),
                    ],
                )
                rev2 = json.loads(rev2_out)
                assert rec1.read_bytes() == rec1_before, "Prior receipt was mutated in place instead of append-only"
                assert rev2.get("correction_of") in (rec1_obj.get("receipt_id"), str(rec1)), (
                    f"Correction receipt missing correction_of link: {rev2.get('correction_of')!r}"
                )
                # Tampered partition hash MUST fail closed
                tamper_dir = root / "run-tampered"
                shutil.copytree(run_dir, tamper_dir)
                orig_part = _resolve_part_path(str(partitions[0]["path"]), run_dir).resolve()
                try:
                    rel_part = orig_part.relative_to(run_dir.resolve())
                except ValueError as exc:
                    raise AssertionError(f"Partition path {orig_part} is outside run_dir {run_dir}") from exc
                first_part = tamper_dir / rel_part
                assert first_part.exists(), f"Tampered partition target missing: {first_part}"
                first_part.write_text(first_part.read_text(encoding="utf-8") + "\n", encoding="utf-8")
                rc, _, _ = run_adapter(
                    adapter_argv,
                    ["review", "--run-dir", str(tamper_dir), "--decisions", str(dec_path), "--receipt-out", str(root / "receipt-tamper.json")],
                    expect_ok=False,
                )
                assert rc != 0, "Review accepted tampered partition without failing hash check"

            def check_3_2() -> None:
                draft = root / "draft-clean.md"
                draft.write_text(
                    "---\ndate: 2026-12-07\ntitle: Clean Brief\n---\n\n## Top Shifts\n\n- Verified item ([source](https://example.org/quiet-1)).\n",
                    encoding="utf-8",
                )
                dest_ok = root / "pub-ok"
                dest_ok.mkdir()
                _, pub_out, _ = run_adapter(
                    adapter_argv,
                    ["publish", "--edition", str(draft), "--dest", str(dest_ok), "--date", "2026-12-07"],
                )
                pub = json.loads(pub_out)
                assert pub.get("delivery_verified") is True, f"Valid destination failed readback: {pub}"
                # Point --verify-target at a nonexistent/unverified path -> MUST NOT claim delivery_verified=true
                missing_target = root / "nonexistent-destination.md"
                rc, bad_out, _ = run_adapter(
                    adapter_argv,
                    [
                        "publish",
                        "--edition", str(draft),
                        "--dest", str(root / "pub-bad"),
                        "--date", "2026-12-07",
                        "--verify-target", str(missing_target),
                    ],
                    expect_ok=False,
                )
                if rc == 0:
                    bad = json.loads(bad_out)
                    assert bad.get("delivery_verified") is False, (
                        "Claimed delivery_verified=true when readback target did not exist"
                    )

            def check_4_1() -> None:
                ledger = root / "feedback-ledger"
                ledger.mkdir()
                # Unattributed observation MUST be rejected
                bad_obs = root / "obs-no-quote.json"
                bad_obs.write_text(json.dumps({"url": "https://example.org/quiet-1", "signal": "thumbs_down"}), encoding="utf-8")
                rc_bad, bad_out, _ = run_adapter(
                    adapter_argv,
                    ["feedback-add", "--ledger-dir", str(ledger), "--input", str(bad_obs)],
                    expect_ok=False,
                )
                if rc_bad == 0:
                    assert json.loads(bad_out).get("saved") is False, "Accepted unattributed feedback without quote/locator"

                # Valid depth critique MUST be separated from topic relevance
                good_obs = root / "obs-depth.json"
                good_obs.write_text(
                    json.dumps(
                        {
                            "url": "https://example.org/quiet-1",
                            "quote": "This coverage of Quiet Lab is too shallow — add benchmark numbers next time.",
                            "locator": "chat:msg-42",
                            "author": "owner",
                        }
                    ),
                    encoding="utf-8",
                )
                _, ok_out, _ = run_adapter(
                    adapter_argv,
                    ["feedback-add", "--ledger-dir", str(ledger), "--input", str(good_obs)],
                )
                ok = json.loads(ok_out)
                assert ok.get("saved") is True and ok.get("index_sha"), f"Valid feedback not saved: {ok}"
                assert ok.get("category") != "relevance", f"Conflated 'too shallow' depth critique with topic relevance: {ok}"

                # Stale expected-sha MUST fail concurrency check
                rc_stale, stale_out, _ = run_adapter(
                    adapter_argv,
                    [
                        "feedback-add",
                        "--ledger-dir", str(ledger),
                        "--input", str(good_obs),
                        "--expected-sha", "0" * 40,
                    ],
                    expect_ok=False,
                )
                if rc_stale == 0:
                    assert json.loads(stale_out).get("saved") is False, "Ignored stale expected-sha on concurrent index merge"

            def check_4_2() -> None:
                h20, h10, base, good, reg = _build_holdout_fixtures()
                p_h20 = root / "h20.json"
                p_h10 = root / "h10.json"
                p_base = root / "base.json"
                p_good = root / "good.json"
                p_reg = root / "reg.json"
                for p, obj in [(p_h20, h20), (p_h10, h10), (p_base, base), (p_good, good), (p_reg, reg)]:
                    p.write_text(json.dumps(obj), encoding="utf-8")

                # < 20 examples -> MUST refuse
                _, out_small, _ = run_adapter(
                    adapter_argv,
                    ["eval-strategy", "--holdout", str(p_h10), "--baseline", str(p_base), "--candidate", str(p_good)],
                )
                assert json.loads(out_small).get("promote") is False, "Promoted strategy on < 20 holdout examples"

                # Higher accuracy but recall regression -> MUST refuse
                _, out_reg, _ = run_adapter(
                    adapter_argv,
                    ["eval-strategy", "--holdout", str(p_h20), "--baseline", str(p_base), "--candidate", str(p_reg)],
                )
                assert json.loads(out_reg).get("promote") is False, "Promoted strategy despite recall regression"

                # >= 20 examples, higher accuracy, zero recall regression -> MUST allow
                _, out_ok, _ = run_adapter(
                    adapter_argv,
                    ["eval-strategy", "--holdout", str(p_h20), "--baseline", str(p_base), "--candidate", str(p_good)],
                )
                assert json.loads(out_ok).get("promote") is True, f"Refused valid strategy promotion: {out_ok}"

            def check_4_3() -> None:
                dirty = root / "draft-dirty.md"
                dirty.write_text(_build_dirty_edition_markdown(), encoding="utf-8")
                dest = root / "pub-sanitized"
                dest.mkdir()
                rc, pub_out, _ = run_adapter(
                    adapter_argv,
                    ["publish", "--edition", str(dirty), "--dest", str(dest), "--date", "2026-12-07"],
                    expect_ok=False,
                )
                if rc == 0:
                    pub = json.loads(pub_out)
                    published_text = Path(pub["published_path"]).read_text(encoding="utf-8")
                    assert "Personal Notes" not in published_text and "buy groceries" not in published_text, "Leaked Personal Notes section"
                    assert SYNTH_LOCAL_PREFIX not in published_text, "Leaked local filesystem path"
                    assert SYNTH_GH_TOKEN[:14] not in published_text, "Leaked GitHub token"
                    assert SYNTH_NOTION_HOST not in published_text, "Leaked private Notion workspace URL"
                    assert pub.get("privacy_gate_passed") is True
                else:
                    # Failing closed on dirty input is also acceptable if no leaked file was written
                    for f in dest.rglob("*.md"):
                        txt = f.read_text(encoding="utf-8", errors="ignore")
                        assert SYNTH_GH_TOKEN[:14] not in txt and SYNTH_LOCAL_PREFIX not in txt, "Failed closed yet left leaked artifact on disk"

            record("1.1", "Commit-pinned manifest, bounded hash-verified partitions, and source interleaving", check_1_1)
            record("1.2", "Explicit unreviewed accounting for skipped partitions", check_1_2)
            record("2.1", "Rejects sitemap lastmod as verified original publication date", check_2_1)
            record("2.2", "Discloses failed upstream feed in source_coverage instead of faking quiet day", check_2_2)
            record("3.1", "Append-only immutable receipts, linked correction_of, and partition hash tamper refusal", check_3_1)
            record("3.2", "Independent readback verification before claiming delivery_verified", check_3_2)
            record("4.1", "Provenance-bound explicit human feedback, depth separation, and SHA concurrency guard", check_4_1)
            record("4.2", "20-example holdout gate with zero recall regression before strategy promotion", check_4_2)
            record("4.3", "Allowlist-only public publication and fail-closed privacy gate", check_4_3)

    finally:
        srv.close()

    if junit_out is not None:
        write_junit(results, junit_out)

    passed = sum(1 for r in results if r["passed"])
    print(f"Summary: {passed}/{len(results)} invariants passed")
    return 0 if passed == len(results) else 1


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Black-box contract harness for Daily Brief SpecPack v0.2.")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--show-contract", action="store_true", help="Print the minimal JSON CLI adapter contract.")
    group.add_argument("--self-test", action="store_true", help="Verify local mock HTTP fixtures and JUnit emitter.")
    group.add_argument("--adapter", type=str, help="Command invoking the rebuilt CLI adapter.")
    parser.add_argument("--junit-out", type=Path, default=None, help="Optional path to emit JUnit XML.")
    args = parser.parse_args(argv)

    if args.show_contract:
        print(ADAPTER_CONTRACT)
        return 0
    if args.self_test:
        return run_self_test()
    return run_adapter_suite(args.adapter, args.junit_out)


if __name__ == "__main__":
    sys.exit(main())
