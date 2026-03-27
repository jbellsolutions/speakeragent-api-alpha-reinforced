"""Deep context enricher — pre-Scout agent.

Extracts non-obvious background signals from a speaker profile before
query generation, giving Scout richer angles to search against.
"""

import json
import logging
import os

import anthropic

from src.agent.scraper import scrape_page

logger = logging.getLogger(__name__)

_PROMPT_TEMPLATE = """You are analyzing a speaker's profile to extract non-obvious background signals that could help find matching podcast/conference opportunities.

Given this profile context:
{context_text}

Extract up to 8 specific, non-obvious background insights that go beyond their main speaking topics.
Focus on: past careers, military/government service, geographic ties, life transitions, hobbies/sports, academic disciplines, community involvement, immigrant/first-gen background, industry origins.

Return a JSON array of objects, each with:
- "signal": short description of the insight (e.g. "Served in US Navy for 10 years")
- "search_queries": list of 2-5 concise search phrases (e.g. ["navy veteran leadership podcast", "military veterans business conference", "veterans in business speaker"])
- "source": where you found it ("bio", "linkedin", "credentials", "topics", "notes")

Each search_query should be 2-5 words, suitable as a direct web search string. Include a mix of podcast and conference queries.
Only return the JSON array, no other text. If no non-obvious insights found, return []."""


def enrich_profile_context(profile: dict) -> dict:
    """Extracts non-obvious background signals from a speaker profile using Claude.

    Optionally scrapes the LinkedIn URL if present.
    Returns the original profile dict with a new 'context_insights' key added.
    Does NOT modify any existing fields.
    """
    try:
        api_key = _get_api_key()
        if not api_key:
            logger.warning("[ENRICHER] No CLAUDE_API_KEY found — skipping context enrichment")
            return profile

        context_text = _build_context_text(profile)
        if not context_text.strip():
            logger.warning("[ENRICHER] No profile context to enrich — skipping")
            return profile

        from config.settings import Settings
        model = Settings().CLAUDE_MODEL
        client = anthropic.Anthropic(api_key=api_key)
        response = client.messages.create(
            model=model,
            max_tokens=1000,
            messages=[{'role': 'user', 'content': _PROMPT_TEMPLATE.format(context_text=context_text)}]
        )
        raw = response.content[0].text.strip()

        # Handle potential markdown wrapping
        if raw.startswith('```'):
            raw = raw.split('\n', 1)[1]
            raw = raw.rsplit('```', 1)[0]

        insights = json.loads(raw)
        if not isinstance(insights, list):
            insights = []

        profile = dict(profile)
        profile['context_insights'] = insights
        logger.info(f"[ENRICHER] Extracted {len(insights)} context insights")

    except json.JSONDecodeError as e:
        logger.warning(f"[ENRICHER] Failed to parse insights JSON: {e}")
    except Exception as e:
        logger.warning(f"[ENRICHER] Context enrichment failed: {e}")

    return profile


def _build_context_text(profile: dict) -> str:
    """Assemble a text block from available profile fields, optionally with LinkedIn."""
    parts = []

    bio = profile.get('bio', '')
    if bio:
        parts.append(f"Bio:\n{bio}")

    notes = profile.get('notes', '')
    if notes:
        parts.append(f"Notes:\n{notes}")

    credentials = profile.get('credentials', '')
    if credentials:
        parts.append(f"Credentials: {credentials}")

    title = profile.get('professional_title', '')
    if title:
        parts.append(f"Professional Title: {title}")

    topics = profile.get('topics', [])
    if topics:
        topic_lines = []
        for t in topics:
            topic_title = t.get('topic', '')
            topic_desc = t.get('description', '')
            if topic_title:
                topic_lines.append(f"- {topic_title}: {topic_desc}" if topic_desc else f"- {topic_title}")
        if topic_lines:
            parts.append("Topics:\n" + "\n".join(topic_lines))

    discussion_points = profile.get('discussion_points', [])
    if discussion_points:
        parts.append("Discussion Points:\n" + "\n".join(f"- {p}" for p in discussion_points))

    years_experience = profile.get('years_experience', '')
    if years_experience:
        parts.append(f"Years Experience: {years_experience}")

    # Optionally scrape LinkedIn
    linkedin_url = profile.get('linkedin', '')
    if linkedin_url and linkedin_url.startswith('http'):
        try:
            scraped = scrape_page(linkedin_url, timeout=10)
            if scraped and scraped.get('full_text'):
                linkedin_text = scraped['full_text'][:3000]
                parts.append(f"LinkedIn Page Content:\n{linkedin_text}")
                logger.info("[ENRICHER] LinkedIn page scraped successfully")
        except Exception as e:
            logger.warning(f"[ENRICHER] LinkedIn scrape failed: {e}")

    return "\n\n".join(parts)


def _get_api_key() -> str:
    """Retrieve the Anthropic API key from environment or settings."""
    api_key = os.getenv('CLAUDE_API_KEY', '') or os.getenv('ANTHROPIC_API_KEY', '')
    if api_key:
        return api_key
    try:
        from config.settings import Settings
        return Settings().CLAUDE_API_KEY
    except Exception:
        return ''
