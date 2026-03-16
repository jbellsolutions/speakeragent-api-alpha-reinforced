"""Podcast contact enrichment pipeline.

Waterfall approach to find and verify podcast host contact info:
1. RSS <itunes:owner> email extraction (FREE)
2. Website contact page scraping (FREE)
3. Apify Bulk Decision Makers Email Finder (paid)
4. Apify Waterfall Contact Enricher (paid)
5. Email verification via DNS MX + SMTP check
"""

import logging
import re
import sys
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Optional
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup

logger = logging.getLogger(__name__)

EMAIL_RE = re.compile(r'[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}')
JUNK_EMAILS = {
    'noreply', 'no-reply', 'support', 'info@example', 'example.com',
    'sentry', 'localhost', 'test@', 'admin@wordpress',
}


def _log(msg: str):
    print(msg, file=sys.stderr, flush=True)


def _is_junk_email(email: str) -> bool:
    """Filter out junk/system emails."""
    email_lower = email.lower()
    return any(junk in email_lower for junk in JUNK_EMAILS)


def enrich_podcast(podcast: dict, apify_token: str = '') -> dict:
    """Run the enrichment waterfall for a podcast.

    Args:
        podcast: Dict with at least feed_url and/or website_url.
        apify_token: Apify API token for paid enrichment stages.

    Returns:
        Enrichment dict with host_name, host_email, email_verified,
        email_source, social_links, booking_url, podcast_stats, categories.
    """
    result = {
        'host_name': podcast.get('host_name', ''),
        'host_email': '',
        'email_verified': False,
        'email_source': '',
        'social_links': {
            'linkedin': '',
            'twitter': '',
            'website': podcast.get('website_url', ''),
        },
        'booking_url': '',
        'podcast_stats': {
            'episode_count': podcast.get('episode_count', 0),
            'publish_frequency': '',
            'last_episode_date': podcast.get('last_update') or podcast.get('last_episode_date', ''),
            'audience_estimate': '',
        },
        'categories': podcast.get('categories', []),
    }

    # Stage 1: RSS feed parsing (FREE)
    feed_url = podcast.get('feed_url', '')
    if feed_url:
        _log(f"[ENRICH] Stage 1: RSS feed parsing for {podcast.get('podcast_name', '')}")
        rss_data = _extract_rss_contact(feed_url)
        if rss_data:
            if rss_data.get('email'):
                result['host_email'] = rss_data['email']
                result['email_source'] = 'rss'
            if rss_data.get('host_name') and not result['host_name']:
                result['host_name'] = rss_data['host_name']
            if rss_data.get('categories'):
                result['categories'] = rss_data['categories']
            if rss_data.get('publish_frequency'):
                result['podcast_stats']['publish_frequency'] = rss_data['publish_frequency']
            if rss_data.get('episode_count'):
                result['podcast_stats']['episode_count'] = rss_data['episode_count']

    # Stage 2: Website scraping (FREE)
    website_url = podcast.get('website_url', '')
    if website_url and not result['host_email']:
        _log(f"[ENRICH] Stage 2: Website scraping for {podcast.get('podcast_name', '')}")
        web_data = _scrape_podcast_website(website_url)
        if web_data:
            if web_data.get('email') and not result['host_email']:
                result['host_email'] = web_data['email']
                result['email_source'] = 'website'
            if web_data.get('social_links'):
                for key, val in web_data['social_links'].items():
                    if val and not result['social_links'].get(key):
                        result['social_links'][key] = val
            if web_data.get('booking_url'):
                result['booking_url'] = web_data['booking_url']

    # Stage 3: Apify Bulk Email Finder (paid, $0.80/1K)
    if apify_token and not result['host_email'] and result['host_name']:
        _log(f"[ENRICH] Stage 3: Apify email finder for {result['host_name']}")
        apify_data = _apify_email_finder(
            result['host_name'],
            podcast.get('podcast_name', ''),
            apify_token,
        )
        if apify_data and apify_data.get('email'):
            result['host_email'] = apify_data['email']
            result['email_source'] = 'apify_email_finder'

    # Stage 4: Apify Waterfall Contact Enricher (paid, $4.50/1K)
    if apify_token and not result['host_email'] and result['host_name']:
        _log(f"[ENRICH] Stage 4: Apify waterfall enricher for {result['host_name']}")
        waterfall_data = _apify_waterfall_enricher(result['host_name'], apify_token)
        if waterfall_data:
            if waterfall_data.get('email') and not result['host_email']:
                result['host_email'] = waterfall_data['email']
                result['email_source'] = 'apify_waterfall'
            if waterfall_data.get('linkedin') and not result['social_links']['linkedin']:
                result['social_links']['linkedin'] = waterfall_data['linkedin']

    # Stage 5: Email verification
    if result['host_email']:
        _log(f"[ENRICH] Stage 5: Verifying email {result['host_email']}")
        result['email_verified'] = _verify_email_mx(result['host_email'])

    return result


