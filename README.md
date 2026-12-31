# VT-10 SkedBot

SkedBot emails you **your** line of the VT-10 schedule as soon as CNATRA posts it, so you don't have to dig through the front page PDF every night.

Each email tells you what you have for the day (flights, sims, ground events, watches, standby) along with the Questions of the Day and their answers, and attaches the full PDF.

> **SkedBot is not an official schedule.** It's a student-built convenience tool that reads the public CNATRA PDF. The PDF on CNATRA is always the authority. If something looks off, check the PDF and trust it over the email.

---

## Signing up

Fill out the **SkedBot sign-up form**. The link is at the bottom of every SkedBot email, so if you don't have it yet, ask a classmate who's already getting them.

On the form you'll need:

- **Last name and first name**, spelled the way they appear on the schedule. SkedBot finds you by matching names like `Hagemaster, C, ENS`, so a nickname or a misspelled sign-up means it won't find you. (If the *schedule* misspells your name, SkedBot usually still finds you; see `NAME CHECK` below.)
- **The email address** where you want the schedule sent.

Your first email arrives the next time a schedule is posted.

**To change your email or unsubscribe:** submit the same form again. To unsubscribe, choose the unsubscribe option (either your name or your email address is enough to find you).

---

## When emails arrive

SkedBot checks CNATRA about every 20 minutes and emails you as soon as a new schedule shows up.

| When it runs | Schedules it looks for |
|---|---|
| Sunday – Thursday | Tomorrow |
| Friday | Saturday, Sunday **and** Monday |
| Saturday | Sunday and Monday |

Runs between midnight and 06:00 still count as the previous day, so a schedule that posts late still gets picked up.

---

## Reading the email

### Subject line

```
VT-10 Sked (Mon 12/07 - Hagemaster): SCHEDULED
```

The word at the end tells you what kind of day you have:

| Status | Meaning |
|---|---|
| `SCHEDULED` | You have at least one flight, sim, ground event or schedule note |
| `WATCH` | You're on a watch or duty (ASDO, SDO, duty driver, …) |
| `STANDBY` | You're on standby |
| `SCHEDULED + WATCH` / `SCHEDULED + STANDBY` | Both |
| `PHONE MUSTER` | Nothing scheduled, and the schedule says unscheduled students must phone muster (0700–0800) |
| `UNSCHEDULED` | Nothing scheduled on a weekday, and no phone muster called for. Check the schedule notes in case you have other tasking. |
| `WEEKEND OFF` | Nothing on a weekend day |

### Tags in front of the subject

| Tag | Meaning |
|---|---|
| `[UPDATED]` | The schedulers posted a revised PDF **and your part of it changed**. If a revision doesn't touch your events, you won't get another email. |
| `[DATE CHECK]` | The PDF was posted in the wrong day's slot on CNATRA (for example, Monday's schedule uploaded as Saturday's). SkedBot sends it under the date printed **on the PDF** and adds a warning at the top. Double-check CNATRA when you see this. |

### Warnings at the top of the body

| Warning | Meaning |
|---|---|
| `⚠️ NAME CHECK` | The schedule prints a misspelling of your name (for example "Fernadez" for Fernandez), and SkedBot matched it to you as a likely typo. The warning names the exact spelling. Check the PDF that those lines are really yours. SkedBot stops treating a spelling as your typo as soon as there's evidence it's someone else (printed with a different initial, or next to your name), and never flags the same spelling for you on more than 3 days, so a classmate with a similar name can't keep setting it off. |

### Weekends

If you're off **both** Saturday and Sunday, you get **one** email covering the whole weekend, with both PDFs attached, instead of two. If Sunday's schedule posts a bit after Saturday's, SkedBot holds your Saturday email briefly (up to about 90 minutes) to wait for it.

If you have anything on either weekend day (a flight, a watch, standby), you get a normal email for each day.

### What's in the body

- **Flights and sims:** brief, takeoff and land times, aircraft or device, instructor, event, hours and remarks
- **Ground events:** event, type (lecture, CAI, lab, test, …), time, location and instructor
- **Watches and standby:** time window, location and who you're on with
- **Notes:** any other schedule line with your name in it
- **Unscheduled tasking:** if you're unscheduled, any schedule note addressed to all unscheduled students (FOD walkdown, working party, …)
- **Questions of the Day:** EOD, IOD, QOD, SOP and WOD, each with a study answer when SkedBot knows it. Answers come from a hand-built answer bank, so occasionally one shows as "Not in QOD bank yet". Always verify answers against the actual publications.

