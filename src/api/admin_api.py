"""Admin API — list endpoints for Speakers, Speaker_Persona, and Conferences."""

import logging
import os

from fastapi import APIRouter, Depends

from src.api.airtable import AirtableAPI
from src.api.deps import verify_api_key
from config.settings import Settings

logger = logging.getLogger(__name__)

router = APIRouter()


# ── Helpers ───────────────────────────────────────────────────────────────────

def _get_airtable() -> AirtableAPI:
    s = Settings()
    return AirtableAPI(
        api_key=s.AIRTABLE_API_KEY,
        base_id=s.AIRTABLE_BASE_ID,
        leads_table=s.LEADS_TABLE,
        speakers_table=s.SPEAKERS_TABLE,
        persona_table=os.getenv('PERSONA_TABLE', 'Speaker_Persona'),
    )


# ── Routes ────────────────────────────────────────────────────────────────────

@router.get("/api/admin/speakers")
def admin_list_speakers(_: None = Depends(verify_api_key)):
    """List all active speakers with lead/podcast counts and avg score."""
    at = _get_airtable()

    records = at.list_active_speakers()

    # Fetch all leads and podcasts once, group by speaker_id
    all_leads = at.get_leads()
    all_podcasts = at.get_podcasts()

    lead_counts: dict = {}
    lead_scores: dict = {}
    for r in all_leads:
        f = r.get('fields', {})
        sid = f.get('speaker_id', '')
        if not sid:
            continue
        lead_counts[sid] = lead_counts.get(sid, 0) + 1
        score = f.get('Match Score', 0)
        if score:
            lead_scores.setdefault(sid, []).append(score)

    podcast_counts: dict = {}
    for r in all_podcasts:
        f = r.get('fields', {})
        sid = f.get('speaker_id', '')
        if not sid:
            continue
        podcast_counts[sid] = podcast_counts.get(sid, 0) + 1

    speakers = []
    for r in records:
        f = r.get('fields', {})
        sid = f.get('speaker_id', '')
        scores = lead_scores.get(sid, [])
        avg = round(sum(scores) / len(scores), 1) if scores else None
        speakers.append({
            "id": r["id"],
            "speaker_id": sid,
            "full_name": f.get('full_name', ''),
            "email": f.get('email', ''),
            "plan": f.get('Plan', ''),
            "status": f.get('status', ''),
            "created_at": f.get('created_at', ''),
            "lead_count": lead_counts.get(sid, 0),
            "podcast_count": podcast_counts.get(sid, 0),
            "avg_score": avg,
        })

    return {"count": len(speakers), "speakers": speakers}


@router.delete("/api/admin/speakers/{speaker_id}")
def admin_delete_speaker(speaker_id: str, _: None = Depends(verify_api_key)):
    """
    Cascade-delete a speaker and all related records:
    Conferences (leads), Podcasts, Speaker_Persona, Contacts, Onboarding_Checklist, Speakers.
    """
    at = _get_airtable()
    results = {}

    # 1. Delete conference leads
    leads = at.get_leads(speaker_id=speaker_id)
    leads_deleted = sum(1 for r in leads if at.delete_lead(r["id"]))
    results["leads_deleted"] = leads_deleted

    # 2. Delete podcast records
    podcasts = at.get_podcasts(speaker_id=speaker_id)
    podcasts_deleted = sum(1 for r in podcasts if at.delete_podcast(r["id"]))
    results["podcasts_deleted"] = podcasts_deleted

    # 3. Delete personas
    personas = at.list_personas(speaker_id=speaker_id)
    personas_deleted = sum(1 for p in personas if at.delete_persona(p.get("id", p.get("persona_id", ""))))
    results["personas_deleted"] = personas_deleted

    # 4. Delete contacts
    contacts = at.get_contacts(speaker_id=speaker_id)
    contacts_deleted = sum(1 for c in contacts if at.delete_contact(c.get("id", "")))
    results["contacts_deleted"] = contacts_deleted

    # 5. Delete onboarding checklist items
    results["checklist_deleted"] = at.delete_checklist_items(speaker_id=speaker_id)

    # 6. Delete the speaker record itself (find by speaker_id field)
    speaker_records = at.list_active_speakers()
    speaker_record_id = None
    for r in speaker_records:
        if r.get("fields", {}).get("speaker_id") == speaker_id:
            speaker_record_id = r["id"]
            break

    if speaker_record_id:
        results["speaker_deleted"] = at.delete_speaker(speaker_record_id)
    else:
        logger.warning(f"Speaker record not found for speaker_id={speaker_id}")
        results["speaker_deleted"] = False

    logger.info(f"[ADMIN] Deleted speaker {speaker_id}: {results}")
    return {"speaker_id": speaker_id, "deleted": True, **results}


