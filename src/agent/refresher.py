"""Refresh pipeline for existing Leads and Podcasts.

Re-scrapes the source URL, re-scores, re-verifies, and regenerates the
hook + email copy for a single existing Airtable record — without touching
Lead Status, Date Found, or the record's identity fields.
"""

import logging
from datetime import date
from typing import Optional

from config.settings import Settings
from src.agent.scraper import scrape_page
from src.agent.scoring import score_lead_with_claude, classify_triage
from src.agent.verifier import verify_lead
from src.agent.pitch import generate_hook
from src.agent.email_writer import generate_outreach_email
from src.agent.email_filter import classify_email
from src.agent.podcast_scoring import score_podcast_with_claude
from src.agent.podcast_enrichment import enrich_podcast
from src.agent.contact_enricher import enrich_contact_by_name

logger = logging.getLogger(__name__)


# ── Helpers (mirrors scout.py) ────────────────────────────────────────────────

def _extract_contact_email(scraped: dict, url: str) -> str:
    from urllib.parse import urlparse
    emails = scraped.get('emails', [])
    if emails:
        return emails[0]
    domain = ''
    try:
        parsed = urlparse(url if url.startswith('http') else f'https://{url}')
        domain = parsed.netloc.replace('www.', '').strip()
    except Exception:
        parts = url.split('/')
        domain = parts[2].replace('www.', '').strip() if len(parts) > 2 else ''
    if domain:
        text = scraped.get('full_text', '').lower()
        if any(kw in text for kw in ['podcast', 'episode', 'host', 'guest']):
            return f'guest@{domain}'
        if any(kw in text for kw in ['conference', 'summit', 'symposium', 'call for speakers']):
            return f'speakers@{domain}'
        return f'info@{domain}'
    return ''


def _guess_audience_label(scraped: dict) -> str:
    text = scraped.get('full_text', '').lower()
    if any(kw in text for kw in ['physician', 'doctor', 'clinician', 'nurse', 'medical']):
        return 'Healthcare professionals'
    if any(kw in text for kw in ['executive', 'ceo', 'cfo', 'leadership', 'c-suite']):
        return 'Business executives'
    if any(kw in text for kw in ['student', 'resident', 'fellow', 'trainee']):
        return 'Students and trainees'
    if any(kw in text for kw in ['pharma', 'pharmaceutical', 'biotech']):
        return 'Pharmaceutical and biotech professionals'
    return 'Industry professionals'


def _parse_date_to_iso(date_str: str) -> Optional[str]:
    if not date_str:
        return None
    import re
    from datetime import datetime
    date_str = date_str.strip()
    date_str = re.sub(r'(\d{1,2})\s*[-–]\s*\d{1,2}', r'\1', date_str)
    for fmt in ('%B %d, %Y', '%B %d %Y', '%b %d, %Y', '%b %d %Y', '%m/%d/%Y', '%Y-%m-%d'):
        try:
            return datetime.strptime(date_str, fmt).strftime('%Y-%m-%d')
        except ValueError:
            continue
    return None


# ── Lead (Conference) refresh ─────────────────────────────────────────────────

