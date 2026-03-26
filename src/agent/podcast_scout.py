"""Podcast scout orchestrator — the main podcast matching pipeline.

Ties together search (PodcastIndex + iTunes + Apify) → score → verify → enrich → pitch → push.
Mirrors the conference scout pipeline but uses podcast-specific data sources.
"""

import hashlib
import json
import logging
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date
from typing import Optional

import requests

from config.settings import Settings
from src.agent.podcast_scoring import score_podcast_with_claude
from src.agent.podcast_enrichment import enrich_podcast
from src.agent.scoring import classify_triage
from src.agent.verifier import verify_lead
from src.agent.pitch import generate_hook
from src.agent.scout import load_profile
from src.api.airtable import AirtableAPI

logger = logging.getLogger(__name__)


def _log(msg: str):
    """Print to stderr for guaranteed visibility in Railway logs."""
    print(msg, file=sys.stderr, flush=True)


def generate_podcast_keywords(profile: dict) -> list:
    """Generate 6-8 search keywords from speaker profile for podcast search."""
    keywords = []

    topics = profile.get('topics', [])
    industries = profile.get('target_industries', [])
    discussion_points = profile.get('discussion_points', [])

    # Topic-based queries
    for t in topics[:3]:
        topic_name = t.get('topic', '') if isinstance(t, dict) else str(t)
        if topic_name:
            keywords.append(f"{topic_name} podcast")
            # Short version for broader matches
            short = topic_name.split(':')[0].strip()
            if short != topic_name:
                keywords.append(f"{short} podcast interview")

    # Industry-based queries
    for ind in industries[:2]:
        keywords.append(f"{ind} podcast guest speakers")

    # Discussion point queries
    for dp in discussion_points[:2]:
        if dp not in [t.get('topic', '') for t in topics]:
            keywords.append(f"{dp} expert interview podcast")

    # Bio-based query
    bio = profile.get('bio', '')
    if bio:
        # Extract key phrases from first sentence
        first_sentence = bio.split('.')[0][:100]
        keywords.append(f"{first_sentence} podcast")

    # Deduplicate while preserving order
    seen = set()
    unique = []
    for kw in keywords:
        kw_lower = kw.lower().strip()
        if kw_lower not in seen:
            seen.add(kw_lower)
            unique.append(kw)

    return unique[:8]


def _search_podcast_index(
    keywords: list,
    api_key: str,
    api_secret: str,
    max_results_per_keyword: int = 20,
) -> list:
    """Search PodcastIndex.org API for podcasts matching keywords."""
    results = []
    if not api_key or not api_secret:
        _log("[PODCAST] PodcastIndex API keys not configured, skipping")
        return results

    base_url = 'https://api.podcastindex.org/api/1.0'

    for kw in keywords:
        try:
            # PodcastIndex requires auth headers
            epoch = int(time.time())
            auth_hash = hashlib.sha1(
                f"{api_key}{api_secret}{epoch}".encode()
            ).hexdigest()

            headers = {
                'X-Auth-Key': api_key,
                'X-Auth-Date': str(epoch),
                'Authorization': auth_hash,
                'User-Agent': 'SpeakerAgent/1.0',
            }

            resp = requests.get(
                f'{base_url}/search/byterm',
                params={'q': kw, 'max': max_results_per_keyword},
                headers=headers,
                timeout=15,
            )

            if resp.status_code != 200:
                _log(f"[PODCAST] PodcastIndex search failed for '{kw}': {resp.status_code}")
                continue

            data = resp.json()
            feeds = data.get('feeds', [])

            for feed in feeds:
                results.append({
                    'source': 'Podcast Index',
                    'podcast_name': feed.get('title', ''),
                    'description': feed.get('description', ''),
                    'feed_url': feed.get('url', ''),
                    'website_url': feed.get('link', ''),
                    'categories': _parse_pi_categories(feed.get('categories', {})),
                    'episode_count': feed.get('episodeCount', 0),
                    'language': feed.get('language', 'en'),
                    'last_update': _epoch_to_iso(feed.get('lastUpdateTime', 0)),
                    'artwork_url': feed.get('artwork', ''),
                    'itunes_id': feed.get('itunesId', 0),
                    'host_name': feed.get('author', ''),
                })

            _log(f"[PODCAST] PodcastIndex: '{kw}' → {len(feeds)} results")
            time.sleep(0.5)  # Rate limiting

        except Exception as e:
            _log(f"[PODCAST] PodcastIndex error for '{kw}': {e}")
            continue

    return results


