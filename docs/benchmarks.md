# Benchmarks & Design Notes

All measurements below come from testing `extended-context` on large private chaotic document archives (including projects in the 50–100 GB range, though the tool works on archives of any size; no project documents or names are included in this repository). The primary tested pairing is **Gemini Helium Medium** as the MCP orchestrator and **Muse Ember 1.1 Low** as the subagents, alongside earlier tests with Haiku 5.5.

## Partitioning & Scale

- **Chunk size:** ~80,000 tokens (above 100,000 tokens, Haiku 5.5 pricing jumps 5×).
- **Splitting:** Long PDFs are split between pages, preferring chapter boundaries when detected, with a 1-page overlap so cross-page items remain intact.
- **Deduplication:** Identical files are stored once by content hash.
- **Verification:** `agents.py verify` confirmed 100% coverage on the test archive (2,032 documents, 15,616 PDF pages, 286,284 spreadsheet cells, 766 subagents, 0 missing).

## Cost & Latency Estimates

On a 360-document subset (16.9M tokens, 228 subagents with sharp images enabled):

| Backend | Load (list price) | One round (list price) | Keep warm / hour | Notes |
|---|---|---|---|---|
| `haiku-api` | $3.38 | ~$0.20–$0.35 | $0.17 | 8–9 min initial load at 2M tok/min; ~0.6 s local overhead per round |
| `ember-*` (Meta) | $1.18 | ~$0.05–$0.09 | Provider-managed | Max 50 pages/images per request |

Against a simulated 1.0 s backend, a 228-agent round completed in **1.6 s** with contents and HTTP connections kept warm (down from 10.3 s cold).

## Model Comparison (Real Key, 2026-12-27)

15 subagents, 41 questions with known answers (plus 38 repeated 5× to their holders = 190 repeats):

| Metric | `ember-minimal` | `ember-low` | `ember-high` | `listen` (minimal → high) |
|---|---|---|---|---|
| Right (41 questions) | 40 | 41 | 41 | 40 |
| Right (190 repeats) | 175 | 187 | 190 | 189 |
| Reply latency, median (s) | 1.7 | 1.9 | 2.4 | 1.9 |
| Output tokens on `NO` | 84 | 226 | 503 | 79 |

## Listen-First Mode

With `"listen": true` (`haiku-listen`, `haiku-api-listen`, `ember-listen`), every agent first replies only `YES` or `NO` so fewer tokens are spent on irrelevant chunks; only agents replying `YES` run the full fact-extraction turn.

- For Claude, thinking remains off in both turns because toggling thinking invalidates the prompt cache.
- For Ember, `listen` gains little over single-turn `ember-low` because switching effort levels loads the files into a separate cache.

## Drawings & Hard-to-Read Pages

Large drawings shrunk by a model API often become illegible. `see.py` detects dense/large/garbled PDF pages and renders them as sharp WebP images (whole page + overlapping enlarged tiles).

Measured with Haiku 5.5 (low effort), without hints in the question:

| Test | As raw PDF | As sharp images |
|---|---|---|
| 23 values from 3 large sheets (×3 runs) | 0 / 69 | **63 / 69** |
| 20 values from the same sheets (mixed agents) | not run | **18 / 20** |
| Area value on a multi-plan page | 1 / 4 | **5 / 5** |

On the 360-document subset, 356 of 2,842 pages triggered sharp image rendering (raising total tokens from 12.2M to 16.9M and subagents from 161 to 228).

## Converted Text vs. Original Files

`"agents_hold": "converted text"` trades native PDF/Excel layout for ~20% fewer tokens. On 23 table-heavy pages:

- Raw PDF: 83 / 87 cells right (74,300 tokens)
- Page images: 84 / 87 cells right (48,900 tokens)
- Extracted text: 79 / 87 cells right (37,700 tokens)

With cell-addressed spreadsheets (`r101: ... | F: 61.985`), Haiku 5.5 medium achieved **40 / 40** column selections (vs. 34–35 without addresses).

## Known Limitations

- **Symbol counting on drawings** is unreliable across runs; verify counts visually.
- **False `NO` replies** can occur on terse labels; for critical facts, re-ask with alternative wording or use `--wide`.
- **CAD/BIM binaries** (`.dwg`, `.rvt`, `.ifc`, `.nwd`, `.mpp`) are indexed by filename only.
