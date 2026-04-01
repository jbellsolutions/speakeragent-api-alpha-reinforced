"""Hook generator using Claude API.

Generates unique, first-person pitch hooks for qualified leads.
Hook + CTA are both AI-generated per lead (not templated).
Skips hook generation for RED (low-score, < 35) leads.
"""

import logging
import random

import anthropic
import anthropic as _anthropic_module
from tenacity import retry, stop_after_attempt, wait_exponential, retry_if_exception_type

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
        cta (str): Soft close, 15-25 words
        suggested_talk (str): The matched topic title
    """
    conf_name = scraped.get('title') or 'the conference'
    conf_desc = scraped.get('description', '')[:300]
    contact_name = (
        scraped.get('contact_name', '') or scraped.get('host_name', '')
    ).strip()

    # Build recipient-aware prompt framing
    if contact_name:
        recipient_line = (
            f"You are writing a short personal note to {contact_name} at "
            f"{conf_name}. You know who they are. Speak to them directly."
        )
    else:
        recipient_line = (
            f"You are writing a short personal note to whoever runs {conf_name}. "
            f"You don't have their name — that's fine. Write like you're texting "
            f"the one person who'll read this. 'Hey — I've been watching what "
            f"you're doing with {conf_name}...' style. Do NOT say 'Dear Team', "
            f"'Dear Conference Organizer', or anything that exposes the gap. "
            f"Just talk to them."
        )

    prompt = f"""You are {profile.get('full_name')}, {profile.get('credentials')}, {profile.get('years_experience')} years of experience, author of "{profile.get('book_title')}".

{recipient_line}

This is not a pitch deck opener. It is the first thing a real person reads from you.

ABOUT THE EVENT:
{conf_desc}
Audience: {_guess_audience(scraped)}
Your matched topic: {best_topic}

WRITE IN FIRST PERSON — "I", "my", "me". You are {profile.get('full_name')}.

RULES:
1. Open with something genuine — connect to their world, their audience, or what makes {conf_name} worth showing up for
2. Bridge naturally to your work and why it fits THIS room
3. Casual-business tone — warm and direct, not formal, not salesy
4. Do NOT use "I'm excited to", "I'd love to", "I'm reaching out", or any corporate filler
5. Do NOT use "Furthermore", "Additionally", "In addition", or any AI transitions
6. The hook is the connection. The CTA is a separate soft close.

Return in this EXACT format:
HOOK: [your 2-3 sentence note, 50-80 words — the connection and the bridge]
CTA: [one soft-close sentence, 15-25 words — a low-pressure question or offer]"""

    hook = ''
    cta = ''

    @retry(
        stop=stop_after_attempt(3),
        wait=wait_exponential(multiplier=1, min=2, max=30),
        retry=retry_if_exception_type((Exception,)),
        reraise=True,
    )
    def _call_claude_hook():
        client = anthropic.Anthropic(api_key=api_key)
        return client.messages.create(
            model=model,
            max_tokens=200,
            messages=[{'role': 'user', 'content': prompt}]
        )

    try:
        response = _call_claude_hook()
        text = response.content[0].text.strip()

        # Remove surrounding quotes if present
        if text.startswith('"') and text.endswith('"'):
            text = text[1:-1]

        # Parse HOOK: / CTA: format
        hook, cta = _parse_hook_cta(text)

    except Exception as e:
        logger.error(f"Claude hook generation failed: {e}")
        hook = _fallback_hook(profile, scraped, best_topic)

    # Fallback CTA if AI didn't produce one or parsing failed
    if not cta:
        cta = _fallback_cta(conf_name)

    return {
        'hook': hook,
        'cta': cta,
        'suggested_talk': best_topic,
    }


def generate_conf_regen_single_shot(
    profile: dict,
    scraped: dict,
    lead: dict,
    best_topic: str,
    api_key: str,
    model: str = 'claude-sonnet-4-20250514',
) -> dict:
    """Generate hook, CTA, email subject, and email body in a single LLM call.

    Used during conference regen to cut 3-4 sequential calls down to 1.

    Returns dict with keys: hook, cta, email_subject, email_body.
    """
    conf_name = scraped.get('title') or 'the conference'
    conf_desc = scraped.get('description', '')[:300]
    contact_name = (
        scraped.get('contact_name', '') or scraped.get('host_name', '')
    ).strip()
    contact_bio = lead.get('contact_bio', '').strip()
    contact_linkedin = lead.get('contact_linkedin', '').strip()
    speaker_name = profile.get('full_name', '')
    years = profile.get('years_experience', 'many')

    if contact_name:
        recipient_hook_line = (
            f"You are writing to {contact_name} at {conf_name}. "
            f"You know who they are. Speak to them directly."
        )
        recipient_email_line = f"You are writing directly to {contact_name} — a real person, not a booking form."
        open_guidance = (
            f"Open by connecting with {contact_name} as a person. "
            "Reference something real and specific about them — their work, "
            "their show's point of view, or something from their background "
            "that genuinely resonates with you."
        )
    else:
        recipient_hook_line = (
            f"You are writing to whoever runs {conf_name}. "
            f"Write like you're texting the one person who'll read this. "
            f"Do NOT say 'Dear Team' or 'Dear Conference Organizer'."
        )
        recipient_email_line = (
            f"You are writing to the person who books or hosts {conf_name} — "
            "you don't have their name, but you are still writing to a human being."
        )
        open_guidance = (
            f"Open by connecting with the soul of {conf_name} — the reason it exists, "
            "the community it serves, what makes it different."
        )

    person_block = ''
    if any([contact_name, contact_bio, contact_linkedin]):
        lines = ['THE PERSON YOU ARE WRITING TO:']
        if contact_name:
            lines.append(f"Name: {contact_name}")
        if contact_linkedin:
            lines.append(f"LinkedIn: {contact_linkedin}")
        if contact_bio:
            lines.append(f"About them: {contact_bio[:400]}")
        person_block = '\n'.join(lines)

    topics = profile.get('topics', [])
    topic_list = '\n'.join([
        f"  - {t.get('topic', '')}: {t.get('description', '')[:150]}"
        for t in topics[:3]
    ])

    prompt = f"""You are {speaker_name}, {profile.get('credentials', '')}, {years} years of experience, author of "{profile.get('book_title', '')}".

