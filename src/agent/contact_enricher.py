"""Contact enrichment by name.

Given a person's name and optionally their organization, runs a cost-ordered
waterfall to find their LinkedIn profile URL and email address.

Waterfall:
  1. Google → LinkedIn profile URL  (FREE — reuses googlesearch-python)
  2. Apify Bulk Decision Makers Email Finder  (paid, ~$0.80/1K)
  3. Apify Waterfall Contact Enricher         (paid, ~$4.50/1K)
  4. DNS MX verification of discovered email

Works for both conference organizers and podcast hosts — the search is
type-agnostic (name + organization name).

Used by:
- refresher.py  — fills in missing contact details during a lead/podcast refresh
- /api/contacts/enrich-by-name  — on-demand enrichment from the dashboard
"""

import logging
import re
from typing import Optional

import requests

logger = logging.getLogger(__name__)

LINKEDIN_PROFILE_RE = re.compile(
    r'https?://(?:www\.)?linkedin\.com/in/[A-Za-z0-9_%-]+/?'
)

JUNK_EMAILS = {
    'noreply', 'no-reply', 'support', 'info@example', 'example.com',
    'sentry', 'localhost', 'test@', 'admin@wordpress', 'privacy@',
    'legal@', 'abuse@',
}


def _is_junk_email(email: str) -> bool:
    return any(junk in email.lower() for junk in JUNK_EMAILS)


def enrich_contact_by_name(
    name: str,
    organization: str = '',
    apify_token: str = '',
) -> dict:
    """Find LinkedIn URL and email for a person given their name.

    Args:
        name:         Full name (e.g. "Jane Smith")
        organization: Company, conference, or podcast name — improves precision
        apify_token:  Apify API token (stages 2+3 are skipped if absent)

    Returns dict:
        linkedin_url    (str)  — LinkedIn profile URL or ''
        linkedin_source (str)  — which stage found it
        email           (str)  — best email found or ''
        email_source    (str)  — which stage found it
        email_verified  (bool) — True if DNS MX check passed
    """
    if not name or not name.strip():
        return _empty_result()

    name = name.strip()
    result = _empty_result()

    logger.info(f"[ENRICH] Starting contact enrichment for '{name}' org='{organization}'")

    # ── Stage 1: Google search → LinkedIn profile URL ─────────────────────────
    linkedin_url = _google_linkedin_search(name, organization)
    if linkedin_url:
        result['linkedin_url'] = linkedin_url
        result['linkedin_source'] = 'google_search'
        logger.info(f"[ENRICH] Stage 1: LinkedIn found → {linkedin_url}")

    # ── Stage 2: Apify Bulk Decision Makers Email Finder ──────────────────────
    if apify_token and not result['email']:
        apify_result = _apify_email_finder(name, organization, apify_token)
        if apify_result:
            if apify_result.get('email') and not _is_junk_email(apify_result['email']):
                result['email'] = apify_result['email']
                result['email_source'] = 'apify_email_finder'
                logger.info(f"[ENRICH] Stage 2: Email found → {result['email']}")
            if apify_result.get('linkedin') and not result['linkedin_url']:
                result['linkedin_url'] = apify_result['linkedin']
                result['linkedin_source'] = 'apify_email_finder'

    # ── Stage 3: Apify Waterfall Contact Enricher ─────────────────────────────
    if apify_token and (not result['email'] or not result['linkedin_url']):
        waterfall_result = _apify_waterfall_enricher(name, organization, apify_token)
        if waterfall_result:
            if waterfall_result.get('email') and not result['email'] and not _is_junk_email(waterfall_result['email']):
                result['email'] = waterfall_result['email']
                result['email_source'] = 'apify_waterfall'
                logger.info(f"[ENRICH] Stage 3: Email found → {result['email']}")
            if waterfall_result.get('linkedin') and not result['linkedin_url']:
                result['linkedin_url'] = waterfall_result['linkedin']
                result['linkedin_source'] = 'apify_waterfall'

    # ── Stage 4: DNS MX verification ──────────────────────────────────────────
    if result['email']:
        result['email_verified'] = _verify_email_mx(result['email'])
        logger.info(f"[ENRICH] Stage 4: Email MX verified={result['email_verified']}")

    logger.info(
        f"[ENRICH] Done for '{name}': "
        f"email={result['email'] or 'not found'} "
        f"linkedin={result['linkedin_url'] or 'not found'}"
    )
    return result


