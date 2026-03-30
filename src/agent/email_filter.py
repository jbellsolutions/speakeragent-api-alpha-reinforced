"""Email blocklist filter for lead delivery.

Prevents placeholder, platform, and spam-trap emails from being delivered
to speakers, which damages their sender reputation and burns credibility.

Spec ref: T0-3 (FIX-A00)
"""

import re
from typing import Optional

# Domains that are conference/event management platforms, NOT the actual event host.
# Emailing these means you're contacting the software vendor, not the conference chair.
BLOCKED_DOMAINS = frozenset([
    "godaddy.com",
    "cadmiumcd.com",
    "whova.com",
    "splashthat.com",
    "eventbrite.com",
    "cvent.com",
    "hopin.com",
    "bizzabo.com",
    "hubspot.com",
    "mailchimp.com",
    "constantcontact.com",
])

# Regex patterns that match placeholder or no-reply addresses.
BLOCKED_PATTERNS = [
    re.compile(r"filler@", re.IGNORECASE),
    re.compile(r"noreply@", re.IGNORECASE),
    re.compile(r"no[-_]reply@", re.IGNORECASE),
    re.compile(r"^donotreply@", re.IGNORECASE),
    re.compile(r"@godaddy\.com$", re.IGNORECASE),
    re.compile(r"^info@godaddy", re.IGNORECASE),
    re.compile(r"^admin@", re.IGNORECASE),
    re.compile(r"^postmaster@", re.IGNORECASE),
    re.compile(r"^mailer-daemon@", re.IGNORECASE),
    re.compile(r"^bounce", re.IGNORECASE),
    re.compile(r"example\.(com|org|net)$", re.IGNORECASE),
    re.compile(r"test@", re.IGNORECASE),
]


def is_valid_contact_email(email: Optional[str]) -> bool:
    """Return True if the email is a real, deliverable contact.

    Returns False for:
    - Empty / None values
    - Conference management platform emails (cadmiumcd, whova, eventbrite, etc.)
    - GoDaddy domain parking placeholders
    - Generic no-reply / admin addresses
    - Known test / example addresses
    """
    if not email or not email.strip():
        return False

    email = email.strip().lower()

    # Basic syntax check — must contain exactly one @
    parts = email.split("@")
    if len(parts) != 2 or not parts[0] or not parts[1]:
        return False

    domain = parts[1]

    # Block platform domains
    if domain in BLOCKED_DOMAINS:
        return False

    # Block pattern-matched addresses
    if any(pattern.search(email) for pattern in BLOCKED_PATTERNS):
        return False

    return True


def classify_email(email: Optional[str]) -> str:
    """Classify an email address for display in lead cards.

    Returns:
        'invalid'    — blocklisted or empty; do not deliver
        'unverified' — generic org address (info@, contact@, hello@, speakers@, guest@)
        'valid'      — specific person's email or domain-derived but not blocklisted
    """
    if not is_valid_contact_email(email):
        return "invalid"

    local = email.strip().lower().split("@")[0]
    generic_prefixes = {"info", "contact", "hello", "support", "speakers", "guest", "inquiries", "booking"}
    if local in generic_prefixes:
        return "unverified"

    return "valid"
