# Contributing to NetEase Music Studio

Thanks for your interest. The project aims to stay lightweight: the core server
uses only the Python standard library.

## Getting Started

1. Fork the repository
2. Clone your fork locally
3. Copy `.env.example` to `.env` and fill in your NetEase cookie
4. Run the server: `python3 server/mcp-server/server.py`
5. Check `GET /health`

## Development Guidelines

- Keep the core dependency-free; optional extensions may have their own deps.
- Put MCP transport and tools in `server/mcp-server/server.py`.
- Put OAuth logic in `server/mcp-server/oauth.py`; keep token signing and scope
  checks there rather than duplicating them in the handler.
- Every new tool needs a `TOOLS` entry and a `TOOL_DISPATCH` entry.
- Mark account-mutating tools in `WRITE_TOOLS` so OAuth and read-only mode gate
  them.
- Handle NetEase failures gracefully and return a structured `error`.
- Never log cookies, tokens, authorization codes or passwords.

## Adding a New Tool

1. Write the implementation function.
2. Add the tool definition to `TOOLS`.
3. Add the function to `TOOL_DISPATCH`.
4. If it mutates the account, add its name to `WRITE_TOOLS`.
5. Add a focused test under `tests/`.
6. Update `CHANGELOG.md`.

## Pull Request Process

1. Create a feature branch.
2. Make your changes.
3. Run `python3 -m unittest discover -s tests -v`.
4. Test locally with a real NetEase cookie when the change touches NetEase.
5. Submit a PR with a clear description of what changed and why.

## Code Style

- Python 3.10+
- Standard library preferred; avoid new hard dependencies in the core.
- Docstrings for public functions.
- Do not commit `.env`, cookies, tokens or generated databases.

## Reporting Issues

- Include your Python version.
- Include the error message from logs.
- Do NOT include your cookie or any credentials.

## License

By contributing, you agree that your contributions will be licensed under the MIT
License. See `NOTICE.md` for upstream attribution.
