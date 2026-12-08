# CLAUDE.md

Guidance for Claude Code when working in this repository.

The project's architecture, commands, conventions and pitfalls are in AGENTS.md, which is shared with other coding agents:

@AGENTS.md

## Claude Code notes

- Run `python -m pytest -W error` from the project root with the `.venv` interpreter before reporting work as done, and quote the result.
- After changing a tool's inputs, outputs or description, also update the tool table and limits in `README.md`.
- To try the server from Claude Code, register it with `claude mcp add devpilot -- <abs path>/.venv/bin/python <abs path>/server.py`.
