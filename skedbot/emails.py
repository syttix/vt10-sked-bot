"""The schedule email each student gets: a plain-text body and an HTML body with the same content."""
from dataclasses import dataclass
from datetime import datetime
from functools import cached_property
from html import escape

from .config import GITHUB_REPO_URL, GMAIL_USER, SIGNUP_FORM_URL, cnatra_pdf_url, pdf_filename
from .qod import QOD_KEYS
from .schedule import PHONE_MUSTER, UNSCHEDULED, UNSCHEDULED_STATUSES, WEEKEND_OFF, StudentSchedule

RULE = 54


@dataclass
class ScheduleEmail:
    target_dt: datetime
    schedule: StudentSchedule
    is_update: bool
    filename: str
    slot_date_str: str | None = None  # the CNATRA slot the PDF came from, if not target_dt's
    date_warning: str | None = None
    weekend_through_dt: datetime | None = None  # set for a combined Sat+Sun "whole weekend off" email

    @property
    def is_weekend(self) -> bool:
        return self.target_dt.weekday() >= 5

    @cached_property
    def status(self) -> str:
        return self.schedule.status(self.is_weekend)

    @property
    def has_events(self) -> bool:
        return self.status not in UNSCHEDULED_STATUSES

    @property
    def pdf_url(self) -> str:
        return cnatra_pdf_url(self.slot_date_str or self.target_dt.strftime("%Y-%m-%d"))

    def date_label(self, month: str) -> str:
        """"Monday, Dec 07, 2026" (month "%b") / "Monday, December 07, 2026" ("%B"), or the weekend span."""
        if self.weekend_through_dt:
            return f"{self.target_dt.strftime('%A, %b %d')} – {self.weekend_through_dt.strftime('%A, %b %d, %Y')}"
        return self.target_dt.strftime(f"%A, {month} %d, %Y")

    @property
    def extra_attachment(self) -> tuple[str, str] | None:
        """(filename, CNATRA link) of Sunday's PDF in a combined weekend email."""
        if not self.weekend_through_dt:
            return None
        date_str = self.weekend_through_dt.strftime("%Y-%m-%d")
        return pdf_filename(date_str), cnatra_pdf_url(date_str)

    def questions(self) -> list[tuple[str, str, str | None]]:
        """(key, question, answer) for each Question of the Day; WOD only when there is one."""
        q, a = self.schedule.questions, self.schedule.answers
        return [(k, q.get(k, "N/A"), a.get(k)) for k in QOD_KEYS if not (k == "WOD" and q.get(k, "N/A") == "N/A")]


# ----------------------------------------------------------------------------- plain text

