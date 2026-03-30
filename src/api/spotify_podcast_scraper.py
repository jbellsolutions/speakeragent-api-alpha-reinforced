"""Spotify podcast scraper integration via Apify cloud9_ai/spotify-scraper actor.

Starts a cloud9_ai/spotify-scraper actor run, polls for results (up to 10 minutes),
then runs the full score → verify → pitch → push pipeline on each returned show —
identical to the Apple Podcasts pipeline in podcast_scraper.py.

Contact enrichment uses an optimised waterfall:
  1. RSS feed discovery + itunes:owner email extraction (free)
  2. Website scraping via _scrape_podcast_website() (free)
  3. Claude extraction from page text (token cost, no extra API)
  4. Domain fallback — guest@{domain} as last resort

Entry point: run_spotify_podcast_scraper() — designed to run inside a daemon thread.
"""

import json
import logging
import re
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date
from typing import Optional
from urllib.parse import urlparse, urljoin

import anthropic
import requests

from config.settings import Settings
from src.api.airtable import AirtableAPI
from src.agent.scoring import score_lead_with_claude
from src.agent.verifier import verify_lead
from src.agent.email_filter import classify_email
from src.agent.pitch import generate_hook
from src.agent.podcast_enrichment import (
    _extract_rss_contact,
    _scrape_podcast_website,
    _is_junk_email,
)
from src.api.podcast_scraper import extract_podcast_queries

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

APIFY_BASE_URL = 'https://api.apify.com/v2'
SPOTIFY_ACTOR_ID = 'cloud9_ai/spotify-scraper'
FALLBACK_ACTOR_ID = 'benthepythondev/spotify-podcast-scraper'
DEFAULT_POLL_INTERVAL = 15    # seconds between status polls
DEFAULT_TIMEOUT = 10 * 60    # 10 minutes
WAIT_FOR_FINISH = 300        # seconds to block on the start call (Apify max)
MAX_LEAD_WORKERS = 10        # concurrent items in thread pool

# Common RSS paths to probe when no <link rel="alternate"> is found in <head>
_RSS_PROBE_PATHS = ['/feed', '/rss', '/podcast/feed', '/feed/podcast']

# Anchor.fm RSS pattern for Spotify-hosted shows
_ANCHOR_RSS_TEMPLATE = 'https://anchor.fm/s/{show_id}/podcast/rss'


# ---------------------------------------------------------------------------
# RSS feed discovery helper
# ---------------------------------------------------------------------------

def _discover_rss_feed(website_url: str) -> Optional[str]:
    """Discover an RSS feed URL from a podcast's external website.

    Strategy (in order):
    1. Fetch the page and look for <link rel="alternate" type="application/rss+xml"> in <head>.
    2. Probe common RSS paths: /feed, /rss, /podcast/feed, /feed/podcast.

    Returns the first valid RSS URL found, or None.
    """
    if not website_url:
        return None

    headers = {'User-Agent': 'SpeakerAgent/1.0 (podcast-matching)'}

    # Step 1: parse <head> for RSS autodiscovery link
    try:
        resp = requests.get(website_url, timeout=10, headers=headers)
        if resp.status_code == 200:
            # Quick regex search — avoids full HTML parse dependency here
            match = re.search(
                r'<link[^>]+type=["\']application/rss\+xml["\'][^>]+href=["\']([^"\']+)["\']',
                resp.text,
                re.IGNORECASE,
            )
            if not match:
                # Try href before type attribute ordering
                match = re.search(
                    r'<link[^>]+href=["\']([^"\']+)["\'][^>]+type=["\']application/rss\+xml["\']',
                    resp.text,
                    re.IGNORECASE,
                )
            if match:
                rss_href = match.group(1).strip()
                rss_url = urljoin(website_url, rss_href)
                logger.debug(f"[SPOTIFY][RSS] Found autodiscovery RSS link: {rss_url}")
                return rss_url
    except Exception as e:
        logger.debug(f"[SPOTIFY][RSS] Error fetching {website_url} for autodiscovery: {e}")

    # Step 2: probe common paths
    base = website_url.rstrip('/')
    for path in _RSS_PROBE_PATHS:
        probe_url = base + path
        try:
            probe_resp = requests.get(probe_url, timeout=8, headers=headers)
            content_type = probe_resp.headers.get('Content-Type', '')
            if probe_resp.status_code == 200 and (
                'xml' in content_type or 'rss' in content_type
            ):
                logger.debug(f"[SPOTIFY][RSS] Probe hit on {probe_url}")
                return probe_url
        except Exception:
            continue

    logger.debug(f"[SPOTIFY][RSS] No RSS feed found for {website_url}")
    return None


# ---------------------------------------------------------------------------
# Spotify item → scraped dict
# ---------------------------------------------------------------------------

