# Security Policy

## Reporting a Vulnerability

If you discover a security vulnerability in **extended-context**, please open a private security advisory on GitHub rather than filing a public issue.

## Data Handling & API Keys

- **Never put API keys in `config.json` or commit them to git.** Backends read keys from environment variables (`PIECE_API_KEY`, `MODEL_API_KEY`, or whatever you configure in `key_env`).
- **Cloud storage of documents:** When using API backends (`claude-api` or `responses-api`), project documents are uploaded to the provider's Files API and remain stored there until `files_days` (default `30`) elapses or you run:
  ```bash
  python agents.py delete-uploads
  ```
- **Local-only option:** Use the `openai-compatible` backend with a local server (e.g., Ollama, vLLM) to keep all documents on your machine.
- **Spreadsheet code execution:** `program.py` runs model-generated Python using a `sys.addaudithook` guard that restricts file reads to the agent's own spreadsheets and blocks network/subprocess modules. Treat this as a safety guard against mistakes and accidental prompt injection, not a hardened sandbox against a determined attacker.
