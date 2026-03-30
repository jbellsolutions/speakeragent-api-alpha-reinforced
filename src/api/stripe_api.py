"""Stripe subscription endpoints for SpeakerAgent.AI.

Architecture notes
------------------
* All Stripe API calls happen here — the secret key NEVER leaves this module.
* The webhook endpoint does NOT use verify_api_key; it uses Stripe's own
  HMAC signature verification instead (stripe.Webhook.construct_event).
* Card data never transits our servers — we use Stripe Checkout (hosted page).
* speaker_id is looked up from our own Airtable after verifying the session /
  API key; it is never blindly trusted from webhook metadata alone.
"""

import logging
import re
from datetime import date, datetime, timezone
from typing import Optional

import stripe
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from config.settings import Settings
from src.api.airtable import AirtableAPI
from src.api.deps import verify_api_key

logger = logging.getLogger(__name__)
router = APIRouter()

# ── Stripe client initialisation ─────────────────────────────────────────────
# Instantiated lazily so tests that never call Stripe can omit the key.
_stripe_initialised = False


def _init_stripe() -> None:
    global _stripe_initialised
    if _stripe_initialised:
        return
    if not Settings.STRIPE_SECRET_KEY:
        raise HTTPException(
            status_code=503,
            detail="Stripe is not configured on this server."
        )
    stripe.api_key = Settings.STRIPE_SECRET_KEY
    _stripe_initialised = True


# ── Airtable helper ───────────────────────────────────────────────────────────

def _get_airtable() -> AirtableAPI:
    return AirtableAPI(
        Settings.AIRTABLE_API_KEY,
        Settings.AIRTABLE_BASE_ID,
        webhook_events_table=Settings.WEBHOOK_EVENTS_TABLE,
    )


def _get_speaker_by_id(at: AirtableAPI, speaker_id: str) -> dict:
    """Return the Airtable record or raise 404."""
    record = at.get_speaker(speaker_id)
    if not record:
        raise HTTPException(status_code=404, detail="Speaker not found")
    return record


_STRIPE_CUSTOMER_ID_RE = re.compile(r'^cus_[A-Za-z0-9]{14,}$')


def _get_speaker_by_customer_id(at: AirtableAPI, customer_id: str) -> Optional[dict]:
    """Look up a speaker record by their Stripe customer ID.

    Used inside webhook handlers where metadata.speaker_id may be absent
    (e.g. portal-initiated plan changes).

    Security: customer_id is validated against Stripe's known format before
    being interpolated into an Airtable formula string to prevent formula
    injection attacks.
    """
    if not _STRIPE_CUSTOMER_ID_RE.match(customer_id):
        logger.error(
            f"[STRIPE] Rejected malformed customer_id (format validation failed): "
            f"{customer_id[:12]!r}..."
        )
        return None
    try:
        # customer_id is now guaranteed to match ^cus_[A-Za-z0-9]+$ — safe to interpolate.
        formula = f'{{stripe_customer_id}}="{customer_id}"'
        records = at.list_speakers_by_formula(formula)
        return records[0] if records else None
    except Exception as exc:
        logger.error(f"[STRIPE] Failed to look up speaker by customer_id (truncated): {exc}")
        return None


# ── Price-ID → Plan tier mapping ──────────────────────────────────────────────

def _price_id_to_tier(price_id: str) -> Optional[str]:
    """Map a Stripe Price ID to our internal plan tier name."""
    mapping = {
        Settings.STRIPE_PRICE_STARTER_MONTHLY: "Starter",
        Settings.STRIPE_PRICE_STARTER_YEARLY:  "Starter",
        Settings.STRIPE_PRICE_PRO_MONTHLY:     "Pro",
        Settings.STRIPE_PRICE_PRO_YEARLY:      "Pro",
    }
    return mapping.get(price_id)


def _whitelisted_price_ids() -> set:
    return {
        Settings.STRIPE_PRICE_STARTER_MONTHLY,
        Settings.STRIPE_PRICE_STARTER_YEARLY,
        Settings.STRIPE_PRICE_PRO_MONTHLY,
        Settings.STRIPE_PRICE_PRO_YEARLY,
    } - {""}


# ── Pydantic request models ───────────────────────────────────────────────────

class CheckoutSessionRequest(BaseModel):
    speaker_id: str
    plan: str          # "Starter" | "Pro"
    interval: str      # "monthly" | "yearly"


class PortalSessionRequest(BaseModel):
    speaker_id: str


# ── Helpers ───────────────────────────────────────────────────────────────────