def _build_scraped_from_spotify(item: dict) -> dict:
    """Convert a cloud9_ai/spotify-scraper item into the standard scraped dict shape.

    Spotify actor fields mapped:
      item['name'] or item['title']          → title
      item['description']                    → description / full_text
      item['publisher']                      → host name (contact_name hint)
      item['externalUrls']['spotify']        → Spotify show URL (used as url fallback)
      item['id']                             → Spotify show ID (used for Anchor RSS probe)
      item['totalEpisodes'] / ['episodeCount'] → episode count
      item['languages']                      → language metadata
      item['mediaType']                      → 'show' or 'episode' (filter guard)
      item['explicit']                       → explicit content flag
      item['href']                           → API href (not useful for contact)

    Returns the same shape as _build_scraped_from_apify() in podcast_scraper.py.
    """
    # Strip HTML tags from description
    raw_desc = item.get('description') or ''
    clean_desc = re.sub(r'<[^>]+>', ' ', raw_desc)
    clean_desc = re.sub(r'\s+', ' ', clean_desc).strip()

    publisher = item.get('publisher') or ''
    episode_count = item.get('totalEpisodes') or item.get('episodeCount') or 0
    languages = item.get('languages') or []
    lang_str = ', '.join(languages) if languages else ''
    show_id = item.get('id') or ''
    explicit = item.get('explicit', False)

    # Build rich full_text for Claude scoring context
    full_text_parts = [clean_desc]
    if publisher:
        full_text_parts.append(f"Host/Publisher: {publisher}")
    if episode_count:
        full_text_parts.append(f"Episodes: {episode_count}")
    if lang_str:
        full_text_parts.append(f"Languages: {lang_str}")
    if explicit:
        full_text_parts.append("Note: explicit content flag is set")
    full_text = '\n'.join(full_text_parts)[:2000]

    # Prefer external website URL from externalUrls dict; fall back to Spotify URL
    external_urls = item.get('externalUrls') or {}
    spotify_url = external_urls.get('spotify') or ''

    # Some actor variants nest external URLs differently
    if not spotify_url:
        spotify_url = item.get('spotifyUrl') or item.get('external_url') or ''

    # Website URL — separate key in some actor versions
    website_url = item.get('websiteUrl') or item.get('website_url') or ''

    # Primary URL for contact enrichment: prefer the real website over Spotify
    url = website_url or spotify_url

    return {
        'url': url,
        'spotify_url': spotify_url,
        'spotify_show_id': show_id,
        'title': (item.get('name') or item.get('title') or '')[:200],
        'description': clean_desc[:500],
        'full_text': full_text,
        'emails': [],           # populated by enrichment waterfall
        'linkedin_links': [],
        'has_cfp': False,
        'mentions_payment': False,
        'mentions_no_payment': False,
        'guest_form_url': '',
        'event_date_raw': '',
        'location': '',
        # Extra Spotify-sourced context kept for contact creation
        'publisher': publisher,
        'episode_count': episode_count,
    }


# ---------------------------------------------------------------------------
# Contact extraction prompt (mirrors podcast_scraper.py exactly)
# ---------------------------------------------------------------------------

_CONTACT_EXTRACTION_PROMPT = """\
You are a contact information extractor. Below is the raw text scraped from a podcast's website.

Extract the following fields for the podcast host or main contact person.
Return ONLY a valid JSON object with exactly these keys — use null for any field not found:

{{
  "name": "<full name of host or contact>",
  "email": "<email address>",
  "phone": "<phone or contact number>",
  "linkedin": "<LinkedIn profile URL>",
  "role_title": "<job title or role>",
  "organization": "<company or podcast network name>"
}}

--- SCRAPED PAGE TEXT ---
{page_text}
--- END ---

Return only the JSON object. No explanation, no markdown, no extra text."""


def _extract_contact_with_claude(page_text: str, api_key: str, model: str) -> dict:
    """Use Claude to extract structured contact info from raw scraped page text.

    Returns a dict with keys: name, email, phone, linkedin, role_title, organization.
    Any field not found will be None.
    """
    prompt = _CONTACT_EXTRACTION_PROMPT.format(page_text=page_text[:4000])
    logger.debug(
        f"[SPOTIFY][ENRICH] Sending {len(page_text)} chars to Claude for contact extraction"
    )

    try:
        client = anthropic.Anthropic(api_key=api_key)
        response = client.messages.create(
            model=model,
            max_tokens=300,
            messages=[{'role': 'user', 'content': prompt}],
        )
        raw = response.content[0].text.strip()
        logger.debug(f"[SPOTIFY][ENRICH] Claude raw response: {raw[:300]}")

        # Strip markdown fences if present
        if raw.startswith('```'):
            raw = raw.split('\n', 1)[1]
            raw = raw.rsplit('```', 1)[0].strip()

        contact = json.loads(raw)
        logger.info(
            f"[SPOTIFY][ENRICH] Claude extracted contact — "
            f"name={contact.get('name')} email={contact.get('email')} "
            f"phone={contact.get('phone')} linkedin={contact.get('linkedin')} "
            f"role={contact.get('role_title')} org={contact.get('organization')}"
        )
        return contact

    except json.JSONDecodeError as e:
        logger.warning(
            f"[SPOTIFY][ENRICH] Claude returned non-JSON — skipping. Error: {e} | Raw: {raw[:200]}"
        )
        return {}
    except Exception as e:
        logger.error(
            f"[SPOTIFY][ENRICH] Claude contact extraction failed: {e}", exc_info=True
        )
        return {}


