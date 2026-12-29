<!-- Generated: 2026-06-30 | Updated: 2026-06-30 -->

# trainingpeaks-mcp
<!-- schema_version: 1 -->

Canonical instructions for this project, for every agent and provider.

## Purpose
Python MCP server (v2.0.0) that serves read tools to AI assistants (Claude Code/Desktop) via stdio transport. Write tools are served only on a machine where the owner ran `tp-mcp writes on`; never turn that switch on yourself. Read tools leave TrainingPeaks state unchanged; the fitness report and workout analysis tools use query POSTs. Operates entirely through TrainingPeaks' internal cookie-based API — no official API key. Cookie extracted from user's browser session is exchanged for a JWT token, which is used for all subsequent requests. Published open-source under MIT by JamsusMaximus.

## Key Files

| File | Description |
|------|-------------|
| `pyproject.toml` | Project metadata, dependencies, build config (hatchling), entry point `tp-mcp` → `tp_mcp.cli:main` |
| `README.md` | User-facing install and setup guide |
| `RESEARCH.md` | Notes on TP API reverse-engineering |
| `uv.lock` | Locked dependency manifest (uv package manager) |
| `LICENSE` | MIT licence |

## Subdirectories

| Directory | Purpose |
|-----------|---------|
| `src/` | All application source code (see `src/AGENTS.md`) |
| `tests/` | Test suite mirroring `src/tp_mcp/` structure (see `tests/AGENTS.md`) |
| `docs/` | ADRs, PRD, progress tracking, plans (see `docs/AGENTS.md`) |
| `scripts/` | Utility shell scripts |

## For AI Agents

### Working In This Directory
- `origin` is someone else's project (JamsusMaximus/trainingpeaks-mcp). Never open a pull request, issue or comment there without the owner's yes in the conversation, each time.
- Never `git add`, `git commit` or `git push` in the main checkout. Never push to `origin`. For a change the owner asked for, use a `.worktrees/` lane, push only to `fork`, then run `gh pr create --repo jara-r-k/trainingpeaks-mcp --base main`. Always pass `--repo` (owner, 2026-12-29).
- Read this whole file before any changes — the sections at the end contain critical gotchas.
- The `tp-mcp` CLI entrypoint is defined in `pyproject.toml` → `tp_mcp.cli:main`.
- Never run `uv sync` or `uv run` here: they rebuild the `.venv` the live connector runs from. Never `pip install` into that `.venv` without the owner's yes. For development, use Python ≥3.10 in a separate throwaway environment.
- ruff line-length is 120 (NOT 88) — never "fix" to 88.

### Testing Requirements
```bash
python3 -m pytest tests/ -v          # Full suite
mypy src/                             # Type checking
ruff check src/                       # Linting
```

### Common Patterns
- One domain = one file in `src/tp_mcp/tools/`.
- All tool results pass through `sanitise_result()` before reaching the MCP client.
- Coach-account multi-athlete support is injected at dispatch time via `athlete_override` context var.

## Dependencies

### External
- `mcp>=1.0.0` — MCP SDK (stdio_server, Server, Tool)
- `httpx>=0.27.0` — async HTTP client for TP API
- `keyring>=25.0.0` — system credential storage
- `cryptography>=42.0.0` — AES-256-GCM fallback storage
- `pydantic>=2.0.0` — response model validation
- `idna>=3.15` — DNS/URL utilities
- `browser-cookie3>=0.19.0` (optional extra `[browser]`) — cookie extraction

<!-- MANUAL: Any manually added notes below this line are preserved on regeneration -->

## Project rules and reference

Moved here from `CLAUDE.md` on 2026-12-20, below the MANUAL marker so regeneration keeps it. Where code or other documents cite `CLAUDE.md` (a section, or a rule or gotcha by number), they mean this file.

> **Root principles**: See ~/projects/AGENTS.md §1–4 (Think Before Coding, Simplicity First,
> Surgical Changes, Goal-Driven Execution). Apply them here — especially §3: touch only the file you need.

> **Wiki**: ~/projects/wiki/ — entity page at [[entities/trainingpeaks-mcp]].

## Tech Stack

- **Python** ≥3.10 (tested 3.10–3.14)
- **Pydantic** v2 — selective response models (`extra='ignore'`)
- **Linting**: ruff (line-length 120), mypy (py310)
- **Testing**: pytest + pytest-asyncio (asyncio_mode = "auto")

## Architecture

