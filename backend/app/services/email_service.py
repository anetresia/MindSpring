import os
from datetime import datetime, timezone
from email.errors import HeaderParseError
from email.headerregistry import Address

import requests
from dotenv import load_dotenv

load_dotenv()


class EmailDeliveryError(Exception):
    def __init__(self, code: str, *, retryable: bool = False, uncertain: bool = False):
        super().__init__(code)
        self.code = code
        self.retryable = retryable
        self.uncertain = uncertain

# mail brevo ku change panniyaachu 
def _send_email(receiver_email: str, subject: str, body: str) -> tuple[datetime, str]:
    key = os.getenv("BREVO_API_KEY")
    sender_email = os.getenv("BREVO_SENDER_EMAIL")
    sender_name = os.getenv("BREVO_SENDER_NAME")
    if not all(value and value.strip() for value in (key, sender_email, sender_name)):
        # Keep contact reply reason codes compatible with existing API consumers.
        raise EmailDeliveryError("smtp_configuration")

    try:
        recipient = Address(addr_spec=receiver_email)
        if not recipient.username or not recipient.domain:
            raise ValueError
    except (HeaderParseError, TypeError, ValueError):
        raise EmailDeliveryError("recipient_rejected") from None

    try:
        response = requests.post(
            "https://api.brevo.com/v3/smtp/email",
            headers={"api-key": key, "Accept": "application/json"},
            json={
                "sender": {"email": sender_email, "name": sender_name},
                "to": [{"email": recipient.addr_spec}],
                "subject": subject,
                "textContent": body,
            },
            timeout=(3, 5),
            allow_redirects=False,
        )
    except requests.ConnectTimeout:
        raise EmailDeliveryError("connection_failure", retryable=True) from None
    except requests.RequestException:
        raise EmailDeliveryError("outcome_unknown", uncertain=True) from None

    if response.status_code == 429:
        raise EmailDeliveryError("smtp_rejected", retryable=True)
    if response.status_code in (401, 403):
        raise EmailDeliveryError("smtp_configuration")
    if response.status_code == 400:
        raise EmailDeliveryError("smtp_rejected")
    if response.status_code != 201:
        raise EmailDeliveryError("outcome_unknown", uncertain=True)
    try:
        message_id = response.json().get("messageId")
    except (ValueError, AttributeError):
        raise EmailDeliveryError("outcome_unknown", uncertain=True) from None
    if not isinstance(message_id, str) or not message_id.strip() or len(message_id) > 255:
        raise EmailDeliveryError("outcome_unknown", uncertain=True)
    return datetime.now(timezone.utc), message_id


def send_learning_reminder_email(receiver_email: str, title: str, message: str):
    return _send_email(receiver_email, f"MindSpring - {title}", message)


def send_otp_email(receiver_email: str, otp: str, *, expiry_minutes: int | None = None):
    if expiry_minutes is None:
        expiry_minutes = int(os.getenv("OTP_EXPIRE_MINUTES", "1"))
    _send_email(
        receiver_email,
        "MindSpring - Email Verification OTP",
        f"""
Hello!

Welcome to MindSpring.

Your email verification OTP is:

{otp}

This OTP is valid for {expiry_minutes} minute{'s' if expiry_minutes != 1 else ''}.

Please do not share this code with anyone.

If you did not request this code, please ignore this email.

Regards,
MindSpring Team
"""
    )


def send_contact_reply_email(
    receiver_email: str, sender_name: str | None, admin_reply: str
) -> datetime:
    name = (sender_name or "").strip()
    greeting = f"Dear {name}," if name else "Hello,"
    accepted_at, _ = _send_email(
        receiver_email,
        "MindSpring – Response to Your Enquiry",
        f"""{greeting}

Thank you for contacting MindSpring.

Our team has responded to your enquiry:

{admin_reply}

If you have any further questions, please feel free to contact us.

Best regards,
MindSpring Support Team
""",
    )


    return accepted_at