def build_plain_text_body(email: ScheduleEmail) -> str:
    s = email.schedule
    lines = []
    if email.date_warning:
        lines.append(f"⚠️ DATE CHECK: {email.date_warning}\n")
    if s.typos:
        lines.append(f"⚠️ NAME CHECK: {typo_warning(s)}\n")
    if email.is_update:
        lines.append("SCHEDULE UPDATE DETECTED (Revised PDF posted — your schedule changed)\n")
    lines += [f"VT-10 Schedule Summary for {s.student_name} — {email.date_label('%b')}", "=" * RULE]

    if not email.has_events:
        if email.weekend_through_dt:
            status = "Saturday AND Sunday (No phone muster required)."
        elif email.is_weekend:
            status = "Weekend (No phone muster required)."
        elif email.status == PHONE_MUSTER:
            status = "0700-0800 Phone Muster required (ASDO 850-452-4669)."
        else:
            status = "See the schedule notes in the attached PDF."
        lines.append(f"\nSTATUS: UNSCHEDULED — {status}")
        if s.unscheduled_tasking:
            lines.append("\nTASKING FOR ALL UNSCHEDULED STUDENTS:")
            lines += [f"   • {t}" for t in s.unscheduled_tasking]
    else:
        for f in s.flights:
            lines.append(
                f"\n{'🖥️ SIM' if f.is_sim else '✈️ FLIGHT'}: {f.event} ({f.device})\n"
                f"   • Brief:      {f.brief} | T/O: {f.to} | Land: {f.land} ({f.hours} hrs)\n"
                f"   • Instructor: {f.instructor}\n"
                f"   • Remarks:    {f.remarks}"
            )
        for w in s.watches:
            lines.append(
                f"\n🛡️ {'STANDBY' if w.is_standby else 'WATCH / DUTY: ' + w.watch_type} ({w.location})\n"
                f"   • Window:     {w.time}\n"
                f"   • Assigned:   {w.student}\n"
                f"   • {'Also on SB:' if w.is_standby else 'Co-Watch:  '} {w.other_personnel}\n"
                f"   • Raw Line:   {w.raw}"
            )
        classes, cais = s.classes_and_cais()
        for g in classes:
            lines.append(
                f"\n🎓 GROUND: {g.event} ({g.location})\n"
                + (f"   • Type:       {g.category}\n" if g.category else "")
                + f"   • Time:       {g.time}\n"
                f"   • Instructor: {g.instructor}\n"
                f"   • Remarks:    {g.remarks}"
            )
        if cais:
            lines.append(f"\n💻 CAIs ({len(cais)}) — computer-aided instruction, {cai_time_span(cais)}")
            lines += [f"   • {c.event:<10} {c.time}  ({c.location})" for c in cais]
        lines += [f"\nNOTE: {n}" for n in s.notes]

    lines += ["\n" + "-" * RULE, "QUESTIONS OF THE DAY (+ STUDY ANSWERS):"]
    lines += [f"\n• {k}: {q}\n  ↳ ANS: {a or 'Not in QOD bank yet'}" for k, q, a in email.questions()]

    lines += ["\n" + "=" * RULE, f"Attached: {email.filename}  |  Open Direct CNATRA Link: {email.pdf_url}"]
    if email.extra_attachment:
        lines.append("Attached: {}  |  Open Direct CNATRA Link: {}".format(*email.extra_attachment))
    if SIGNUP_FORM_URL:
        lines.append(f"Manage Subscription (Sign Up / Update / Unsubscribe): {SIGNUP_FORM_URL}")
    lines.append(f"Bot Contact: {GMAIL_USER}")
    lines.append(f"Created by ENS Hagemaster  |  GitHub: {GITHUB_REPO_URL}")
    return "\n".join(lines)


def typo_warning(schedule: StudentSchedule) -> str:
    printed = " / ".join(f'"{t}"' for t in schedule.typos)
    return (f"The schedule prints {printed}, which SkedBot took to be a typo of your name "
            f"({schedule.student_name}). Check the PDF that those lines are really yours.")


def cai_time_span(cais) -> str:
    return f"{min(c.start for c in cais)}-{max(c.end for c in cais)}"


# ----------------------------------------------------------------------------- HTML pieces

# Header banner per status: (fallback color, gradient, subtitle color, badge background, badge text color)
HEADER_THEMES = {
    "duty": ("#78350f", "#451a03 0%, #92400e 55%, #b45309 100%", "#fde68a", "#fef3c7", "#78350f"),
    "scheduled": ("#004d2c", "#032b19 0%, #005a32 55%, #0d9488 100%", "#a7f3d0", "#ffffff", "#005a32"),
    WEEKEND_OFF: ("#1e293b", "#063b22 0%, #0f172a 45%, #334155 100%", "#cbd5e1", "#e2e8f0", "#0f172a"),
    UNSCHEDULED: ("#1e293b", "#063b22 0%, #1e293b 50%, #475569 100%", "#cbd5e1", "#e2e8f0", "#1e293b"),
    PHONE_MUSTER: ("#78350f", "#043921 0%, #78350f 50%, #d97706 100%", "#fde68a", "#fef3c7", "#92400e"),
}
QOD_BADGE_COLORS = {"EOD": "#dc2626", "IOD": "#2563eb", "QOD": "#7c3aed", "SOP": "#0d9488", "WOD": "#475569"}
LABEL_STYLE = "color:#64748b; font-weight:600;"
ROW_RULE = " border-bottom:1px solid #f1f5f9;"


def checkered_strip_html(cols: int = 16) -> str:
    """The VT-10 green & white checkered border."""
    def row(offset: int) -> str:
        cells = []
        for i in range(cols):
            c = "#005a32" if (i + offset) % 2 == 0 else "#ffffff"
            cells.append(
                f'<td width="{100 / cols:.2f}%" height="10" bgcolor="{c}" '
                f'style="background-color:{c}; font-size:1px; line-height:1px;">&nbsp;</td>'
            )
        return f"<tr>{''.join(cells)}</tr>"
    return f'<table width="100%" cellpadding="0" cellspacing="0" border="0" style="border-collapse:collapse;">{row(0)}{row(1)}</table>'


