# Alpha Remediation Roadmap

```
================================================================
PRE-ALPHA REMEDIATION ROADMAP
================================================================
Repo:    speakeragent-api (scrum-78-before-alpha)
Date:    2026-04-01
Based on: AGI-1 Audit (39/250) + Council Critique (32/50)
================================================================
```

## Executive Summary

The Speaker Agent API has a **solid foundation** (council score 32/50) with well-defined agent boundaries, innovative features, and working end-to-end pipeline. However, it scores **39/250** on AGI-1 due to missing documentation, no AI-agent scaffolding, and zero self-healing infrastructure.

More critically, the deep architecture analysis uncovered **1 critical security vulnerability** (formula injection), **3 high-severity reliability issues** (no rate limiting, no retry, verifier fail-open), and **2 race conditions** that will cause data integrity problems at alpha scale.

---

## Tier 1: MUST FIX Before Alpha (Security + Reliability)

These are **blocking issues** that will cause failures or vulnerabilities in production.

### 1.1 Airtable Formula Injection (CRITICAL)
- **File:** `src/api/airtable.py` lines 159, 291, 361
- **Problem:** User-controlled values interpolated directly into Airtable formulas
- **Fix:** Escape all single quotes in user input before formula interpolation. Create a `_safe_formula_value(val)` helper that replaces `'` with `\\'` and use it everywhere.
- **Pattern:** Already correctly done in `lead_exists()` at line 92-96 — replicate this pattern to all other queries.

### 1.2 Verifier Fail-Open (HIGH)
- **File:** `src/agent/verifier.py` lines 282-285
- **Problem:** Any error causes the lead to be marked "Approved" instead of "Flagged"
- **Fix:** Change the except block to return `{"status": "Flagged", "notes": "Verification error — manual review required"}`

### 1.3 Claude API Rate Limiting (HIGH)
- **Problem:** 5 workers x 7+ Claude calls/lead = 35+ concurrent requests with no throttling
- **Fix:** Add a `threading.Semaphore(10)` to limit concurrent Claude API calls. Wrap all `anthropic.Anthropic().messages.create()` calls with the semaphore.
- **Alternative:** Add `tenacity` to requirements.txt and use `@retry(wait=wait_exponential(min=1, max=60), stop=stop_after_attempt(3))` on all Claude calls.

### 1.4 Airtable Rate Limiting (HIGH)
- **Problem:** 5 workers can exceed Airtable's 5 req/sec per base limit
- **Fix:** Add a rate limiter to AirtableAPI. Simple approach: `threading.Semaphore(4)` on all API methods + `time.sleep(0.2)` between calls.

### 1.5 Retry Logic on External Calls (HIGH)
- **Files:** `scoring.py`, `pitch.py`, `verifier.py`, `scraper.py`, `airtable.py`
- **Problem:** Any API failure silently skips the lead with no retry
- **Fix:** Add `tenacity` retry decorator with exponential backoff to all external API calls. Start with 3 retries, 1s initial wait.

### 1.6 Race Condition on Dedup (MEDIUM)
- **File:** `scout.py:175` + `airtable.py:92`
- **Problem:** Check-then-push is not atomic; two threads can push same lead
- **Fix:** Add a `threading.Lock()` per (speaker_id, conference_name) pair. Or use Airtable's upsert API with a unique key if available.

---

## Tier 2: SHOULD FIX Before Alpha (Core Documentation + Quality)

These bring the repo to baseline professionalism for developer handoff.

### 2.1 Create README.md (+4 G-Stack)
- Project overview, setup instructions, how to run locally, API endpoints summary
- Reference `.env.example` for configuration

### 2.2 Create CLAUDE.md (+13 AI-Ready)
- Session checklist for AI agents working in this repo
- Constraints: NEVER commit .env, ALWAYS run tests before push, MUST use formula escaping
- Architecture overview for AI context

### 2.3 Create ARCHITECTURE.md (+4 G-Stack, +5 AI-Ready)
- System diagrams (already exist in the local `claude-code-build/ARCHITECTURE.md` — adapt for this repo)
- Data flow, external dependencies, deployment topology

### 2.4 Add pytest to requirements.txt (+5 Verification)
- Add `pytest>=7.0.0` and `pytest-asyncio>=0.21.0` to requirements.txt
- Ensure existing tests pass

### 2.5 Add Linter Config (+5 G-Stack, +5 AI-Ready)
- Create `pyproject.toml` with ruff configuration
- Add `ruff>=0.1.0` to requirements.txt (dev dependency)

### 2.6 Add GitHub Actions CI/CD (+5 G-Stack, +5 AI-Ready)
- Create `.github/workflows/ci.yml` with: lint, test, security scan
- Trigger on push and PR

