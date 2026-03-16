"""Scoring engine for podcast leads.

Uses Claude for intelligent topic matching and scoring,
then applies weighted formula to produce 0-100 score + triage color.
"""

import json
import logging
from typing import Optional

import anthropic

from src.agent.scoring import classify_triage

logger = logging.getLogger(__name__)


def score_podcast_with_claude(
    podcast: dict,
    profile: dict,
    api_key: str,
    model: str = 'claude-sonnet-4-20250514'
) -> Optional[dict]:
    """Use Claude to intelligently score a podcast match.

    Args:
        podcast: Podcast data dict with keys like podcast_name, description,
                 categories, episode_count, last_update, etc.
        profile: Speaker profile dict.
        api_key: Claude API key.
        model: Claude model to use.

    Returns dict with:
        match_score (int 0-100),
        triage (str RED/YELLOW/GREEN),
        best_topic (str),
        best_topic_confidence (float 0-1),
        podcast_type (str),
        reach_estimate (str),
        scores_breakdown (dict of 6 criteria)
    """
    topics_str = json.dumps(profile.get('topics', []), indent=2)
    description = (podcast.get('description') or '')[:1500]
    podcast_name = podcast.get('podcast_name', 'Unknown Podcast')
    categories = podcast.get('categories', [])
    if isinstance(categories, list):
        categories_str = ', '.join(str(c) for c in categories)
    else:
        categories_str = str(categories)

    prompt = f"""You are an expert at matching professional speakers to podcast guest opportunities.

SPEAKER PROFILE:
- Name: {profile.get('full_name')}
- Credentials: {profile.get('credentials')}
- Title: {profile.get('professional_title')}
- Years Experience: {profile.get('years_experience')}
- Book: {profile.get('book_title')}
- Target Industries: {', '.join(profile.get('target_industries', []))}
- Target Geography: {profile.get('target_geography')}

SPEAKER TOPICS:
{topics_str}

PODCAST TO EVALUATE:
Name: {podcast_name}
Description: {description}
Categories: {categories_str}
Episode Count: {podcast.get('episode_count', 'Unknown')}
Last Episode: {podcast.get('last_update') or podcast.get('last_episode_date', 'Unknown')}
Website: {podcast.get('website_url', '')}
Language: {podcast.get('language', 'en')}
Listen Score: {podcast.get('listen_score', 'N/A')}/100 (popularity metric, 100=top global podcast)
Listen Score Rank: {podcast.get('listen_score_rank', 'N/A')} (e.g. "0.5%" means top 0.5% globally)

EVALUATE this podcast on 6 criteria, each scored 0-10:

1. TOPIC_ALIGNMENT (weight 30%): How well does this podcast's theme/niche match one of the speaker's topics? 10 = exact topic match, 5 = tangentially related, 0 = no connection.
2. AUDIENCE_OVERLAP (weight 20%): Does the podcast's audience match the speaker's target demographic/industry? 10 = exact audience match, 5 = partial overlap, 0 = completely different audience.
3. PODCAST_REACH (weight 15%): Signals of audience size. If a Listen Score is provided, use it directly (score 70+ = 9-10, 50-69 = 7-8, 30-49 = 5-6, under 30 = 2-4). Otherwise estimate from episode count: 10 = established show (200+ episodes), 7 = growing show (50-200), 3 = new show (<50), 0 = inactive/dead.
4. GUEST_FORMAT (weight 10%): Does this podcast invite guests? Is it interview-style? 10 = clearly interviews guests regularly, 5 = sometimes has guests, 0 = solo/narrative format unlikely to have guests.
5. RECENCY (weight 10%): Is the podcast actively publishing? 10 = last episode within 30 days, 7 = within 90 days, 3 = within 1 year, 0 = 1+ year inactive.
6. CREDIBILITY (weight 15%): Professional production, reputable host, associated with known organization? 10 = top-tier/well-known, 5 = professional but niche, 0 = amateur/low quality.

Also determine:
- BEST_TOPIC: Which of the speaker's topics is the best fit for this podcast? Return the EXACT topic title.
- BEST_TOPIC_CONFIDENCE: 0.0 to 1.0
- PODCAST_TYPE: One of: interview, solo, panel, narrative, mixed
- REACH_ESTIMATE: One of: "Small (<1K listeners)", "Medium (1K-10K listeners)", "Large (10K-50K listeners)", "Major (50K+ listeners)"

Return ONLY valid JSON (no markdown, no explanation):
{{
  "topic_alignment": <0-10>,
  "audience_overlap": <0-10>,
  "podcast_reach": <0-10>,
  "guest_format": <0-10>,
  "recency": <0-10>,
  "credibility": <0-10>,
  "best_topic": "<exact topic title>",
  "best_topic_confidence": <0.0-1.0>,
  "podcast_type": "<type>",
  "reach_estimate": "<estimate>"
}}"""

    try:
        client = anthropic.Anthropic(api_key=api_key)
        response = client.messages.create(
            model=model,
            max_tokens=300,
            messages=[{'role': 'user', 'content': prompt}]
        )
        raw = response.content[0].text.strip()

        # Parse JSON — handle potential markdown wrapping
        if raw.startswith('```'):
            raw = raw.split('\n', 1)[1]
            raw = raw.rsplit('```', 1)[0]
        scores = json.loads(raw)

        # Calculate weighted score
        topic = scores.get('topic_alignment', 0)
        audience = scores.get('audience_overlap', 0)
        reach = scores.get('podcast_reach', 0)
        guest = scores.get('guest_format', 0)
        recency = scores.get('recency', 0)
        credibility = scores.get('credibility', 0)

        match_score = round(
            (topic * 0.30 + audience * 0.20 + reach * 0.15 +
             guest * 0.10 + recency * 0.10 + credibility * 0.15) * 10
        )
        match_score = max(0, min(100, match_score))

        return {
            'match_score': match_score,
            'triage': classify_triage(match_score),
            'best_topic': scores.get('best_topic', ''),
            'best_topic_confidence': scores.get('best_topic_confidence', 0),
            'podcast_type': scores.get('podcast_type', 'mixed'),
            'reach_estimate': scores.get('reach_estimate', 'Unknown'),
            'scores_breakdown': {
                'topic_alignment': topic,
                'audience_overlap': audience,
                'podcast_reach': reach,
                'guest_format': guest,
                'recency': recency,
                'credibility': credibility,
            }
        }
    except json.JSONDecodeError as e:
        logger.error(f"Failed to parse Claude podcast scoring response: {e}\nRaw: {raw}")
        return _fallback_podcast_score(podcast, profile)
    except Exception as e:
        logger.error(f"Claude podcast scoring failed: {e}")
        return _fallback_podcast_score(podcast, profile)


