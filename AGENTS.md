# AGENTS.md — Multi-Agent Architecture

## Agent Roster

### 1. Scout Agent (`src/agent/scout.py`)
- **Role:** Lead discovery orchestrator
- **Boundary:** Search -> Scrape -> Score -> Verify -> Hook -> Push
- **Inputs:** Speaker profile (JSON), keywords, max_leads
- **Outputs:** Scored, verified leads pushed to Airtable
- **External calls:** Google Search, Claude API (scoring, verification, hook), Airtable

### 2. Scoring Agent (`src/agent/scoring.py`)
- **Role:** Multi-dimensional lead scoring via Claude
- **Boundary:** Takes scraped data + speaker profile, returns 0-100 score + triage
- **Model:** Claude Sonnet (configurable via CLAUDE_MODEL)
- **Retry:** 3 attempts with exponential backoff (tenacity)

### 3. Verification Agent (`src/agent/verifier.py`)
- **Role:** Quality control gate — second AI check before publishing
- **Boundary:** Takes scored lead + scraped data, returns Approved/Flagged/Rejected
- **Model:** Claude Haiku (cost-efficient for binary decisions)
- **Fail mode:** FLAGGED (never silently approves on error)

### 4. Pitch Agent (`src/agent/pitch.py`)
- **Role:** Personalized hook and outreach email generation
- **Boundary:** Takes profile + conference + matched topic, returns 50-100 word hook
- **Sub-agents:** Writer -> Authenticity Checker -> Editorial (3-agent email pipeline)
- **Retry:** 3 attempts with exponential backoff

### 5. Podcast Scout Agent (`src/agent/podcast_scout.py`)
- **Role:** Podcast-specific discovery pipeline
- **Boundary:** Same phases as conference scout, adapted for podcast metadata
- **Sources:** PodcastIndex, iTunes, Listen Notes, Apify, Spotify scraper

### 6. Profile Enrichment Agent (`src/agent/profile_utils.py`)
- **Role:** Deep context extraction from speaker profiles
- **Boundary:** Takes raw profile, extracts career signals, generates search queries
- **Model:** Claude Sonnet

## Agent Communication

```
Dashboard API (FastAPI)
    ↓ triggers
Scout Agent (orchestrator)
    ├── calls → Scoring Agent (per lead)
    ├── calls → Verification Agent (per lead)
    ├── calls → Pitch Agent (per verified lead)
    └── writes → Airtable (per approved lead)
```

## Escalation Paths
- Scoring failure → lead skipped with `skipped_score_fail` counter
- Verification failure → lead FLAGGED for manual review
- Pitch failure → lead pushed without hook (empty hook field)
- Airtable failure → lead lost (logged but not retried across runs)
