"""Three-agent email copy architecture for personalized outreach.

Agent 1 (Empathetic Writer): Writes a first-person email from the speaker's desk,
    addressed to the specific person (host, booker, producer) at the destination.
    Leads with a human connection to that individual — their work, their show's
    philosophy, something real about them — then bridges to why the speaker belongs
    in front of their audience. Casual-business tone. CTA is soft and last.

Agent 2 (Authenticity Checker): Devil's advocate — checks whether the email is
    human, personal, vulnerable, and real. Specifically checks person-to-person
    connection quality. If it fails, triggers a revision.

Agent 3 (Editorial Checker): Final editorial pass — checks conversion potential,
    subject line strength, clarity of ask, and makes surgical edits if needed.

Lead dict supports these contact-person fields (populated by enrichment pipeline):
    contact_name     — full name of the person being addressed
    contact_title    — their role/title (e.g. "host", "executive producer")
    contact_linkedin — their LinkedIn profile URL
    contact_bio      — 1-3 sentence snippet about them (from LinkedIn/web)
    host_name        — fallback if contact_name not set (podcasts)
"""

import logging

import anthropic

logger = logging.getLogger(__name__)


def generate_outreach_email(
    profile: dict,
    lead: dict,
    api_key: str,
    model: str = 'claude-sonnet-4-20250514',
    max_revisions: int = 2,
) -> dict:
    """Run three-agent pipeline to produce a personalized outreach email.

    Args:
        profile: Speaker profile dict (full_name, bio, credentials, topics, etc.)
        lead: Lead data dict (conference_name, event_type, description, audience,
              location, event_date, url, best_topic)
        api_key: Anthropic API key.
        model: Claude model to use.
        max_revisions: Max times Agent 2 can send back to Agent 1 for rewrite.

    Returns:
        dict with keys:
            email_subject (str)
            email_body (str)
            authenticity_score (int 1-10)
            editorial_score (int 1-10)
            revision_count (int)
            notes (str)
    """
    client = anthropic.Anthropic(api_key=api_key)

    # Agent 1: Empathetic Writer — first draft
    email_subject, email_body = _write_email(client, model, profile, lead)

    # Agent 2: Authenticity check + revision loop
    auth_result = {'score': 7, 'passes': True, 'critique': ''}
    revision_count = 0

    for attempt in range(max_revisions + 1):
        auth_result = _check_authenticity(client, model, profile, lead, email_subject, email_body)
        if auth_result['passes']:
            break
        if attempt < max_revisions:
            email_subject, email_body = _revise_email(
                client, model, profile, lead,
                email_subject, email_body, auth_result['critique']
            )
            revision_count += 1

    # Agent 3: Editorial check + final polish
    editorial_result = _check_editorial(client, model, profile, lead, email_subject, email_body)

    return {
        'email_subject': editorial_result.get('final_subject', email_subject),
        'email_body': editorial_result.get('final_body', email_body),
        'authenticity_score': auth_result.get('score', 7),
        'editorial_score': editorial_result.get('score', 7),
        'revision_count': revision_count,
        'notes': editorial_result.get('notes', ''),
    }


# ── Agent 1: Empathetic Writer ─────────────────────────────────────────────

