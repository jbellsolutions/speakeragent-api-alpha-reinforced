# ARCHITECTURE.md -- SpeakerAgent.AI API

## High-Level System Diagram

```
                          +-------------------+
                          |   Frontend (V0)   |
                          |  Speaker Dashboard |
                          +--------+----------+
                                   |
                                   | HTTPS (X-API-Key)
                                   v
                          +-------------------+
                          |   FastAPI Server   |
                          |  dashboard_api.py  |
                          +--------+----------+
                                   |
                  +----------------+----------------+
                  |                |                 |
                  v                v                 v
          +-------+----+  +-------+------+  +-------+------+
          | Scout Agent |  | Airtable API |  | Stripe API   |
          | (Pipeline)  |  | (Database)   |  | (Billing)    |
          +------+------+  +-------+------+  +--------------+
                 |                 |
      +----------+----------+     |
      |          |          |     |
      v          v          v     |
  +-------+ +-------+ +-------+  |
  |Claude | |Search | |Scraper|  |
  |  API  | | APIs  | |(BS4)  |  |
  +-------+ +-------+ +-------+  |
                                  |
                          +-------+------+
                          |   Airtable   |
                          |  (4 tables)  |
                          +--------------+
```

## Scout Pipeline Flow (8 Phases)

```
Phase 1: Profile Loading
    |  Load speaker profile from Airtable (topics, keywords, geography)
    v
Phase 2: Search Query Generation
    |  Generate targeted queries from profile + event-type suffixes
    v
Phase 3: Web Search
    |  Execute across Tavily, SerpAPI, Serper, Google; deduplicate URLs
    v
Phase 4: Scraping
    |  Fetch URLs, extract metadata via BeautifulSoup (title, date, CFP, etc.)
    v
Phase 5: Deduplication
    |  Check Airtable for existing (speaker_id, conference_name); skip dupes
    v
Phase 6: AI Scoring
    |  Claude scores 0-100; classify RED (>=65), YELLOW (35-64), GREEN (<35)
    v
Phase 7: AI Verification
    |  Second Claude check: geography, industry, content quality, date validity
    |  Errors -> Flagged (never auto-approved)
    v
Phase 8: Hook Generation + Push
    |  Claude generates 50-100 word pitch; push verified lead to Airtable
    v
  [DONE]
```

## API Layer

### FastAPI Endpoints (grouped by domain)

**Health**
- `GET /health` -- Service health check

**Speakers**
- `GET /speakers` -- List speaker profiles
- `POST /speakers` -- Create speaker profile
- `GET /speakers/{id}` -- Get speaker by ID
- `PATCH /speakers/{id}` -- Update speaker profile

**Leads / Conferences**
- `GET /leads` -- List leads for a speaker
- `PATCH /leads/{id}` -- Update lead status
- `GET /leads/stats` -- Lead statistics

**Scout**
- `POST /scout/run` -- Trigger scout pipeline for a speaker
- `GET /scout/status` -- Check running scout status

**Podcasts**
- `GET /podcasts` -- List podcast leads
- `POST /podcasts/scout` -- Trigger podcast discovery

**Admin**
- `GET /admin/stats` -- System-wide statistics
- `POST /admin/rescore` -- Re-score existing leads

**Stripe**
- `POST /stripe/webhook` -- Stripe webhook receiver (HMAC verified)
- `POST /stripe/checkout` -- Create checkout session

## Database Schema (Airtable)

### Speakers Table
| Field | Type | Description |
|-------|------|-------------|
| speaker_id | Autonumber | Primary key |
| name | Text | Speaker full name |
| email | Email | Contact email |
| topics | Text | Comma-separated topic keywords |
| target_geography | Text | Preferred regions |
| industry | Text | Target industries |
| tier | Select | Subscription tier |
| stripe_customer_id | Text | Stripe customer reference |

### Leads / Conferences Table
| Field | Type | Description |
|-------|------|-------------|
| lead_id | Autonumber | Primary key |
| speaker_id | Number | Foreign key to Speakers |
| conference_name | Text | Event name |
| url | URL | Event URL |
| score | Number | AI relevance score (0-100) |
| score_color | Select | RED / YELLOW / GREEN |
| status | Select | New / Contacted / Booked / Rejected |
| verification_status | Select | Approved / Flagged |
| hook | Long text | Generated pitch |
| date | Date | Event date |
| location | Text | Event location |
| cfp_status | Text | Call for proposals status |
| contact_email | Email | Organizer contact |

### Podcasts Table
| Field | Type | Description |
|-------|------|-------------|
| podcast_id | Autonumber | Primary key |
| speaker_id | Number | Foreign key to Speakers |
| podcast_name | Text | Show name |
| url | URL | Podcast URL |
| score | Number | AI relevance score |
| status | Select | Pipeline status |
| hook | Long text | Generated pitch |

### Contacts Table
| Field | Type | Description |
|-------|------|-------------|
| contact_id | Autonumber | Primary key |
| name | Text | Contact name |
| email | Email | Contact email |
| role | Text | Contact role |
| organization | Text | Associated organization |

## External Services

| Service | Purpose | Rate Limits |
|---------|---------|-------------|
| Anthropic Claude | Scoring, verification, pitch generation | Per-key limits |
| Airtable | Database (REST API) | 5 req/sec per base |
| Stripe | Billing and subscriptions | Standard limits |
| Tavily | Web search | Per-plan limits |
| SerpAPI | Google search results | Per-plan limits |
| Serper | Google search results | Per-plan limits |
| SendGrid | Outreach emails | Per-plan limits |
| PodcastIndex | Podcast discovery | Per-key limits |
| Apify | Web scraping | Per-plan limits |

## Deployment Architecture

```
+------------------+       +------------------+
|   Railway (BE)   |       |   Railway (FE)   |
|  FastAPI Server  | <---> |   V0 Dashboard   |
|  Python 3.11     |       |   Next.js        |
+--------+---------+       +------------------+
         |
         +---> Airtable (database)
         +---> Claude API (AI)
         +---> Stripe (billing)
         +---> Search APIs (discovery)
```

- Backend deployed via `Procfile` + `railway.toml`
- Frontend deployed separately on Railway
- Environment variables managed via Railway dashboard
- No persistent local storage; all state in Airtable

## Security Model

1. **API Authentication:** `X-API-Key` header validated in `src/api/deps.py`
2. **Stripe Webhooks:** HMAC signature verification using `STRIPE_WEBHOOK_SECRET`
3. **Formula Injection Prevention:** `_safe()` helper escapes all user input in Airtable formulas
4. **CORS:** Restricted to explicit origins via `CORS_ORIGINS` env var
5. **Secrets Management:** All keys in environment variables, never in code
6. **Rate Limiting:** Internal `_rate_limit()` for Airtable (4.5 req/sec)
