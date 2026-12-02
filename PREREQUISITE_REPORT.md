# Phase 0: Prerequisite Report. Snowflake AI Engineering Copilot

Date: 2026-11-30 | Platform: Windows 11 Pro (10.0.26200) | Shell: PowerShell 5.1

## Executive Summary

The environment is **ready for Phase 1 with minor gaps**. Python 3.12.10, a project-local `.venv` (active), Git, Claude Code CLI, VS Code and the Snowflake connector are all present. No blocking issues were found.

Gaps to resolve before or early in Phase 1:
1. The project folder is **not a Git repository** (`git init` needed).
2. There is **no dependency manifest** (`requirements.txt` or `pyproject.toml`) and no `.gitignore`.
3. Some likely-needed libraries are missing (pydantic, PyYAML, rich/typer, Snowpark). Each is optional, depending on design.
4. Snowflake CLI (`snow`) is not installed. It is optional.

No secrets were read or printed. Environment variables were listed by name only.

## 1. Available Components

| Component | Status | Detail |
|---|---|---|
| Python | OK | 3.12.10 (also installed system-wide: 3.12 and 3.11 under `C:\Program Files`) |
| Virtual environment | OK | `.venv` in project root, currently active (`VIRTUAL_ENV` set); pip 26.3 |
| Git | OK | 2.52.0.windows.1; `user.name` and `user.email` are configured |
| Claude Code CLI | OK | 2.1.326 at `~\.local\bin\claude.exe` (Enterprise login, no API key used) |
| VS Code | OK | `code` on PATH |
| Node / npm | OK | v26.13.1 / 11.20.0 (not required by the project) |
| Snowflake connector | OK | `snowflake-connector-python` 5.2.0 imports successfully |
| Snowflake VS Code extension | Likely | `SNOWFLAKE_SNOWPARK_VSC_QUERY_HISTORY_DIR` is set, and `~\.snowflake` exists (contents not inspected) |
| pandas / pyarrow / numpy | OK | 3.1.1 / 26.0.1 / 2.5.5 |
| sqlglot | OK | 30.35.0 (SQL parsing; useful for the copilot) |
| pytest | OK | 9.2.0 |
| python-dotenv | OK | 1.2.4 |
| requests, click, cryptography | OK | 2.34.2 / 8.5.1 / 50.0.2 (cryptography supports key-pair auth) |
| streamlit | OK | 1.67.0 (possible UI) |
| PowerShell execution policy | OK | Machine policy `RemoteSigned`; process scope `Bypass`; venv activation works |

## 2. Missing Components

| Component | Severity | Note |
|---|---|---|
| Git repository | Medium | Project folder is not a repo |
| `requirements.txt` / `pyproject.toml` | Medium | No pinned dependency manifest |
| `.gitignore` | Medium | Needed to keep `.venv`, `.env` and credentials out of Git |
| `.env.example` (config template) | Low | For non-secret Snowflake settings |
| `snowflake-snowpark-python` | Optional | Only if Snowpark or Cortex APIs are used |
| `pydantic` | Optional | Config and schema validation |
| `PyYAML` | Optional | YAML config |
| `rich` / `typer` | Optional | CLI UX |
| `ruff` (or black) | Optional | Linting and formatting |
| Snowflake CLI (`snow`) | Optional | Convenience only; the connector is sufficient |
| Snowflake connectivity test | Not performed | Credentials were deliberately not touched; confirm the trial account works in Phase 1 |

## 3. Installation Commands

Run from the project root with `.venv` active. Everything installs into `.venv` only, with no global changes. Install only what the design needs.

```powershell
# Activate the venv (skip if the prompt already shows (.venv))
.\.venv\Scripts\Activate.ps1

# Initialize Git (project is not yet a repo)
git init

# Optional libraries (choose as needed)
python -m pip install pydantic pyyaml rich typer
python -m pip install ruff
python -m pip install "snowflake-snowpark-python"      # only if Snowpark or Cortex is required
python -m pip install snowflake-cli                    # optional CLI

# Freeze the manifest once the dependency set is settled
python -m pip freeze > requirements.txt
```

Suggested `.gitignore` starter (create it before the first commit):

```
.venv/
.env
*.pem
*.p8
__pycache__/
.pytest_cache/
.claude/settings.local.json
```

## 4. Verification Commands

```powershell
python --version                       # expect 3.12.x
python -c "import sys; print(sys.prefix != sys.base_prefix)"   # True = venv active
git --version; git rev-parse --is-inside-work-tree
claude --version
python -c "import snowflake.connector as c; print(c.__version__)"
python -c "import pandas, pyarrow, sqlglot, pytest, dotenv; print('deps OK')"
python -m pip check                    # dependency conflicts
python -m pytest --version
```

Snowflake connectivity (Phase 1; credentials are read from your own config or `.env`, never pasted into chat):

```powershell
python -c "import snowflake.connector as c, os; con=c.connect(connection_name='default'); print(con.cursor().execute('select current_version()').fetchone()); con.close()"
```

This assumes a `[connections.default]` entry in `~\.snowflake\connections.toml`. Adjust the name if different.

## 5. Known Limitations and Risks

1. **OneDrive-synced project path.** The folder lives under `OneDrive - Capgemini`. Syncing a `.venv` (thousands of files) and `.git` can cause slow sync, file locks and corruption. **Recommendation:** exclude `.venv` from sync, or move the project and venv to a non-synced path such as `C:\dev\...`. Moving a venv breaks its hard-coded paths, so recreate it afterwards.
2. **Venv path shows mixed separators** (`...Copilot\.venv/Scripts\python.exe`). This is cosmetic, but note it if scripts compare paths.
3. **No LLM API.** With no Anthropic API key and no paid LLM APIs, the copilot cannot call an LLM at runtime from Python. Claude Code (Enterprise login) is an interactive development tool, not a programmatic backend. Runtime AI features need one of: Snowflake Cortex functions (subject to trial availability, region and credits), a local or open-source model, or a rule-based design. Decide this in Phase 1. **Do not assume** the trial account has Cortex access. Verify it.
4. **Snowflake trial constraints.** Trial credits and expiry limit usage. Some features (Cortex, certain regions, network policies) may be unavailable. Confirm the account's edition, region and remaining credits.
5. **Capgemini data policy.** Use synthetic or sample data only. Flag any client or regulated data (GDPR and similar) to the Data Privacy Officer before it enters the project.
6. **Credentials.** Use key-pair auth or `connections.toml` with restricted file permissions. Never commit secrets, and never paste them into chat. Claude Code attached to the folder can read files in it, so keep secrets outside the project directory.
7. **Package versions.** Several installed versions are very recent (for example pandas 3.x, numpy 2.x). Pin versions in `requirements.txt` to avoid surprises when reproducing the environment.
8. **Not verified.** Snowflake login, network and proxy access to Snowflake endpoints, and the `~\.snowflake` contents were not tested.

## Status

Phase 0 complete. No application development was started, and no files other than this report were created. No installations or global changes were made.