def _write_email(client, model: str, profile: dict, lead: dict) -> tuple:
    """Agent 1: Write a first-person email from the speaker to the contact person."""
    speaker_ctx = _build_speaker_context(profile)
    lead_ctx = _build_lead_context(lead)
    person_ctx = _build_person_context(lead)
    speaker_name = profile.get('full_name', 'the speaker')
    lead_name = lead.get('conference_name', lead.get('title', 'your event'))
    years = profile.get('years_experience', 'many')

    contact_name = (
        lead.get('contact_name', '')
        or lead.get('host_name', '')
    ).strip()
    has_person_info = bool(
        contact_name
        or lead.get('contact_bio', '')
        or lead.get('contact_linkedin', '')
    )

    if contact_name:
        recipient_line = f"You are writing directly to {contact_name} — a real person, not a booking form."
        open_guidance = (
            f"Open by connecting with {contact_name} as a person. "
            "Reference something real and specific about them — their work, "
            "their show's point of view, a theme they champion, or something "
            "from their background that genuinely resonates with you. "
            "Make it clear you know who they are, not just what their show is called."
        )
    else:
        recipient_line = f"You are writing to the person who books or hosts {lead_name} — you don't have their name, but you are still writing to a human being, not a logo."
        open_guidance = (
            f"Open by connecting with the soul of {lead_name} — the reason it exists, "
            "the community it serves, what makes it different. Show that you have paid "
            "attention to their work, not just googled their name. Make the reader feel "
            "seen and valued before you say anything about yourself."
        )

    prompt = f"""You are {speaker_name}. You are at your desk writing a personal note — not a pitch deck, not a template, a note.

{recipient_line}

You have {years} years of experience. You are a practitioner, not just a speaker. You have a real mission. But right now none of that matters until you make a human connection first.

{open_guidance}

THEN — and only then — bridge naturally to why you think your work could genuinely serve their audience. This is not a hard sell. It is one professional reaching out to another, saying: I think there's something here worth a conversation.

{speaker_ctx}

{lead_ctx}

{person_ctx}

TONE & STYLE:
- Casual business — like a thoughtful text from a colleague, not a cover letter
- Warm, direct, unhurried — you are not desperate, you are interested
- First person throughout: "I", "my", "me" — your voice, your words
- 150-220 words in the body
- NO bullet points, NO headers, NO "I'm reaching out because", NO "I'd love to"
- NO "I'm excited to...", NO corporate filler, NO AI transitions ("Furthermore", "Additionally")
- Write like a busy human who carved out 10 minutes to say something real

STRUCTURE (natural flow, not rigid sections):
1. Personal connection — to them as a person or to what their show/conference stands for
2. The bridge — one or two sentences connecting your work to their world
3. The value — what their audience would actually walk away with (concrete, not vague)
4. Soft close — a low-pressure ask; "happy to chat if it makes sense", "curious if there's a fit", a simple yes/no question

Return in this EXACT format (nothing before SUBJECT:, nothing after the body):
SUBJECT: [subject line — conversational, not a press release headline]
---
[email body]"""

    try:
        response = client.messages.create(
            model=model,
            max_tokens=600,
            messages=[{'role': 'user', 'content': prompt}]
        )
        text = response.content[0].text.strip()
        return _parse_email_response(text, profile, lead)
    except Exception as e:
        logger.error(f"[EmailWriter] Agent 1 failed: {e}")
        return _fallback_email(profile, lead)


# ── Agent 2: Authenticity Checker ─────────────────────────────────────────