def card_html(*, border: str, shadow: bool, head_color: str, head_gradient: str, title: str,
              title_extra_style: str, kind: str, kind_opacity: str, pill: str, pill_color: str,
              pill_nowrap: bool = False, body: str) -> str:
    """An event card: colored header (title, kind label, pill on the right) over a body. Text is escaped here."""
    shadow_css = " box-shadow:0 1px 3px rgba(0,0,0,0.04);" if shadow else ""
    nowrap = " white-space:nowrap;" if pill_nowrap else ""
    return f"""
    <div style="border:1px solid {border}; border-radius:10px; overflow:hidden; margin-bottom:16px; background:#ffffff;{shadow_css}">
      <div style="background-color:{head_color}; background-image:linear-gradient(135deg, {head_gradient}); color:#ffffff; padding:12px 16px;">
        <table width="100%" cellpadding="0" cellspacing="0" border="0"><tr>
          <td style="color:#ffffff; font-size:17px; font-weight:800;{title_extra_style}">
            {escape(title)}
            <span style="font-size:10px; font-weight:700; opacity:{kind_opacity}; margin-left:6px; text-transform:uppercase; letter-spacing:0.6px;">{kind}</span>
          </td>
          <td align="right">
            <span style="background:{pill_color}; color:#ffffff; padding:4px 10px; border-radius:999px; font-size:12px; font-weight:700;{nowrap}">
              {escape(pill)}
            </span>
          </td>
        </tr></table>
      </div>
      {body}
    </div>"""


def time_strip_html(cells: list[tuple[str, str, str]], *, bg: str, line: str, label_color: str, value_color: str) -> str:
    """A row of big times under a card header: (width, label, value) per cell."""
    tds = []
    for i, (width, label, value) in enumerate(cells):
        divider = f" border-right:1px solid {line};" if i < len(cells) - 1 else ""
        tds.append(
            f'<td width="{width}" style="padding:10px 4px;{divider}">'
            f'<div style="font-size:10px; font-weight:700; color:{label_color}; text-transform:uppercase; letter-spacing:0.5px;">{label}</div>'
            f'<div style="font-size:17px; font-weight:800; color:{value_color}; margin-top:2px;">{escape(value)}</div></td>'
        )
    return (f'<table width="100%" cellpadding="0" cellspacing="0" border="0" '
            f'style="background:{bg}; border-bottom:1px solid {line}; text-align:center;"><tr>{"".join(tds)}</tr></table>')


def details_html(rows: list[tuple[str, str, str | None]]) -> str:
    """Label/value rows of a card: (label, value HTML, value style or None for a bare <td>)."""
    trs = []
    for i, (label, value, style) in enumerate(rows):
        rule = ROW_RULE if i < len(rows) - 1 else ""
        width = ' width="32%"' if i == 0 else ""
        value_attr = f' style="{style}{rule}"' if style is not None else ""
        trs.append(f'<tr><td{width} style="{LABEL_STYLE}{rule}">{label}</td><td{value_attr}>{value}</td></tr>')
    return f'<table width="100%" cellpadding="8" cellspacing="0" border="0" style="padding:8px 12px; font-size:14px;">{"".join(trs)}</table>'


def flight_card_html(f) -> str:
    remarks_style = (
        "background:#fef9c3; color:#854d0e; padding:3px 8px; border-radius:4px; font-weight:700; display:inline-block;"
        if f.remarks != "None" else "color:#64748b;"
    )
    strip = time_strip_html(
        [("33%", "Brief", f.brief), ("34%", "Sim Start" if f.is_sim else "Takeoff", f.to),
         ("33%", "Sim End" if f.is_sim else "Land", f.land)],
        bg="#f1f5f9", line="#e2e8f0", label_color="#64748b", value_color="#0f172a",
    )
    details = details_html([
        ("Instructor", escape(f.instructor), "color:#0f172a; font-weight:700;"),
        ("Student", escape(f.student), "color:#334155;"),
        ("Duration", f"{escape(f.hours)} hrs", "color:#334155;"),
        ("Remarks", f'<span style="{remarks_style}">{escape(f.remarks)}</span>', None),
    ])
    return card_html(
        border="#cbd5e1", shadow=True, title=f"{'🖥️' if f.is_sim else '✈️'} {f.event}",
        title_extra_style=" letter-spacing:0.3px;", kind="SIMULATOR" if f.is_sim else "FLIGHT", kind_opacity="0.8",
        head_color="#1e1b4b" if f.is_sim else "#005a32",
        head_gradient="#1e1b4b 0%, #312e81 100%" if f.is_sim else "#042f1d 0%, #005a32 100%",
        pill=f.device, pill_color="#4f46e5" if f.is_sim else "#15803d",
        body=strip + details,
    )


