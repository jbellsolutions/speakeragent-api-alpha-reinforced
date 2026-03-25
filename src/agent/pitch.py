"""Hook generator using Claude API.

Generates unique, conference-specific pitch hooks for qualified leads.
Skips hook generation for RED (low-score, < 35) leads.
"""

import logging

import anthropic

logger = logging.getLogger(__name__)


def generate_hook(
    profile: dict,
    scraped: dict,
    best_topic: str,
    api_key: str,
    model: str = 'claude-sonnet-4-20250514'
) -> dict:
    """Generate a unique pitch hook and CTA for a lead.

    Returns dict with:
        hook (str): 2-3 sentence pitch, 50-80 words
        cta (str): Call to action
        suggested_talk (str): The matched topic title
    """
    conf_name = scraped.get('title') or 'the conference'
    conf_desc = scraped.get('description', '')[:300]
    contact_name = (
        scraped.get('contact_name', '') or scraped.get('host_name', '')
    ).strip()
    recipient = contact_name if contact_name else f"the person behind {conf_name}"

    prompt = f"""You are {profile.get('full_name')}, {profile.get('credentials')}, {profile.get('years_experience')} years of experience, author of "{profile.get('book_title')}".

You are writing a short personal note — 2-3 sentences, 50-80 words — to {recipient} at {conf_name}. This is not a pitch deck opener. It is the first thing a real person reads from you.

ABOUT THE EVENT:
{conf_desc}
Audience: {_guess_audience(scraped)}
Your matched topic: {best_topic}

WRITE IN FIRST PERSON — "I", "my", "me". You are {profile.get('full_name')}, speaking directly to {recipient}.

RULES:
1. Open with something genuine — connect to their world, their audience, or what makes {conf_name} worth showing up for
2. Bridge naturally to your work and why it fits THIS room
3. Casual-business tone — warm and direct, not formal, not salesy
4. Do NOT use "I'm excited to", "I'd love to", "I'm reaching out", or any corporate filler
5. End with one light, curiosity-opening sentence — not a hard CTA

Return ONLY the hook text, nothing else."""

    try:
        client = anthropic.Anthropic(api_key=api_key)
        response = client.messages.create(
            model=model,
            max_tokens=150,
            messages=[{'role': 'user', 'content': prompt}]
        )
        hook = response.content[0].text.strip()
        # Remove any surrounding quotes
        if hook.startswith('"') and hook.endswith('"'):
            hook = hook[1:-1]
    except Exception as e:
        logger.error(f"Claude hook generation failed: {e}")
        hook = _fallback_hook(profile, scraped, best_topic)

    cta = _generate_cta(profile, conf_name, best_topic)

    return {
        'hook': hook,
        'cta': cta,
        'suggested_talk': best_topic,
    }


def _guess_audience(scraped: dict) -> str:
    """Guess audience type from scraped content."""
    text = scraped.get('full_text', '').lower()
    if any(kw in text for kw in ['physician', 'doctor', 'clinician', 'nurse']):
        return 'Healthcare professionals'
    if any(kw in text for kw in ['executive', 'ceo', 'cfo', 'leadership']):
        return 'Business executives'
    if any(kw in text for kw in ['student', 'resident', 'fellow']):
        return 'Medical students and trainees'
    if any(kw in text for kw in ['pharma', 'pharmaceutical', 'biotech']):
        return 'Pharmaceutical industry professionals'
    if any(kw in text for kw in ['wellness', 'hr ', 'human resource']):
        return 'Corporate wellness and HR leaders'
    return 'Industry professionals'


def _fallback_hook(profile: dict, scraped: dict, best_topic: str) -> str:
    """Generate a basic first-person hook without Claude as fallback."""
    years = profile.get('years_experience', 'many')
    conf = scraped.get('title', 'your conference')
    topic = best_topic.split(':')[0].strip()
    contact_name = (
        scraped.get('contact_name', '') or scraped.get('host_name', '')
    ).strip()
    greeting = f"Hey {contact_name.split()[0]}" if contact_name else f"What you're building with {conf}"
    return (
        f"{greeting} — after {years} years doing this work I've gotten pretty good at "
        f"knowing when a room is right for what I have to say. {conf} feels like that room. "
        f"The conversation around {topic} is one I've been living inside, and I think "
        f"your audience would leave with something they can actually use."
    )


def _generate_cta(profile: dict, conf_name: str, topic: str) -> str:
    """Generate a soft, first-person call to action."""
    return (
        f"Happy to share more if it makes sense — even a quick yes or no helps me "
        f"know if {conf_name} is the right fit."
    )