def _check_authenticity(client, model: str, profile: dict, lead: dict,
                         subject: str, body: str) -> dict:
    """Agent 2: Devil's advocate — checks human, personal, vulnerable, real."""
    speaker_name = profile.get('full_name', 'the speaker')
    lead_name = lead.get('conference_name', lead.get('title', 'the destination'))

    contact_name = (
        lead.get('contact_name', '') or lead.get('host_name', '')
    ).strip()
    has_person_info = bool(
        contact_name
        or lead.get('contact_bio', '')
        or lead.get('contact_linkedin', '')
    )
    recipient_label = contact_name if contact_name else f"the team at {lead_name}"

    # Criterion 3 adapts based on whether we actually have person info
    if has_person_info:
        criterion_3 = (
            "3. PERSON-TO-PERSON — Does it connect with the INDIVIDUAL being "
            "addressed (their work, their perspective, who they are) — not just "
            "their conference or podcast brand?"
        )
    else:
        criterion_3 = (
            "3. PERSON-TO-PERSON — Does it feel addressed to a specific human "
            "(even unnamed) rather than a faceless organization? Does it read like "
            "one person talking to another, not a press release or form letter?"
        )

    prompt = f"""You are a seasoned communications expert and ruthless detector of AI-generated or templated content. Your job is to be a devil's advocate.

{speaker_name} ({profile.get('years_experience', '?')} years experience, {profile.get('credentials', '')}) has written the following outreach email to {recipient_label} at {lead_name}.

SUBJECT: {subject}

EMAIL:
{body}

Evaluate on FIVE criteria. Score each 1-10:

1. HUMAN — Does this read like a real person wrote it, or AI / template?
2. PERSONAL — Is it specific to this speaker AND this recipient, or generic filler?
{criterion_3}
4. VULNERABLE — Does the speaker show genuine humanity, stakes, or authentic feeling?
5. REAL — Would the recipient feel this was written specifically to them, not copy-pasted?

Overall score = average of five (round to integer).
PASS threshold: 7 or above. FAIL: below 7.

Return in this EXACT format:
SCORE: [1-10]
PASSES: [YES or NO]
CRITIQUE: [2-3 specific, blunt sentences. Name exact phrases that sound templated or AI. Specifically flag if the email talks to the brand/venue instead of the person. Say what to fix.]"""

    try:
        response = client.messages.create(
            model=model,
            max_tokens=300,
            messages=[{'role': 'user', 'content': prompt}]
        )
        text = response.content[0].text.strip()

        score = 7
        passes = True
        critique = ''

        for line in text.split('\n'):
            line = line.strip()
            if line.startswith('SCORE:'):
                try:
                    score = int(line.replace('SCORE:', '').strip())
                except ValueError:
                    pass
            elif line.startswith('PASSES:'):
                passes = 'YES' in line.upper()
            elif line.startswith('CRITIQUE:'):
                critique = line.replace('CRITIQUE:', '').strip()

        logger.info(f"[EmailWriter] Agent 2 score={score} passes={passes}")
        return {'score': score, 'passes': passes, 'critique': critique}
    except Exception as e:
        logger.error(f"[EmailWriter] Agent 2 failed: {e}")
        return {'score': 7, 'passes': True, 'critique': ''}


def _revise_email(client, model: str, profile: dict, lead: dict,
                   subject: str, body: str, critique: str) -> tuple:
    """Revise email based on Agent 2 critique."""
    speaker_name = profile.get('full_name', 'the speaker')
    lead_name = lead.get('conference_name', lead.get('title', 'the destination'))

    contact_name = (
        lead.get('contact_name', '') or lead.get('host_name', '')
    ).strip()
    contact_bio = lead.get('contact_bio', '')
    recipient_label = contact_name if contact_name else f"the person at {lead_name}"

    prompt = f"""You are {speaker_name}. A communications expert reviewed your outreach email and gave you this critique:

CRITIQUE: {critique}

YOUR ORIGINAL EMAIL:
Subject: {subject}
---
{body}

Rewrite it. Keep what works. Fix what sounds generic or AI-generated.

The most important thing: this email goes to a real person — {recipient_label}. If you are talking to their brand or their show instead of to THEM as a human being, fix that first.{(' Here is what you know about them: ' + contact_bio) if contact_bio else ''}

Reminders:
- You are {speaker_name}, {profile.get('credentials', '')}, {profile.get('years_experience', '')} years of experience
- Casual-business tone — warm, direct, human — not corporate
- First person throughout, 150-220 words
- CTA is soft and at the end, not the centerpiece

Return in this EXACT format:
SUBJECT: [subject line]
---
[email body]"""

    try:
        response = client.messages.create(
            model=model,
            max_tokens=600,
            messages=[{'role': 'user', 'content': prompt}]
        )
        text = response.content[0].text.strip()
        return _parse_email_response(text, profile, lead)
    except Exception as e:
        logger.error(f"[EmailWriter] Revision failed: {e}")
        return subject, body


# ── Agent 3: Editorial Checker ─────────────────────────────────────────────

