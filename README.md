# extended-context

[![Python 3.12+](https://img.shields.io/badge/python-3.12%2B-blue.svg)](https://www.python.org/downloads/)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)
[![CI](https://github.com/estwald11/extended-context/actions/workflows/ci.yml/badge.svg)](https://github.com/estwald11/extended-context/actions/workflows/ci.yml)

**A practical alternative to RAG for large, chaotic document archives.**

`extended-context` is an MCP server that turns an entire project folder into a **tool** for your standard AI agent. Files are split into ~80k-token pieces and assigned to cheap, cached **subagents**—so **the sum of all subagent contexts equals 100% of the project folder**, with no embeddings, summaries, or direct folder access.

Works on folders of any size. Validated on **50–100 GB of chaotic documents** (PDFs, `.p7m`, drawings, scans, Excel, Word, emails, images) using **Gemini Helium Medium** as the orchestrator and **Muse Ember 1.1 Low** as subagents; compatible with any MCP client and backend.

![How extended-context splits a project folder into cached subagent fragments](assets/architecture.svg)

## Architecture

- **Orchestrator (standard agent):** Reasons, remembers the conversation, and calls `ask` / `contents` over MCP—never sees raw folder noise.
- **Subagents (tool backend):** Hold one static ~80k-token raw slice each, run concurrently, and return only verified verbatim facts (`[#doc p.page]`) or `NO`. Pairing a capable orchestrator with cheap cached subagents keeps retrieval fast, precise, and low-cost.
- **Constant context:** Every subagent call is stateless (`[cached prefix] + [single question]`). Questions, answers, and spreadsheet outputs are discarded after each turn (verified: identical prompt token count on the 1st and 10th call).
- **Caching & keep-alive:** Uses provider-managed caches (e.g., Muse Ember `/files` + `/responses`) or 60-minute TTL caches kept warm by `agents.py hold` (pinging idle pieces at 50 min for ~1/20th of a load; auto-stops after 14 h).
- **Why API subagents:** Local CLI subscription subprocesses need ~0.16 GB RAM each—hundreds of concurrent agents hit PC RAM limits (~100 max on 32 GB, plus startup overhead). Cloud API backends run the entire pool in parallel with ~0 GB local RAM.

## Quick Start

Requires Python 3.12+ (`pip install -r requirements.txt`). Optional: Tesseract OCR for scans, OpenSSL for `.p7m`.

```bash
python agents.py setup "C:\path\to\project"
python agents.py start          # extract & split (no model calls)
python agents.py verify         # confirm 100% coverage
python agents.py load --load    # warm subagent caches
python agents.py connect "C:\path\to\agent-workspace"
```

Or register directly with any stdio MCP client:

```bash
claude mcp add extended-context -s user -- python -X utf8 "/path/to/extended-context/server.py"
```

## Backends

Set `"backend"` in `config.json` (presets in [`config.example.json`](config.example.json)):

| Backend | Provider / Kind | Key env var |
|---|---|---|
| `ember-low` *(tested)* / `minimal` / `high` | Meta `responses-api` | `MODEL_API_KEY` |
| `haiku-api` | Anthropic `claude-api` | `PIECE_API_KEY` |
| `haiku` | Local `claude-cli` (RAM-limited) | — |
| `local-example` | `openai-compatible` (Ollama, vLLM, etc.) | Optional |

> API backends upload files to the provider for up to `files_days` (default `30`); remove anytime with `python agents.py delete-uploads`.

## Docs & Tests

```bash
python -m unittest discover -s tests -v
```

- Benchmarks & design details: [`docs/benchmarks.md`](docs/benchmarks.md)
- Security & data handling: [`SECURITY.md`](SECURITY.md)
- Contributing: [`CONTRIBUTING.md`](CONTRIBUTING.md)
- License: [MIT](LICENSE)
