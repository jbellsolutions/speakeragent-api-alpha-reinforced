"""Three-agent email copy architecture for personalized outreach.

Agent 1 (Empathetic Writer): Writes a first-person email from the speaker's desk,
    drawing on their bio, credentials, years of experience, and deep knowledge of
    the destination (conference/podcast).

Agent 2 (Authenticity Checker): Devil's advocate — checks whether the email is
    human, personal, vulnerable, and real. If it fails, triggers a revision.

Agent 3 (Editorial Checker): Final editorial pass — checks conversion potential,
    subject line strength, clarity of ask, and makes surgical edits if needed.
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
    """Agent 1: Write a first-person email from the speaker's perspective."""
    speaker_ctx = _build_speaker_context(profile)
    lead_ctx = _build_lead_context(lead)
    speaker_name = profile.get('full_name', 'the speaker')
    lead_name = lead.get('conference_name', lead.get('title', 'your event'))
    years = profile.get('years_experience', 'many')

    prompt = f"""You are {speaker_name}. You are sitting at your desk writing a personal outreach email to {lead_name}.

You have {years} years of experience in your field. You have seen things, lived through things, and have hard-won wisdom you are eager to share with the right audience. You are not just a speaker — you are a practitioner, an author, a human being who has dedicated their career to this work. You have hopes, you have a mission, and you want to get in front of this specific audience because you genuinely believe you can help them.

Write this email AS {speaker_name}, in FIRST PERSON. This is not a template. This is you, writing from the heart, based on everything you know about yourself and everything you have learned about {lead_name}.

{speaker_ctx}

{lead_ctx}

WRITING RULES:
1. Write in first person — "I", "my", "me" — this is YOUR voice, not a pitch template
2. Be specific — reference actual details from the destination (name, theme, audience)
3. Be specific about yourself — reference real credentials, real experience, real impact
4. Show vulnerability and humanity — you are a real person who cares about this work
5. 150-250 words in the body (not counting subject line)
6. Do NOT use:
   - "I'm excited to..." or "I'd love to..."
   - "I'm reaching out because..."
   - Corporate boilerplate or filler phrases
   - Bullet point lists inside the body
   - AI-sounding transitions like "Furthermore" or "Additionally"
7. Write like a busy professional who sat down for 15 minutes to write something real — not like an AI
8. End with a clear, low-pressure ask (15-min call, quick question, a simple yes/no)

Return in this EXACT format (nothing before SUBJECT:, nothing after the body):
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
        logger.error(f"[EmailWriter] Agent 1 failed: {e}")
        return _fallback_email(profile, lead)


# ── Agent 2: Authenticity Checker ─────────────────────────────────────────

def _check_authenticity(client, model: str, profile: dict, lead: dict,
                         subject: str, body: str) -> dict:
    """Agent 2: Devil's advocate — checks human, personal, vulnerable, real."""
    speaker_name = profile.get('full_name', 'the speaker')
    lead_name = lead.get('conference_name', lead.get('title', 'the destination'))

    prompt = f"""You are a seasoned communications expert and ruthless detector of AI-generated or templated content. Your job is to be a devil's advocate.

A speaker named {speaker_name} ({profile.get('years_experience', '?')} years experience, {profile.get('credentials', '')}) has written the following email to {lead_name}.

SUBJECT: {subject}

EMAIL:
{body}

Evaluate this email on four criteria. Score each 1-10 (10 = excellent):

1. HUMAN — Does this read like a real person wrote it, or does it feel AI-generated / templated?
2. PERSONAL — Is it specific to this speaker and this destination, or is it generic filler?
3. VULNERABLE — Does the speaker show genuine humanity, personal stakes, or authentic emotion?
4. REAL — Would a real event booker or podcast producer believe this was written personally to them?

Overall authenticity score = average of the four scores (round to nearest integer).

PASS threshold: 7 or above.
FAIL: below 7, needs revision.

Return in this EXACT format:
SCORE: [1-10]
PASSES: [YES or NO]
CRITIQUE: [2-3 specific, blunt sentences. Point to exact phrases that sound AI-generated or generic. Say what to fix.]"""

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

    prompt = f"""You are {speaker_name}. You wrote an outreach email and a communications expert gave you this critique:

CRITIQUE: {critique}

YOUR ORIGINAL EMAIL:
Subject: {subject}
---
{body}

Rewrite the email. Keep what works. Fix what sounds generic or AI-generated. Make it more personal, more human, more specific to who you are and who they are. Keep it 150-250 words.

Quick reminders:
- You are {speaker_name}, {profile.get('credentials', '')}, {profile.get('years_experience', '')} years of experience
- Writing to: {lead_name}
- You are writing in first person, from your own perspective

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
    return f"""WHERE YOU ARE WRITING TO (the destination — be specific about this in your email):
Name: {lead.get('conference_name', lead.get('title', ''))}
Type: {lead.get('event_type', 'Conference')}
Theme / Description: {lead.get('description', '')[:400]}
Audience: {lead.get('audience', 'Industry professionals')}
Location: {lead.get('location', '')}
Date: {lead.get('event_date', '')}
URL: {lead.get('url', '')}
Best matched topic from your repertoire: {lead.get('best_topic', '')}"""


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

    subject = f"Speaking proposal — {topic}" if topic else f"Speaking inquiry for {lead_name}"
    body = (
        f"My name is {name}{', ' + cred if cred else ''}, and after {years} years in this "
        f"field I still get energized by the chance to get in front of an audience that cares "
        f"about what I care about.\n\n"
        f"{lead_name} looks like exactly that kind of event. The challenges your audience is "
        f"working through are ones I have spent my career addressing, and I believe I have "
        f"something concrete to offer them — not theory, but hard-won perspective from "
        f"real-world practice.\n\n"
        f"Would you have 15 minutes for a quick call? I would rather show you what I can "
        f"bring to your stage than try to fit it into an email."
    )
    return subject, body