def _parse_pi_categories(categories: dict) -> list:
    """Parse PodcastIndex categories dict to list of strings."""
    if isinstance(categories, dict):
        return [v for v in categories.values() if v]
    if isinstance(categories, list):
        return categories
    return []


def _epoch_to_iso(epoch: int) -> str:
    """Convert Unix epoch to ISO date string."""
    if not epoch:
        return ''
    try:
        from datetime import datetime
        return datetime.utcfromtimestamp(epoch).strftime('%Y-%m-%d')
    except Exception:
        return ''


def _search_itunes(
    keywords: list,
    max_results_per_keyword: int = 20,
) -> list:
    """Search iTunes Search API for podcasts."""
    results = []

    for kw in keywords:
        try:
            resp = requests.get(
                'https://itunes.apple.com/search',
                params={
                    'term': kw,
                    'media': 'podcast',
                    'limit': max_results_per_keyword,
                },
                timeout=10,
            )

            if resp.status_code != 200:
                _log(f"[PODCAST] iTunes search failed for '{kw}': {resp.status_code}")
                continue

            data = resp.json()
            items = data.get('results', [])

            for item in items:
                results.append({
                    'source': 'iTunes',
                    'podcast_name': item.get('collectionName', ''),
                    'description': item.get('description', '') or item.get('shortDescription', ''),
                    'feed_url': item.get('feedUrl', ''),
                    'website_url': item.get('collectionViewUrl', ''),
                    'categories': [item.get('primaryGenreName', '')] if item.get('primaryGenreName') else [],
                    'episode_count': item.get('trackCount', 0),
                    'language': '',
                    'last_update': item.get('releaseDate', ''),
                    'artwork_url': item.get('artworkUrl600', ''),
                    'itunes_id': item.get('collectionId', 0),
                    'host_name': item.get('artistName', ''),
                })

            _log(f"[PODCAST] iTunes: '{kw}' → {len(items)} results")
            time.sleep(3)  # Apple rate limits at ~20 req/min

        except Exception as e:
            _log(f"[PODCAST] iTunes error for '{kw}': {e}")
            continue

    return results


def _search_listen_notes(
    keywords: list,
    api_key: str,
    max_results_per_keyword: int = 10,
) -> list:
    """Search Listen Notes API for podcasts.

    Listen Notes provides:
    - Listen Score (0-100 popularity metric)
    - AI-powered guest interview detection
    - Curated, human-moderated database
    - Superior search relevance with spelling correction

    Free tier: 300 requests/month. We use the /search endpoint
    with type=podcast to find shows, then extract Listen Score
    for more accurate reach scoring.
    """
    results = []
    if not api_key:
        _log("[PODCAST] Listen Notes API key not configured, skipping")
        return results

    base_url = 'https://listen-api.listennotes.com/api/v2'
    headers = {
        'X-ListenAPI-Key': api_key,
    }

    for kw in keywords:
        try:
            resp = requests.get(
                f'{base_url}/search',
                params={
                    'q': kw,
                    'type': 'podcast',
                    'only_in': 'title,description',
                    'language': 'English',
                    'sort_by_date': 0,  # Sort by relevance
                    'offset': 0,
                    'len_min': 10,  # At least 10 min episodes
                    'interview_filter': 'has_interviews',  # AI filter for guest shows
                },
                headers=headers,
                timeout=15,
            )

            if resp.status_code == 429:
                _log("[PODCAST] Listen Notes rate limit hit, stopping Listen Notes search")
                break
            if resp.status_code == 401:
                _log("[PODCAST] Listen Notes API key invalid")
                break
            if resp.status_code != 200:
                _log(f"[PODCAST] Listen Notes search failed for '{kw}': {resp.status_code}")
                continue

            data = resp.json()
            podcasts = data.get('results', [])

            for pod in podcasts[:max_results_per_keyword]:
                # Extract Listen Score — the key quality metric
                listen_score = pod.get('listen_score')
                listen_score_global_rank = pod.get('listen_score_global_rank', '')

                results.append({
                    'source': 'Listen Notes',
                    'podcast_name': pod.get('title_original', ''),
                    'description': pod.get('description_original', ''),
                    'feed_url': pod.get('rss', ''),
                    'website_url': pod.get('website', '') or pod.get('listennotes_url', ''),
                    'categories': _parse_ln_genres(pod.get('genre_ids', [])),
                    'episode_count': pod.get('total_episodes', 0),
                    'language': 'en',
                    'last_update': _epoch_ms_to_iso(pod.get('latest_episode_id_pub_date', 0)) or pod.get('latest_pub_date_ms', ''),
                    'artwork_url': pod.get('image', '') or pod.get('thumbnail', ''),
                    'itunes_id': pod.get('itunes_id', 0),
                    'host_name': pod.get('publisher_original', ''),
                    # Listen Notes exclusive data
                    'listen_score': int(listen_score) if listen_score else 0,
                    'listen_score_rank': listen_score_global_rank,
                    'listennotes_id': pod.get('id', ''),
                    'explicit_content': pod.get('explicit_content', False),
                    'earliest_pub_date': _epoch_ms_to_iso(pod.get('earliest_pub_date_ms', 0)),
                })

            _log(f"[PODCAST] Listen Notes: '{kw}' → {len(podcasts)} results")
            time.sleep(1)  # Conservative rate limiting for free tier

        except Exception as e:
            _log(f"[PODCAST] Listen Notes error for '{kw}': {e}")
            continue

    return results


