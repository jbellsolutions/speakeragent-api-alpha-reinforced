# GEMINI.md — Gemini/Google AI Context

## Project Overview
SpeakerAgent.AI API — Python/FastAPI backend for AI-powered speaker lead discovery.

## Key Constraints
- All Airtable formulas MUST use `_safe()` escaping (see `src/api/airtable.py`)
- External API calls MUST use `@retry` decorators from tenacity
- Airtable requests MUST call `_rate_limit()` first
- Verifier errors MUST flag leads, never silently approve

## Architecture
- Entry: `src/api/dashboard_api.py` (FastAPI)
- Scout pipeline: `src/agent/scout.py` → scoring → verification → pitch → push
- Database: Airtable REST API (not ORM)
- Auth: X-API-Key header
- Deploy: Railway

## File Structure
```
src/
  agent/   — AI agents (scout, scoring, pitch, verifier)
  api/     — FastAPI endpoints (dashboard, persona, stripe, admin)
config/    — Settings and speaker schemas
tests/     — pytest test suite
skills/    — SKILL.md definitions
```