def _empty_result() -> dict:
    return {
        'linkedin_url': '',
        'linkedin_source': '',
        'email': '',
        'email_source': '',
        'email_verified': False,
    }


# ── Stage 1: Google → LinkedIn ────────────────────────────────────────────────

def _google_linkedin_search(name: str, organization: str = '') -> str:
    """Search Google for a LinkedIn profile URL by name + organization."""
    try:
        from googlesearch import search as google_search

        query_parts = [f'"{name}"', 'site:linkedin.com/in']
        if organization:
            query_parts.append(f'"{organization}"')
        query = ' '.join(query_parts)

        urls = list(google_search(query, num_results=5, sleep_interval=1))
        for url in urls:
            match = LINKEDIN_PROFILE_RE.search(url)
            if match:
                return match.group(0).rstrip('/')

        # Fallback: drop quotes on org name for broader match
        if organization:
            query2 = f'"{name}" {organization} linkedin.com/in'
            urls2 = list(google_search(query2, num_results=5, sleep_interval=1))
            for url in urls2:
                match = LINKEDIN_PROFILE_RE.search(url)
                if match:
                    return match.group(0).rstrip('/')

    except ImportError:
        logger.debug("[ENRICH] googlesearch not installed, skipping LinkedIn search")
    except Exception as e:
        logger.debug(f"[ENRICH] Google LinkedIn search failed: {e}")

    return ''


# ── Stage 2: Apify Bulk Decision Makers Email Finder ─────────────────────────

def _apify_email_finder(name: str, organization: str, apify_token: str) -> Optional[dict]:
    """Apify actor: snipercoder~bulk-decision-makers-email-finder"""
    try:
        actor_id = 'snipercoder~bulk-decision-makers-email-finder'
        resp = requests.post(
            f'https://api.apify.com/v2/acts/{actor_id}/runs',
            headers={'Authorization': f'Bearer {apify_token}'},
            json={'input': {'names': [name], 'company': organization}},
            params={'waitForFinish': 120},
            timeout=130,
        )
        if resp.status_code not in (200, 201):
            return None

        dataset_id = resp.json().get('data', {}).get('defaultDatasetId', '')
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
        if items and isinstance(items, list):
            item = items[0]
            result = {}
            email = item.get('email') or item.get('Email') or ''
            if email:
                result['email'] = email
            linkedin = item.get('linkedin') or item.get('LinkedIn') or item.get('linkedinUrl') or ''
            if linkedin:
                result['linkedin'] = linkedin
            return result or None

    except Exception as e:
        logger.debug(f"[ENRICH] Apify email finder error: {e}")
    return None


# ── Stage 3: Apify Waterfall Contact Enricher ────────────────────────────────

def _apify_waterfall_enricher(name: str, organization: str, apify_token: str) -> Optional[dict]:
    """Apify actor: fatihtahta~waterfall-contact-enricher"""
    try:
        actor_id = 'fatihtahta~waterfall-contact-enricher'
        payload: dict = {'names': [name]}
        if organization:
            payload['company'] = organization
        resp = requests.post(
            f'https://api.apify.com/v2/acts/{actor_id}/runs',
            headers={'Authorization': f'Bearer {apify_token}'},
            json={'input': payload},
            params={'waitForFinish': 120},
            timeout=130,
        )
        if resp.status_code not in (200, 201):
            return None

        dataset_id = resp.json().get('data', {}).get('defaultDatasetId', '')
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
        if items and isinstance(items, list):
            item = items[0]
            result = {}
            email = item.get('email') or item.get('Email') or ''
            if email:
                result['email'] = email
            linkedin = item.get('linkedin') or item.get('LinkedIn') or item.get('linkedinUrl') or ''
            if linkedin:
                result['linkedin'] = linkedin
            return result or None

    except Exception as e:
        logger.debug(f"[ENRICH] Apify waterfall enricher error: {e}")
    return None


# ── Stage 4: DNS MX verification ─────────────────────────────────────────────

def _verify_email_mx(email: str) -> bool:
    """Check domain has MX records (confirms domain accepts mail)."""
    try:
        import dns.resolver
        domain = email.split('@')[1]
        answers = dns.resolver.resolve(domain, 'MX')
        return len(answers) > 0
    except Exception:
        return False