---

## Troubleshooting

**I'm not getting emails.**
Check your spam or junk folder first, and mark SkedBot as "not spam". Then make sure the name on your sign-up matches the schedule exactly.

**It says I'm unscheduled, but I'm on the schedule.**
Most likely a name mismatch. Classmates who share your last name are told apart by first initial, so your first name on the form matters. Re-submit the form with the corrected name. Also let the bot maintainer know, since it might be a parsing bug.

**Something in the email doesn't match the PDF.**
Trust the PDF. Then reply to the SkedBot email (the contact address is at the bottom of every email) with the date and what was wrong, so it can be fixed.

---

## Privacy

- Your name and email are kept in the private sign-up sheet and are used only to send you the schedule.
- This repository is public. The only per-student data stored in it (`state.json`, which tracks what has already been sent and which names appeared on recent schedules) is **anonymized with a keyed hash**, so names can't be recovered from it.
- Schedule PDFs are never committed to the repo.
- If a schedule PDF ever carries a CUI or FOUO marking, SkedBot doesn't email it to anyone. It alerts only the maintainer.

---

## For maintainers

<details>
<summary>How it works</summary>

- `bot.py` runs as a GitHub Actions workflow (`.github/workflows/schedule_bot.yml`), triggered about every 20 minutes. The code is in `skedbot/`:

  | Module | Does |
  |---|---|
  | `runner.py` | One run: fetch → plan → weekend combining → deliver → record |
  | `pdf.py` | Fetching the PDF, CUI/FOUO markings, and reading its layout (flight/sim and ground tables by column) |
  | `names.py`, `history.py` | Finding a student's name on a line (initials, instructors in ALL CAPS, typo tolerance) and the name history that keeps typo matches safe |
  | `schedule.py` | One student's day: flights, watches, ground events, notes, status |
  | `qod.py` | Questions of the Day and the answer bank |
  | `emails.py`, `recap.py`, `mail.py` | The student email, the diagnostic recap, sending |
  | `roster.py`, `state.py`, `config.py` | Sign-up sheet, `state.json`, settings |

- For each target date it downloads `https://www.cnatra.navy.mil/scheds/TW6/SQ-VT-10/!YYYY-MM-DD!VT-10!Frontpage.pdf` and parses it with PyMuPDF.
- It checks the PDF for CUI / FOUO markings. A marked PDF is never emailed or attached anywhere. The SkedBot inbox gets a text-only alert (once per marked PDF) instead.
- It checks that the date printed on the PDF matches the URL slot, then builds a per-student summary and emails each subscriber.
- `state.json` stores, for each date, the PDF hash plus a per-student fingerprint (both HMAC-keyed). These are used to skip unchanged PDFs and to send `[UPDATED]` emails only to students whose part changed. It also keeps a 60-day `name_history` (HMAC-keyed, see `skedbot/history.py`): which names were printed with which initials, which similar names appeared side by side, and which spellings were already matched as typos. A misspelling counts as a student's typo until that history shows it belongs to someone else, and for at most 3 days. Typo matching stays off until there are 14 days of history; the first run without it reads the previous 45 days of PDFs once. The workflow commits it after every run.
- `qod_bank.json` holds the Question of the Day answer bank, keyed by EOD / IOD / QOD / SOP / WOD.

**Secrets:** `GMAIL_USER`, `GMAIL_APP_PASSWORD`, `ROSTER_CSV_URL` (published CSV of the sign-up sheet), `SIGNUP_FORM_URL`, and optionally `STATE_HMAC_KEY` (defaults to the Gmail app password; the bot refuses to run if the resulting key is empty or under 16 characters).

**Manual runs** (Actions → VT-10 Schedule Bot → Run workflow):

- `test_date`: renders one date for one student and sends it **only** to the SkedBot inbox.
- `force_diagnostic`: dry-runs the whole roster and sends only the diagnostic recap to the SkedBot inbox. Students get no emails.

After each real run, a diagnostic recap goes to the SkedBot inbox showing who was sent what.

</details>