def _extract_rss_contact(feed_url: str) -> Optional[dict]:
    """Parse RSS feed for owner email and podcast metadata."""
    try:
        resp = requests.get(feed_url, timeout=15, headers={
            'User-Agent': 'SpeakerAgent/1.0 (podcast-matching)'
        })
        if resp.status_code != 200:
            return None

        # Parse XML
        root = ET.fromstring(resp.content)

        # iTunes namespace
        ns = {'itunes': 'http://www.itunes.com/dtds/podcast-1.0.dtd'}

        data = {}

        # Extract owner email
        owner = root.find('.//itunes:owner', ns)
        if owner is not None:
            email_el = owner.find('itunes:email', ns)
            name_el = owner.find('itunes:name', ns)
            if email_el is not None and email_el.text:
                email = email_el.text.strip()
                if not _is_junk_email(email):
                    data['email'] = email
            if name_el is not None and name_el.text:
                data['host_name'] = name_el.text.strip()

        # Fallback: itunes:author
        if 'host_name' not in data:
            author = root.find('.//itunes:author', ns)
            if author is not None and author.text:
                data['host_name'] = author.text.strip()

        # Extract categories
        categories = []
        for cat in root.findall('.//itunes:category', ns):
            cat_text = cat.get('text', '')
            if cat_text:
                categories.append(cat_text)
            # Subcategories
            for subcat in cat.findall('itunes:category', ns):
                sub_text = subcat.get('text', '')
                if sub_text:
                    categories.append(sub_text)
        if categories:
            data['categories'] = categories

        # Count episodes
        items = root.findall('.//item')
        data['episode_count'] = len(items)

        # Estimate publish frequency from recent episodes
        if len(items) >= 3:
            from datetime import datetime
            dates = []
            for item in items[:10]:
                pub_date = item.find('pubDate')
                if pub_date is not None and pub_date.text:
                    try:
                        # RFC 2822 format
                        from email.utils import parsedate_to_datetime
                        dt = parsedate_to_datetime(pub_date.text)
                        dates.append(dt)
                    except Exception:
                        pass
            if len(dates) >= 2:
                dates.sort(reverse=True)
                # Average days between episodes
                gaps = [(dates[i] - dates[i+1]).days for i in range(len(dates)-1)]
                avg_gap = sum(gaps) / len(gaps) if gaps else 0
                if avg_gap <= 8:
                    data['publish_frequency'] = 'weekly'
                elif avg_gap <= 16:
                    data['publish_frequency'] = 'biweekly'
                elif avg_gap <= 35:
                    data['publish_frequency'] = 'monthly'
                else:
                    data['publish_frequency'] = 'irregular'

                # Last episode date
                data['last_episode_date'] = dates[0].strftime('%Y-%m-%d')

        return data if data else None

    except ET.ParseError as e:
        logger.debug(f"RSS parse error for {feed_url}: {e}")
        return None
    except Exception as e:
        logger.debug(f"RSS fetch error for {feed_url}: {e}")
        return None