def _parse_ln_genres(genre_ids: list) -> list:
    """Map Listen Notes genre IDs to human-readable names."""
    # Listen Notes genre mapping (most common)
    genre_map = {
        67: 'Religion & Spirituality', 68: 'TV & Film', 69: 'Health & Fitness',
        77: 'Sports', 78: 'Society & Culture', 79: 'Arts',
        82: 'Leisure', 83: 'Kids & Family', 84: 'Science',
        85: 'Education', 86: 'Music', 88: 'History',
        89: 'Technology', 90: 'True Crime', 93: 'Business',
        94: 'Comedy', 95: 'News', 99: 'Fiction',
        100: 'Government', 102: 'Self-Help', 103: 'Entrepreneurship',
        104: 'Marketing', 105: 'Management', 107: 'Investing',
        111: 'Careers', 122: 'Mental Health', 125: 'Medicine',
        127: 'Personal Journals', 131: 'Tech News', 132: 'Startup',
        133: 'Nutrition', 134: 'Cryptocurrency', 135: 'AI & Data Science',
        144: 'Personal Finance', 148: 'Philosophy', 149: 'Psychology',
        151: 'Life Sciences', 157: 'Leadership',
    }
    return [genre_map.get(gid, f'Genre-{gid}') for gid in genre_ids if gid in genre_map]


def _epoch_ms_to_iso(epoch_ms) -> str:
    """Convert millisecond epoch to ISO date string."""
    if not epoch_ms:
        return ''
    try:
        from datetime import datetime
        # Handle both ms and seconds
        ts = epoch_ms / 1000 if epoch_ms > 1e10 else epoch_ms
        return datetime.utcfromtimestamp(ts).strftime('%Y-%m-%d')
    except Exception:
        return ''


def _to_date_only(raw: str) -> str:
    """Convert any date/datetime string to YYYY-MM-DD for Airtable Date fields.

    Handles: '2025-12-17T23:46:00Z', '2025-12-17', 'Tue, 17 Dec 2025 23:46:00 GMT'
    """
    if not raw:
        return ''
    # Already YYYY-MM-DD?
    if len(raw) == 10 and raw[4] == '-' and raw[7] == '-':
        return raw
    # ISO datetime with T separator
    if 'T' in raw:
        return raw.split('T')[0]
    # Has dashes and is longer (e.g. YYYY-MM-DD HH:MM:SS)
    if '-' in raw and len(raw) > 10:
        return raw[:10]
    # Try parsing as datetime
    try:
        from datetime import datetime
        for fmt in ('%Y-%m-%d', '%Y-%m-%dT%H:%M:%S', '%Y-%m-%dT%H:%M:%SZ',
                    '%Y-%m-%dT%H:%M:%S%z', '%a, %d %b %Y %H:%M:%S %z',
                    '%a, %d %b %Y %H:%M:%S %Z'):
            try:
                dt = datetime.strptime(raw, fmt)
                return dt.strftime('%Y-%m-%d')
            except ValueError:
                continue
    except Exception:
        pass
    # Last resort: return first 10 chars if they look like a date
    if len(raw) >= 10:
        return raw[:10]
    return raw


