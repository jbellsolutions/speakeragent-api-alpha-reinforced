# SpeakerAgent.AI API

AI-powered lead discovery platform for professional speakers. Finds conferences and podcasts, scores them for relevance, generates personalized pitches, and manages the full pipeline from discovery to outreach.

## Tech Stack

- **Language:** Python 3.11
- **Framework:** FastAPI
- **AI:** Anthropic Claude API
- **Database:** Airtable (REST API)
- **Billing:** Stripe
- **Deployment:** Railway

## Setup

```bash
# Clone the repository
git clone <repo-url>
cd speakeragent-api

# Create and activate virtual environment
python3.11 -m venv venv
source venv/bin/activate

# Install dependencies
pip install -r requirements.txt

# Configure environment
cp .env.example .env
# Edit .env with your API keys and configuration
```

## Running Locally

```bash
uvicorn src.api.dashboard_api:app --reload
```

The API will be available at `http://localhost:8000`. Interactive docs at `http://localhost:8000/docs`.

## API Endpoints

| Group | Endpoints | Description |
|-------|-----------|-------------|
| **Health** | `GET /health` | Service health check |
| **Leads** | `GET /leads`, `PATCH /leads/{id}` | Lead management and status updates |
| **Speakers** | `GET /speakers`, `POST /speakers` | Speaker profile CRUD |
| **Scout** | `POST /scout/run`, `GET /scout/status` | Trigger and monitor lead discovery pipeline |
| **Admin** | `GET /admin/stats`, `POST /admin/...` | Administrative operations |
| **Stripe** | `POST /stripe/webhook`, `POST /stripe/checkout` | Billing and subscription management |
| **Podcasts** | `GET /podcasts`, `POST /podcasts/scout` | Podcast lead discovery |

## Running Tests

```bash
pytest tests/ -v
```

## Linting

```bash
ruff check src/
```

## Deployment

Deployed on Railway using the included `Procfile` and `railway.toml`.

```
# Procfile
web: uvicorn src.api.dashboard_api:app --host 0.0.0.0 --port $PORT
```

## Environment Variables

See `.env.example` for the full list of required environment variables including:

- `ANTHROPIC_API_KEY` - Claude API key
- `AIRTABLE_API_KEY` - Airtable personal access token
- `AIRTABLE_BASE_ID` - Airtable base identifier
- `STRIPE_SECRET_KEY` - Stripe secret key
- `STRIPE_WEBHOOK_SECRET` - Stripe webhook signing secret
- `API_KEY` - Internal API authentication key
- `CORS_ORIGINS` - Comma-separated allowed origins

## License

Proprietary. All rights reserved.