def _check_editorial(client, model: str, profile: dict, lead: dict,
                      subject: str, body: str) -> dict:
    """Agent 3: Editorial check — conversion potential, subject line, final polish."""
    lead_type = lead.get('event_type', 'Conference')

    prompt = f"""You are a senior editor who has reviewed thousands of speaker outreach emails. Your job: final editorial pass.

This email has already passed a human-authenticity check. Now assess conversion potential:
1. Will this get a RESPONSE? (Does it give the recipient a clear reason to reply?)
2. Does it pass the PERSONAL TEST? (Would a booker feel this was written specifically to them?)
3. Is the SUBJECT LINE strong? (Compelling — would they open it?)
4. Is the ASK clear and low-pressure?

TYPE OF LEAD: {lead_type}

SUBJECT: {subject}

EMAIL:
{body}

If the email is strong, return it as-is. If you see one or two specific improvements (a weak phrase, a generic ending, a subject line that undersells), make those surgical edits only — do NOT rewrite the whole thing.

Return in this EXACT format:
SCORE: [1-10]
NOTES: [1-2 sentences on overall quality and what you changed, if anything]
FINAL SUBJECT: [subject line — same or improved]
---
[final email body — same or lightly edited]"""

    try:
        response = client.messages.create(
            model=model,
            max_tokens=700,
            messages=[{'role': 'user', 'content': prompt}]
        )
        text = response.content[0].text.strip()

        score = 7
        notes = ''
        final_subject = subject
        final_body = body
        body_lines = []
        body_started = False

        for line in text.split('\n'):
            if body_started:
                body_lines.append(line)
                continue
            stripped = line.strip()
            if stripped.startswith('SCORE:'):
                try:
                    score = int(stripped.replace('SCORE:', '').strip())
                except ValueError:
                    pass
            elif stripped.startswith('NOTES:'):
                notes = stripped.replace('NOTES:', '').strip()
            elif stripped.startswith('FINAL SUBJECT:'):
                final_subject = stripped.replace('FINAL SUBJECT:', '').strip()
            elif stripped == '---':
                body_started = True

        if body_lines:
            final_body = '\n'.join(body_lines).strip()

        logger.info(f"[EmailWriter] Agent 3 score={score}")
        return {
            'score': score,
            'notes': notes,
            'final_subject': final_subject,
            'final_body': final_body,
        }
    except Exception as e:
        logger.error(f"[EmailWriter] Agent 3 failed: {e}")
        return {'score': 7, 'notes': '', 'final_subject': subject, 'final_body': body}


# ── Helpers ────────────────────────────────────────────────────────────────

def _build_speaker_context(profile: dict) -> str:
    """Build rich speaker context string for prompts."""
    topics = profile.get('topics', [])
    topic_list = '\n'.join([
        f"  - {t.get('topic', '')}: {t.get('description', '')[:200]}"
        for t in topics[:3]
    ])

    discussion_points = profile.get('discussion_points', [])
    dp_list = '\n'.join([f"  - {dp}" for dp in discussion_points[:5]])

    bio = profile.get('bio', '')

    return f"""ABOUT YOU (the speaker writing this email):
Name: {profile.get('full_name', '')}
Credentials: {profile.get('credentials', '')}
Title: {profile.get('professional_title', '')}
Years of Experience: {profile.get('years_experience', '')}
Book: {profile.get('book_title', '')}
LinkedIn: {profile.get('linkedin', '')}
Website: {profile.get('website', '')}

YOUR BIO (draw from this — your story, your expertise, your impact):
{bio[:800] if bio else '(Not provided)'}

YOUR SPEAKING TOPICS:
{topic_list if topic_list else '(See bio)'}

YOUR KEY DISCUSSION POINTS:
{dp_list if dp_list else '(See topics)'}"""


def _build_lead_context(lead: dict) -> str:
    """Build destination/lead context string for prompts."""
    return f"""THE SHOW / EVENT (use this to understand the world you're writing into):
Name: {lead.get('conference_name', lead.get('title', ''))}
Type: {lead.get('event_type', 'Conference')}
Theme / Description: {lead.get('description', '')[:400]}
Audience: {lead.get('audience', 'Industry professionals')}
Location: {lead.get('location', '')}
Date: {lead.get('event_date', '')}
URL: {lead.get('url', '')}
Best matched topic from your repertoire: {lead.get('best_topic', '')}"""