# ---------------------------------------------------------------------------
# Optimised enrichment waterfall
# ---------------------------------------------------------------------------

def _enrich_scraped(scraped: dict, api_key: str, model: str) -> dict:
    """Run the contact enrichment waterfall for a Spotify podcast item.

    Priority order:
      1. RSS feed via _discover_rss_feed() + _extract_rss_contact()
         — also tries the Anchor.fm RSS pattern for Spotify-hosted shows
      2. Website scraping via _scrape_podcast_website()
      3. Claude extraction from page text (when website scraped but no email)
      4. Domain fallback: guest@{domain} derived from website URL

    Merges all found fields back into scraped and returns the updated dict.
    """
    website_url = scraped.get('url', '')
    show_id = scraped.get('spotify_show_id', '')

    # ── Stage 1: RSS feed ────────────────────────────────────────────────────
    rss_url: Optional[str] = None

    # 1a: Try autodiscovery from the website
    if website_url:
        logger.info(f"[SPOTIFY][ENRICH] Stage 1a: RSS autodiscovery for {website_url}")
        rss_url = _discover_rss_feed(website_url)

    # 1b: Try Anchor.fm RSS pattern if we have a Spotify show ID and no RSS yet
    if not rss_url and show_id:
        anchor_rss = _ANCHOR_RSS_TEMPLATE.format(show_id=show_id)
        logger.debug(f"[SPOTIFY][ENRICH] Stage 1b: Probing Anchor RSS: {anchor_rss}")
        try:
            probe = requests.get(
                anchor_rss,
                timeout=8,
                headers={'User-Agent': 'SpeakerAgent/1.0'},
            )
            content_type = probe.headers.get('Content-Type', '')
            if probe.status_code == 200 and ('xml' in content_type or 'rss' in content_type):
                rss_url = anchor_rss
                logger.info(f"[SPOTIFY][ENRICH] Stage 1b: Anchor RSS found: {rss_url}")
        except Exception as e:
            logger.debug(f"[SPOTIFY][ENRICH] Anchor RSS probe failed: {e}")

    if rss_url:
        logger.info(f"[SPOTIFY][ENRICH] Stage 1: Parsing RSS feed: {rss_url}")
        rss_data = _extract_rss_contact(rss_url)
        if rss_data:
            if rss_data.get('email'):
                scraped['emails'] = [rss_data['email']]
                logger.info(f"[SPOTIFY][ENRICH] RSS email: {rss_data['email']}")
            if rss_data.get('host_name') and not scraped.get('contact_name'):
                scraped['contact_name'] = rss_data['host_name']
                logger.info(f"[SPOTIFY][ENRICH] RSS host name: {rss_data['host_name']}")
            if rss_data.get('categories'):
                scraped['rss_categories'] = rss_data['categories']
            if rss_data.get('episode_count'):
                scraped['episode_count'] = rss_data['episode_count']
            if rss_data.get('publish_frequency'):
                scraped['publish_frequency'] = rss_data['publish_frequency']
                freq_note = f"\nFrequency: {rss_data['publish_frequency']}"
                scraped['full_text'] = (scraped.get('full_text', '') + freq_note)[:2000]
            if rss_data.get('last_episode_date'):
                scraped['last_episode_date'] = rss_data['last_episode_date']

    # If we already have an email from RSS, skip remaining stages
    if scraped.get('emails'):
        return scraped

    # ── Stage 2: Website scraping ────────────────────────────────────────────
    if not website_url:
        logger.info(
            f"[SPOTIFY][ENRICH] No website URL — skipping website scrape and Claude stages"
        )
        return _apply_domain_fallback(scraped)

    logger.info(f"[SPOTIFY][ENRICH] Stage 2: Scraping website: {website_url}")
    web_data = _scrape_podcast_website(website_url)

    if web_data:
        if web_data.get('email'):
            scraped['emails'] = [web_data['email']]
            logger.info(f"[SPOTIFY][ENRICH] Website email: {web_data['email']}")
        if web_data.get('social_links', {}).get('linkedin'):
            scraped['linkedin_links'] = [web_data['social_links']['linkedin']]
            logger.info(
                f"[SPOTIFY][ENRICH] LinkedIn: {web_data['social_links']['linkedin']}"
            )
        if web_data.get('booking_url'):
            scraped['guest_form_url'] = web_data['booking_url']
            logger.info(f"[SPOTIFY][ENRICH] Booking URL: {web_data['booking_url']}")

    # If website scrape found email, return early
    if scraped.get('emails'):
        return scraped

    # ── Stage 3: Claude extraction from page text ────────────────────────────
    logger.info(
        f"[SPOTIFY][ENRICH] Stage 3: Website scraped but no email — sending to Claude"
    )
    try:
        page_resp = requests.get(
            website_url,
            timeout=10,
            headers={'User-Agent': 'Mozilla/5.0 (compatible; SpeakerAgent/1.0)'},
        )
        if page_resp.status_code == 200:
            from bs4 import BeautifulSoup
            soup = BeautifulSoup(page_resp.text, 'html.parser')
            page_text = soup.get_text(separator=' ', strip=True)
            if page_text:
                contact = _extract_contact_with_claude(page_text, api_key, model)
                email = contact.get('email') or ''
                if email and not _is_junk_email(email):
                    scraped['emails'] = [email]
                    logger.info(f"[SPOTIFY][ENRICH] Claude email: {email}")
                if contact.get('name') and not scraped.get('contact_name'):
                    scraped['contact_name'] = contact['name']
                if contact.get('phone'):
                    scraped['contact_phone'] = contact['phone']
                if contact.get('linkedin') and not scraped.get('linkedin_links'):
                    scraped['linkedin_links'] = [contact['linkedin']]
                if contact.get('role_title'):
                    scraped['role_title'] = contact['role_title']
                if contact.get('organization'):
                    scraped['organization'] = contact['organization']
                # Append page text to full_text for better scoring context
                existing = scraped.get('full_text', '')
                scraped['full_text'] = (existing + '\n' + page_text)[:3000]
        else:
            logger.warning(
                f"[SPOTIFY][ENRICH] Claude stage: HTTP {page_resp.status_code} for {website_url}"
            )
    except Exception as e:
        logger.warning(f"[SPOTIFY][ENRICH] Claude stage fetch error: {e}")

    # ── Stage 4: Domain fallback ─────────────────────────────────────────────
    if not scraped.get('emails'):
        scraped = _apply_domain_fallback(scraped)

    return scraped


