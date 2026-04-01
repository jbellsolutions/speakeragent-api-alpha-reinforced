# Alpha Sprint Plan — SpeakerAgent.AI

## Sprint Goal
Harden the system for alpha launch with 6+ speakers.

## Completed Tasks
- [x] Fix Airtable formula injection (CRITICAL) — applied `_safe()` to all queries
- [x] Fix verifier fail-open — errors now flag instead of approve
- [x] Add retry logic with tenacity — Claude API calls retry 3x with backoff
- [x] Add Airtable rate limiting — `_rate_limit()` enforces 4.5 req/sec
- [x] Fix dedup race condition — `_dedup_lock` in scout pipeline
- [x] Tighten CORS — explicit methods and headers only
- [x] Add CI/CD pipeline — GitHub Actions lint + test
- [x] Add comprehensive documentation — README, CLAUDE.md, ARCHITECTURE.md
- [x] Add AGI-1 framework compliance — ETHOS, SKILL.md, healing/learning infra

## Remaining Tasks
- [ ] Load test with concurrent speakers
- [ ] Configure production CORS_ORIGINS
- [ ] Set up monitoring/alerting for API failures
- [ ] Add comprehensive API endpoint tests

## Definition of Done
- AGI-1 audit score >= 225/250
- All CRITICAL and HIGH security issues resolved
- CI pipeline passes on push
- Documentation complete for developer handoff