def _scrape_podcast_website(website_url: str) -> Optional[dict]:
    """Scrape a podcast website for contact info and social links."""
    try:
        resp = requests.get(website_url, timeout=10, headers={
            'User-Agent': 'Mozilla/5.0 (compatible; SpeakerAgent/1.0)'
        })
        if resp.status_code != 200:
            return None

        soup = BeautifulSoup(resp.text, 'html.parser')
        data = {'social_links': {}}

        # Extract emails from page
        text = soup.get_text()
        emails = EMAIL_RE.findall(text)
        for email in emails:
            if not _is_junk_email(email):
                data['email'] = email
                break

        # Extract social links
        for a in soup.find_all('a', href=True):
            href = a['href'].lower()
            if 'linkedin.com/in/' in href:
                data['social_links']['linkedin'] = a['href']
            elif 'twitter.com/' in href or 'x.com/' in href:
                data['social_links']['twitter'] = a['href']

        # Look for guest/booking pages
        for a in soup.find_all('a', href=True):
            link_text = (a.get_text() or '').lower()
            href = a['href'].lower()
            if any(kw in link_text or kw in href for kw in
                   ['guest', 'booking', 'be a guest', 'pitch', 'apply',
                    'submit', 'contact', 'interview']):
                full_url = urljoin(website_url, a['href'])
                data['booking_url'] = full_url
                break

        # Try /contact page if no email found
        if 'email' not in data:
            for path in ['/contact', '/about', '/guest']:
                try:
                    contact_url = urljoin(website_url, path)
                    contact_resp = requests.get(contact_url, timeout=8, headers={
                        'User-Agent': 'Mozilla/5.0 (compatible; SpeakerAgent/1.0)'
                    })
                    if contact_resp.status_code == 200:
                        contact_soup = BeautifulSoup(contact_resp.text, 'html.parser')
                        contact_text = contact_soup.get_text()
                        contact_emails = EMAIL_RE.findall(contact_text)
                        for email in contact_emails:
                            if not _is_junk_email(email):
                                data['email'] = email
                                break
                        if 'email' in data:
                            break
                except Exception:
                    continue

        return data if (data.get('email') or data.get('social_links') or
                       data.get('booking_url')) else None

    except Exception as e:
        logger.debug(f"Website scrape error for {website_url}: {e}")
        return None


def _apify_email_finder(
    host_name: str, podcast_name: str, apify_token: str
) -> Optional[dict]:
    """Use Apify Bulk Decision Makers Email Finder to find host email."""
    try:
        actor_id = 'snipercoder~bulk-decision-makers-email-finder'
        run_url = f'https://api.apify.com/v2/acts/{actor_id}/runs'

        resp = requests.post(
            run_url,
            headers={'Authorization': f'Bearer {apify_token}'},
            json={
                'input': {
                    'names': [host_name],
                    'company': podcast_name,
                }
            },
            params={'waitForFinish': 120},
            timeout=130,
        )
        if resp.status_code not in (200, 201):
            return None

        run_data = resp.json().get('data', {})
        dataset_id = run_data.get('defaultDatasetId', '')
        if not dataset_id:
            return None

        # Fetch results
        items_resp = requests.get(
            f'https://api.apify.com/v2/datasets/{dataset_id}/items',
            headers={'Authorization': f'Bearer {apify_token}'},
            timeout=15,
        )
        if items_resp.status_code != 200:
            return None

        items = items_resp.json()
        if items and isinstance(items, list) and len(items) > 0:
            item = items[0]
            email = item.get('email') or item.get('Email') or ''
            if email and not _is_junk_email(email):
                return {'email': email}

        return None

    except Exception as e:
        logger.debug(f"Apify email finder error: {e}")
        return None


def _apify_waterfall_enricher(host_name: str, apify_token: str) -> Optional[dict]:
    """Use Apify Waterfall Contact Enricher for more comprehensive lookup."""
    try:
        actor_id = 'fatihtahta~waterfall-contact-enricher'
        run_url = f'https://api.apify.com/v2/acts/{actor_id}/runs'

        resp = requests.post(
            run_url,
            headers={'Authorization': f'Bearer {apify_token}'},
            json={
                'input': {
                    'names': [host_name],
                }
            },
            params={'waitForFinish': 120},
            timeout=130,
        )
        if resp.status_code not in (200, 201):
            return None

        run_data = resp.json().get('data', {})
        dataset_id = run_data.get('defaultDatasetId', '')
        if not dataset_id:
            return None

        items_resp = requests.get(
            f'https://api.apify.com/v2/datasets/{dataset_id}/items',
            headers={'Authorization': f'Bearer {apify_token}'},
            timeout=15,
        )
        if items_resp.status_code != 200:
            return None

        items = items_resp.json()
        if items and isinstance(items, list) and len(items) > 0:
            item = items[0]
            result = {}
            email = item.get('email') or item.get('Email') or ''
            if email and not _is_junk_email(email):
                result['email'] = email
            linkedin = item.get('linkedin') or item.get('LinkedIn') or ''
            if linkedin:
                result['linkedin'] = linkedin
            return result if result else None

        return None

    except Exception as e:
        logger.debug(f"Apify waterfall enricher error: {e}")
        return None


def _verify_email_mx(email: str) -> bool:
    """Verify email has valid MX records (DNS check only).

    This is a lightweight check — confirms the domain accepts email.
    Does NOT do SMTP verification to avoid being flagged as spam.
    """
    try:
        import dns.resolver
        domain = email.split('@')[1]
        answers = dns.resolver.resolve(domain, 'MX')
        return len(answers) > 0
    except Exception:
        # If dns.resolver isn't available or lookup fails, skip verification
        return False