```
src/tp_mcp/
├── server.py          # MCP server: read tools, plus write tools behind the switch
├── write_switch.py    # Per-machine switch for the write tools (off by default)
├── cli.py             # CLI entrypoint (tp-mcp serve|auth|auth-status|writes|config)
├── auth/              # Cookie storage, token exchange, validation
│   ├── browser.py     # browser-cookie3 extraction (hardcoded .trainingpeaks.com)
│   ├── keyring.py     # System keyring storage
│   ├── encrypted.py   # AES-256-GCM fallback storage
│   ├── storage.py     # Credential retrieval chain (env → keyring → file)
│   └── validator.py   # Token validation
├── client/
│   ├── http.py        # TPClient — async httpx wrapper, token cache, rate limiting
│   ├── models.py      # Selective Pydantic models (WorkoutSummary, etc.)
│   ├── cache.py       # Response caching tiers
│   └── context.py     # Athlete ID override context manager
└── tools/             # One file per domain
    ├── __init__.py    # Re-exports all tool handlers
    ├── _validation.py # Shared Pydantic input validation
    ├── workouts.py    # tp_get_workouts, tp_create_workout, etc.
    ├── fitness.py     # tp_get_fitness
    ├── analyze.py     # tp_analyze_workout
    └── ...            # One or more handlers per file
```

**Key invariant**: one domain = one file. Create a new file only for a new domain.

## Dev Commands

```bash
pip install -e ".[dev]"           # Install with dev deps (throwaway environment only)
python3 -m pytest tests/ -v      # Run tests
mypy src/                         # Type checking
ruff check src/                   # Linting
.venv/bin/tp-mcp serve            # Start MCP server (stdio)
tp-mcp auth --from-browser chrome # Auth setup
tp-mcp auth-status                # Check auth
```

## Testing

- Tests mirror source: `tests/test_tools/test_[tool].py`
- `conftest.py` provides `mock_keyring`, fake cookie/athlete fixtures
- Auth mocked in all tests — no real TP calls in CI
- `test_server_functional.py` for integration-level server tests
- `test_benchmarks.py` for performance checks

## Success Criteria Patterns

**New MCP tool**

1. Add the async function to its domain module. Create a file only for a new domain.
2. From `src/tp_mcp/`, re-export it in `tools/__init__.py`. Add a `TOOLS` entry and `@_handler` wrapper in `server.py`.
3. Only read-only tools belong in `READ_TOOLS`. Writes require the owner’s switch. `GUARDED_ONLY_TOOLS` never reach MCP. Keep `tp_apply_training_plan` unregistered.
4. Extend the domain tests and check dispatch in `tests/test_server_functional.py`. The full suite must pass.

**Bug fix**: Reproduce with a failing test → fix → test passes → no other tests break.

**Auth change**: Verify all three storage backends still work (env, keyring, encrypted).
Verify token refresh race condition handling. Run `test_auth/` suite.

**Model change**: Update `client/models.py` → verify `extra='ignore'` still handles missing
fields → test with multiple sport types (bike, run, swim have different field shapes).

## Gotchas & Failure Modes

1. **Cookie expiry**: Browser sessions expire after ~2–4 weeks. If 401 errors appear, call
   `tp_refresh_auth` or re-run `tp-mcp auth`. The cookie is the root of all auth.
2. **Field shape varies by sport/tier**: TP API returns different fields for cycling vs running
   vs swimming, and for premium vs free accounts. Every varying field must be `Optional`.
3. **Undocumented rate limits**: ~100 req/min, 60s reset. `MIN_REQUEST_INTERVAL = 0.15s` in
   `http.py` provides basic throttling. Bulk fetches need small delays.
4. **Token refresh race**: Concurrent tool calls can both detect expired token. `TokenCache`
   class variable + lock handles this — don't bypass it.
5. **`title` vs `workoutTitle`**: List endpoint returns `title`, detail endpoint returns
   `workoutTitle`. Pydantic `field_validator` fallbacks handle the inconsistency.
6. **ruff line-length 120**: Not the root convention (88 for Black). This project uses ruff
   at 120 — match it, don't "fix" to 88.
7. **No official API**: This uses TP's internal API via cookie auth. If TP changes their
   internal endpoints, the entire server breaks. Monitor for 404s on known endpoints.
8. **Result sanitisation**: Tool results are scrubbed for auth-related keys before returning
   to Claude. Never log or return cookie/token values.
9. **Wiki raw/ safety**: This project is part of the ~/projects/ LLM Wiki. Never write to ~/projects/raw/ — that layer is human-curated and immutable. See ~/projects/AGENTS.md for the full wiki schema.

## Compact Instructions

When compacting, always preserve:
- Modified files and their paths
- Auth status (authenticated vs expired)
- Any tool additions or changes to the MCP server
- Which sport types were tested (field shape variance)