def _fallback_podcast_score(podcast: dict, profile: dict) -> dict:
    """Basic keyword-based fallback when Claude is unavailable."""
    text = (
        (podcast.get('description') or '') + ' ' +
        (podcast.get('podcast_name') or '')
    ).lower()

    # Topic score
    topic_score = 0
    best_topic = ''
    for t in profile.get('topics', []):
        topic_name = t.get('topic', '') if isinstance(t, dict) else str(t)
        keywords = topic_name.lower().split()
        matches = sum(1 for kw in keywords if kw in text)
        ratio = matches / max(len(keywords), 1)
        if ratio > topic_score / 10:
            topic_score = min(10, round(ratio * 10))
            best_topic = topic_name

    # Use Listen Score if available, otherwise episode count as reach proxy
    listen_score = podcast.get('listen_score', 0) or 0
    ep_count = podcast.get('episode_count', 0) or 0
    if listen_score >= 70:
        reach_score = 9
    elif listen_score >= 50:
        reach_score = 7
    elif listen_score >= 30:
        reach_score = 5
    elif listen_score > 0:
        reach_score = 3
    elif ep_count >= 200:
        reach_score = 8
    elif ep_count >= 50:
        reach_score = 6
    elif ep_count >= 10:
        reach_score = 4
    else:
        reach_score = 2

    audience_score = 5  # Unknown
    guest_score = 7  # Assume most podcasts accept guests
    recency_score = 5  # Unknown
    credibility_score = 5  # Unknown

    match_score = round(
        (topic_score * 0.30 + audience_score * 0.20 + reach_score * 0.15 +
         guest_score * 0.10 + recency_score * 0.10 + credibility_score * 0.15) * 10
    )
    match_score = max(0, min(100, match_score))

    reach_estimate = 'Unknown'
    if listen_score >= 70:
        reach_estimate = 'Major (50K+ listeners)'
    elif listen_score >= 50:
        reach_estimate = 'Large (10K-50K listeners)'
    elif listen_score >= 30:
        reach_estimate = 'Medium (1K-10K listeners)'
    elif listen_score > 0:
        reach_estimate = 'Small (<1K listeners)'
    elif ep_count >= 200:
        reach_estimate = 'Large (10K-50K listeners)'
    elif ep_count >= 50:
        reach_estimate = 'Medium (1K-10K listeners)'
    else:
        reach_estimate = 'Small (<1K listeners)'

    return {
        'match_score': match_score,
        'triage': classify_triage(match_score),
        'best_topic': best_topic,
        'best_topic_confidence': 0.3,
        'podcast_type': 'mixed',
        'reach_estimate': reach_estimate,
        'scores_breakdown': {
            'topic_alignment': topic_score,
            'audience_overlap': audience_score,
            'podcast_reach': reach_score,
            'guest_format': guest_score,
            'recency': recency_score,
            'credibility': credibility_score,
        }
    }