{recipient_hook_line}

Generate FOUR things in a single pass:

HOOK (2-3 sentences, 50-80 words): A personal opening that connects your work to this specific event. First person. Warm and direct.
CTA (1 sentence, 15-25 words): A soft-close — low-pressure question or offer. Not desperate.
SUBJECT LINE: Conversational — what a real person would write, not a press release.
EMAIL BODY (150-220 words): A full outreach email. {recipient_email_line} {open_guidance} Then bridge naturally to why your work serves their audience. Soft CTA at the end. No bullet points, no headers, no "I'm reaching out because", no corporate filler.

ABOUT THE EVENT:
Name: {conf_name}
Description: {conf_desc}
Audience: {_guess_audience(scraped)}
Location: {lead.get('location', '')}
Date: {lead.get('event_date', '')}
Your matched topic: {best_topic}

ABOUT YOU:
Credentials: {profile.get('credentials', '')}
Bio: {profile.get('bio', '')[:600]}
Topics: {topic_list}

{person_block}

Return in this EXACT format — nothing before HOOK:, nothing after the email body:
HOOK: [hook text]
CTA: [cta text]
SUBJECT: [subject line]
---
[email body]"""

    @retry(
        stop=stop_after_attempt(3),
        wait=wait_exponential(multiplier=1, min=2, max=30),
        retry=retry_if_exception_type((Exception,)),
        reraise=True,
    )
    def _call_claude_regen():
        client = anthropic.Anthropic(api_key=api_key)
        return client.messages.create(
            model=model,
            max_tokens=700,
            messages=[{'role': 'user', 'content': prompt}],
        )

    try:
        response = _call_claude_regen()
        text = response.content[0].text.strip()
        return _parse_single_shot(text, profile, scraped, lead, best_topic)
    except Exception as e:
        logger.error(f"[SingleShot] Conference regen failed: {e}")
        hook = _fallback_hook(profile, scraped, best_topic)
        cta = _fallback_cta(conf_name)
        subject, body = _fallback_conf_email(profile, lead)
        return {'hook': hook, 'cta': cta, 'email_subject': subject, 'email_body': body}


def _parse_single_shot(text: str, profile: dict, scraped: dict, lead: dict, best_topic: str) -> dict:
    """Parse the combined HOOK/CTA/SUBJECT/email body response."""
    hook = ''
    cta = ''
    subject = ''
    body = ''

    # Split on --- to separate header fields from email body
    if '---' in text:
        header, body = text.split('---', 1)
        body = body.strip()
    else:
        header = text

    for line in header.split('\n'):
        stripped = line.strip()
        if stripped.startswith('HOOK:'):
            hook = stripped[5:].strip().strip('"')
        elif stripped.startswith('CTA:'):
            cta = stripped[4:].strip().strip('"')
        elif stripped.startswith('SUBJECT:'):
            subject = stripped[8:].strip().strip('"')

    conf_name = scraped.get('title') or 'the conference'
    if not hook:
        hook = _fallback_hook(profile, scraped, best_topic)
    if not cta:
        cta = _fallback_cta(conf_name)
    if not subject or not body:
        fb_subject, fb_body = _fallback_conf_email(profile, lead)
        subject = subject or fb_subject
        body = body or fb_body

    return {'hook': hook, 'cta': cta, 'email_subject': subject, 'email_body': body}


def _fallback_conf_email(profile: dict, lead: dict) -> tuple:
    """Minimal fallback email for conference regen when Claude is unavailable."""
    name = profile.get('full_name', '')
    cred = profile.get('credentials', '')
    years = profile.get('years_experience', 'many')
    conf_name = lead.get('conference_name', 'your event')
    topic = lead.get('best_topic', '').split(':')[0].strip()
    contact_name = (lead.get('contact_name', '') or lead.get('host_name', '')).strip()

    greeting = f"Hey {contact_name.split()[0]}," if contact_name else "Hey,"
    subject = f"Speaking proposal — {topic}" if topic else f"Quick note re: {conf_name}"
    body = (
        f"{greeting}\n\n"
        f"I've been watching what {conf_name} is building and the audience you've "
        f"put together is exactly the kind I do my best work in front of.\n\n"
        f"I'm {name}{', ' + cred if cred else ''}. After {years} years in this space "
        f"my take on {topic + ' ' if topic else ''}has been shaped by real practice, "
        f"not theory — and I think that distinction matters to your people.\n\n"
        f"Would it make sense to find 15 minutes to see if there's a fit?"
    )
    return subject, body


def _parse_hook_cta(text: str) -> tuple:
    """Parse HOOK: / CTA: format from Claude response.

    Returns (hook, cta). If markers not found, treats full text as hook
    and returns empty cta for fallback handling.
    """
    hook = ''
    cta = ''

    if 'HOOK:' in text and 'CTA:' in text:
        # Split on CTA: first (it comes after HOOK:)
        parts = text.split('CTA:', 1)
        hook_part = parts[0]
        cta = parts[1].strip() if len(parts) > 1 else ''

        # Clean up HOOK: prefix
        hook = hook_part.replace('HOOK:', '').strip()

        # Remove surrounding quotes from each
        for s in [hook, cta]:
            if s.startswith('"') and s.endswith('"'):
                s = s[1:-1]
        hook = hook.strip('"')
        cta = cta.strip('"')

    elif 'HOOK:' in text:
        hook = text.replace('HOOK:', '').strip().strip('"')
    else:
        # No markers — treat whole text as hook
        hook = text.strip().strip('"')

    return hook, cta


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
    """Generate a first-person fallback hook when Claude is unavailable."""
    years = profile.get('years_experience', 'many')
    conf = scraped.get('title', 'your conference')
    topic = best_topic.split(':')[0].strip()
    contact_name = (
        scraped.get('contact_name', '') or scraped.get('host_name', '')
    ).strip()

    first_name = contact_name.split()[0] if contact_name else ''

    variants = [
        (
            f"{'Hey ' + first_name + ' — ' if first_name else 'Hey — '}"
            f"after {years} years doing this work I've gotten pretty good at "
            f"knowing when a room is right for what I have to say. {conf} feels "
            f"like that room. The conversation around {topic} is one I've been "
            f"living inside, and I think your audience would leave with something "
            f"they can actually use."
        ),
        (
            f"{'Hey ' + first_name + ', ' if first_name else ''}"
            f"I've been paying attention to what {conf} is doing and the audience "
            f"you've built is exactly the kind I do my best work with. After "
            f"{years} years in this space, my take on {topic} has been shaped by "
            f"real-world practice, not theory — and I think that distinction matters "
            f"to your people."
        ),
        (
            f"{'Hey ' + first_name + ' — ' if first_name else ''}"
            f"What drew me to {conf} is the kind of people who show up. After "
            f"{years} years working on {topic}, I've learned that the right room "
            f"changes the conversation. I think yours is that room."
        ),
        (
            f"{'Hey ' + first_name + ', ' if first_name else ''}"
            f"There's a specific reason I'm reaching out about {conf} and not "
            f"somewhere else. The work your audience is doing lines up with what "
            f"I've spent {years} years building around {topic} — not in a general "
            f"way, but in the specifics."
        ),
    ]
    return random.choice(variants)


def _fallback_cta(conf_name: str) -> str:
    """Return a varied, first-person soft CTA when AI doesn't produce one."""
    variants = [
        f"Would it be worth a quick conversation to see if there's a fit?",
        f"Curious if this lands with you — happy to hear either way.",
        f"If this makes sense for {conf_name}, I'm easy to reach. If not, no worries at all.",
        f"Would a 10-minute call make sense, or is there a better way to explore this?",
    ]
    return random.choice(variants)