def _search_apify(
    keywords: list,
    apify_token: str,
    max_results_per_keyword: int = 20,
) -> list:
    """Search using Apify podcast actors."""
    results = []
    if not apify_token:
        _log("[PODCAST] No Apify token, skipping Apify search")
        return results

    actor_id = 'benthepythondev~podcast-intelligence-aggregator'

    for kw in keywords[:3]:  # Limit to 3 keywords to control costs
        try:
            run_url = f'https://api.apify.com/v2/acts/{actor_id}/runs'
            resp = requests.post(
                run_url,
                headers={'Authorization': f'Bearer {apify_token}'},
                json={
                    'input': {
                        'keyword': kw,
                        'maxResults': max_results_per_keyword,
                    }
                },
                params={'waitForFinish': 120},
                timeout=130,
            )

            if resp.status_code not in (200, 201):
                _log(f"[PODCAST] Apify actor failed for '{kw}': {resp.status_code}")
                continue

            run_data = resp.json().get('data', {})
            status = run_data.get('status', '')
            if status != 'SUCCEEDED':
                _log(f"[PODCAST] Apify actor status: {status} for '{kw}'")
                continue

            dataset_id = run_data.get('defaultDatasetId', '')
            if not dataset_id:
                continue

            items_resp = requests.get(
                f'https://api.apify.com/v2/datasets/{dataset_id}/items',
                headers={'Authorization': f'Bearer {apify_token}'},
                timeout=15,
            )

            if items_resp.status_code != 200:
                continue

            items = items_resp.json()
            for item in items:
                results.append({
                    'source': 'Apple Podcasts',
                    'podcast_name': item.get('title') or item.get('name', ''),
                    'description': item.get('description', ''),
                    'feed_url': item.get('feedUrl') or item.get('feed_url', ''),
                    'website_url': item.get('website') or item.get('url', ''),
                    'categories': item.get('categories', []),
                    'episode_count': item.get('episodeCount') or item.get('episode_count', 0),
                    'language': item.get('language', 'en'),
                    'last_update': item.get('lastUpdate') or item.get('last_update', ''),
                    'artwork_url': item.get('artwork') or item.get('image', ''),
                    'itunes_id': item.get('itunesId') or item.get('itunes_id', 0),
                    'host_name': item.get('author') or item.get('host', ''),
                })

            _log(f"[PODCAST] Apify: '{kw}' → {len(items)} results")

        except Exception as e:
            _log(f"[PODCAST] Apify error for '{kw}': {e}")
            continue

    return results


def _deduplicate_podcasts(podcasts: list) -> list:
    """Deduplicate podcasts by normalized name.

    When duplicates are found, merges Listen Score and other enrichment
    data from Listen Notes results into the primary entry.
    """
    seen = {}  # name_key → index in unique list
    unique = []
    for p in podcasts:
        name = (p.get('podcast_name') or '').lower().strip()
        # Normalize: remove punctuation and extra spaces
        name_key = ''.join(c for c in name if c.isalnum() or c == ' ').strip()
        if not name_key:
            continue

        if name_key in seen:
            # Merge Listen Score data from Listen Notes into existing entry
            existing = unique[seen[name_key]]
            if p.get('listen_score') and not existing.get('listen_score'):
                existing['listen_score'] = p['listen_score']
                existing['listen_score_rank'] = p.get('listen_score_rank', '')
                existing['listennotes_id'] = p.get('listennotes_id', '')
            # Also merge any missing fields
            if p.get('feed_url') and not existing.get('feed_url'):
                existing['feed_url'] = p['feed_url']
            if p.get('description') and len(p.get('description', '')) > len(existing.get('description', '')):
                existing['description'] = p['description']
            continue

        seen[name_key] = len(unique)
        unique.append(p)
    return unique


