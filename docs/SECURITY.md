# Security and governance

Scope: the whole application (reviewed in Phase 12). Status: **Implemented** = enforced in code and covered by tests; **Partial** = enforced with a stated limit;
**Open** = not solved here.

## Checklist

| # | Area | Status | How / evidence |
|---|---|---|---|
| 1 | Credential handling | Implemented | Credentials only from `.env`/`connections.toml`; `Settings` hides the password (`repr`, `safe_dict`); prompts reject credential-like input (`SensitiveContentError`); `test_settings_never_expose_the_password` |
| 2 | Environment configuration | Implemented | `.env` is git-ignored, `.env.example` has no secrets; stale terminal variables that override `.env` are detected and explained; `COPILOT_DISABLE_DOTENV=1` for tests |
| 3 | Git secret protection | Partial | `.gitignore` covers `.env*`, `*.pem`, `*.p8`, `*.key`, outputs, audit; a test scans `src/ config/ scripts/ sql/ docs/` for assigned secrets. No pre-commit hook or CI secret scanner is installed |
| 4 | SQL injection | Implemented | DQ rules and generated SQL use validated identifiers and escaped literals; user text is never concatenated into executable SQL elsewhere; metadata queries bind values |
| 5 | SQL statement validation | Implemented | Two independent AST guards (SQLGlot), not keyword matching: `validate_sql` and `validate_read_only_sql` |
| 6 | Multiple statements | Implemented | Rejected, including comment tricks (`SELECT 1; -- x\nDROP ...`) |
| 7 | DDL/DML prevention | Implemented | DDL, DML, COPY, GRANT, USE, SET, CALL, EXECUTE, transactions and state-changing `SYSTEM$` functions are refused before a connection opens (`tests/test_phase12_security.py`, 50+ unsafe statements) |
| 8 | File upload validation | Partial | Extension allow-list, size limit, safe file names, text decoding; the log page also rejects NUL-byte (binary) content. Content is not virus-scanned |
| 9 | Prompt injection | Partial | Logs, uploads and pasted text are labelled UNTRUSTED, instruction-like text is flagged and never obeyed or executed, the response contract is re-validated. A human reading Claude's reply can still be misled |
| 10 | Log sanitization | Implemented | Credentials, tokens, JWTs, AWS keys, URL credentials, private keys and e-mail addresses are redacted (best effort) before display, export and prompts |
| 11 | Sensitive information | Partial | Sample rows are opt-in, redacted in prompts and reports, and flagged as possibly personal data. Regulated data (GDPR, PCI, HIPAA) must be reviewed by the Data Privacy Officer before real data is used |
| 12 | Query timeout | Implemented | `STATEMENT_TIMEOUT_IN_SECONDS` session parameter (60 s default) on every connection |
| 13 | Result size limits | Implemented | Row cap on every SELECT with a visible `truncated` flag; DQ samples capped at 50 rows; logs capped at 200,000 lines |
| 14 | Snowflake role permissions | Partial | `scripts/create_sandbox_role.py` creates one least-privilege role; secondary roles are disabled when a role is set. The **role is the real control**: AST checks cannot see side effects inside a user-defined function or procedure |
| 15 | Audit history | Implemented | Metadata only (operation, module, status, duration, error category); a test proves no SQL, names, secrets or log text are stored |
| 16 | Human approval controls | Implemented | Execution approval bound to the statement hash; workflow approvals need a note; a data-changing tool cannot run without one; **no tool executes DDL/DML** |
| 17 | Session handling | Open | Streamlit has no built-in login; the app is designed for a single local user. Do not expose it on a network without an authenticating reverse proxy |
| 18 | Error disclosure | Implemented | Service errors carry a category and a sanitised message; unexpected exceptions go through `safe_error` (no traceback, no paths, redacted); UI code never calls `st.exception` |

## Unresolved limitations

1. No authentication or authorisation layer in the UI (item 17).
2. Side-effecting UDFs/procedures/external functions cannot be recognised from SQL text; rely on the Snowflake role.
3. Redaction is pattern based; unknown secret formats or personal data in free text will not be caught.
4. The prompt-injection defence is detection and labelling, not prevention; a person must read replies critically.
5. No CI, pre-commit secret scanning or dependency vulnerability scanning is configured.
6. Local outputs (`outputs/`, `data/audit/`) are plain files with whatever permissions the user account gives them.
7. Workflow in-memory context (prompts, SQL) lives in the Streamlit process until it ends.

## Rules for contributors

Never weaken `tests/test_phase12_security.py`. Never add an API client, a credential field, a DDL/DML execution path or a code path that runs text found in a file, log or reply.