### 2.7 CORS Tightening (MEDIUM Security)
- **File:** `dashboard_api.py:685-691`
- **Fix:** Change `allow_methods=["*"]` to `allow_methods=["GET", "POST", "PUT", "DELETE"]` and `allow_headers=["*"]` to explicit list

### 2.8 Dev Mode Auth Bypass (MEDIUM Security)
- **File:** `deps.py:29-35`
- **Fix:** In production, NEVER skip auth. Only bypass in explicit `ENVIRONMENT=development` mode.

---

## Tier 3: NICE TO HAVE Post-Alpha (Framework Compliance + Self-Healing)

### 3.1 Create Scout SKILL.md (+25 Skill Quality)
- YAML frontmatter, Iron Law, 8 phases, stop conditions, completion states

### 3.2 Create ETHOS.md, VERSION, CHANGELOG.md, TODOS.md (+13 G-Stack)
- Standard project documentation files

### 3.3 Add Pre-commit Hooks (+5 G-Stack)
- `.pre-commit-config.yaml` with ruff, secret scanning

### 3.4 Install Self-Healing Infrastructure (+20 Self-Healing)
- Create `.claude/healing/patterns.json`
- Create `.claude/healing/observations.json`
- Wire hooks to healing system

### 3.5 Install Learning Infrastructure (+20 Learning)
- Create `.claude/learning/insights.json`
- Create `.claude/learning/experiments.json`
- Create feedback loop from lead status changes -> scoring weight adjustment

### 3.6 Connect to Genome (+10 Genome)
- Link to `~/.claude/agi-1-genome/`
- Run genome sync

### 3.7 Add Monitoring/Alerting
- Track error rates per external service
- Alert on Claude API failures
- Alert on Airtable rate limiting
- Alert on scout run failures

---

## Projected Score Progression

| Phase | G-Stack | AI-Ready | Self-Heal | Combined | Council |
|-------|---------|----------|-----------|----------|---------|
| **Current** | 30/100 | 9/100 | 0/50 | **39/250** | **32/50** |
| After Tier 1 | 30/100 | 9/100 | 0/50 | **39/250** | **42/50** |
| After Tier 2 | 53/100 | 42/100 | 0/50 | **95/250** | **44/50** |
| After Tier 3 | 83/100 | 76/100 | 40/50 | **199/250** | **46/50** |

Note: Tier 1 focuses on security/reliability (improves Council score, not AGI-1). Tier 2 adds documentation/tooling (improves AGI-1 score). Tier 3 adds framework compliance (full AGI-1 score).

---

## Implementation Priority Order

For the developer, execute in this order:

```
WEEK 1 — Security & Reliability (Tier 1)
  Day 1: Fix formula injection (airtable.py) — 30 min
  Day 1: Fix verifier fail-open (verifier.py) — 10 min
  Day 2: Add tenacity retry + rate limiting — 2 hrs
  Day 3: Fix race conditions (dedup lock) — 1 hr
  Day 3: Tighten CORS + auth bypass — 30 min

WEEK 2 — Documentation & Quality (Tier 2)
  Day 1: Create README.md, ARCHITECTURE.md — 2 hrs
  Day 1: Create CLAUDE.md — 1 hr
  Day 2: Add pytest to deps, verify tests pass — 1 hr
  Day 2: Add ruff linter config — 30 min
  Day 3: Add GitHub Actions CI/CD — 1 hr

WEEK 3+ — Framework Compliance (Tier 3)
  Create SKILL.md, ETHOS.md, VERSION, CHANGELOG.md
  Add pre-commit hooks
  Install self-healing/learning infrastructure
  Connect to genome
  Add monitoring/alerting
```

---

## Files Modified/Created Summary

### Tier 1 (Modified)
- `src/api/airtable.py` — add `_safe_formula_value()`, apply to all queries
- `src/agent/verifier.py` — change fail-open to fail-flagged
- `src/agent/scout.py` — add rate limiting semaphores
- `src/agent/scoring.py` — add retry decorator
- `src/agent/pitch.py` — add retry decorator
- `requirements.txt` — add `tenacity>=8.0.0`

### Tier 2 (Created)
- `README.md`
- `CLAUDE.md`
- `ARCHITECTURE.md`
- `pyproject.toml` (ruff config)
- `.github/workflows/ci.yml`

### Tier 2 (Modified)
- `requirements.txt` — add pytest, ruff
- `src/api/dashboard_api.py` — tighten CORS
- `src/api/deps.py` — fix auth bypass logic

### Tier 3 (Created)
- `skills/scout/SKILL.md`
- `ETHOS.md`, `VERSION`, `CHANGELOG.md`, `TODOS.md`
- `.pre-commit-config.yaml`
- `.claude/healing/patterns.json`
- `.claude/healing/observations.json`
- `.claude/learning/insights.json`
- `.claude/learning/experiments.json`