def _generate_podcast_hook(
    profile: dict,
    podcast: dict,
    best_topic: str,
    api_key: str,
    model: str,
) -> dict:
    """Generate a first-person pitch hook for a podcast appearance.

    Hook + CTA are both AI-generated per podcast (not templated).
    """
    import random

    podcast_name = podcast.get('podcast_name', 'the podcast')
    host_name = podcast.get('host_name', '').strip()

    # Build recipient-aware prompt framing
    if host_name:
        recipient_line = (
            f"You are writing a short personal note to {host_name}, "
            f"the host of {podcast_name}. You know who they are. Speak to them directly."
        )
    else:
        recipient_line = (
            f"You are writing a short personal note to whoever hosts {podcast_name}. "
            f"You don't have their name — that's fine. Write like you're texting "
            f"the one person who'll read this. 'Hey — I caught your episode on...' "
            f"style. Do NOT say 'Dear Host', 'Dear Producer', or anything that "
            f"exposes the gap. Just talk to them."
        )

    prompt = f"""You are {profile.get('full_name')}, {profile.get('credentials')}, {profile.get('years_experience')} years of experience, author of "{profile.get('book_title')}".

{recipient_line}

This is not a pitch deck. It is the first thing a real person reads from you.

ABOUT THE PODCAST:
{podcast.get('description', '')[:300]}
Your matched topic: {best_topic}

WRITE IN FIRST PERSON — "I", "my", "me". You are {profile.get('full_name')}.

RULES:
1. Open with something genuine — connect to their show, their angle, the kind of conversations they have
2. Bridge naturally to your work and why it would make a good episode for THIS audience
3. Casual-business tone — warm and direct, like a thoughtful DM, not a press release
4. Do NOT use "I'm excited to", "I'd love to", "I'm reaching out", or any corporate filler
5. Do NOT use "Furthermore", "Additionally", "In addition", or any AI transitions
6. The hook is the connection. The CTA is a separate soft close.

Return in this EXACT format:
HOOK: [your 2-3 sentence note, 50-80 words — the connection and the bridge]
CTA: [one soft-close sentence, 15-25 words — a low-pressure question or offer]"""

    hook = ''
    cta = ''

    try:
        import anthropic
        client = anthropic.Anthropic(api_key=api_key)

        response = client.messages.create(
            model=model,
            max_tokens=200,
            messages=[{'role': 'user', 'content': prompt}]
        )
        text = response.content[0].text.strip()

        # Remove surrounding quotes
        if text.startswith('"') and text.endswith('"'):
            text = text[1:-1]

        # Parse HOOK: / CTA: format
        from src.agent.pitch import _parse_hook_cta
        hook, cta = _parse_hook_cta(text)

    except Exception as e:
        logger.error(f"Podcast hook generation failed: {e}")
        hook = _podcast_fallback_hook(profile, podcast, best_topic)

    # Fallback CTA if AI didn't produce one
    if not cta:
        cta = _podcast_fallback_cta(podcast_name)

    return {
        'hook': hook,
        'cta': cta,
        'suggested_talk': best_topic,
    }