def _apply_domain_fallback(scraped: dict) -> dict:
    """Derive guest@{domain} from the website URL as a last-resort contact email.

    Only applied when all other enrichment stages found nothing.
    """
    url = scraped.get('url', '')
    if not url:
        return scraped

    try:
        parsed = urlparse(url if url.startswith('http') else f'https://{url}')
        domain = parsed.netloc.replace('www.', '').strip()
        if domain:
            fallback_email = f'guest@{domain}'
            scraped['emails'] = [fallback_email]
            scraped['email_is_fallback'] = True
            logger.info(
                f"[SPOTIFY][ENRICH] Stage 4: Domain fallback email: {fallback_email}"
            )
    except Exception as e:
        logger.debug(f"[SPOTIFY][ENRICH] Domain fallback failed: {e}")

    return scraped


# ---------------------------------------------------------------------------
# Start Apify run
# ---------------------------------------------------------------------------

def _start_apify_run(keywords: list, token: str) -> tuple[Optional[str], Optional[list]]:
    """POST to Apify to start a cloud9_ai/spotify-scraper actor run.

    Uses waitForFinish={WAIT_FOR_FINISH} so the call blocks up to 5 minutes and
    returns results immediately if the run completes within that window.

    Returns:
        (run_id, items) where:
        - run_id is the Apify run ID (always set on success)
        - items is the dataset list if the run already SUCCEEDED, else None
    """
    url = f'{APIFY_BASE_URL}/acts/{SPOTIFY_ACTOR_ID}/runs'
    params = {'token': token, 'waitForFinish': WAIT_FOR_FINISH}

    # cloud9_ai/spotify-scraper accepts search keywords as an array
    payload = {
        'searchQueries': keywords,
        'searchType': 'show',       # 'show' returns podcast shows (not music/episodes)
        'maxResults': 200,
        'proxyConfiguration': {
            'useApifyProxy': True,
            'apifyProxyGroups': ['RESIDENTIAL'],
            'apifyProxyCountry': 'US',
        },
    }

    preview = keywords[:5]
    logger.info(
        f"[SPOTIFY] Starting actor run — {len(keywords)} searchQueries "
        f"(waitForFinish={WAIT_FOR_FINISH}s). "
        f"First 5: {preview}{'...' if len(keywords) > 5 else ''}"
    )

    try:
        resp = requests.post(
            url, params=params, json=payload, timeout=WAIT_FOR_FINISH + 30
        )
        logger.info(f"[SPOTIFY] Start run response — HTTP {resp.status_code}")

        if resp.status_code not in (200, 201):
            logger.error(
                f"[SPOTIFY] Failed to start run — HTTP {resp.status_code}: "
                f"{resp.text[:400]}"
            )
            return None, None

        data = resp.json()
        run_data = data.get('data') or {}
        run_id = run_data.get('id', '')
        if not run_id:
            logger.error(
                f"[SPOTIFY] Start run response missing run ID. Full response: {data}"
            )
            return None, None

        run_status = run_data.get('status', 'UNKNOWN')
        logger.info(
            f"[SPOTIFY] Actor run started — run_id={run_id} status={run_status}"
        )

        # If the run finished within the waitForFinish window, fetch items immediately
        if run_status == 'SUCCEEDED':
            logger.info(
                f"[SPOTIFY] Run completed within waitForFinish window — fetching dataset"
            )
            items_url = f'{APIFY_BASE_URL}/actor-runs/{run_id}/dataset/items'
            try:
                items_resp = requests.get(
                    items_url, params={'token': token}, timeout=30
                )
                if items_resp.status_code == 200:
                    items = items_resp.json()
                    logger.info(
                        f"[SPOTIFY] Received {len(items)} items immediately (no polling needed)"
                    )
                    return run_id, items if isinstance(items, list) else []
                else:
                    logger.warning(
                        f"[SPOTIFY] Dataset fetch HTTP {items_resp.status_code} "
                        f"— will fall back to polling"
                    )
            except Exception as e:
                logger.warning(
                    f"[SPOTIFY] Dataset fetch error after immediate SUCCEEDED: {e} "
                    f"— falling back to polling"
                )

        if run_status in ('FAILED', 'ABORTED', 'ABORTING', 'TIMED-OUT'):
            logger.error(
                f"[SPOTIFY] Run {run_id} ended with terminal status {run_status} — aborting"
            )
            return run_id, None

        # Still RUNNING/READY after the wait window — caller must poll
        logger.info(
            f"[SPOTIFY] Run still {run_status} after {WAIT_FOR_FINISH}s — polling required"
        )
        return run_id, None

    except requests.exceptions.Timeout:
        logger.error(
            f"[SPOTIFY] Timeout ({WAIT_FOR_FINISH + 30}s) while starting actor run"
        )
        return None, None
    except Exception as e:
        logger.error(
            f"[SPOTIFY] Unexpected error starting actor run: {e}", exc_info=True
        )
        return None, None