def _resolve_price_id(plan: str, interval: str) -> str:
    """Return the correct Stripe Price ID or raise 400."""
    plan_map = {
        ("Starter", "monthly"): Settings.STRIPE_PRICE_STARTER_MONTHLY,
        ("Starter", "yearly"):  Settings.STRIPE_PRICE_STARTER_YEARLY,
        ("Pro",     "monthly"): Settings.STRIPE_PRICE_PRO_MONTHLY,
        ("Pro",     "yearly"):  Settings.STRIPE_PRICE_PRO_YEARLY,
    }
    price_id = plan_map.get((plan, interval), "")
    if not price_id:
        valid_plans = ["Starter", "Pro"]
        valid_intervals = ["monthly", "yearly"]
        if plan not in valid_plans:
            raise HTTPException(
                status_code=400,
                detail=f"Invalid plan '{plan}'. Must be one of: {', '.join(valid_plans)}"
            )
        if interval not in valid_intervals:
            raise HTTPException(
                status_code=400,
                detail=f"Invalid interval '{interval}'. Must be one of: {', '.join(valid_intervals)}"
            )
        raise HTTPException(
            status_code=503,
            detail=f"Stripe price ID for {plan}/{interval} is not configured."
        )
    return price_id


def _apply_subscription_fields(
    subscription: dict,
    extra: Optional[dict] = None,
) -> dict:
    """Build the Airtable field dict from a Stripe subscription object."""
    price_id = subscription["items"]["data"][0]["price"]["id"]
    tier = _price_id_to_tier(price_id)
    period_end = subscription.get("current_period_end")
    period_end_iso = (
        datetime.fromtimestamp(period_end, tz=timezone.utc).isoformat()
        if period_end else None
    )
    fields = {
        "stripe_subscription_id":     subscription["id"],
        "stripe_subscription_status": subscription["status"],
        "stripe_price_id":            price_id,
        "stripe_current_period_end":  period_end_iso,
        "stripe_cancel_at_period_end": subscription.get("cancel_at_period_end", False),
        "billing_source": "stripe",
    }
    if tier:
        fields["Plan"] = tier
        # Reset weekly scout quota on plan change
        fields["scouts_used"] = 0
        fields["scouts_reset_date"] = date.today().isoformat()
    if extra:
        fields.update(extra)
    return fields


# ── Endpoints ─────────────────────────────────────────────────────────────────

@router.post("/api/stripe/create-checkout-session")
def create_checkout_session(
    body: CheckoutSessionRequest,
    _: None = Depends(verify_api_key),
):
    """Create a Stripe Checkout Session and return the hosted URL.

    Security:
    - price_id is resolved server-side from a whitelist — callers cannot
      pass an arbitrary price ID.
    - speaker_id comes from the X-API-Key-authenticated request; the
      frontend always injects it from the JWT session, never from user input.
    - speaker_id is stored in session metadata (server-side only) rather
      than in the success_url query string.
    """
    _init_stripe()

    price_id = _resolve_price_id(body.plan, body.interval)

    at = _get_airtable()
    record = _get_speaker_by_id(at, body.speaker_id)
    fields = record.get("fields", {})

    # Prevent double-billing: block checkout if already on an active Stripe sub
    billing_source = fields.get("billing_source", "")
    sub_status = fields.get("stripe_subscription_status", "")
    if billing_source == "stripe" and sub_status == "active":
        raise HTTPException(
            status_code=409,
            detail="An active subscription already exists on this account. Use the billing portal to manage it."
        )

    # Reuse existing Stripe Customer or create a new one
    stripe_customer_id: str = fields.get("stripe_customer_id", "") or ""
    if not stripe_customer_id:
        try:
            customer = stripe.Customer.create(
                email=fields.get("email", ""),
                name=fields.get("full_name", ""),
                metadata={"speaker_id": body.speaker_id},
            )
            stripe_customer_id = customer["id"]
            # Persist immediately so future sessions reuse the same Customer
            at.update_speaker(record["id"], {"stripe_customer_id": stripe_customer_id})
            logger.info(f"[STRIPE] Created Stripe Customer {stripe_customer_id} for {body.speaker_id}")
        except stripe.error.StripeError as exc:
            logger.error(f"[STRIPE] Failed to create customer for {body.speaker_id}: {exc}")
            raise HTTPException(status_code=502, detail="Failed to create billing customer")

    try:
        session = stripe.checkout.Session.create(
            customer=stripe_customer_id,
            mode="subscription",
            line_items=[{"price": price_id, "quantity": 1}],
            success_url=Settings.STRIPE_SUCCESS_URL,
            cancel_url=Settings.STRIPE_CANCEL_URL,
            # speaker_id is in metadata, NOT in the success_url query string,
            # so it never appears in access logs or browser history.
            subscription_data={
                "metadata": {"speaker_id": body.speaker_id}
            },
            # Allow promotion codes entered on the Checkout page
            allow_promotion_codes=True,
        )
    except stripe.error.StripeError as exc:
        logger.error(f"[STRIPE] Failed to create checkout session for {body.speaker_id}: {exc}")
        raise HTTPException(status_code=502, detail="Failed to create checkout session")

    logger.info(f"[STRIPE] Checkout session {session['id']} created for {body.speaker_id}")
    return {"checkout_url": session["url"], "session_id": session["id"]}


