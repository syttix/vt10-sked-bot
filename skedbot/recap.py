"""The diagnostic recap sent to the SkedBot inbox after each schedule goes out."""
import hashlib
from dataclasses import dataclass
from datetime import datetime
from html import escape

from .pdf import SchedulePdf
from .qod import QOD_KEYS
from .roster import RosterDiag, Student
from .schedule import SCHEDULED, UNSCHEDULED_STATUSES


@dataclass
class Delivery:
    """What happened with one student's email."""
    student: Student
    email: str
    status_tag: str
    summary: str
    sent: bool = False
    error: str | None = None
    unchanged: bool = False  # their schedule matches what they were last sent
    skipped_unchanged: bool = False
    held: bool = False  # Saturday email waiting for Sunday's PDF
    note: str | None = None

    @property
    def display_name(self) -> str:
        s = self.student
        return f"{s.last_name}, {s.first_name}" if s.first_name else s.last_name

    def outcome(self) -> tuple[str, str, str]:
        """(plain-text label, HTML label, HTML color)."""
        if self.sent:
            note = f" ({self.note})" if self.note else ""
            return f"SENT OK{note}", f"✓ Sent{escape(note)}", "#15803d"
        if self.held:
            return "HELD (waiting for Sunday's PDF to send one weekend email)", "⏸ Held for Sunday", "#7c3aed"
        if self.error:
            return f"ERROR: {self.error}", f"✗ {escape(str(self.error))}", "#dc2626"
        if self.skipped_unchanged:
            return "SKIPPED (UNCHANGED FROM PREVIOUS PDF)", "= Unchanged (skipped)", "#0369a1"
        if self.unchanged:
            return "UNSENT (DIAGNOSTIC ONLY) — unchanged from previous PDF", "— Unsent (unchanged)", "#64748b"
        return "UNSENT (DIAGNOSTIC ONLY)", "— Unsent", "#64748b"


def status_color(status_tag: str) -> str:
    if "WATCH" in status_tag or "STANDBY" in status_tag:
        return "#b45309"
    return "#16a34a" if status_tag == SCHEDULED else "#64748b"


def recipient_row_html(d: Delivery) -> str:
    cell = "padding:8px 10px; border-bottom:1px solid #e2e8f0;"
    _, outcome, color = d.outcome()
    return f"""
        <tr>
          <td style="{cell} font-weight:700; color:#0f172a;">{escape(d.display_name)}</td>
          <td style="{cell} color:#475569; font-size:12px;">{escape(d.email)}</td>
          <td style="{cell}">
            <span style="background:{status_color(d.status_tag)}; color:#ffffff; font-size:10px; font-weight:800; padding:2px 6px; border-radius:4px;">
              {escape(d.status_tag)}
            </span>
          </td>
          <td style="{cell} color:#334155; font-size:12.5px;">{escape(d.summary)}</td>
          <td style="{cell} font-size:12.5px;"><span style="color:{color}; font-weight:700;">{outcome}</span></td>
        </tr>"""