def _podcast_fallback_hook(profile: dict, podcast: dict, best_topic: str) -> str:
    """First-person fallback hook when Claude is unavailable for podcasts."""
    import random

    years = profile.get('years_experience', 'many')
    show = podcast.get('podcast_name', 'your show')
    topic = best_topic.split(':')[0].strip()
    host_name = podcast.get('host_name', '').strip()
    first_name = host_name.split()[0] if host_name else ''

    variants = [
        (
            f"{'Hey ' + first_name + ' — ' if first_name else 'Hey — '}"
            f"I've been listening to {show} and the conversations you're having "
            f"are the same ones I've been living for {years} years. My work around "
            f"{topic} comes from practice, not theory — and I think your listeners "
            f"would hear the difference."
        ),
        (
            f"{'Hey ' + first_name + ', ' if first_name else ''}"
            f"There's a reason I'm reaching out about {show} specifically. "
            f"After {years} years working on {topic}, I've learned that the best "
            f"conversations happen when the audience already cares — and yours does."
        ),
        (
            f"{'Hey ' + first_name + ' — ' if first_name else 'Hey — '}"
            f"What {show} is doing resonates with me. I've spent {years} years "
            f"in the trenches on {topic} and your audience strikes me as people "
            f"who'd rather hear from someone who's done it than someone who's "
            f"studied it."
        ),
        (
            f"{'Hey ' + first_name + ', ' if first_name else ''}"
            f"I found {show} while digging into who's doing the real work on "
            f"{topic}. After {years} years in this space, I've got a perspective "
            f"that doesn't come from textbooks — and I think it would make for "
            f"a good episode."
        ),
    ]
    return random.choice(variants)


def _podcast_fallback_cta(podcast_name: str) -> str:
    """Varied first-person soft CTA for podcasts when AI doesn't produce one."""
    import random
    variants = [
        f"Would it be worth a quick conversation to see if there's an episode here?",
        f"Curious if this resonates — happy to hear either way.",
        f"If this sounds like it could work for {podcast_name}, I'm easy to reach.",
        f"Would a 10-minute call make sense to see if there's a fit?",
    ]
    return random.choice(variants)


