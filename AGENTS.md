# Agent Guidelines for llmodem

## Versioning Policy (Required on Every Commit)

- **Every commit must bump the patch (last) version number** (`X.Y.Z` → `X.Y.(Z+1)`), unless the user explicitly asks for a minor or major bump.
- The single source of truth in Python is `llmodem/__init__.py` (`__version__`), and packaging metadata in `pyproject.toml` (`[project].version`) must always match it identically.
- **Never hardcode version numbers elsewhere** in source code, UI templates, logs, or API payloads:
  - TUI (`llmodem/app.py`): `LlmodemApp.TITLE = f"llmodem v{__version__}"`
  - CLI (`llmodem/cli.py`): `--version` uses `__version__`
  - Daemon (`llmodem/daemon.py`): PID file, startup log, and health use `__version__`
  - Proxy (`llmodem/proxy.py`): `GET /health` includes `"version": __version__`
  - Control API & Web UI (`llmodem/control_service.py`, `llmodem/web.py`, `llmodem/webui/`): `health()["version"]` returns `__version__`, and the Web UI renders it from `/ui/health` and `/ui/api/state` (`setAppVersion`).

### Workflow Before Every `git commit`

1. Bump the patch version in both `llmodem/__init__.py` and `pyproject.toml`:
   ```bash
   python3 scripts/bump_version.py
   ```
   Verify consistency with:
   ```bash
   python3 scripts/bump_version.py --check
   ```
2. Stage the updated `llmodem/__init__.py` and `pyproject.toml` along with your changes.
3. Optional (recommended for local clones): install the tracked pre-commit hook so uncommitted version bumps are caught automatically:
   ```bash
   ./scripts/install-hooks.sh
   ```

## Running Tests

Run the test suite before committing:

```bash
.venv/bin/pytest -q
```

If running outside the `10.10.1.101` LAN where the live-park integration test cannot reach `10.10.1.101:8888`, exclude that test and report the scope:

```bash
.venv/bin/pytest -q -k "not test_p_parks_only_in_models_window_and_keeps_the_model"
```