def build_diagnostic_recap_email(
    now: datetime,
    target_dt: datetime,
    pdf_bytes: bytes,
    pdf: SchedulePdf,
    is_update: bool,
    roster_diag: RosterDiag,
    deliveries: list[Delivery],
    date_warning: str | None = None,
) -> tuple[str, str, str]:
    """(subject, plain body, HTML body)."""
    pdf_hash = hashlib.sha256(pdf_bytes).hexdigest()
    size = f"{len(pdf_bytes) / 1024:.1f} KB"
    date_pretty = target_dt.strftime("%a %m/%d/%Y")
    run_time = now.strftime("%Y-%m-%d %H:%M:%S %Z")
    release = "Revised Update" if is_update else "Initial Release"

    total = len(deliveries)
    sent = sum(d.sent for d in deliveries)
    failed = sum(bool(d.error) for d in deliveries)
    skipped = sum(d.skipped_unchanged for d in deliveries)
    held = sum(d.held for d in deliveries)
    unsent = total - sent - failed - skipped - held
    scheduled = sum(d.status_tag not in UNSCHEDULED_STATUSES for d in deliveries)

    active_keys = [k for k in QOD_KEYS if pdf.questions.get(k, "N/A") != "N/A"]
    missing_keys = [k for k in active_keys if not pdf.answers.get(k)]
    matched = len(active_keys) - len(missing_keys)
    muster_summary = (
        f"Required — note found: {pdf.muster_lines[0]}" if pdf.muster_lines
        else "Not mentioned in schedule notes (unscheduled weekday students shown as UNSCHEDULED)"
    )

    subject = (
        f"[DIAGNOSTIC] {'[DATE MISMATCH] ' if date_warning else ''}"
        f"VT-10 SkedBot Recap ({target_dt.strftime('%a %m/%d')}): {sent}/{total} Sent"
        f"{f' ({skipped} Unchanged)' if skipped else ''}"
        f"{f' ({held} Held for Sunday)' if held else ''}"
        f" | {scheduled} Active Events/Watch"
    )

    plain = [
        f"VT-10 SkedBot System Diagnostic & Recap — {date_pretty}",
        "=" * 60,
        f"Run Timestamp:    {run_time}",
        f"Schedule Date:    {target_dt.strftime('%Y-%m-%d')} ({'REVISED PDF UPDATE' if is_update else 'Initial Release'})",
        f"PDF SHA-256:      {pdf_hash[:16]}... ({size}, {pdf.page_count} pages)",
        f"Roster CSV Sync:  {'OK' if roster_diag.csv_fetch_ok else 'FALLBACK/WARNING'} "
        f"({roster_diag.active_count} active, {roster_diag.unsubscribed_count} unsubscribed)",
        f"Delivery Totals:  {sent} Sent, {skipped} Unchanged (skipped), "
        f"{held} Held for Sunday, {unsent} Unsent, {failed} Failed",
        f"QOD Bank Matches: {matched}/{len(active_keys)} matched "
        f"{'(Missing: ' + ', '.join(missing_keys) + ')' if missing_keys else '(100%)'}",
        *[
            f"  {k} not in bank. Closest bank question (NOT used): {pdf.closest_bank_q.get(k) or 'none similar'}"
            for k in missing_keys
        ],
        f"Phone Muster:     {muster_summary}",
        f"Date Check:       {('MISMATCH — ' + date_warning) if date_warning else 'OK (PDF date matches URL slot)'}",
        "\nRECIPIENT BREAKDOWN:",
        "-" * 60,
    ]
    plain += [
        f"• {d.display_name} ({d.email}): {d.status_tag} | {d.summary} | {d.outcome()[0]}"
        for d in deliveries
    ]

    recipient_rows = "".join(recipient_row_html(d) for d in deliveries)

    def question_status(k: str) -> str:
        if pdf.answers.get(k):
            return '<span style="color:#15803d; font-weight:700;">✓ Matched</span>'
        closest = pdf.closest_bank_q.get(k)
        return '<span style="color:#d97706; font-weight:700;">⚠️ Missing in qod_bank.json</span>' + (
            f'<div style="margin-top:4px; color:#64748b; font-size:11px;">Closest bank question '
            f'(not used): {escape(closest)}</div>' if closest else ""
        )

    qcell = "padding:6px 10px; border-bottom:1px solid #e2e8f0;"
    question_rows = "".join(
        f'<tr><td style="{qcell} font-weight:700; width:50px;">{k}</td>'
        f'<td style="{qcell} font-size:12px; color:#334155;">{escape(pdf.questions.get(k, ""))}</td>'
        f'<td style="{qcell} font-size:12px; width:150px;">{question_status(k)}</td></tr>'
        for k in active_keys
    )

    mismatch_banner = "" if not date_warning else (
        '<div style="background:#fffbeb; border-bottom:2px solid #d97706; color:#92400e; padding:10px 20px; '
        f'font-size:13px; font-weight:700;">⚠️ DATE MISMATCH — {escape(date_warning)}</div>'
    )
    roster_error = "" if not roster_diag.error else (
        f"<br><span style='color:#dc2626;'>Error: {escape(str(roster_diag.error))}</span>"
    )
    label = "color:#64748b; font-weight:600;"
    section = "font-size:12px; font-weight:800; text-transform:uppercase; color:#475569; margin-bottom:6px;"

    html_body = f"""
    <!DOCTYPE html>
    <html>
      <body style="margin:0; padding:14px; background:#f1f5f9; font-family:-apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif;">
        <div style="max-width:680px; margin:0 auto; background:#ffffff; border:1px solid #cbd5e1; border-radius:10px; overflow:hidden;">
          <div style="background:#0f172a; color:#ffffff; padding:16px 20px;">
            <div style="font-size:11px; text-transform:uppercase; letter-spacing:1px; color:#38bdf8; font-weight:700;">VT-10 SkedBot • System Diagnostic &amp; Daily Recap</div>
            <div style="font-size:18px; font-weight:800; margin-top:4px;">Schedule Target: {escape(date_pretty)} ({release})</div>
          </div>
          {mismatch_banner}

          <div style="padding:18px 20px;">
            <table width="100%" cellpadding="6" cellspacing="0" border="0" style="background:#f8fafc; border:1px solid #e2e8f0; border-radius:8px; font-size:13px; margin-bottom:18px;">
              <tr><td width="30%" style="{label}">Run Timestamp</td><td style="color:#0f172a; font-weight:700;">{escape(run_time)}</td></tr>
              <tr><td style="{label}">PDF Integrity</td><td style="color:#0f172a; font-family:monospace; font-size:12px;">SHA256: {pdf_hash[:20]}... ({size} • {pdf.page_count} pages)</td></tr>
              <tr>
                <td style="{label}">Google Sheet Roster</td>
                <td style="color:#0f172a;">
                  <b>{'✓ Synced' if roster_diag.csv_fetch_ok else '⚠️ Fallback/Error'}</b> —
                  {roster_diag.active_count} active subscribers ({roster_diag.raw_rows_processed} form rows, {roster_diag.unsubscribed_count} unsubscribed)
                  {roster_error}
                </td>
              </tr>
              <tr><td style="{label}">Phone Muster</td><td style="color:#0f172a;">{escape(muster_summary)}</td></tr>
              <tr>
                <td style="{label}">Delivery Totals</td>
                <td style="color:#0f172a;">
                  <b>{sent} Sent</b>, {skipped} Unchanged (skipped), {held} Held, {unsent} Unsent, {failed} Failed &nbsp;|&nbsp;
                  <b>{scheduled} Active Events/Watch</b>, {total - scheduled} Unscheduled
                </td>
              </tr>
            </table>

            <div style="{section}">Recipient Distribution Log ({total})</div>
            <table width="100%" cellpadding="0" cellspacing="0" border="0" style="border:1px solid #e2e8f0; border-radius:8px; overflow:hidden; margin-bottom:18px;">
              <tr style="background:#f1f5f9; font-size:11px; text-transform:uppercase; color:#475569; text-align:left;">
                <th style="padding:8px 10px;">Student</th>
                <th style="padding:8px 10px;">Email</th>
                <th style="padding:8px 10px;">Status</th>
                <th style="padding:8px 10px;">Parsed Events</th>
                <th style="padding:8px 10px;">SMTP</th>
              </tr>
              {recipient_rows}
            </table>

            <div style="{section}">QOD / WOD Bank Coverage ({matched}/{len(active_keys)} Matched)</div>
            <table width="100%" cellpadding="0" cellspacing="0" border="0" style="border:1px solid #e2e8f0; border-radius:8px; overflow:hidden;">
              {question_rows}
            </table>
          </div>
        </div>
      </body>
    </html>
    """
    return subject, "\n".join(plain), html_body