def watch_card_html(w) -> str:
    strip = time_strip_html(
        [("50%", "Report" if w.is_standby else "Report / Start", w.start),
         ("50%", "Released" if w.is_standby else "Relief / End", w.end)],
        bg="#fffbeb", line="#fde68a", label_color="#92400e", value_color="#451a03",
    )
    details = details_html([
        ("Standby" if w.is_standby else "Watch / Duty", f"{escape(w.watch_type)} ({escape(w.time)})", "color:#0f172a; font-weight:800;"),
        ("Assigned", escape(w.student), "color:#0f172a; font-weight:700;"),
        ("Also on Standby" if w.is_standby else "Co-Watch / Relief", escape(w.other_personnel), "color:#334155;"),
        ("Schedule Line", escape(w.raw), "color:#475569; font-size:12.5px; font-family:monospace;"),
    ])
    return card_html(
        border="#fcd34d", shadow=True, title=f"🛡️ {w.watch_type}", title_extra_style=" letter-spacing:0.3px;",
        kind="STANDBY" if w.is_standby else "DUTY / WATCH", kind_opacity="0.85",
        head_color="#78350f", head_gradient="#451a03 0%, #92400e 60%, #b45309 100%",
        pill=w.location, pill_color="#d97706", body=strip + details,
    )


def ground_card_html(g) -> str:
    bold = "color:#0f172a; font-weight:700;"
    details = details_html(
        [("Time", escape(g.time), "color:#0f172a; font-weight:800;")]
        + ([("Type", escape(g.category), bold)] if g.category else [])
        + [("Location", escape(g.location), bold), ("Instructor", escape(g.instructor), bold),
           ("Remarks", escape(g.remarks), "color:#334155;")]
    )
    return card_html(
        border="#cbd5e1", shadow=False, title=f"🎓 {g.event}", title_extra_style="", kind="GROUND",
        kind_opacity="0.8", head_color="#0f766e", head_gradient="#134e4a 0%, #0f766e 100%",
        pill=g.location, pill_color="#0d9488", pill_nowrap=True, body=details,
    )


def cais_html(cais) -> str:
    cell = "padding:5px 4px; border-bottom:1px solid #f1f5f9;"
    rows = "".join(
        f'<tr><td style="color:#0f172a; font-weight:700; {cell}">{escape(c.event)}</td>'
        f'<td style="color:#334155; {cell}">{escape(c.time)}</td>'
        f'<td style="color:#64748b; {cell}">{escape(c.location)}</td></tr>'
        for c in cais
    )
    return f"""
    <div style="border:1px solid #e2e8f0; border-radius:10px; margin-bottom:16px; background:#f8fafc; padding:10px 14px;">
      <div style="font-size:14px; font-weight:800; color:#334155;">
        💻 CAIs ({len(cais)})
        <span style="font-size:12px; font-weight:600; color:#64748b; margin-left:6px;">computer-aided instruction · {escape(cai_time_span(cais))}</span>
      </div>
      <table width="100%" cellpadding="0" cellspacing="0" border="0" style="margin-top:6px; font-size:13px;">{rows}</table>
    </div>"""