def run_podcast_scout(
    profile_path: str,
    speaker_id: str = '',
    max_leads: Optional[int] = None,
    dry_run: bool = False,
    persona_record_id: str = '',
) -> dict:
    """Run the full podcast scouting pipeline.

    Args:
        profile_path: Path to speaker profile JSON.
        speaker_id: Unique ID for this speaker.
        max_leads: Max podcasts to process (None = use settings).
        dry_run: If True, skip Airtable push.

    Returns:
        Summary dict with counts and results.
    """
    settings = Settings()
    profile = load_profile(profile_path)
    if max_leads is None:
        max_leads = settings.MAX_PODCASTS_PER_RUN

    airtable = AirtableAPI(
        api_key=settings.AIRTABLE_API_KEY,
        base_id=settings.AIRTABLE_BASE_ID,
        leads_table=settings.LEADS_TABLE,
        speakers_table=settings.SPEAKERS_TABLE,
        podcasts_table=settings.PODCASTS_TABLE,
        persona_table=settings.PERSONA_TABLE,
    )

    if not dry_run:
        if not airtable.health_check():
            _log("[PODCAST] Airtable connection failed")
            return {'error': 'Airtable connection failed'}

    summary = {
        'total_found': 0,
        'unique_after_dedup': 0,
        'scored': 0,
        'pushed': 0,
        'skipped_duplicate': 0,
        'skipped_score_fail': 0,
        'skipped_rejected': 0,
        'triage_counts': {'RED': 0, 'YELLOW': 0, 'GREEN': 0},
        'podcasts': [],
    }

    # Step 1: Generate search keywords
    keywords = generate_podcast_keywords(profile)
    _log(f"[PODCAST] Generated {len(keywords)} search keywords")
    for i, kw in enumerate(keywords):
        _log(f"  K{i+1}: {kw}")

    # Step 2: Search all sources in parallel
    sources_label = "PodcastIndex + iTunes"
    if settings.LISTEN_NOTES_API_KEY:
        sources_label += " + Listen Notes"
    _log(f"[PODCAST] Phase A: Searching sources ({sources_label})...")
    all_results = []

    with ThreadPoolExecutor(max_workers=3) as executor:
        futures = {
            executor.submit(
                _search_podcast_index,
                keywords,
                settings.PODCAST_INDEX_API_KEY,
                settings.PODCAST_INDEX_API_SECRET,
            ): 'podcastindex',
            executor.submit(
                _search_itunes,
                keywords,
            ): 'itunes',
        }
        # Add Listen Notes if API key is configured
        if settings.LISTEN_NOTES_API_KEY:
            futures[executor.submit(
                _search_listen_notes,
                keywords,
                settings.LISTEN_NOTES_API_KEY,
            )] = 'listennotes'

        for future in as_completed(futures):
            source = futures[future]
            try:
                results = future.result()
                all_results.extend(results)
                _log(f"[PODCAST] {source}: {len(results)} total results")
            except Exception as e:
                _log(f"[PODCAST] {source} search failed: {e}")

    # Step 3: Deduplicate
    unique_results = _deduplicate_podcasts(all_results)
    summary['total_found'] = len(all_results)
    summary['unique_after_dedup'] = len(unique_results)
    _log(f"[PODCAST] After dedup: {len(unique_results)} unique podcasts (from {len(all_results)} total)")

    # Step 4: If not enough results, try Apify
    if len(unique_results) < 10 and settings.APIFY_API_TOKEN:
        _log(f"[PODCAST] Phase B: Only {len(unique_results)} results, trying Apify...")
        apify_results = _search_apify(keywords, settings.APIFY_API_TOKEN)
        all_results.extend(apify_results)
        unique_results = _deduplicate_podcasts(all_results)
        summary['total_found'] = len(all_results)
        summary['unique_after_dedup'] = len(unique_results)
        _log(f"[PODCAST] After Apify + dedup: {len(unique_results)} unique podcasts")

    if not unique_results:
        _log("[PODCAST] WARNING: No podcasts found from any source!")
        return summary

    # Step 5: Score, verify, enrich, and push each podcast
    processed = 0
    for i, podcast in enumerate(unique_results):
        if processed >= max_leads:
            _log(f"[PODCAST] Reached max leads ({max_leads}), stopping.")
            break

        podcast_name = podcast.get('podcast_name', 'Unknown')
        _log(f"[PODCAST] [{i+1}/{len(unique_results)}] Processing: {podcast_name}")

        # Check for duplicates
        if not dry_run and airtable.podcast_exists(speaker_id, podcast_name):
            summary['skipped_duplicate'] += 1
            _log(f"[PODCAST] [{i+1}] SKIP: Duplicate")
            continue

        # Score with Claude
        score_result = score_podcast_with_claude(
            podcast=podcast,
            profile=profile,
            api_key=settings.CLAUDE_API_KEY,
            model=settings.CLAUDE_MODEL,
        )
        if not score_result:
            summary['skipped_score_fail'] += 1
            _log(f"[PODCAST] [{i+1}] SKIP: Scoring failed")
            continue
        summary['scored'] += 1

        match_score = score_result['match_score']
        triage = score_result['triage']
        best_topic = score_result['best_topic']
        summary['triage_counts'][triage] += 1

        _log(f"[PODCAST] [{i+1}] Score: {match_score}/100 → {triage} | Topic: {best_topic}")

        # Verify (simplified for podcasts — skip geographic checks)
        if match_score < 20:
            summary['skipped_rejected'] += 1
            _log(f"[PODCAST] [{i+1}] SKIP: Score too low ({match_score})")
            continue

        # Enrich contact info
        _log(f"[PODCAST] [{i+1}] Enriching contact info...")
        enrichment = enrich_podcast(podcast, apify_token=settings.APIFY_API_TOKEN)

        # Generate pitch hook (skip for RED leads)
        hook = ''
        cta = ''
        if match_score >= 35:
            pitch_result = _generate_podcast_hook(
                profile=profile,
                podcast=podcast,
                best_topic=best_topic,
                api_key=settings.CLAUDE_API_KEY,
                model=settings.CLAUDE_MODEL,
            )
            hook = pitch_result.get('hook', '')
            cta = pitch_result.get('cta', '')
            _log(f"[PODCAST] [{i+1}] Hook generated ({len(hook)} chars)")
        else:
            _log(f"[PODCAST] [{i+1}] Hook SKIPPED (RED lead, score < 35)")

        # Build Airtable payload
        podcast_payload = {
            'Podcast Name': podcast_name[:200],
            'Host Name': enrichment.get('host_name', podcast.get('host_name', '')),
            'Description': (podcast.get('description') or '')[:5000],
            'Podcast URL': podcast.get('website_url', ''),
            'Feed URL': podcast.get('feed_url', ''),
            'Match Score': match_score,
            'Lead Triage': triage,
            'Best Topic': best_topic,
            'The Hook': hook,
            'CTA': cta,
            'Lead Status': 'New',
            'speaker_id': speaker_id,
            'Date Found': date.today().isoformat(),
            'Podcast Type': score_result.get('podcast_type', ''),
            'Reach Estimate': score_result.get('reach_estimate', ''),
            'Data Source': podcast.get('source', ''),
        }
        if persona_record_id:
            podcast_payload['persona_id'] = persona_record_id

        # Add Listen Score as Audience Estimate if available
        listen_score = podcast.get('listen_score', 0)
        if listen_score:
            rank_str = podcast.get('listen_score_rank', '')
            audience_str = f"Listen Score: {listen_score}/100"
            if rank_str:
                audience_str += f" (top {rank_str})"
            podcast_payload['Audience Estimate'] = audience_str

        # Add enrichment data
        if enrichment.get('host_email'):
            podcast_payload['Contact Email'] = enrichment['host_email']
        if enrichment.get('email_verified'):
            podcast_payload['Email Verified'] = True
        if enrichment.get('email_source'):
            podcast_payload['Email Source'] = enrichment['email_source']
        if enrichment.get('social_links', {}).get('linkedin'):
            podcast_payload['Contact LinkedIn'] = enrichment['social_links']['linkedin']
        if enrichment.get('social_links', {}).get('twitter'):
            podcast_payload['Contact Twitter'] = enrichment['social_links']['twitter']
        if enrichment.get('booking_url'):
            podcast_payload['Booking URL'] = enrichment['booking_url']
        if enrichment.get('podcast_stats', {}).get('episode_count'):
            podcast_payload['Episode Count'] = enrichment['podcast_stats']['episode_count']
        elif podcast.get('episode_count'):
            podcast_payload['Episode Count'] = podcast['episode_count']
        if enrichment.get('podcast_stats', {}).get('publish_frequency'):
            podcast_payload['Publish Frequency'] = enrichment['podcast_stats']['publish_frequency']
        if enrichment.get('podcast_stats', {}).get('last_episode_date'):
            # Airtable Date field requires YYYY-MM-DD format only (no time component)
            raw_date = enrichment['podcast_stats']['last_episode_date']
            podcast_payload['Last Episode Date'] = _to_date_only(raw_date)
        if enrichment.get('categories'):
            cats = enrichment['categories']
            if isinstance(cats, list):
                podcast_payload['Categories'] = ', '.join(str(c) for c in cats)

        # Push to Airtable
        if dry_run:
            _log(f"[PODCAST] [{i+1}] DRY RUN — would push: {podcast_name}")
            summary['pushed'] += 1
        else:
            result = airtable.push_podcast(podcast_payload)
            if result:
                summary['pushed'] += 1
                _log(f"[PODCAST] [{i+1}] PUSHED to Airtable: {podcast_name}")
            else:
                _log(f"[PODCAST] [{i+1}] PUSH FAILED: {podcast_name}")

        summary['podcasts'].append({
            'podcast': podcast_name,
            'score': match_score,
            'triage': triage,
            'topic': best_topic,
            'host_email': enrichment.get('host_email', ''),
            'email_verified': enrichment.get('email_verified', False),
            'listen_score': podcast.get('listen_score', 0),
            'source': podcast.get('source', ''),
        })
        processed += 1

    # Print summary
    _log(f"[PODCAST] ====== RUN COMPLETE ======")
    _log(f"[PODCAST]   Total found:        {summary['total_found']}")
    _log(f"[PODCAST]   Unique after dedup:  {summary['unique_after_dedup']}")
    _log(f"[PODCAST]   Scored:              {summary['scored']}")
    _log(f"[PODCAST]   Pushed to Airtable:  {summary['pushed']}")
    _log(f"[PODCAST]   Skipped (duplicate):  {summary['skipped_duplicate']}")
    _log(f"[PODCAST]   Skipped (score fail): {summary['skipped_score_fail']}")
    _log(f"[PODCAST]   Skipped (rejected):   {summary['skipped_rejected']}")
    _log(f"[PODCAST]   Triage: GREEN={summary['triage_counts']['GREEN']} "
         f"YELLOW={summary['triage_counts']['YELLOW']} "
         f"RED={summary['triage_counts']['RED']}")

    return summary