@router.post("/api/stripe/create-portal-session")
def create_portal_session(
    body: PortalSessionRequest,
    _: None = Depends(verify_api_key),
):
    """Create a Stripe Billing Portal session.

    Security:
    - speaker_id is resolved from the authenticated request (JWT session via
      Next.js proxy) — callers cannot open another user's billing portal.
    - return_url is set server-side from env var, not from the request body.
    """
    _init_stripe()

    at = _get_airtable()
    record = _get_speaker_by_id(at, body.speaker_id)
    fields = record.get("fields", {})

    stripe_customer_id = fields.get("stripe_customer_id", "") or ""
    if not stripe_customer_id:
        raise HTTPException(
            status_code=400,
            detail="No billing account found. Please subscribe first."
        )

    try:
        portal_session = stripe.billing_portal.Session.create(
            customer=stripe_customer_id,
            return_url=Settings.STRIPE_PORTAL_RETURN_URL,
        )
    except stripe.error.StripeError as exc:
        logger.error(f"[STRIPE] Failed to create portal session for {body.speaker_id}: {exc}")
        raise HTTPException(status_code=502, detail="Failed to open billing portal")

    logger.info(f"[STRIPE] Portal session created for {body.speaker_id}")
    return {"portal_url": portal_session["url"]}


@router.get("/api/speaker/{speaker_id}/subscription")
def get_subscription(
    speaker_id: str,
    _: None = Depends(verify_api_key),
):
    """Return the speaker's current subscription / billing status."""
    at = _get_airtable()
    record = _get_speaker_by_id(at, speaker_id)
    fields = record.get("fields", {})

    tier = (fields.get("Plan") or "Free").strip()
    billing_source = fields.get("billing_source") or "free"
    voucher_redeemed = bool(fields.get("voucher_redeemed"))

    # Derive billing_source retroactively for legacy rows that predate the field
    if not fields.get("billing_source"):
        if voucher_redeemed:
            billing_source = "voucher"
        elif fields.get("stripe_subscription_id"):
            billing_source = "stripe"
        else:
            billing_source = "free"

    return {
        "speaker_id": speaker_id,
        "plan": tier,
        "billing_source": billing_source,
        "stripe_subscription_status": fields.get("stripe_subscription_status"),
        # stripe_subscription_id is intentionally excluded — the frontend has no
        # use for the raw Stripe ID; all billing management flows through the portal URL.
        "stripe_current_period_end": fields.get("stripe_current_period_end"),
        "stripe_cancel_at_period_end": bool(fields.get("stripe_cancel_at_period_end")),
        "voucher_redeemed": voucher_redeemed,
    }


# ── Webhook ────────────────────────────────────────────────────────────────────

