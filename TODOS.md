# TODOs -- SpeakerAgent.AI

## Alpha Blockers
- [ ] Verify formula escaping is applied to all new Airtable queries
- [ ] Load test with 6+ concurrent speakers
- [ ] Set up monitoring/alerting for Claude API failures
- [ ] Configure production CORS_ORIGINS to actual frontend domain

## Post-Alpha
- [ ] Add feedback loop: lead status changes -> scoring weight adjustment
- [ ] Migrate from Airtable to PostgreSQL when >10K records
- [ ] Add Redis caching layer for frequent reads
- [ ] Implement proper task queue (Celery/Redis) replacing daemon threads
- [ ] Add comprehensive API endpoint tests