# ---------------------------------------------------------------------------
# Poll for results
# ---------------------------------------------------------------------------

def _poll_for_results(
    run_id: str,
    token: str,
    timeout_sec: int = DEFAULT_TIMEOUT,
    poll_interval_sec: int = DEFAULT_POLL_INTERVAL,
) -> Optional[list]:
    """Poll Apify for run results until SUCCEEDED or timeout.

    Uses /actor-runs/{runId} endpoints per Apify v2 docs.
    Polls every poll_interval_sec seconds.
    Returns list of dataset items on success, None on timeout or fatal error.
    """
    status_url = f'{APIFY_BASE_URL}/actor-runs/{run_id}'
    items_url = f'{APIFY_BASE_URL}/actor-runs/{run_id}/dataset/items'
    params = {'token': token}

    start_time = time.monotonic()
    deadline = start_time + timeout_sec
    attempt = 0

    logger.info(
        f"[SPOTIFY] Starting poll loop — run_id={run_id} "
        f"timeout={timeout_sec}s interval={poll_interval_sec}s"
    )

    while time.monotonic() < deadline:
        attempt += 1
        elapsed = int(time.monotonic() - start_time)
        remaining = int(deadline - time.monotonic())

        try:
            status_resp = requests.get(status_url, params=params, timeout=15)
            if status_resp.status_code == 200:
                resp_json = status_resp.json()
                run_data = resp_json.get('data') or resp_json
                run_status = run_data.get('status', 'UNKNOWN')
                logger.info(
                    f"[SPOTIFY] Poll attempt {attempt}: run_id={run_id} "
                    f"status={run_status} elapsed={elapsed}s remaining={remaining}s"
                )

                if run_status == 'SUCCEEDED':
                    logger.info(
                        f"[SPOTIFY] Run {run_id} SUCCEEDED on attempt {attempt} "
                        f"— fetching dataset"
                    )
                    try:
                        items_resp = requests.get(
                            items_url, params=params, timeout=30
                        )
                        if items_resp.status_code == 200:
                            items = items_resp.json()
                            if isinstance(items, list) and len(items) > 0:
                                logger.info(
                                    f"[SPOTIFY] Received {len(items)} items after {elapsed}s"
                                )
                                return items
                            else:
                                logger.warning(
                                    f"[SPOTIFY] Run SUCCEEDED but dataset returned 0 items"
                                )
                                return []
                        else:
                            logger.warning(
                                f"[SPOTIFY] Dataset fetch HTTP {items_resp.status_code}: "
                                f"{items_resp.text[:200]}"
                            )
                    except Exception as e:
                        logger.warning(
                            f"[SPOTIFY] Dataset fetch error after SUCCEEDED: {e}"
                        )
                    return None

                if run_status == 'FAILED':
                    logger.error(
                        f"[SPOTIFY] Run {run_id} FAILED — aborting poll"
                    )
                    return None
                if run_status in ('ABORTED', 'ABORTING'):
                    logger.warning(
                        f"[SPOTIFY] Run {run_id} was {run_status} — aborting poll"
                    )
                    return None
                if run_status in ('TIMED-OUT', 'TIMING-OUT'):
                    logger.warning(
                        f"[SPOTIFY] Run {run_id} timed out on Apify side ({run_status}) "
                        f"— aborting poll"
                    )
                    return None
                # Still RUNNING/READY — sleep and poll again
            else:
                logger.warning(
                    f"[SPOTIFY] Status check HTTP {status_resp.status_code} "
                    f"for run_id={run_id} (attempt {attempt})"
                )
        except requests.exceptions.Timeout:
            logger.warning(
                f"[SPOTIFY] Status check timed out on attempt {attempt} for run_id={run_id}"
            )
        except Exception as e:
            logger.warning(
                f"[SPOTIFY] Status check error on attempt {attempt}: {e}"
            )

        if time.monotonic() < deadline:
            logger.debug(
                f"[SPOTIFY] Sleeping {poll_interval_sec}s before next poll "
                f"(attempt {attempt} done)"
            )
            time.sleep(poll_interval_sec)

    logger.error(
        f"[SPOTIFY] TIMEOUT — no SUCCEEDED results after {timeout_sec}s "
        f"({attempt} poll attempts) for run_id={run_id}"
    )
    return None