def refresh_lead(
    record_id: str,
    at,
    profile: dict,
    settings: Settings,
) -> dict:
    """Re-scrape, re-score, and re-generate copy for a single Conference lead.

    Preserves: Lead Status, Date Found, speaker_id, persona_id, Conference Name,
    Conference URL.
    Updates: score, triage, hook, CTA, email, contact info, dates, verification.

    Returns a summary dict with 'status' and updated field values.
    """
    lead_record = at.get_lead_by_id(record_id)
    if not lead_record:
        return {'status': 'error', 'detail': 'Lead not found'}

    fields = lead_record.get('fields', {})
    url = fields.get('Conference URL', '')
    conf_name = fields.get('Conference Name', '')
    event_type = fields.get('Type', 'Conference')

    if not url:
        return {'status': 'error', 'detail': 'No Conference URL to re-scrape'}

    logger.info(f"[REFRESH] Lead {record_id} — scraping {url}")
    scraped = scrape_page(url)
    if not scraped:
        return {'status': 'error', 'detail': f'Failed to scrape {url}'}

    # Re-score
    score_result = score_lead_with_claude(
        scraped=scraped,
        profile=profile,
        api_key=settings.CLAUDE_API_KEY,
        model=settings.CLAUDE_MODEL,
        event_type=event_type,
    )
    if not score_result:
        return {'status': 'error', 'detail': 'Scoring failed'}

    match_score = score_result['match_score']
    triage = score_result['triage']
    best_topic = score_result['best_topic']
    logger.info(f"[REFRESH] Lead {record_id} — score={match_score} triage={triage}")

    # Re-verify
    verification = verify_lead(
        lead_data={'Conference Name': conf_name, 'Match Score': match_score, 'Event Location': scraped.get('location', '')},
        scraped=scraped,
        profile=profile,
        api_key=settings.CLAUDE_API_KEY,
        event_type=event_type,
    )

    hook = ''
    cta = ''
    email_subject = ''
    email_body = ''

    if match_score >= 35:
        pitch_result = generate_hook(
            profile=profile,
            scraped=scraped,
            best_topic=best_topic,
            api_key=settings.CLAUDE_API_KEY,
            model=settings.CLAUDE_MODEL,
        )
        hook = pitch_result.get('hook', '')
        cta = pitch_result.get('cta', '')

        try:
            email_result = generate_outreach_email(
                profile=profile,
                lead={
                    'conference_name': conf_name,
                    'event_type': event_type,
                    'description': scraped.get('description', ''),
                    'audience': _guess_audience_label(scraped),
                    'location': scraped.get('location', ''),
                    'event_date': scraped.get('event_date_raw', ''),
                    'url': url,
                    'best_topic': best_topic,
                },
                api_key=settings.CLAUDE_API_KEY,
                model=settings.CLAUDE_MODEL,
            )
            email_subject = email_result.get('email_subject', '')
            email_body = email_result.get('email_body', '')
        except Exception as e:
            logger.error(f"[REFRESH] Email writer failed for {record_id}: {e}")

    # Contact info — scrape first, then name-based enrichment as fallback
    raw_email = _extract_contact_email(scraped, url)
    email_classification = classify_email(raw_email)
    contact_email = raw_email if email_classification != 'invalid' else ''
    contact_linkedin = ''
    if scraped.get('linkedin_links'):
        contact_linkedin = scraped['linkedin_links'][0]

    # Name-based enrichment when we know the contact but are still missing
    # their email or LinkedIn (pulls existing Contact Name from the record)
    contact_name = fields.get('Contact Name', '') or fields.get('Host Name', '')
    apify_token = getattr(settings, 'APIFY_TOKEN', '') or getattr(settings, 'APIFY_API_TOKEN', '')
    if contact_name and (not contact_email or not contact_linkedin):
        enriched = enrich_contact_by_name(
            name=contact_name,
            organization=conf_name,
            apify_token=apify_token,
        )
        if enriched.get('email') and not contact_email:
            contact_email = enriched['email']
            email_classification = 'valid' if enriched.get('email_verified') else 'unverified'
        if enriched.get('linkedin_url') and not contact_linkedin:
            contact_linkedin = enriched['linkedin_url']

    update_fields = {
        'Match Score': match_score,
        'Lead Triage': triage,
        'Suggested Talk': best_topic,
        'Pay Estimate': score_result.get('pay_estimate', ''),
        'The Hook': hook,
        'CTA': cta,
        'Email Subject': email_subject,
        'Email Draft': email_body,
        'Verification Status': verification['status'],
        'Verification Notes': verification.get('notes', ''),
        'Contact Email': contact_email,
        'Contact Verified': email_classification,
        'Last Refreshed': date.today().isoformat(),
    }
    if contact_linkedin:
        update_fields['Contact LinkedIn'] = contact_linkedin
    if scraped.get('location'):
        update_fields['Event Location'] = scraped['location']
    if scraped.get('guest_form_url'):
        update_fields['Guest Form URL'] = scraped['guest_form_url']
    event_date_iso = _parse_date_to_iso(scraped.get('event_date_raw', ''))
    if event_date_iso:
        update_fields['Event Date'] = event_date_iso

    result = at.update_lead(record_id, update_fields)
    if not result:
        return {'status': 'error', 'detail': 'Failed to update Airtable record'}

    logger.info(f"[REFRESH] Lead {record_id} updated — score={match_score} triage={triage}")
    return {
        'status': 'refreshed',
        'record_id': record_id,
        'match_score': match_score,
        'triage': triage,
        'best_topic': best_topic,
        'verification': verification['status'],
        'email_generated': bool(email_subject),
    }


