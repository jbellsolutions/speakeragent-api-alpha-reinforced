# CLAUDE.md -- AI Agent Instructions for SpeakerAgent API

## Session Checklist
- [ ] Read ARCHITECTURE.md before making structural changes
- [ ] Run `pytest tests/` before committing
- [ ] Check .env.example is updated if new env vars are added
- [ ] Verify Airtable formula escaping uses `_safe()` helper

## Constraints
- NEVER commit .env files or API keys to version control
- NEVER bypass the `_safe()` formula escaping in airtable.py
- ALWAYS use the `@retry` decorator on external API calls (Claude, Airtable)
- ALWAYS use `_rate_limit()` before Airtable HTTP requests
- MUST run ruff linter before pushing: `ruff check src/`
- DO NOT modify Stripe webhook signature verification logic
- NEVER set verifier errors to "Approved" -- use "Flagged" for review

## Architecture Overview
- Entry point: `src/api/dashboard_api.py` (FastAPI app)
- Scout pipeline: `src/agent/scout.py` -> scoring.py -> pitch.py -> verifier.py
- Database: Airtable via `src/api/airtable.py` (REST API, not ORM)
- Auth: X-API-Key header via `src/api/deps.py`
- Deployment: Railway (Procfile + railway.toml)

## Key Patterns
- All Airtable formula values MUST be escaped with `_safe()` from airtable.py
- External API calls use tenacity retry decorators
- Scout pipeline uses ThreadPoolExecutor with dedup locking
- CORS restricted to configured origins only
