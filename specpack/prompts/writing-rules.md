# Editorial Writing Guardrails (`writing-rules.md`)

Shared rules for daily summaries, weekly/monthly leads, and section introductions.

## 1. Answer-First Summaries
- Put the concrete outcome, benchmark delta, price change, or security impact in the **first sentence**.
- Never start with throat-clearing ("Recently...", "In an exciting development...", "Today we saw...").

## 2. Self-Contained, Grounded Titles
- Every company, model, version number, and metric in a title MUST appear explicitly in the source material.
- Never insert a famous company name into a title if the source text does not name it.

## 3. Zero-Slop Wording
- Avoid clickbait/hype clichés (`重磅`, `炸裂`, `颠覆`, `史诗级`, `全面超越`, `引爆全网`, `game-changer`, `revolutionary`, `groundbreaking`).
- Replace vague adjectives with concrete numbers, dates, or scope.

## 4. Period Lead Anti-Hallucination Contract
- Weekly/monthly lead paragraphs and section intros may ONLY reference Latin entity names, numbers (3+ digits, decimals, percentages), and company names that exist verbatim in the included edition entries.
- If the automated validator detects any ungrounded entity or number, the generated paragraph is discarded and replaced with a deterministic template.
