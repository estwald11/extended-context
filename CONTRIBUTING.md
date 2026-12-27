# Contributing

Contributions are welcome!

## Development Setup

```bash
python -m venv .venv
# Windows
.venv\Scripts\activate
# macOS / Linux
source .venv/bin/activate

pip install -r requirements.txt
```

## Running Tests

Tests run without API keys, network access, or real project documents:

```bash
python -m unittest discover -s tests -v
```

## Guidelines

- Keep tests self-contained: do not commit real documents, benchmark answer files (`bench.json`, `bench_models.json`, `bench_varied.json`), `MAP*.md`, `OVERVIEW.md`, or `config.json`.
- Never commit API keys or personal emails.
- Match the concise, minimal-dependency style of the existing modules.
- Update `docs/` or `README.md` when adding user-facing options or backends.