# ---------------------------------------------------------------------------
# Full score → verify → pitch → push pipeline per item
# ---------------------------------------------------------------------------

def _process_single_item(
    idx: int,
    total: int,
    item: dict,
    speaker_id: str,
    persona_record_id: str,
    profile: dict,
    at: 'AirtableAPI',
    api_key: str,
    model: str,
) -> dict:
    """Process one Spotify podcast item through the full pipeline.

    Returns a local summary dict. Each call is independent and safe for thread pools.
    """
    local = {
        'pushed': 0,
        'skipped_duplicate': 0,
        'skipped_score_fail': 0,
        'skipped_rejected': 0,
        'failed': 0,
        'triage_counts': {'RED': 0, 'YELLOW': 0, 'GREEN': 0},
    }

    podcast_name = (
        item.get('name') or
        item.get('title') or
        ''
    )[:200].strip()

    if not podcast_name:
        logger.warning(
            f"[SPOTIFY] [{idx}/{total}] No show name — skipping. "
            f"Keys present: {list(item.keys())}"
        )
        local['failed'] += 1
        return local

    # Guard: skip episode-level items if the actor returns mixed types
    media_type = (item.get('mediaType') or item.get('type') or '').lower()
    if media_type and media_type not in ('show', 'podcast', ''):
        logger.debug(
            f"[SPOTIFY] [{idx}/{total}] Skipping non-show item "
            f"type={media_type} name='{podcast_name}'"
        )
        local['skipped_duplicate'] += 1
        return local

    logger.info(f"[SPOTIFY] [{idx}/{total}] ── Processing: '{podcast_name}'")

    # Step 1: Build scraped dict from Spotify data
    scraped = _build_scraped_from_spotify(item)
    logger.debug(
        f"[SPOTIFY] [{idx}] Built scraped dict — "
        f"url={scraped['url'] or '(none)'} "
        f"spotify_url={scraped.get('spotify_url', '(none)')} "
        f"show_id={scraped.get('spotify_show_id', '(none)')}"
    )

    # Step 2: Dedup check before expensive enrichment/Claude calls
    if at.podcast_exists(speaker_id, podcast_name):
        logger.info(f"[SPOTIFY] [{idx}] SKIP: Duplicate — '{podcast_name}'")
        local['skipped_duplicate'] += 1
        return local

    # Step 3: Contact enrichment waterfall (RSS → website → Claude → domain fallback)
    logger.info(f"[SPOTIFY] [{idx}] Running enrichment waterfall...")
    scraped = _enrich_scraped(scraped, api_key=api_key, model=model)

    email_found = scraped.get('emails', [])
    is_fallback = scraped.get('email_is_fallback', False)
    logger.info(
        f"[SPOTIFY] [{idx}] Enrichment complete — "
        f"email={'(fallback) ' if is_fallback else ''}"
        f"{email_found[0] if email_found else '(none)'}"
    )

    # Step 4: Score with Claude
    logger.info(f"[SPOTIFY] [{idx}] Scoring with Claude (event_type=Podcast)...")
    score_result = score_lead_with_claude(
        scraped=scraped,
        profile=profile,
        api_key=api_key,
        model=model,
        event_type='Podcast',
    )
    if not score_result:
        logger.warning(
            f"[SPOTIFY] [{idx}] SKIP: Scoring failed for '{podcast_name}'"
        )
        local['skipped_score_fail'] += 1
        return local

    match_score = score_result['match_score']
    triage = score_result['triage']
    best_topic = score_result['best_topic']
    triage_key = triage if triage in local['triage_counts'] else 'RED'
    local['triage_counts'][triage_key] += 1
    logger.info(
        f"[SPOTIFY] [{idx}] Score: {match_score}/100 → {triage} | "
        f"Topic: {best_topic}"
    )

    # Step 5: Verify
    logger.info(f"[SPOTIFY] [{idx}] Verifying lead...")
    verification = verify_lead(
        lead_data={
            'Conference Name': podcast_name,
            'Match Score': match_score,
            'Event Location': '',
        },
        scraped=scraped,
        profile=profile,
        api_key=api_key,
        event_type='Podcast',
    )
    logger.info(
        f"[SPOTIFY] [{idx}] Verification: {verification['status']} — "
        f"{verification.get('notes', '')}"
    )

    if verification['status'] == 'Rejected':
        logger.info(
            f"[SPOTIFY] [{idx}] SKIP: Rejected by verifier — '{podcast_name}'"
        )
        local['skipped_rejected'] += 1
        return local

    # Step 6: Generate pitch hook (only for non-RED leads)
    hook = ''
    cta = ''
    if match_score >= 35:
        logger.info(f"[SPOTIFY] [{idx}] Generating pitch hook...")
        pitch_result = generate_hook(
            profile=profile,
            scraped=scraped,
            best_topic=best_topic,
            api_key=api_key,
            model=model,
        )
        hook = pitch_result.get('hook', '')
        cta = pitch_result.get('cta', '')
        logger.info(f"[SPOTIFY] [{idx}] Hook generated ({len(hook)} chars)")
    else:
        logger.info(
            f"[SPOTIFY] [{idx}] Hook skipped — RED lead (score {match_score} < 35)"
        )

    # Contact email for payload (exclude fallback-derived and platform/placeholder emails)
    contact_email = scraped['emails'][0] if scraped.get('emails') else ''
    email_classification = classify_email(contact_email)
    real_email = contact_email if (not scraped.get('email_is_fallback') and email_classification != "invalid") else ''

    # Step 7: Build Airtable podcast payload
    podcast_url = scraped.get('spotify_url') or scraped.get('url', '')
    if podcast_url and not podcast_url.startswith('http'):
        podcast_url = f'https://{podcast_url}'

    host_name = scraped.get('contact_name') or scraped.get('publisher') or ''

    podcast_payload = {
        'Podcast Name': podcast_name,
        'Date Found': date.today().isoformat(),
        'Lead Triage': triage,
        'Match Score': match_score,
        'Podcast URL': podcast_url,
        'Best Topic': best_topic,
        'The Hook': hook,
        'CTA': cta,
        'Lead Status': 'New',
        'speaker_id': speaker_id,
        'Verification Status': verification['status'],
        'Verification Notes': verification.get('notes', ''),
        'Data Source': 'Spotify',
    }
    if host_name:
        podcast_payload['Host Name'] = host_name
    if real_email:
        podcast_payload['Contact Email'] = real_email
        podcast_payload['Contact Verified'] = email_classification
    if scraped.get('linkedin_links'):
        podcast_payload['Contact LinkedIn'] = scraped['linkedin_links'][0]
    if scraped.get('guest_form_url'):
        podcast_payload['Booking URL'] = scraped['guest_form_url']
    if persona_record_id:
        podcast_payload['persona_id'] = persona_record_id

    # Step 8: Push to Airtable Podcasts table
    push_result = at.push_podcast(podcast_payload)
    if push_result:
        local['pushed'] += 1
        logger.info(
            f"[SPOTIFY] [{idx}] PUSHED to Podcasts table: '{podcast_name}' "
            f"(id={push_result.get('id')})"
        )
    else:
        local['skipped_duplicate'] += 1
        logger.info(
            f"[SPOTIFY] [{idx}] PUSH FAILED/DUPLICATE: '{podcast_name}'"
        )

    return local