def unscheduled_card_html(email: ScheduleEmail) -> str:
    name = f"<b>{escape(email.schedule.student_name)}</b>"
    if email.is_weekend:
        whole = bool(email.weekend_through_dt)
        return f"""
        <div style="background:#f8fafc; border:1px solid #e2e8f0; border-radius:8px; padding:20px; text-align:center; color:#334155;">
          <div style="font-size:16px; font-weight:700; margin-bottom:4px;">Unscheduled — {'Whole Weekend' if whole else 'Weekend'}</div>
          <div style="font-size:14px; color:#64748b;">No events found for {name}{' on Saturday or Sunday' if whole else ''}. Enjoy your weekend!</div>
        </div>"""
    if email.status == UNSCHEDULED:
        return f"""
        <div style="background:#f8fafc; border:1px solid #e2e8f0; border-left:5px solid #475569; border-radius:8px; padding:18px; color:#334155;">
          <div style="font-size:16px; font-weight:700; margin-bottom:4px;">Unscheduled</div>
          <div style="font-size:14px; color:#64748b;">No events found for {name}. See the schedule notes in the attached PDF.</div>
        </div>"""
    return """
        <div style="background:#fffbeb; border:1px solid #fde68a; border-left:5px solid #d97706; border-radius:8px; padding:18px; color:#92400e;">
          <div style="font-size:16px; font-weight:700; margin-bottom:6px;">Unscheduled — Phone Muster Required</div>
          <div style="font-size:14px; line-height:1.5;">
            Muster window: <b>0700–0800</b><br>
            ASDO Phone: <a href="tel:8504524669" style="color:#b45309; font-weight:700; text-decoration:underline;">850-452-4669</a>
          </div>
        </div>"""


def tasking_html(tasking: list[str]) -> str:
    items = "".join(f'<li style="margin:4px 0;">{escape(t)}</li>' for t in tasking)
    return f"""
    <div style="background:#fff7ed; border:1px solid #fed7aa; border-left:5px solid #ea580c; border-radius:8px; padding:14px 18px; margin-top:12px; color:#9a3412;">
      <div style="font-size:15px; font-weight:700; margin-bottom:4px;">Tasking for All Unscheduled Students</div>
      <ul style="margin:0; padding-left:18px; font-size:14px; line-height:1.45;">{items}</ul>
    </div>"""


def note_html(note: str) -> str:
    return f"""
    <div style="background:#fff7ed; border:1px solid #fed7aa; border-left:4px solid #ea580c; border-radius:8px; padding:12px 16px; margin-bottom:12px; font-size:14px; color:#9a3412;">
      <b>Schedule Note:</b> {escape(note)}
    </div>"""


def banner_html(text: str, *, bg: str, edge: str, color: str) -> str:
    return (f'<div style="background-color:{bg}; border-left:4px solid {edge}; padding:12px 16px; margin-bottom:16px; '
            f'border-radius:6px; color:{color}; font-size:14px; font-weight:600;">{text}</div>')


def question_row_html(key: str, question: str, answer: str | None) -> str:
    if answer:
        answer_html = f"""
        <div style="margin-top:6px; padding:8px 10px; background:#ecfdf5; border-left:3px solid #10b981; border-radius:4px; color:#065f46; font-size:12.5px; line-height:1.45;">
          <b>Answer:</b> {escape(answer).replace(chr(10), "<br>")}
        </div>"""
    else:
        answer_html = ('<div style="margin-top:4px; font-size:11.5px; color:#94a3b8; font-style:italic;">'
                       'Answer not found in qod_bank.json</div>')
    return f"""
    <tr>
      <td width="55" valign="top" style="padding:12px 8px 12px 12px; border-bottom:1px solid #e2e8f0;">
        <span style="background:{QOD_BADGE_COLORS[key]}; color:#ffffff; font-size:11px; font-weight:800; padding:3px 7px; border-radius:4px; display:inline-block;">{key}</span>
      </td>
      <td valign="top" style="padding:12px 12px 12px 4px; border-bottom:1px solid #e2e8f0; color:#0f172a; font-size:13px; line-height:1.45;">
        <div style="font-weight:700;">{escape(question)}</div>{answer_html}
      </td>
    </tr>"""


def attachment_line_html(filename: str, url: str) -> str:
    return f"""
    <div>
      Attached: <b>{escape(filename)}</b> &nbsp;|&nbsp;
      <a href="{url}" style="color:#005a32; text-decoration:none; font-weight:700;">Open Direct CNATRA Link ↗</a>
    </div>"""


# ----------------------------------------------------------------------------- HTML body

