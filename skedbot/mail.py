"""Building and sending email through Gmail."""
import smtplib
from contextlib import contextmanager
from email.message import EmailMessage
from html import escape

from .config import GMAIL_APP_PASSWORD, GMAIL_USER, cnatra_pdf_url


@contextmanager
def gmail():
    """A logged-in SMTP connection to Gmail."""
    with smtplib.SMTP_SSL("smtp.gmail.com", 465) as smtp:
        smtp.login(GMAIL_USER, GMAIL_APP_PASSWORD)
        yield smtp


def build_email_message(
    to: str, subject: str, plain_body: str, html_body: str, attachments: list[tuple[bytes, str]] = ()
) -> EmailMessage:
    """A plain + HTML email with PDF attachments given as (bytes, filename)."""
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = GMAIL_USER
    msg["To"] = to
    msg.set_content(plain_body)
    msg.add_alternative(html_body, subtype="html")
    for pdf_bytes, filename in attachments:
        msg.add_attachment(pdf_bytes, maintype="application", subtype="pdf", filename=filename)
    return msg


def build_marking_alert_email(slot_str: str, markings: list[str]) -> EmailMessage:
    """Alert to the SkedBot inbox only. The marked PDF is deliberately NOT attached."""
    found = ", ".join(markings)
    plain = (
        f"The VT-10 front page PDF for {slot_str} contains a handling marking: {found}.\n\n"
        "SkedBot did NOT email it to anyone, and did not attach it here.\n"
        "Students on the roster got nothing for this PDF. If CNATRA posts a revised, unmarked PDF, "
        "SkedBot will send that one normally.\n\n"
        f"Review it on CNATRA: {cnatra_pdf_url(slot_str)}\n\n"
        "If CUI markings are going to be routine, SkedBot should stay off until its handling is "
        "approved: disable the workflow in GitHub Actions."
    )
    html_body = (
        "<div style='font-family:Arial,sans-serif; font-size:14px; color:#0f172a;'>"
        + "".join(f"<p>{escape(p)}</p>" for p in plain.split("\n\n"))
        + "</div>"
    )
    subject = f"[ACTION NEEDED] SkedBot held the {slot_str} schedule: {found} marking found"
    return build_email_message(GMAIL_USER, subject, plain, html_body)