# ── Podcast refresh ───────────────────────────────────────────────────────────

def refresh_podcast(
    record_id: str,
    at,
    profile: dict,
    settings: Settings,
) -> dict:
    """Re-enrich, re-score, and re-generate copy for a single Podcast lead.

    Preserves: Lead Status, Date Found, speaker_id, persona_id, Podcast Name.
    Updates: episode count, last episode date, score, triage, hook, CTA, email,
    contact info.

    Returns a summary dict with 'status' and updated field values.
    """
    podcast_record = at.get_podcast_by_id(record_id)
    if not podcast_record:
        return {'status': 'error', 'detail': 'Podcast not found'}

    fields = podcast_record.get('fields', {})
    podcast_name = fields.get('Podcast Name', '')
    website_url = fields.get('Website URL', '') or fields.get('Conference URL', '')
    feed_url = fields.get('Feed URL', '')

    if not website_url and not feed_url:
        return {'status': 'error', 'detail': 'No Website URL or Feed URL to re-fetch'}

    logger.info(f"[REFRESH] Podcast {record_id} — enriching '{podcast_name}'")

    # Re-run enrichment (RSS + website scraping)
    podcast_data = {
        'podcast_name': podcast_name,
        'website_url': website_url,
        'feed_url': feed_url,
        'host_name': fields.get('Host Name', ''),
        'description': fields.get('Podcast Description', ''),
        'categories': fields.get('Podcast Categories', []),
        'episode_count': fields.get('Episode Count', 0),
        'last_update': fields.get('Last Episode Date', ''),
        'listen_score': fields.get('Listen Score', 0),
    }

    enriched = enrich_podcast(podcast_data, apify_token=getattr(settings, 'APIFY_TOKEN', '') or getattr(settings, 'APIFY_API_TOKEN', ''))

    # Merge enrichment results back into podcast_data for scoring
    podcast_data['host_name'] = enriched.get('host_name') or podcast_data['host_name']
    podcast_data['episode_count'] = enriched.get('podcast_stats', {}).get('episode_count') or podcast_data['episode_count']
    podcast_data['has_guest_form'] = bool(enriched.get('booking_url'))

    # Re-score
    score_result = score_podcast_with_claude(
        podcast=podcast_data,
        profile=profile,
        api_key=settings.CLAUDE_API_KEY,
        model=settings.CLAUDE_MODEL,
    )
    if not score_result:
        return {'status': 'error', 'detail': 'Scoring failed'}

    match_score = score_result['match_score']
    triage = score_result['triage']
    best_topic = score_result['best_topic']
    logger.info(f"[REFRESH] Podcast {record_id} — score={match_score} triage={triage}")

    # Re-verify
    verification = verify_lead(
        lead_data={'Conference Name': podcast_name, 'Match Score': match_score},
        scraped={'title': podcast_name, 'description': podcast_data.get('description', ''), 'full_text': podcast_data.get('description', '')},
        profile=profile,
        api_key=settings.CLAUDE_API_KEY,
        event_type='Podcast',
    )

    hook = ''
    cta = ''
    email_subject = ''
    email_body = ''

    if match_score >= 35:
        scraped_for_pitch = {
            'title': podcast_name,
            'description': podcast_data.get('description', ''),
            'full_text': podcast_data.get('description', ''),
            'location': '',
        }
        pitch_result = generate_hook(
            profile=profile,
            scraped=scraped_for_pitch,
            best_topic=best_topic,
            api_key=settings.CLAUDE_API_KEY,
            model=settings.CLAUDE_MODEL,
        )
        hook = pitch_result.get('hook', '')
        cta = pitch_result.get('cta', '')

        try:
            email_result = generate_outreach_email(
                profile=profile,
                lead={
                    'conference_name': podcast_name,
                    'event_type': 'Podcast',
                    'description': podcast_data.get('description', ''),
                    'audience': 'Podcast listeners',
                    'location': '',
                    'event_date': '',
                    'url': website_url or feed_url,
                    'best_topic': best_topic,
                },
                api_key=settings.CLAUDE_API_KEY,
                model=settings.CLAUDE_MODEL,
            )
            email_subject = email_result.get('email_subject', '')
            email_body = email_result.get('email_body', '')
        except Exception as e:
            logger.error(f"[REFRESH] Email writer failed for podcast {record_id}: {e}")

    # Contact info — RSS/website enrichment first, then name-based fallback
    host_email = enriched.get('host_email', '')
    host_linkedin = enriched.get('social_links', {}).get('linkedin', '') or fields.get('Contact LinkedIn', '')
    if host_email:
        email_classification = classify_email(host_email)
        contact_email = host_email if email_classification != 'invalid' else ''
    else:
        contact_email = fields.get('Contact Email', '')
        email_classification = fields.get('Contact Verified', 'unverified')

    # Name-based enrichment: if we know the host name but still lack email/LinkedIn
    host_name = podcast_data['host_name']
    apify_token = getattr(settings, 'APIFY_TOKEN', '') or getattr(settings, 'APIFY_API_TOKEN', '')
    if host_name and (not contact_email or not host_linkedin):
        name_enriched = enrich_contact_by_name(
            name=host_name,
            organization=podcast_name,
            apify_token=apify_token,
        )
        if name_enriched.get('email') and not contact_email:
            contact_email = name_enriched['email']
            email_classification = 'valid' if name_enriched.get('email_verified') else 'unverified'
        if name_enriched.get('linkedin_url') and not host_linkedin:
            host_linkedin = name_enriched['linkedin_url']

    update_fields = {
        'Match Score': match_score,
        'Lead Triage': triage,
        'Suggested Talk': best_topic,
        'The Hook': hook,
        'CTA': cta,
        'Email Subject': email_subject,
        'Email Draft': email_body,
        'Verification Status': verification['status'],
        'Verification Notes': verification.get('notes', ''),
        'Contact Email': contact_email,
        'Contact Verified': email_classification,
        'Last Refreshed': date.today().isoformat(),
    }
    if host_linkedin:
        update_fields['Contact LinkedIn'] = host_linkedin
    if enriched.get('booking_url'):
        update_fields['Guest Form URL'] = enriched['booking_url']
    stats = enriched.get('podcast_stats', {})
    if stats.get('episode_count'):
        update_fields['Episode Count'] = stats['episode_count']
    if stats.get('last_episode_date'):
        update_fields['Last Episode Date'] = stats['last_episode_date']

    result = at.update_podcast(record_id, update_fields)
    if not result:
        return {'status': 'error', 'detail': 'Failed to update Airtable record'}

    logger.info(f"[REFRESH] Podcast {record_id} updated — score={match_score} triage={triage}")
    return {
        'status': 'refreshed',
        'record_id': record_id,
        'match_score': match_score,
        'triage': triage,
        'best_topic': best_topic,
        'verification': verification['status'],
        'email_generated': bool(email_subject),
    }