def _build_person_context(lead: dict) -> str:
    """Build contact-person context block for prompts.

    Pulls from contact_name / contact_title / contact_linkedin / contact_bio
    on the lead dict (populated by enrichment pipeline). Falls back to
    host_name for podcasts. Returns an empty string if no person data exists.
    """
    contact_name = (
        lead.get('contact_name', '') or lead.get('host_name', '')
    ).strip()
    contact_title = lead.get('contact_title', '').strip()
    contact_linkedin = (
        lead.get('contact_linkedin', '')
        or lead.get('social_links', {}).get('linkedin', '')
    ).strip()
    contact_bio = lead.get('contact_bio', '').strip()

    if not any([contact_name, contact_linkedin, contact_bio]):
        return (
            "PERSON YOU ARE WRITING TO: You don't have their name or profile. "
            "That's okay — write to the human behind the work. Talk to them like "
            "you're texting the one person who'll read this. 'Hey — I've been "
            "watching what you're doing with...' style. Never 'Dear Team' or "
            "'Dear Organizer'. Just talk to them."
        )

    lines = ["THE PERSON YOU ARE WRITING TO (make a human connection with them):"]
    if contact_name:
        title_str = f" — {contact_title}" if contact_title else ""
        lines.append(f"Name: {contact_name}{title_str}")
    if contact_linkedin:
        lines.append(f"LinkedIn: {contact_linkedin}")
    if contact_bio:
        lines.append(f"About them: {contact_bio[:400]}")
    lines.append(
        "\nUse this to open with something genuine — a specific observation about their "
        "work, a theme they care about, or something in their background that connects "
        "to your own story. Do NOT compliment them generically. Be specific."
    )
    return '\n'.join(lines)


def _parse_email_response(text: str, profile: dict, lead: dict) -> tuple:
    """Parse SUBJECT / --- / body format from Claude response."""
    if 'SUBJECT:' in text and '---' in text:
        parts = text.split('---', 1)
        subject = parts[0].replace('SUBJECT:', '').strip()
        body = parts[1].strip()
        return subject, body

    # Fallback: first line is subject
    lines = text.split('\n')
    subject = lines[0].replace('Subject:', '').replace('SUBJECT:', '').strip()
    body = '\n'.join(lines[1:]).strip()
    if subject and body:
        return subject, body

    return _fallback_email(profile, lead)


def _fallback_email(profile: dict, lead: dict) -> tuple:
    """Generate a minimal fallback email when Claude is unavailable."""
    name = profile.get('full_name', '')
    cred = profile.get('credentials', '')
    years = profile.get('years_experience', 'many')
    lead_name = lead.get('conference_name', lead.get('title', 'your event'))
    topic = lead.get('best_topic', '').split(':')[0].strip()
    contact_name = (
        lead.get('contact_name', '') or lead.get('host_name', '')
    ).strip()

    greeting = f"Hey {contact_name.split()[0]}," if contact_name else "Hey,"
    subject = f"Speaking proposal — {topic}" if topic else f"Quick note re: {lead_name}"

    body = (
        f"{greeting}\n\n"
        f"I've been following {lead_name} for a while and the work you're doing there "
        f"genuinely resonates with me. The audience you've built — people who care enough "
        f"to show up — is exactly the kind I do my best work in front of.\n\n"
        f"I'm {name}{', ' + cred if cred else ''}. After {years} years in this field I've "
        f"stopped collecting credentials and started focusing on what actually moves people. "
        f"{'The topic I have in mind — ' + topic + ' — ' if topic else ''}I think it lands "
        f"differently when the room is already invested, which yours is.\n\n"
        f"Would it make sense to find 15 minutes? Happy to make it easy on your end."
    )
    return subject, body