@router.post("/api/stripe/webhook")
async def stripe_webhook(request: Request):
    """Receive and process Stripe webhook events.

    Security:
    - No API key required — Stripe's HMAC signature replaces it.
    - Raw request body is read BEFORE any parsing to preserve the exact
      bytes that Stripe signed.
    - Any signature failure returns 400 immediately with no business logic.
    - Airtable writes are performed in a background thread so we can return
      200 quickly (Stripe times out after 30 s and will retry).
    """
    payload = await request.body()
    sig_header = request.headers.get("stripe-signature", "")

    if not Settings.STRIPE_WEBHOOK_SECRET:
        logger.error("[STRIPE][WEBHOOK] STRIPE_WEBHOOK_SECRET is not configured — rejecting all webhooks")
        return JSONResponse(status_code=400, content={"error": "Webhook secret not configured"})

    try:
        event = stripe.Webhook.construct_event(
            payload, sig_header, Settings.STRIPE_WEBHOOK_SECRET
        )
    except ValueError:
        logger.warning("[STRIPE][WEBHOOK] Invalid payload received")
        return JSONResponse(status_code=400, content={"error": "Invalid payload"})
    except stripe.error.SignatureVerificationError:
        logger.warning("[STRIPE][WEBHOOK] Invalid signature — possible replay or spoofed request")
        return JSONResponse(status_code=400, content={"error": "Invalid signature"})

    # Process synchronously — return 200 only after Airtable writes succeed.
    # If we return 200 prematurely (e.g. from a daemon thread) and the process
    # restarts mid-write, Stripe will NOT retry and the plan state becomes
    # inconsistent. A 500 response here causes Stripe to retry the event.
    try:
        _process_webhook_event(event)
    except Exception as exc:
        logger.error(
            f"[STRIPE][WEBHOOK] Failed to process {event['id']}: {exc}", exc_info=True
        )
        return JSONResponse(
            status_code=500,
            content={"error": "Webhook processing failed — will retry"}
        )

    return {"received": True}


def _process_webhook_event(event: dict) -> None:
    """Dispatch webhook events to their handler. Called synchronously from the endpoint."""
    event_id = event.get("id", "")
    event_type = event.get("type", "")

    # Idempotency guard — Stripe may deliver the same event more than once on
    # retries. Check ProcessedWebhookEvents before doing any Airtable writes.
    # On table-not-found or Airtable error, the check returns False (safe-fail:
    # prefer a duplicate write over a missed event).
    at = _get_airtable()
    if at.is_webhook_event_processed(event_id):
        logger.info(f"[STRIPE][WEBHOOK] Duplicate event {event_id} ({event_type}) — skipping")
        return

    logger.info(f"[STRIPE][WEBHOOK] Processing event type={event_type}")

    if event_type == "customer.subscription.created":
        _handle_subscription_created(event["data"]["object"])

    elif event_type == "customer.subscription.updated":
        _handle_subscription_updated(event["data"]["object"])

    elif event_type == "customer.subscription.deleted":
        _handle_subscription_deleted(event["data"]["object"])

    elif event_type == "invoice.payment_succeeded":
        _handle_payment_succeeded(event["data"]["object"])

    elif event_type == "invoice.payment_failed":
        _handle_payment_failed(event["data"]["object"])

    elif event_type == "checkout.session.completed":
        _handle_checkout_completed(event["data"]["object"])

    else:
        logger.debug(f"[STRIPE][WEBHOOK] Unhandled event type: {event_type}")
        return  # Don't mark unhandled events as processed — nothing was written

    # Mark the event as processed only after the handler completes successfully.
    # If the handler throws, the exception propagates to the endpoint which
    # returns 500, causing Stripe to retry — so we never mark a failed event.
    at.mark_webhook_event_processed(event_id, event_type)


# ── Webhook event handlers ─────────────────────────────────────────────────────

def _resolve_speaker_from_subscription(
    at: AirtableAPI,
    subscription: dict,
) -> Optional[dict]:
    """Find the speaker record for a subscription event.

    Priority:
    1. subscription.metadata.speaker_id  (set by create-checkout-session)
    2. customer lookup via stripe_customer_id (for portal-initiated events)
    """
    event_customer_id = subscription.get("customer", "")
    speaker_id = (subscription.get("metadata") or {}).get("speaker_id")
    if speaker_id:
        record = at.get_speaker(speaker_id)
        if record:
            # Cross-verify: the speaker's stored stripe_customer_id must match
            # the customer on this event, preventing metadata spoofing from
            # updating the wrong speaker's account.
            stored_customer_id = record.get("fields", {}).get("stripe_customer_id", "")
            if stored_customer_id and stored_customer_id != event_customer_id:
                logger.warning(
                    f"[STRIPE][WEBHOOK] speaker_id={speaker_id} customer mismatch — "
                    f"stored={stored_customer_id[:12]}... event={event_customer_id[:12]}... "
                    f"Falling back to customer_id lookup."
                )
            else:
                return record
        else:
            logger.warning(f"[STRIPE][WEBHOOK] metadata.speaker_id not found in Airtable")

    customer_id = subscription.get("customer")
    if customer_id:
        record = _get_speaker_by_customer_id(at, customer_id)
        if record:
            return record
        logger.warning(f"[STRIPE][WEBHOOK] No speaker found for customer_id={customer_id}")

    return None