# ---------------------------------------------------------------------------
# Process all items via thread pool
# ---------------------------------------------------------------------------

def _process_and_save_leads(
    items: list,
    speaker_id: str,
    persona_record_id: str,
    profile: dict,
) -> dict:
    """Run the full pipeline on each Spotify podcast item and push to Airtable.

    Items are processed concurrently via ThreadPoolExecutor (MAX_LEAD_WORKERS).
    Each worker returns a local summary dict; results are merged in the main thread.
    """
    settings = Settings()
    at = AirtableAPI(
        api_key=settings.AIRTABLE_API_KEY,
        base_id=settings.AIRTABLE_BASE_ID,
        leads_table=settings.LEADS_TABLE,
        speakers_table=settings.SPEAKERS_TABLE,
        podcasts_table=settings.PODCASTS_TABLE,
    )

    summary = {
        'total': len(items),
        'pushed': 0,
        'skipped_duplicate': 0,
        'skipped_score_fail': 0,
        'skipped_rejected': 0,
        'failed': 0,
        'triage_counts': {'RED': 0, 'YELLOW': 0, 'GREEN': 0},
    }

    logger.info(
        f"[SPOTIFY] Starting pipeline for {len(items)} Spotify podcast items "
        f"— speaker={speaker_id} workers={MAX_LEAD_WORKERS}"
    )

    with ThreadPoolExecutor(max_workers=MAX_LEAD_WORKERS) as pool:
        futures = {
            pool.submit(
                _process_single_item,
                idx, len(items), item,
                speaker_id, persona_record_id, profile,
                at, settings.CLAUDE_API_KEY, settings.CLAUDE_MODEL,
            ): idx
            for idx, item in enumerate(items, 1)
        }
        for future in as_completed(futures):
            try:
                local = future.result()
                for key in (
                    'pushed', 'skipped_duplicate', 'skipped_score_fail',
                    'skipped_rejected', 'failed',
                ):
                    summary[key] += local[key]
                for triage_key in ('RED', 'YELLOW', 'GREEN'):
                    summary['triage_counts'][triage_key] += local['triage_counts'][triage_key]
            except Exception as e:
                logger.error(f"[SPOTIFY] Worker failed: {e}", exc_info=True)
                summary['failed'] += 1

    logger.info(
        f"[SPOTIFY] Pipeline complete for speaker={speaker_id}: "
        f"total={summary['total']} pushed={summary['pushed']} "
        f"rejected={summary['skipped_rejected']} "
        f"score_fail={summary['skipped_score_fail']} "
        f"dupes={summary['skipped_duplicate']} "
        f"triage={summary['triage_counts']}"
    )
    return summary


