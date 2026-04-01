---
name: speaker-scout
version: 1.0.0
description: |
  Conference and podcast lead discovery pipeline for professional speakers.
  Searches, scrapes, scores, verifies, and pushes qualified leads to Airtable.
allowed-tools:
  - Bash
  - Read
  - Grep
  - Glob
---

# /scout -- Speaker Lead Discovery Pipeline

Discovers speaking engagement opportunities through an 8-phase pipeline.

## Iron Law

**EVERY LEAD MUST PASS SCORING AND VERIFICATION BEFORE BEING PUSHED.**
No lead reaches the speaker's dashboard without both an AI score and an AI verification check.
When verification encounters an error, the lead is FLAGGED for manual review -- never silently approved.

## Phase 1: Profile Loading
Load speaker profile from Airtable or JSON file. Extract topics, keywords, target geography, and industry preferences.

## Phase 2: Search Query Generation
Generate targeted search queries from profile. Combine topic keywords with event-type suffixes (conference, summit, symposium, etc.).

## Phase 3: Web Search
Execute queries across multiple search backends (Tavily, SerpAPI, Serper, Google). Deduplicate URLs. Rate limit between queries.

## Phase 4: Scraping
Fetch each URL and extract metadata via BeautifulSoup: title, theme, date, location, contact info, CFP status, payment info.

## Phase 5: Deduplication
Check Airtable for existing leads with same (speaker_id, conference_name). Skip duplicates. Uses threading lock for concurrent safety.

## Phase 6: AI Scoring
Send scraped data + speaker profile to Claude for multi-dimensional scoring (0-100). Classify into RED (>=65), YELLOW (35-64), GREEN (<35).

## Phase 7: AI Verification
Second Claude check validates geographic match, industry relevance, content quality, and date validity. Errors flag for review.

## Phase 8: Hook Generation + Push
Generate personalized 50-100 word pitch via Claude. Push verified lead to Airtable with all metadata.

## Stop Conditions
- Max leads reached (configurable, default 30)
- All URLs processed
- Airtable connection failure (abort run)
- Claude API key invalid (abort run)

## Completion States
- `COMPLETE` -- All phases executed, N leads pushed
- `PARTIAL` -- Some leads processed, errors on others
- `ABORTED` -- Critical failure (Airtable down, invalid API key)
