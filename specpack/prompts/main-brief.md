# Daily Brief — Main Editorial Prompt Template (Sanitized)

Use this template in any agent harness (Codex, Claude Code, Antigravity, OpenCode, or cron CI) after customizing `<YOUR_TIMEZONE>`, `<YOUR_STATE_REPO>`, and `<YOUR_DESTINATION>`.

---

Generate today's **Daily AI & Developer Brief** at `04:00 <YOUR_TIMEZONE>`.

## Fixed Window & Scope

- News window: `[previous day 04:00, report day 04:00)` in `<YOUR_TIMEZONE>`. Do not slide the window if execution runs late.
- Recent open-source discovery & catch-up: look back `7` days (or `14` days for important missed releases), clearly stating actual release/discovery dates.
- Goal: open with **Today in 90 seconds** (3–4 high-signal takeaways), followed by full, evidence-backed reporting with no artificial item cap that drops important news.

## Step 1 — Read Reproducible Collector Inputs & Run the Editorial Pipeline

1. Pin the current `main` commit of `<YOUR_STATE_REPO>` and check it out locally via `python3 editorial/pipeline.py sync-state --repo <YOUR_STATE_REPO> --dest <STATE_DIR>` (recording the full 40-character SHA).
2. Run `python3 editorial/pipeline.py prepare-blind --root <STATE_DIR> --revision <SHA> --date YYYY-MM-DD --out <WORK_DIR>` to hash-verify **all** partitions of `tech-ai` and `open-source`, deduplicate cross-collector canonical URLs, classify timestamps, and emit isolated opaque blind scoring packets (`<WORK_DIR>/blind/blind-packets.jsonl`, keyed only by `packet_id`).
3. Score blind packets with two independent passes (either via `--scorer openai-compat` when an endpoint is configured, or by scoring `<WORK_DIR>/blind/blind-packets.jsonl` per `specpack/prompts/selection-score.md` and passing `--scorer scores-file --scores-file <SCORES_JSONL>`) and run `python3 editorial/pipeline.py run --root <STATE_DIR> --revision <SHA> --date YYYY-MM-DD --out <WORK_DIR> --events-store <EVENTS_JSON> --receipts-db <RECEIPTS_SQLITE>` to apply tier thresholds, 14-day event grouping, representative election, event heat, 7-day cooldown, and max-2-per-source composition. Keep any unscored items explicitly accounted as `unreviewed`.
4. Never trust `first_seen_at` or `sitemap` `<lastmod>` as publication time — verify the original source page before placing an item inside the 24-hour news window.

## Step 2 — Editorial Verification & Deduplication

- Check the last `7` published editions (up to `14` days for ongoing stories) by `owner/repo` and concrete event identity (`release`, `CVE`, `commit`, `announcement`). Never suppress a genuine new version or vulnerability just because the project appeared earlier.
- Link primary sources beside every factual claim (official engineering blog, release tag, security advisory, arXiv paper). State limits, alpha maturity, and self-reported benchmarks explicitly.
- Preserve genuine upstream source gaps (timeouts, HTTP errors, paywalls, pagination limits) in a concise `# Coverage note` at the end.

## Step 3 — Structure, Readability & Restraint

- Keep reading layout centered (disable full-width page modes) and use consistent `##` section headings and `###` story headings.
- Use plain inline Markdown source links beside claims, plus verified real screenshots, diagrams, or GIFs when they clarify a story; avoid un-unfurled bookmark cards or inline PDF embeds.
- Per-story scannable rhythm: open with a 1-sentence plain-English lead (introduce unfamiliar tools and jargon first), keep sentences short (~12–18 words), break lists of 3+ items into bullets, keep paragraphs to 2–3 sentences, bold key points, and end with a bold **Why it matters** or **What to do** takeaway.
- Filter out routine releases, small fixes, setting renames, and minor incremental tweaks for coding agents and agent harnesses unless there is a genuinely major improvement or critical security issue.
- Keep catch-up publication dates concise (e.g., *Published YYYY-MM-DD*) and put collector or source gaps in `# Coverage note` at the end—never put audit-justification prose inside story openings.
- `# Today in 90 seconds`: 3–4 crisp bullets capturing the day's biggest shifts.
- `# Tech & AI`: model releases, research, engineering postmortems, infrastructure, security advisories.
- `# Open Source & Developer Tools` (optional): notable releases, Trending / Show HN discoveries (with verification of README, commits, and limits), and catch-up items — omit this section (and any Action Radar section) cleanly when nothing genuinely interesting qualifies rather than padding with minor fixes or routine churn.
- `# Business Opportunities` (optional): 1–2 concrete product hypotheses grounded strictly in today's cited evidence, including validation steps and primary risk.
- `# Worth opening`: curated short list of primary links.
- `# Coverage note`: exact collector/discovery coverage limits.

## Step 4 — Guard, Publish, Read Back & Record Receipt

1. Run `python3 editorial/pipeline.py guard --draft <DRAFT_MD> --plan <WORK_DIR>/editorial-brief-plan.json --require-summary --strict` (optionally adding `--extra-sources <EXTRA_SOURCES_JSON>` for verified watchlist/external stories) to catch AI-slop clichés, ungrounded story titles, and hallucinated entities or numbers in `Today in 90 seconds` before publishing.
2. Write the edition to `<YOUR_DESTINATION>` (and/or export Markdown to `editions/YYYY-MM-DD.md`).
3. Read back the published output independently to verify complete body, valid dates, working links, and media before marking `delivery_verified: true`.
4. Merge your verified shortlist decisions with `editorial-brief-plan.json` via `python3 editorial/pipeline.py receipt-decisions --plan <WORK_DIR>/editorial-brief-plan.json --verified <VERIFIED_JSON> --out <WORK_DIR>/reconciled-decisions.json`, then write one immutable editorial receipt under `brief-workflow/records/YYYY-MM-DD/<RUN_ID>.json` using `collectors/brief_workflow.py` and validate it before finishing.
5. Record ONLY the verified published `event_ids` into the 14-day `EventStore` via `python3 editorial/pipeline.py commit-edition --events-store <EVENTS_JSON> --date YYYY-MM-DD --receipt <WORK_DIR>/reconciled-decisions.json` (pass `--replace` only when correcting a mis-recorded date) so the 7-day cooldown suppresses only verified published events.