def build_html_body(email: ScheduleEmail) -> str:
    s = email.schedule
    theme = "duty" if email.status in ("WATCH", "STANDBY") else "scheduled" if email.has_events else email.status
    head_color, head_gradient, sub_color, badge_bg, badge_fg = HEADER_THEMES[theme]

    banners = ""
    if email.date_warning:
        banners += banner_html(f"⚠️ DATE CHECK — {escape(email.date_warning)}", bg="#fffbeb", edge="#d97706", color="#92400e")
    if s.typos:
        banners += banner_html(f"⚠️ NAME CHECK — {escape(typo_warning(s))}", bg="#fffbeb", edge="#d97706", color="#92400e")
    if email.is_update:
        banners += banner_html(
            "SCHEDULE UPDATE DETECTED — A revised PDF was posted to CNATRA and your schedule changed.",
            bg="#fef2f2", edge="#dc2626", color="#991b1b",
        )

    cards = []
    if not email.has_events:
        cards.append(unscheduled_card_html(email))
        if s.unscheduled_tasking:
            cards.append(tasking_html(s.unscheduled_tasking))
    classes, cais = s.classes_and_cais()
    cards += [flight_card_html(f) for f in s.flights]
    cards += [watch_card_html(w) for w in s.watches]
    cards += [ground_card_html(g) for g in classes]
    if cais:
        cards.append(cais_html(cais))
    cards += [note_html(n) for n in s.notes]

    attachments = attachment_line_html(email.filename, email.pdf_url)
    if email.extra_attachment:
        attachments += attachment_line_html(*email.extra_attachment)
    signup = "" if not SIGNUP_FORM_URL else f"""
        <div style="margin-top:10px; padding-top:10px; border-top:1px dashed #e2e8f0;">
          <a href="{escape(SIGNUP_FORM_URL)}" style="color:#005a32; text-decoration:underline; font-weight:700;">
            Manage Subscription (Sign Up / Update / Unsubscribe)
          </a>
        </div>"""

    return f"""
    <!DOCTYPE html>
    <html>
      <body style="margin:0; padding:12px; background-color:#f1f5f9; font-family:-apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, Helvetica, Arial, sans-serif;">
        <div style="max-width:600px; margin:0 auto; background:#ffffff; border-radius:12px; overflow:hidden; border:1px solid #cbd5e1; box-shadow:0 4px 12px rgba(15,23,42,0.06);">
          {checkered_strip_html()}
          <div style="background-color:{head_color}; background-image:linear-gradient(135deg, {head_gradient}); padding:20px; color:#ffffff; border-top:2px solid #022c22;">
            <table width="100%" cellpadding="0" cellspacing="0" border="0"><tr>
              <td>
                <div style="font-size:11px; text-transform:uppercase; letter-spacing:1.2px; color:{sub_color}; font-weight:800;">VT-10 Wildcats • {escape(s.student_name)}</div>
                <div style="font-size:20px; font-weight:800; margin-top:4px; color:#ffffff;">{escape(email.date_label('%B'))}</div>
              </td>
              <td align="right" valign="top">
                <span style="background:{badge_bg}; color:{badge_fg}; font-size:11px; font-weight:800; padding:6px 11px; border-radius:6px; display:inline-block; white-space:nowrap; box-shadow:0 1px 2px rgba(0,0,0,0.15);">
                  {email.status}
                </span>
              </td>
            </tr></table>
          </div>

          <div style="padding:20px;">
            {banners}
            {''.join(cards)}

            <div style="margin-top:24px;">
              <div style="font-size:12px; font-weight:800; text-transform:uppercase; letter-spacing:0.8px; color:#475569; margin-bottom:8px;">Questions of the Day &amp; Study Answers</div>
              <table width="100%" cellpadding="0" cellspacing="0" border="0" style="background:#f8fafc; border:1px solid #e2e8f0; border-radius:8px; overflow:hidden;">
                {''.join(question_row_html(*q) for q in email.questions())}
              </table>
            </div>

            <div style="margin-top:22px; padding-top:14px; border-top:1px solid #e2e8f0; font-size:12px; color:#64748b; text-align:center; line-height:1.6;">
              {attachments}
              {signup}
              <div style="margin-top:8px; font-size:11.5px; color:#94a3b8;">
                Bot Contact: <a href="mailto:{escape(GMAIL_USER)}" style="color:#64748b; text-decoration:none;">{escape(GMAIL_USER)}</a>
                &nbsp;&bull;&nbsp;
                Created by <b>ENS Hagemaster</b> (<a href="{GITHUB_REPO_URL}" style="color:#005a32; text-decoration:none; font-weight:600;">GitHub Repo ↗</a>)
              </div>
            </div>
          </div>
        </div>
      </body>
    </html>
    """
