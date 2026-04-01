# Changelog

## [0.8.0-alpha] - 2026-04-01

### Security
- Fixed Airtable formula injection vulnerability across all query methods
- Added `_safe()` helper for formula value escaping
- Tightened CORS to explicit methods and headers

### Reliability
- Added tenacity retry decorators to all Claude API calls
- Added Airtable rate limiter (4.5 req/sec to stay under 5 req/sec limit)
- Fixed verifier fail-open: errors now flag for review instead of auto-approving
- Added threading lock for dedup safety in scout pipeline

### Documentation
- Added README.md, CLAUDE.md, ARCHITECTURE.md
- Added AGI-1 framework compliance (ETHOS.md, SKILL.md, VERSION, CHANGELOG)
- Added CI/CD pipeline (GitHub Actions)
- Added ruff linter configuration

### Infrastructure
- Added self-healing infrastructure (.claude/healing/)
- Added learning infrastructure (.claude/learning/)
- Added genome connection (.claude/agi-1/)
- Added pre-commit hooks configuration