# ---------------------------------------------------------------------------
# Top-level orchestrator
# ---------------------------------------------------------------------------

def run_spotify_podcast_scraper(
    speaker_id: str,
    profile: dict,
    persona_record_id: str = '',
) -> None:
    """Orchestrate the full Spotify podcast scraper pipeline for one speaker.

    Designed to run inside a daemon thread alongside run_apify_podcast_scraper().
    Logs all failures and exits cleanly on timeout, missing token, or API errors.

    Args:
        speaker_id: Unique identifier for the speaker (used for Airtable dedup).
        profile: Speaker profile dict (same shape as used by the main scout pipeline).
        persona_record_id: Optional Airtable Persona record ID for relational linking.
    """
    try:
        settings = Settings()
        token = settings.APIFY_TOKEN

        if not token:
            logger.warning(
                f"[SPOTIFY] APIFY_TOKEN not configured — skipping Spotify scraper "
                f"for speaker={speaker_id}"
            )
            return

        logger.info(
            f"[SPOTIFY] ===== Spotify podcast scraper STARTING "
            f"speaker={speaker_id} persona={persona_record_id or '(none)'} ====="
        )

        # Step 1: Extract podcast-type query strings from profile (reuses Apple scraper logic)
        keywords = extract_podcast_queries(profile)
        if not keywords:
            logger.warning(
                f"[SPOTIFY] No podcast queries generated for speaker={speaker_id} — "
                f"check profile topics/industries. Aborting."
            )
            return

        # Step 2: Start the Apify actor run (blocks up to WAIT_FOR_FINISH seconds)
        run_id, items = _start_apify_run(keywords, token)
        if not run_id:
            logger.error(
                f"[SPOTIFY] Failed to start actor run for speaker={speaker_id} — aborting"
            )
            return

        # Step 3: If items not yet returned (run still in progress), poll for results
        if items is None:
            logger.info(
                f"[SPOTIFY] Polling for results — run_id={run_id} "
                f"timeout={DEFAULT_TIMEOUT}s interval={DEFAULT_POLL_INTERVAL}s"
            )
            items = _poll_for_results(
                run_id=run_id,
                token=token,
                timeout_sec=DEFAULT_TIMEOUT,
                poll_interval_sec=DEFAULT_POLL_INTERVAL,
            )
        else:
            logger.info(f"[SPOTIFY] Skipping poll — items already received from start call")

        if items is None:
            logger.error(
                f"[SPOTIFY] No results received within {DEFAULT_TIMEOUT}s timeout "
                f"for speaker={speaker_id} run_id={run_id} — terminating"
            )
            return

        if len(items) == 0:
            logger.warning(
                f"[SPOTIFY] Actor returned 0 items for speaker={speaker_id} "
                f"run_id={run_id} — nothing to process"
            )
            return

        logger.info(
            f"[SPOTIFY] Received {len(items)} Spotify podcast items — starting pipeline "
            f"for speaker={speaker_id}"
        )

        # Step 4: Full pipeline — enrich, score, verify, pitch, push
        summary = _process_and_save_leads(items, speaker_id, persona_record_id, profile)

        logger.info(
            f"[SPOTIFY] ===== Spotify podcast scraper COMPLETE "
            f"speaker={speaker_id} "
            f"pushed={summary['pushed']} "
            f"rejected={summary['skipped_rejected']} "
            f"score_fail={summary['skipped_score_fail']} "
            f"dupes={summary['skipped_duplicate']} "
            f"triage={summary['triage_counts']} ====="
        )

    except Exception as e:
        logger.error(
            f"[SPOTIFY] Unhandled exception in Spotify scraper for speaker={speaker_id}: {e}",
            exc_info=True,
        )