def _handle_subscription_created(subscription: dict) -> None:
    at = _get_airtable()
    record = _resolve_speaker_from_subscription(at, subscription)
    if not record:
        logger.error(f"[STRIPE][WEBHOOK] subscription.created — could not find speaker for sub {subscription['id']}")
        return

    fields = _apply_subscription_fields(subscription)
    at.update_speaker(record["id"], fields)
    logger.info(f"[STRIPE][WEBHOOK] subscription.created → updated plan for record {record['id']}")


def _handle_subscription_updated(subscription: dict) -> None:
    at = _get_airtable()
    record = _resolve_speaker_from_subscription(at, subscription)
    if not record:
        logger.error(f"[STRIPE][WEBHOOK] subscription.updated — could not find speaker for sub {subscription['id']}")
        return

    existing_fields = record.get("fields", {})
    # Only reset scout quota if the plan tier actually changed
    new_price_id = subscription["items"]["data"][0]["price"]["id"]
    old_price_id = existing_fields.get("stripe_price_id", "")
    extra = {}
    if new_price_id != old_price_id:
        extra = {"scouts_used": 0, "scouts_reset_date": date.today().isoformat()}

    fields = _apply_subscription_fields(subscription, extra=extra)
    at.update_speaker(record["id"], fields)
    logger.info(f"[STRIPE][WEBHOOK] subscription.updated → record {record['id']}")


def _handle_subscription_deleted(subscription: dict) -> None:
    at = _get_airtable()
    record = _resolve_speaker_from_subscription(at, subscription)
    if not record:
        logger.error(f"[STRIPE][WEBHOOK] subscription.deleted — could not find speaker for sub {subscription['id']}")
        return

    at.update_speaker(record["id"], {
        "Plan": "Free",
        "billing_source": "free",
        "stripe_subscription_status": "canceled",
        "stripe_cancel_at_period_end": False,
        "scouts_used": 0,
        "scouts_reset_date": date.today().isoformat(),
        # Retain stripe_customer_id and stripe_subscription_id for audit trail
    })
    logger.info(f"[STRIPE][WEBHOOK] subscription.deleted → downgraded record {record['id']} to Free")


def _handle_payment_succeeded(invoice: dict) -> None:
    customer_id = invoice.get("customer")
    if not customer_id:
        return

    at = _get_airtable()
    record = _get_speaker_by_customer_id(at, customer_id)
    if not record:
        logger.warning(f"[STRIPE][WEBHOOK] invoice.payment_succeeded — no speaker for customer {customer_id}")
        return

    # Recover from past_due; refresh period end from the attached subscription
    update: dict = {"stripe_subscription_status": "active"}
    sub_id = invoice.get("subscription")
    if sub_id:
        try:
            sub = stripe.Subscription.retrieve(sub_id)
            period_end = sub.get("current_period_end")
            if period_end:
                update["stripe_current_period_end"] = (
                    datetime.fromtimestamp(period_end, tz=timezone.utc).isoformat()
                )
        except stripe.error.StripeError as exc:
            logger.warning(f"[STRIPE][WEBHOOK] Could not refresh period_end: {exc}")

    at.update_speaker(record["id"], update)
    logger.info(f"[STRIPE][WEBHOOK] invoice.payment_succeeded → record {record['id']} active")


def _handle_payment_failed(invoice: dict) -> None:
    customer_id = invoice.get("customer")
    if not customer_id:
        return

    at = _get_airtable()
    record = _get_speaker_by_customer_id(at, customer_id)
    if not record:
        logger.warning(f"[STRIPE][WEBHOOK] invoice.payment_failed — no speaker for customer {customer_id}")
        return

    # Mark as past_due — do NOT downgrade Plan yet; Stripe will retry.
    at.update_speaker(record["id"], {"stripe_subscription_status": "past_due"})
    logger.info(f"[STRIPE][WEBHOOK] invoice.payment_failed → record {record['id']} past_due")


def _handle_checkout_completed(session: dict) -> None:
    """Belt-and-suspenders: ensure stripe_customer_id is saved even if
    subscription.created fires first and the customer write from
    create-checkout-session had not yet committed."""
    customer_id = session.get("customer")
    speaker_id = (session.get("metadata") or {}).get("speaker_id")
    if not customer_id or not speaker_id:
        return

    at = _get_airtable()
    record = at.get_speaker(speaker_id)
    if not record:
        return

    fields = record.get("fields", {})
    if not fields.get("stripe_customer_id"):
        at.update_speaker(record["id"], {"stripe_customer_id": customer_id})
        logger.info(f"[STRIPE][WEBHOOK] checkout.completed → saved customer_id for {speaker_id}")
