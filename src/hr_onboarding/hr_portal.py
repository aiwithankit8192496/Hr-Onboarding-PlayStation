"""
HR Review Portal: lets HR review every onboarding submission from employee_portal.py in
seven steps (identity, address and family, education, experience, bank, references and
policies, decision). In each step the submitted details sit next to a viewer for the
documents they came from (zoom, rotate, full screen), with a "Matches" tick and a flag for
every field and document, and the "Need to reconsider" results beside the items they concern.

Reads and writes each employee's record and documents through storage.py (local folders,
or DynamoDB and S3 on AWS). Sign-in is a login form and a signed session cookie (hr_login.py); set
HR_USERS (or HR_USER + HR_PASSWORD_HASH) and SESSION_SECRET to require it, and leave them unset only on a local machine.

Run:
    python hr_portal.py
Then open http://localhost:8001
"""

import datetime
import hmac
import http.cookies
import json
import logging
import os
import re
import secrets
from pathlib import Path

import uvicorn
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.middleware.gzip import GZipMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse, RedirectResponse, Response
from starlette.routing import Route

from hr_onboarding import assets
from hr_onboarding import bank_details as bank
from hr_onboarding import flagging
from hr_onboarding import hr_login
from hr_onboarding import jsonlog
from hr_onboarding import storage
from hr_onboarding import theme
from hr_onboarding import work_details
from hr_onboarding.security_headers import AllowedHosts, SecurityHeaders

jsonlog.setup()  # JSON log lines with the level and the employee ID only, never personal details
log = logging.getLogger("hr")


# ==========================================================
# 1. APPLICATION CONFIGURATION
# ==========================================================

BASE_DIR = Path(__file__).resolve().parents[2]  # the project folder (.env and the local data folders live here)

# Local folders or S3, chosen by STORAGE_BACKEND (see storage.py); .env is read first
storage.load_env_file(BASE_DIR / ".env")
storage.check_config(require_hr_login=True)  # refuse to start on an unsafe S3 or login setup (see storage.py)

HOST = os.environ.get("HOST", "127.0.0.1")  # 0.0.0.0 inside a container
PORT = int(os.environ.get("PORT", "8001"))

# Document key -> (label shown to HR, file type); keys match employee_portal.DOCUMENTS.
# "aadhaar" is kept for older submissions that uploaded a single Aadhaar image.
DOCUMENTS = {
    "aadhaar_front": ("Aadhaar Card (Front)", "jpg"),
    "aadhaar_back": ("Aadhaar Card (Back)", "jpg"),
    "aadhaar": ("Aadhaar Card", "jpg"),
    "pan": ("PAN Card (Front)", "jpg"),
    "photo": ("Profile Photograph", "jpg"),
    "education_certificate": ("Highest Education Certificate", "pdf"),
    "bank_proof": ("Bank Proof (Cheque / Passbook)", "jpg"),
    **{f"payslip_{n}": (f"Payslip {n}", "pdf") for n in range(1, 7)},
    "relieving_letter": ("Relieving Letter", "pdf"),
    "resume": ("Resume", "pdf"),
}

MEDIA_TYPES = {"jpg": "image/jpeg", "pdf": "application/pdf"}

# New: just submitted, or sent back by the employee after HR flagged something.
# Changes Requested: HR flagged items and is waiting for the employee.
# Pending / Approved / Rejected: HR's decision after reviewing.
STATUSES = ("New", "Changes Requested", "Pending", "Approved", "Rejected")
HR_DECISIONS = ("Pending", "Approved", "Rejected")

# Applications from before these statuses were added were saved as "Pending HR Review"
LEGACY_NEW = "Pending HR Review"

# Where employees open the onboarding form (employee_portal.py); the flagged-application
# link HR shares is built from it. Set ONBOARDING_URL to the public address on AWS.
ONBOARDING_URL = os.environ.get("ONBOARDING_URL", "http://127.0.0.1:8000").rstrip("/")

# A valid key for an application's data: the random reference it starts under (APP-...), or - once HR has
# approved it, or for one saved before that scheme existed - the real employee ID (IGTPL... or the older EMP-...).
RECORD_KEY_PATTERN = re.compile(r"APP-[A-Z0-9]{10}|IGTPL\d{3,}|EMP-[0-9A-F]{8}")

# Keys of the fields and documents HR ticks as matching (name, bank.ifsc, payslip_1, ...)
VERIFIED_KEY_PATTERN = re.compile(r"[A-Za-z0-9_.]{1,60}")


# ==========================================================
# 2. SUBMISSION STORAGE
# ==========================================================

def load_record(employee_id):

    # Only a well-formed ID reaches storage (blocks path tricks)
    if not RECORD_KEY_PATTERN.fullmatch(employee_id or ""):
        return None

    record = storage.get_store().get_json("submission", employee_id)

    if record is None:
        return None

    if record.get("application_status") in (None, LEGACY_NEW):
        record["application_status"] = STATUSES[0]

    return record


# Saves the record and keeps the HR tables in step with it (storage.py)
save_record = storage.save_record


def list_documents(employee_id):

    if not RECORD_KEY_PATTERN.fullmatch(employee_id or ""):
        return []

    stored = set(storage.get_store().list_documents(employee_id))

    return [
        {
            "key": key,
            "label": label,
            "type": file_type,
            "url": f"/api/employees/{employee_id}/documents/{key}",
        }
        for key, (label, file_type) in DOCUMENTS.items()
        if f"{key}.{file_type}" in stored
    ]


def summarize(record):
    """The few fields HR needs in the employee list.

    "employee_id" here is the record's current key: the application reference before HR has approved
    it (so the list shows that, not an employee ID, for anything still pending - see storage.record_key),
    the real employee ID afterwards."""

    personal = record.get("personal_information", {})
    professional = record.get("professional_details", {})

    return {
        "employee_id": storage.record_key(record),
        "name": personal.get("name", ""),
        "email": personal.get("email", ""),
        "last_designation": professional.get("last_designation", ""),
        "application_status": record.get("application_status", STATUSES[0]),
        "submitted_at": record.get("submitted_at", ""),
        # Sent back by the employee after HR flagged something: shown at the top as New
        "resubmitted_at": record.get("resubmitted_at", ""),
        "open_flags": sum(1 for flag in record.get("flags", []) if flag.get("status") == "open"),
    }


# ==========================================================
# 3. API ENDPOINTS
# ==========================================================

def not_found():
    return JSONResponse({"error": "Employee not found."}, status_code=404)


async def index(request: Request):
    return ASSETS.page("hr")


async def employees(request: Request):

    # One query for every record (MongoDB), not one lookup per employee
    records = storage.get_store().list_records()
    log.info("HR viewed the list: %d application(s)", len(records))
    for record in records:
        if record.get("application_status") in (None, LEGACY_NEW):
            record["application_status"] = STATUSES[0]

    # Newest activity first: a resubmitted application counts from when it came back
    summaries = sorted(
        (summarize(record) for record in records),
        key=lambda summary: summary["resubmitted_at"] or summary["submitted_at"],
        reverse=True,
    )

    return JSONResponse(summaries)


async def employee_detail(request: Request):

    employee_id = request.path_params["employee_id"]
    record = load_record(employee_id)

    if record is None:
        return not_found()

    jsonlog.set_employee(employee_id)
    log.info("HR viewed application")
    return JSONResponse(detail_payload(record))


def detail_payload(record):
    """Everything the detail page needs: the record, its documents and the employee's link.

    The record's own "employee_id" is overlaid with its current storage key (storage.record_key): the
    page always gets a usable key to address this application by, whether that is still its random
    application reference (not yet approved) or, once HR has approved it, the real employee ID."""

    key = storage.record_key(record)
    token = record.get("access_token")
    # Only applications saved with their form can be reopened by the employee
    can_flag = bool(token) and storage.get_store().has_form(key)

    # The AI checks are shown with today's comparison rules (an older, stricter rule may have saved a
    # difference that is not real). The saved record itself is not changed.
    shown = record
    verification = (record.get("bank_details") or {}).get("verification")
    if verification:
        shown = {**record, "bank_details": {**record["bank_details"], "verification": bank.recheck(verification)}}

    shown = {**shown, "employee_id": key}

    return {
        "record": shown,
        "documents": list_documents(key),
        "application_link": f"{ONBOARDING_URL}/?application={key}&token={token}" if token else "",
        "can_flag": can_flag,
        # What the AI agent could not match, as DRAFT flags for HR to edit, remove or send. Nothing is sent from here.
        # Only while HR can still act on it: a decided or already-sent application gets none.
        "agent_flags": flagging.agent_drafts(record) if can_flag and record.get("application_status") in ("New", "Pending") else [],
        # Empty until HR has approved: the real employee ID (unlike the record's own, possibly overlaid,
        # "employee_id" above), so the page can tell a draft suggestion from an already-claimed one.
        "approved_employee_id": key if storage.has_employee_id(record) else "",
    }


async def employee_document(request: Request):

    employee_id = request.path_params["employee_id"]
    document = request.path_params["document"]
    content = None

    store = storage.get_store()

    if document in DOCUMENTS and RECORD_KEY_PATTERN.fullmatch(employee_id):
        file_type = DOCUMENTS[document][1]
        filename = f"{document}.{file_type}"

        # On AWS the file does not pass through this function: HR is sent to a link that works
        # for 5 minutes. Only a logged-in HR user gets here (SessionAuth runs first).
        if hasattr(store, "presign_download"):
            if filename not in store.list_documents(employee_id):
                return JSONResponse({"error": "Document not found."}, status_code=404)
            jsonlog.set_employee(employee_id)
            log.info("Document opened")
            return RedirectResponse(
                store.presign_download(employee_id, filename), status_code=302,
                headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"},
            )

        content = store.get_document(employee_id, filename)

    if content is None:
        return JSONResponse({"error": "Document not found."}, status_code=404)

    return Response(content, media_type=MEDIA_TYPES[file_type])


async def employee_photo(request: Request):
    """The profile photograph's bytes, for the downloadable application page (HR session required)."""

    employee_id = request.path_params["employee_id"]
    filename = "photo." + DOCUMENTS["photo"][1]

    if not RECORD_KEY_PATTERN.fullmatch(employee_id):
        return JSONResponse({"error": "Document not found."}, status_code=404)

    content = storage.get_store().get_document(employee_id, filename)

    if content is None:
        return JSONResponse({"error": "Document not found."}, status_code=404)

    jsonlog.set_employee(employee_id)
    log.info("Photograph read for the application download")
    return Response(content, media_type=MEDIA_TYPES[DOCUMENTS["photo"][1]], headers={"Cache-Control": "no-store"})


def apply_work_details(store, record, details):
    """Validate and apply department, designation, Report to and (most notably) the Employee ID to
    `record`, right away, whatever the application's status - the real data is renamed immediately
    if the Employee ID changed (work_details.rename_employee_id). Returns (message, status_code) if
    anything was wrong or a step failed, else None (the record has been saved either way).

    Every failure here logs exactly one line naming the step, so a 500 is never silent: jsonlog
    already carries the employee ID, and log.exception adds the error's type and where it was
    raised (jsonlog.py) - never the error's own text, which could quote what was being read."""

    current_key = storage.record_key(record)

    try:
        people = work_details.directory(store)
    except Exception:
        log.exception("Work details: could not read the employee directory")
        return "Could not check work details right now. Please try again.", 500

    wrong = work_details.problems(current_key, details, people)

    if wrong:
        return " ".join(wrong), 400

    candidate = str(details.get("employee_id") or "").strip().upper()
    new_id = None

    if candidate and candidate != current_key:
        try:
            new_id = work_details.finalize_employee_id(store, candidate)
        except ValueError as error:
            return str(error), 400
        except Exception:
            log.exception("Work details: could not check the Employee ID")
            return "Could not check the Employee ID right now. Please try again.", 500

    try:
        changes = work_details.apply(record, details)
    except Exception:
        log.exception("Work details: could not record the change")
        return "Could not save work details right now. Please try again.", 500

    if new_id:
        try:
            work_details.rename_employee_id(store, record, new_id)
        except Exception:
            log.exception("Work details: could not rename the employee to %s", new_id)
            return "Could not change this Employee ID. Please try again.", 500
    elif changes:
        try:
            save_record(record)
        except Exception:
            log.exception("Work details: could not save")
            return "Could not save work details right now. Please try again.", 500

    return None


async def update_status(request: Request):

    employee_id = request.path_params["employee_id"]
    jsonlog.set_employee(employee_id)
    record = load_record(employee_id)

    if record is None:
        return not_found()

    try:
        body = await request.json()
    except json.JSONDecodeError:
        body = None

    status = body.get("status") if isinstance(body, dict) else None

    if status not in HR_DECISIONS:
        return JSONResponse({"error": "Invalid status."}, status_code=400)

    # Work details sent with the decision (Approve with "Report to" set): checked first, saved with it.
    details = body.get("work_details") if isinstance(body, dict) else None

    try:
        if isinstance(details, dict):
            wrong = work_details.problems(employee_id, details, work_details.directory(storage.get_store()))

            if wrong:
                return JSONResponse({"error": " ".join(wrong)}, status_code=400)

        if status == "Approved" and open_flags(record):
            return JSONResponse(
                {"error": "This application has open flags. Wait for the employee to send the changes back first."},
                status_code=409,
            )

        if isinstance(details, dict):
            error = apply_work_details(storage.get_store(), record, details)

            if error:
                message, status_code = error
                return JSONResponse({"error": message}, status_code=status_code)

        # Whether it came with this decision or was already set earlier with Update
        if status == "Approved" and not storage.has_employee_id(record):
            return JSONResponse({"error": "Assign an Employee ID before approving."}, status_code=400)

        record["application_status"] = status
        record["reviewed_at"] = datetime.datetime.now().isoformat()

        save_record(record)
        jsonlog.set_employee(storage.record_key(record))
        log.info("HR set the application to %s", status)  # Approved, Rejected or Pending

        return JSONResponse(detail_payload(record))
    except Exception:
        # apply_work_details logs each of its own steps; this is the safety net for anything
        # else in the path (for example building the response below it).
        log.exception("Decision (%s) failed", status)
        return JSONResponse({"error": "Could not save this decision right now. Please try again."}, status_code=500)


async def save_verification(request: Request):
    """Remember which fields and documents HR has ticked as matching (the review can be continued later).

    A resubmitted application is rebuilt without these ticks, so HR checks the new answers again.
    """

    employee_id = request.path_params["employee_id"]
    record = load_record(employee_id)

    if record is None:
        return not_found()

    try:
        body = await request.json()
    except json.JSONDecodeError:
        body = None

    keys = body.get("verified") if isinstance(body, dict) else None

    if (
        not isinstance(keys, list) or len(keys) > 300
        or not all(isinstance(key, str) and VERIFIED_KEY_PATTERN.fullmatch(key) for key in keys)
    ):
        return JSONResponse({"error": "Invalid list of verified items."}, status_code=400)

    record["hr_verification"] = {
        "verified": sorted(set(keys)),
        "updated_at": datetime.datetime.now().isoformat(),
    }

    # The ticks are not part of the HR tables, so only the record itself is rewritten
    storage.get_store().put_json("submission", employee_id, record)

    return JSONResponse({"ok": True})


async def work_details_options(request: Request):
    """Departments, designation suggestions and the employees "Report to" can point at (id, name, designation)."""

    try:
        return JSONResponse(work_details.options(storage.get_store()))
    except Exception:
        log.exception("Work details: could not load the dropdown options")
        return JSONResponse({"error": "Could not load Work details right now. Please try again."}, status_code=500)


async def save_work_details(request: Request):
    """HR sets or changes the employee ID, department, designation and Report to for one employee
    (new or existing) - applied right away, pending or already approved. A changed Employee ID
    renames the employee everywhere immediately (work_details.rename_employee_id, via
    apply_work_details); the front end confirms with HR first when one is already approved."""

    employee_id = request.path_params["employee_id"]
    jsonlog.set_employee(employee_id)
    record = load_record(employee_id)

    if record is None:
        return not_found()

    try:
        body = await request.json()
    except json.JSONDecodeError:
        body = None

    if not isinstance(body, dict) or set(body) - set(work_details.FIELDS):
        return JSONResponse({"error": "Send employee_id, department, designation and manager_id only."}, status_code=400)

    try:
        error = apply_work_details(storage.get_store(), record, body)

        if error:
            message, status_code = error
            return JSONResponse({"error": message}, status_code=status_code)

        jsonlog.set_employee(storage.record_key(record))

        return JSONResponse(detail_payload(record))
    except Exception:
        # apply_work_details logs each of its own steps; this is the safety net for anything
        # else in the path (for example building the response below it).
        log.exception("Work details: request failed")
        return JSONResponse({"error": "Could not save work details right now. Please try again."}, status_code=500)


def open_flags(record):
    return [flag for flag in record.get("flags", []) if flag.get("status") == "open"]


async def request_changes(request: Request):
    """HR flags what is wrong: the application goes back to the employee as Changes Requested."""

    employee_id = request.path_params["employee_id"]
    record = load_record(employee_id)

    if record is None:
        return not_found()

    if not detail_payload(record)["can_flag"]:
        return JSONResponse(
            {"error": "This application was submitted before flags were added, so the employee cannot reopen it."},
            status_code=400,
        )

    try:
        body = await request.json()
    except json.JSONDecodeError:
        body = None

    raised = body.get("flags") if isinstance(body, dict) else None
    now = datetime.datetime.now().isoformat()
    new_flags = []

    for item in raised if isinstance(raised, list) else []:
        key, label, note = (str(item.get(name) or "").strip() for name in ("key", "label", "note"))
        if not key:
            continue
        if not note:
            return JSONResponse({"error": f"Please write what is wrong with {label or key}."}, status_code=400)
        # PAN, Aadhaar and bank numbers never reach the employee in full
        label, note = flagging.mask_sensitive(label), flagging.mask_sensitive(note)
        new_flags.append({
            "id": secrets.token_hex(4), "key": key, "label": label or key, "note": note,
            "raised_at": now, "status": "open",
        })

    if not new_flags:
        return JSONResponse({"error": "Flag at least one field or document first."}, status_code=400)

    # A newer flag on the same item replaces the one still open
    flagged_keys = {flag["key"] for flag in new_flags}
    record["flags"] = [
        flag for flag in record.get("flags", [])
        if not (flag.get("status") == "open" and flag["key"] in flagged_keys)
    ] + new_flags
    record["application_status"] = "Changes Requested"
    record["reviewed_at"] = now
    save_record(record)
    jsonlog.set_employee(employee_id)
    log.info("HR flagged the application: %d new flag(s)", len(new_flags))

    return JSONResponse(detail_payload(record))


async def dismiss_agent_flag(request: Request):
    """HR removes a flag the AI agent drafted, with a short reason. Who, when and which check are saved
    on the record (dismissed_ai_flags) so the AI checks can be improved; the employee sees nothing."""

    employee_id = request.path_params["employee_id"]
    record = load_record(employee_id)

    if record is None:
        return not_found()

    try:
        body = await request.json()
    except json.JSONDecodeError:
        body = None

    body = body if isinstance(body, dict) else {}
    entry = flagging.dismiss(record, str(body.get("key") or ""), body.get("reason"), jsonlog.hr_user_var.get())

    if isinstance(entry, str):
        return JSONResponse({"error": entry}, status_code=400)

    # Only the record is rewritten: nothing in the HR tables changes
    storage.get_store().put_json("submission", employee_id, record)
    jsonlog.set_employee(employee_id)
    log.info("HR removed an AI flag (%s)", entry["key"])  # the reason and the values stay in the record only

    return JSONResponse(detail_payload(record))


# ==========================================================
# 4. REACT FRONTEND
# ==========================================================

PAGE = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>HR Review Portal</title>
<link rel="icon" href="data:image/svg+xml,<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 100 100'><text y='.9em' font-size='90'>🗂️</text></svg>">
<!-- __THEME_HEAD__ -->
<script src="https://unpkg.com/react@18.3.1/umd/react.production.min.js" crossorigin></script>
<script src="https://unpkg.com/react-dom@18.3.1/umd/react-dom.production.min.js" crossorigin></script>
<script src="https://unpkg.com/@babel/standalone@7.26.4/babel.min.js"></script>
<style>
:root {
  --navy: #142d59;
  --navy-2: #234b83;
  --ink: #1d2939;
  --muted: #5b6b82;
  --line: #d5d9e1;
  --field-line: #bcc2cd;
  --bg: #e6e9ef;
  --card: #f5f6f8;
  --primary: #1260d5;
  --primary-dark: #0d48a5;
  --banner: #e4efff;
  --banner-ink: #183b75;
  --error-bg: #fdecec;
  --error: #b42318;
  --ok-bg: #e8f6ee;
  --ok: #1e7a46;
  --warn-bg: #fff4e0;
  --warn: #9a5b00;
  --hover: #eceef2;
  --active-line: #aebbd4;
  --active-bg: #e9eef8;
  --active-ring: #c5d3ee;
  --info-bg: #dbeafe;
  --info-ink: #1d4ed8;
  --info-bg-2: #eff6ff;
  --info-ink-2: #1e40af;
  --info-line: #bfdbfe;
  --flag-bg: #fff7ed;
  --flag-bg-2: #ffedd5;
  --flag-line: #fdba74;
  --flag-ink: #9a3412;
  --flag-ink-2: #c2410c;
  --flag-tab-bg: #ffe8d4;
  --flag-tab-line: #f5a35e;
  --flag-tab-ink: #a5400a;
  --ok-soft: #e9f1ec;
  --ok-line: #9bc7ae;
  --ok-tab-bg: #d9eadf;
  --ok-tab-line: #7cc79b;
  --ok-tab-ink: #14633a;
  --update-bg: #e8f1ff;
  --update-line: #9ebdf0;
  --update-ink: #123a7a;
  --update-hover: #dbe9ff;
  --warn-line: #f0c987;
  --warn-hover: #ffe9c2;
  --soft: #e3e6ec;
  --card-soft: #eceef2;
  --track: #d9dde5;
  --rail: #b4bbc8;
  --tabs-bg: #d3d8e2;
  --tabs-line: #a9b2c4;
  --heading: #173568;
  --heading-strong: #10223f;
  --ink-soft: #3d4b61;
}
/* Dark theme: set on <html> by the script from theme.py (Default follows the device) */
:root[data-theme="dark"] {
  --navy: #0e1d3c;
  --navy-2: #1a3560;
  --ink: #e4e9f4;
  --muted: #9aa6bf;
  --line: #27324d;
  --field-line: #3a4766;
  --bg: #0b1120;
  --card: #141c30;
  --primary: #3b7ae4;
  --primary-dark: #5b93ee;
  --banner: #1b2b4a;
  --banner-ink: #bcd3ff;
  --error-bg: #3a1618;
  --error: #dc4040;
  --ok-bg: #10291d;
  --ok: #22a05f;
  --warn-bg: #33270d;
  --warn: #c98512;
  --hover: #1b2542;
  --active-line: #3a5a94;
  --active-bg: #1b2b4a;
  --active-ring: #2c4a7c;
  --info-bg: #1e3a5f;
  --info-ink: #93c5fd;
  --info-bg-2: #172a4a;
  --info-ink-2: #93c5fd;
  --info-line: #2c4a7c;
  --flag-bg: #33200f;
  --flag-bg-2: #4a2a12;
  --flag-line: #a85a1f;
  --flag-ink: #fdba74;
  --flag-ink-2: #fb923c;
  --flag-tab-bg: #4a2a12;
  --flag-tab-line: #a85a1f;
  --flag-tab-ink: #fdba74;
  --ok-soft: #10291d;
  --ok-line: #1f6b45;
  --ok-tab-bg: #10291d;
  --ok-tab-line: #1f6b45;
  --ok-tab-ink: #6ee7b7;
  --update-bg: #172a4a;
  --update-line: #2c4a7c;
  --update-ink: #bcd3ff;
  --update-hover: #1f3560;
  --warn-line: #7a5a14;
  --warn-hover: #45340f;
  --soft: #1b2440;
  --card-soft: #19223a;
  --track: #26324f;
  --rail: #3a4766;
  --tabs-bg: #1b2744;
  --tabs-line: #38496f;
  --heading: #a9c4f5;
  --heading-strong: #e4e9f4;
  --ink-soft: #b6c0d6;
}
* { box-sizing: border-box; }
body {
  margin: 0;
  background: var(--bg);
  color: var(--ink);
  font-family: system-ui, -apple-system, "Segoe UI", Roboto, sans-serif;
  font-size: 15px;
  line-height: 1.45;
}
.page { max-width: 1280px; margin: 0 auto; padding: 24px 16px 64px; }
.hero {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 16px;
  background: linear-gradient(100deg, var(--navy), var(--navy-2));
  color: #fff;
  padding: 25px;
  border-radius: 12px;
  margin-bottom: 20px;
}
.hero-brand { display: flex; align-items: center; gap: 20px; }
.hero-logo { display: block; height: 56px; width: auto; background: #fff; border-radius: 10px; padding: 5px 12px; box-sizing: border-box; flex: none; }
/* The logo glows softly (still, when the device asks for less motion) */
@keyframes logo-glow {
  0%, 100% { box-shadow: 0 0 8px 1px rgba(56, 189, 248, 0.45), 0 0 18px 3px rgba(56, 189, 248, 0.20); }
  50% { box-shadow: 0 0 16px 4px rgba(56, 189, 248, 0.85), 0 0 34px 10px rgba(56, 189, 248, 0.38); }
}
.hero-logo, .home-logo { animation: logo-glow 2.8s ease-in-out infinite; }
@media (prefers-reduced-motion: reduce) {
  .hero .hero-logo, .home .home-logo { animation: none; box-shadow: 0 0 14px 3px rgba(56, 189, 248, 0.6); }
}
.hero h1 { margin: 0 0 5px; font-size: 28px; }
.hero p { margin: 0; color: #dce8ff; }
.layout { display: grid; grid-template-columns: 330px minmax(0, 1fr); gap: 20px; align-items: start; }
.card { background: var(--card); border: 1px solid var(--line); border-radius: 12px; padding: 20px; }
.sidebar { padding: 14px; position: sticky; top: 16px; }
.filters { display: flex; flex-direction: column; gap: 8px; margin-bottom: 10px; }
input, select {
  font: inherit;
  color: var(--ink);
  background: var(--card);
  border: 1px solid var(--field-line);
  border-radius: 8px;
  padding: 8px 11px;
  width: 100%;
}
input:focus, select:focus { outline: 2px solid var(--primary); outline-offset: -1px; }
.count { color: var(--muted); font-size: 13px; margin: 4px 2px 8px; }
.employee-list { list-style: none; margin: 0; padding: 0; max-height: calc(100vh - 260px); overflow-y: auto; }
.employee-list button {
  display: block;
  width: 100%;
  text-align: left;
  background: none;
  border: 1px solid transparent;
  border-radius: 8px;
  padding: 10px;
  color: inherit;
}
.employee-list button:hover { background: var(--hover); }
.employee-list button.active { background: var(--banner); border-color: var(--active-line); }
.employee-name { font-weight: 600; }
.employee-meta { color: var(--muted); font-size: 13px; display: flex; justify-content: space-between; gap: 8px; margin-top: 2px; }
.badge { display: inline-block; font-size: 12px; font-weight: 600; padding: 2px 9px; border-radius: 999px; white-space: nowrap; }
.badge.new { background: var(--info-bg); color: var(--info-ink); }
.badge.flagged { background: var(--flag-bg-2); color: var(--flag-ink-2); }
.tag { display: inline-block; font-size: 11px; font-weight: 700; padding: 1px 7px; border-radius: 999px; background: #1d4ed8; color: #fff; margin-left: 6px; vertical-align: middle; }
.flag-control { margin-top: 4px; }
.flag-btn { background: none; border: 1px dashed var(--field-line); color: var(--muted); border-radius: 999px; font-size: 12px; font-weight: 600; padding: 1px 10px; }
.flag-btn:hover { color: var(--flag-ink-2); border-color: var(--flag-line); background: var(--flag-bg); }
.flag-edit { display: grid; gap: 6px; }
.flag-edit textarea { font: inherit; width: 100%; min-height: 60px; border: 1px solid var(--flag-line); background: var(--flag-bg); border-radius: 8px; padding: 8px 10px; }
.flag-edit button { justify-self: start; background: none; border: none; color: var(--error); font-size: 12.5px; font-weight: 600; padding: 0; }
.flag-chip { font-size: 12.5px; padding: 5px 9px; border-radius: 8px; margin-bottom: 4px; }
.flag-chip.open { background: var(--flag-bg); color: var(--flag-ink); border: 1px solid var(--flag-line); }
.flag-chip.resolved { background: var(--info-bg-2); color: var(--info-ink-2); border: 1px solid var(--info-line); }
.flag-panel { margin-top: 16px; padding: 14px 16px; border: 1px solid var(--flag-line); background: var(--flag-bg); border-radius: 10px; }
.flag-panel h3 { margin: 0 0 8px; font-size: 15px; color: var(--flag-ink); }
.flag-panel ul { margin: 0 0 12px; padding-left: 18px; display: grid; gap: 4px; }
.link-row { display: flex; gap: 8px; align-items: center; margin-top: 14px; flex-wrap: wrap; }
.link-row input { flex: 1; min-width: 240px; font-size: 12.5px; }
.badge.pending { background: var(--warn-bg); color: var(--warn); }
.badge.approved { background: var(--ok-bg); color: var(--ok); }
.badge.rejected { background: var(--error-bg); color: var(--error); }
.profile { display: flex; gap: 20px; align-items: center; flex-wrap: wrap; }
.avatar { width: 110px; height: 130px; object-fit: cover; border-radius: 10px; border: 1px solid var(--line); background: var(--soft); }
.avatar.empty { display: flex; align-items: center; justify-content: center; font-size: 42px; }
.profile h2 { margin: 0 0 4px; font-size: 24px; }
.profile-meta { color: var(--muted); font-size: 14px; display: flex; flex-direction: column; gap: 2px; }
.actions { display: flex; flex-wrap: wrap; gap: 8px; margin-top: 16px; }
button { font: inherit; cursor: pointer; }
.btn { border-radius: 8px; font-weight: 600; padding: 8px 16px; border: 1px solid transparent; }
.btn:disabled { opacity: 0.6; cursor: not-allowed; }
.btn.working:disabled { cursor: progress; }
.btn.approve { background: var(--ok); color: #fff; }
.btn.reject { background: var(--card); color: var(--error); border-color: #f1b8b3; }
.btn.neutral { background: var(--card); color: var(--primary); border-color: var(--active-line); }
.btn.light { background: rgba(255, 255, 255, 0.14); color: #fff; border-color: rgba(255, 255, 255, 0.35); }
.section-title { color: var(--heading); font-size: 19px; font-weight: 700; margin: 26px 0 12px; }
.sub { font-size: 15px; font-weight: 700; margin: 20px 0 10px; color: var(--heading); }
.info-grid { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 14px 20px; }
.info { display: flex; flex-direction: column; gap: 2px; min-width: 0; }
.info.wide { grid-column: 1 / -1; }
.info-label { font-size: 12px; text-transform: uppercase; letter-spacing: 0.04em; color: var(--muted); font-weight: 600; }
.info-value { white-space: pre-wrap; overflow-wrap: anywhere; }
.table-wrap { overflow-x: auto; }
table { width: 100%; border-collapse: collapse; min-width: 520px; }
th { text-align: left; font-size: 13px; color: var(--muted); font-weight: 600; padding: 8px; border-bottom: 1px solid var(--line); }
td { padding: 8px; border-bottom: 1px solid var(--line); }
tr.check-row.match td { background: var(--ok-bg); }
tr.check-row.match td:first-child { box-shadow: inset 4px 0 0 var(--ok); }
tr.check-row.mismatch td { background: var(--error-bg); }
tr.check-row.mismatch td:first-child { box-shadow: inset 4px 0 0 var(--error); }
tr.check-row.missing td { background: var(--warn-bg); }
tr.check-row.missing td:first-child { box-shadow: inset 4px 0 0 var(--warn); }
.check-badge { display: inline-block; padding: 2px 10px; border-radius: 999px; font-weight: 600; font-size: 13px; white-space: nowrap; }
.check-badge.match { background: var(--ok); color: #fff; }
.check-badge.mismatch { background: var(--error); color: #fff; }
.check-badge.missing { background: var(--warn); color: #fff; }
tr:last-child td { border-bottom: none; }
.doc-grid { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 16px; }
.doc-card { border: 1px solid var(--line); border-radius: 10px; padding: 12px; }
.doc-card h3 { margin: 0 0 10px; font-size: 15px; }
.doc-card img { display: block; width: 100%; height: 170px; object-fit: contain; background: var(--soft); border-radius: 6px; cursor: zoom-in; }
.doc-pdf { display: flex; align-items: center; justify-content: center; height: 170px; background: var(--error-bg); color: #b42318; border-radius: 6px; font-weight: 600; text-decoration: none; }
.doc-links { display: flex; gap: 14px; margin-top: 10px; font-size: 14px; }
a { color: var(--primary); font-weight: 600; text-decoration: none; }
a:hover { text-decoration: underline; }
.caption { color: var(--muted); font-size: 14px; margin: 0; }
.alert { padding: 12px 14px; border-radius: 8px; margin-bottom: 14px; }
.alert.error { background: var(--error-bg); color: var(--error); }
.alert.success { background: var(--ok-bg); color: var(--ok); }
.work-details { margin: 14px 0; }
.wd-field { display: grid; gap: 4px; margin-top: 10px; font-size: 14px; font-weight: 600; }
.wd-field select, .wd-field input { padding: 8px 10px; border: 1px solid var(--line, #d0d5dd); border-radius: 8px; font: inherit; font-weight: 400; background: var(--card, #fff); color: inherit; }
.home { display: flex; align-items: center; justify-content: center; min-height: 52vh; }
.home-logo { display: block; width: min(338px, 70%); height: auto; background: #fff; border-radius: 16px; padding: 14px 28px; box-shadow: 0 0 0 1px var(--line); }
.empty-state { text-align: center; color: var(--muted); padding: 60px 20px; }
.empty-state div { font-size: 40px; }
.lightbox {
  position: fixed;
  inset: 0;
  background: rgba(10, 18, 32, 0.85);
  display: flex;
  align-items: center;
  justify-content: center;
  padding: 24px;
  z-index: 10;
  cursor: zoom-out;
}
.lightbox img { max-width: 100%; max-height: 100%; border-radius: 8px; background: #fff; }
pre {
  background: #0f1b2d;
  color: #dce8ff;
  padding: 14px;
  border-radius: 8px;
  overflow: auto;
  font-size: 13px;
  max-height: 420px;
}
details { margin-top: 20px; }
summary { cursor: pointer; color: var(--primary); font-weight: 600; }
@media (max-width: 900px) {
  .layout { grid-template-columns: 1fr; }
  .sidebar { position: static; }
  .employee-list { max-height: 300px; }
  .info-grid, .doc-grid { grid-template-columns: 1fr; }
  .hero { flex-direction: column; align-items: flex-start; }
  .hero-brand { flex-direction: column; align-items: flex-start; gap: 12px; }
  .hero-logo { height: 46px; }
  .hero h1 { font-size: 22px; }
}

/* ---------- guided review ---------- */
.page { max-width: 1680px; }
.layout.collapsed { grid-template-columns: minmax(0, 1fr); }
.layout.collapsed .sidebar { display: none; }
.list-toggle { margin-bottom: 12px; }
.alert.update { background: var(--update-bg); color: var(--update-ink); border: 1px solid var(--update-line); }
.update-banner { display: flex; flex-wrap: wrap; align-items: center; gap: 8px 12px; background: var(--update-bg); border: 1px solid var(--update-line); border-left: 6px solid var(--primary); color: var(--update-ink); border-radius: 10px; padding: 11px 14px; margin-bottom: 16px; }
.update-banner button { background: var(--card); border: 1px solid var(--update-line); color: var(--update-ink); border-radius: 999px; font-weight: 700; padding: 4px 12px; }
.update-banner button:hover { background: var(--update-hover); }
.profile-main { flex: 1; min-width: 220px; }
.profile-progress { min-width: 280px; max-width: 360px; display: flex; flex-direction: column; gap: 8px; align-items: flex-start; }
.progress-bar { width: 100%; height: 10px; background: var(--track); border-radius: 999px; overflow: hidden; }
.progress-bar span { display: block; height: 100%; background: var(--ok); border-radius: 999px; transition: width 0.25s; }
.ai-chip { background: var(--warn-bg); color: var(--warn); border: 1px solid var(--warn-line); border-radius: 8px; font-weight: 600; font-size: 13px; padding: 6px 10px; text-align: left; }
.ai-chip:hover { background: var(--warn-hover); }

.stepper { display: flex; gap: 8px; overflow-x: auto; padding: 14px 2px 12px; position: sticky; top: 0; z-index: 6; background: var(--bg); }
.step-tab { display: flex; align-items: center; gap: 9px; background: var(--card); border: 1px solid var(--line); border-radius: 10px; padding: 8px 14px 8px 10px; color: var(--ink); white-space: nowrap; flex: 1 0 auto; text-align: left; }
.step-tab:hover { border-color: var(--active-line); }
.step-tab.active { border-color: var(--primary); box-shadow: 0 0 0 2px var(--active-ring); background: var(--active-bg); }
.step-num { width: 26px; height: 26px; border-radius: 50%; background: var(--track); color: var(--muted); display: inline-flex; align-items: center; justify-content: center; font-weight: 700; font-size: 13px; flex: none; }
.step-tab.active .step-num { background: var(--primary); color: #fff; }
.step-tab.complete .step-num { background: var(--ok); color: #fff; }
.step-tab.has-flag .step-num { background: #ea580c; color: #fff; }
.step-text { display: flex; flex-direction: column; line-height: 1.2; }
.step-title { font-weight: 700; font-size: 14px; }
.step-count { font-size: 12px; color: var(--muted); }

.step-card { padding: 20px 22px; }
.step-heading { margin: 0 0 4px; font-size: 21px; color: var(--heading); }
.step-help { color: var(--muted); margin: 0 0 16px; }
.step-nav { display: flex; align-items: center; justify-content: space-between; gap: 12px; margin-top: 24px; padding-top: 16px; border-top: 1px solid var(--line); }
.btn.primary { background: var(--primary); color: #fff; }
.btn.primary:hover { background: var(--primary-dark); }
.btn.send { background: #ea580c; color: #fff; }

.review-split { display: grid; grid-template-columns: minmax(340px, 5fr) minmax(0, 7fr); gap: 22px; align-items: start; }
.review-split.no-docs { grid-template-columns: minmax(0, 1fr); }
.review-fields { display: flex; flex-direction: column; gap: 10px; min-width: 0; }
.review-fields .sub { margin: 14px 0 0; }
.review-fields > .btn { align-self: flex-start; margin-top: 6px; }
.review-viewer { position: sticky; top: 84px; min-width: 0; }

.review-row { display: grid; grid-template-columns: minmax(0, 1fr) minmax(150px, 270px); gap: 8px 14px; align-items: start; border: 1px solid var(--line); border-left: 5px solid var(--rail); border-radius: 10px; padding: 10px 12px; background: var(--card); }
.review-row.verified { border-left-color: var(--ok); background: var(--ok-soft); }
.review-row.flagged { border-left-color: #ea580c; background: var(--flag-bg); }
.review-row.skipped { opacity: 0.55; border-style: dashed; }
.review-row .review-controls { min-width: 150px; }
.review-row.wide { grid-template-columns: minmax(0, 1fr); }
.review-ai { grid-column: 1 / -1; }
.review-row.wide .review-controls { min-width: 0; }
.review-value { min-width: 0; display: flex; flex-direction: column; gap: 3px; }
.info-value.big { font-size: 17px; font-weight: 600; color: var(--heading-strong); }
.hint { color: var(--muted); font-size: 13px; }
.review-controls { display: flex; flex-direction: column; gap: 6px; }
.mark-buttons { display: flex; gap: 6px; flex-wrap: wrap; }
.mark { background: var(--card); border: 1px solid var(--field-line); color: var(--muted); border-radius: 8px; font-weight: 600; font-size: 13px; padding: 5px 11px; }
.mark.ok:hover { color: var(--ok); border-color: var(--ok-line); background: var(--ok-bg); }
.mark.bad:hover { color: var(--flag-ink-2); border-color: var(--flag-line); background: var(--flag-bg); }
.mark.ok.on { background: var(--ok); border-color: var(--ok); color: #fff; }
.mark.bad.on { background: #ea580c; border-color: #ea580c; color: #fff; }
.mark.remove { color: var(--flag-ink-2); border-color: var(--flag-line); }
.mark.remove:hover { background: var(--flag-bg); }
.remove-ai { display: grid; gap: 8px; margin-top: 8px; padding: 10px; border: 1px solid var(--flag-line); border-radius: 10px; background: var(--flag-bg); font-size: 13px; }
.remove-ai input { width: 100%; box-sizing: border-box; }
.remove-ai .row { display: flex; gap: 6px; flex-wrap: wrap; }
.flag-edit textarea { font: inherit; width: 100%; min-height: 64px; border: 1px solid var(--flag-line); background: var(--card); border-radius: 8px; padding: 8px 10px; }

.ai-box { margin-top: 8px; border: 1px solid var(--line); border-radius: 8px; padding: 8px 10px; background: var(--card-soft); }
.ai-title { font-size: 12px; font-weight: 700; text-transform: uppercase; letter-spacing: 0.04em; color: var(--muted); margin-bottom: 6px; }
.ai-row { display: flex; gap: 10px; align-items: flex-start; padding: 6px 8px; border-radius: 6px; margin-bottom: 4px; font-size: 13.5px; }
.ai-row.match { background: var(--ok-bg); }
.ai-row.mismatch { background: var(--error-bg); }
.ai-row.missing { background: var(--warn-bg); }
.ai-detail { color: var(--ink-soft); font-size: 13px; overflow-wrap: anywhere; }

.viewer { border: 1px solid var(--line); border-radius: 12px; background: var(--card); overflow: hidden; }
.viewer.full { position: fixed; inset: 12px; z-index: 30; display: flex; flex-direction: column; box-shadow: 0 0 0 100vmax rgba(10, 18, 32, 0.75); }
.viewer-title { display: flex; justify-content: space-between; align-items: center; gap: 10px; background: linear-gradient(100deg, var(--navy), var(--navy-2)); color: #fff; font-size: 17px; font-weight: 700; padding: 11px 14px; }
.viewer-title.verified { background: linear-gradient(100deg, #14633a, #1e7a46); }
.viewer-title.flagged { background: linear-gradient(100deg, #b4400c, #ea580c); }
.viewer-title-state { font-size: 13px; font-weight: 700; background: rgba(255, 255, 255, 0.22); border-radius: 999px; padding: 2px 10px; }
.viewer-title-state:empty { display: none; }
.viewer-tabs { display: flex; gap: 6px; overflow-x: auto; padding: 8px 8px 8px; background: var(--tabs-bg); border-bottom: 2px solid var(--navy-2); }
.viewer-tab { background: var(--card); border: 1px solid var(--tabs-line); border-radius: 8px; padding: 6px 13px; font-size: 13.5px; font-weight: 700; color: var(--heading); white-space: nowrap; }
.viewer-tab:hover { background: var(--hover); }
.viewer-tab.active { background: var(--navy-2); border-color: var(--navy-2); color: #fff; box-shadow: 0 2px 6px rgba(20, 45, 89, 0.35); }
.viewer-tab.verified:not(.active) { background: var(--ok-tab-bg); border-color: var(--ok-tab-line); color: var(--ok-tab-ink); }
.viewer-tab.flagged:not(.active) { background: var(--flag-tab-bg); border-color: var(--flag-tab-line); color: var(--flag-tab-ink); }
.viewer-toolbar { display: flex; align-items: center; gap: 8px; padding: 8px 10px; border-bottom: 1px solid var(--line); flex-wrap: wrap; }
.viewer-toolbar button { background: var(--card); border: 1px solid var(--field-line); border-radius: 6px; padding: 3px 10px; font-weight: 600; color: var(--ink); }
.viewer-toolbar button:hover { background: var(--hover); }
.viewer-toolbar a { font-size: 14px; }
.toolbar-spacer { flex: 1; }
.zoom-label { min-width: 44px; text-align: center; font-size: 13px; color: var(--muted); }
.viewer-body { background: var(--soft); }
.viewer-scroll { height: min(68vh, 760px); overflow: auto; cursor: grab; touch-action: pan-x pan-y; padding: 3px; }
.viewer-scroll.dragging { cursor: grabbing; user-select: none; }
.viewer-scroll { overflow: hidden; position: relative; padding: 0; cursor: grab; touch-action: none; user-select: none; background: #1f2937; }
.viewer-scroll img { user-select: none; will-change: transform; }
.viewer.full .viewer-body { flex: 1; min-height: 0; }
.viewer.full .viewer-scroll, .viewer.full .viewer-frame { height: 100%; }
.viewer-frame { display: block; width: 100%; height: min(68vh, 760px); border: 0; background: #fff; }
.viewer-hint { font-size: 12.5px; color: var(--muted); padding: 6px 10px 0; }
.doc-review { margin: 8px 10px 10px; padding: 10px 12px; border: 1px solid var(--line); border-left: 5px solid var(--rail); border-radius: 10px; display: flex; flex-direction: column; gap: 6px; }
.doc-review.verified { border-left-color: var(--ok); background: var(--ok-soft); }
.doc-review.flagged { border-left-color: #ea580c; background: var(--flag-bg); }
.viewer.full .doc-review { max-height: 30vh; overflow: auto; }

.decision-grid { display: grid; grid-template-columns: minmax(0, 1fr) minmax(0, 1fr); gap: 16px; }
.card.inner { box-shadow: none; padding: 14px 16px; background: var(--card-soft); }
.progress-line { display: flex; justify-content: space-between; width: 100%; background: none; border: none; border-bottom: 1px solid var(--line); padding: 8px 2px; color: var(--ink); font-size: 14.5px; text-align: left; }
.progress-line:hover { background: var(--hover); }
.flag-list { margin: 0; padding-left: 18px; display: grid; gap: 6px; }
.decision .actions { margin-top: 18px; }
.step-card .caption { margin-top: 0; }

@media (max-width: 1100px) {
  .review-split { grid-template-columns: minmax(0, 1fr); }
  .review-viewer { position: static; }
  .decision-grid { grid-template-columns: minmax(0, 1fr); }
  .review-row { grid-template-columns: minmax(0, 1fr); }
  .profile-progress { max-width: none; width: 100%; }
}
.hero-actions { display: flex; align-items: center; gap: 10px; flex-wrap: wrap; }
/* __THEME_CSS__ */
</style>
</head>
<body>
<div id="root"></div>

<script type="text/babel" data-presets="react">
const { useState, useEffect, useMemo, useRef } = React;

// __THEME_SCRIPT__

const STATUSES = ["New", "Changes Requested", "Pending", "Approved", "Rejected"];

const STATUS_CLASS = {
  "New": "new",
  "Changes Requested": "flagged",
  "Pending": "pending",
  "Approved": "approved",
  "Rejected": "rejected",
};

// An application the employee sent back after HR flagged something, not yet looked at again
const isUpdated = (employee) => Boolean(employee.resubmitted_at) && employee.application_status === "New";
const UPDATED_FILTER = "Updated applications";

// Behind CloudFront's origin access control a POST must carry the SHA-256 of its body in
// x-amz-content-sha256, or the request is refused (403)
async function withBodyHash(options = {}) {
  if (typeof options.body !== "string" || !(window.crypto && crypto.subtle)) return options;
  const digest = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(options.body));
  const hex = [...new Uint8Array(digest)].map((byte) => byte.toString(16).padStart(2, "0")).join("");
  return { ...options, headers: { ...options.headers, "x-amz-content-sha256": hex } };
}

// true when the portal asks for a sign-in (the sign-out button is shown)
const AUTH_ON = __AUTH_ON__;

// Where the "HR Assistant" header button opens the separate HR RAG assistant app
const HR_ASSISTANT_URL = __HR_ASSISTANT_URL__;

async function signOut() {
  await request("/logout", { method: "POST", body: "{}", headers: { "Content-Type": "application/json" } }).catch(() => {});
  location.href = "/login";
}

async function request(url, options) {
  let response;
  try {
    response = await fetch(url, await withBodyHash(options));
  } catch {
    throw new Error("Could not reach the server. Is hr_portal.py still running?");
  }
  // The 8-hour sign-in ended: back to the login form
  if (response.status === 401 && AUTH_ON) { location.href = "/login"; throw new Error("Please sign in again."); }
  const data = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(data.error || `Request failed (${response.status}).`);
  return data;
}

function formatDateTime(iso) {
  if (!iso) return "—";
  const date = new Date(iso);
  return isNaN(date) ? iso : date.toLocaleString(undefined, { dateStyle: "medium", timeStyle: "short" });
}

// ---------------------------------------------------------------
// Building blocks
// ---------------------------------------------------------------

function StatusBadge({ status }) {
  return <span className={`badge ${STATUS_CLASS[status] || "pending"}`}>{status}</span>;
}

const escapeHtml = (value) =>
  String(value ?? "").replace(/[&<>"']/g, (char) =>
    ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[char]
  );

// A standalone, printable HTML page with everything the employee submitted
function applicationPage(record, photoUrl, documentLabels) {
  const personal = record.personal_information || {};
  const emergency = personal.emergency_contact || {};
  const address = record.address || {};
  const professional = record.professional_details || {};
  const job = professional.employment_history || {};
  const references = record.references || {};

  const info = (label, value, wide) =>
    `<div class="info${wide ? " wide" : ""}"><span>${escapeHtml(label)}</span>` +
    `<strong>${escapeHtml(value === "" || value == null ? "—" : value)}</strong></div>`;
  const grid = (...items) => `<div class="grid">${items.join("")}</div>`;
  const section = (title, body) => `<section><h2>${escapeHtml(title)}</h2>${body}</section>`;
  const table = (rows) =>
    rows && rows.length
      ? `<table><thead><tr>${Object.keys(rows[0]).map((column) => `<th>${escapeHtml(column)}</th>`).join("")}</tr></thead>` +
        `<tbody>${rows.map((row) => `<tr>${Object.values(row).map((value) => `<td>${escapeHtml(value || "—")}</td>`).join("")}</tr>`).join("")}</tbody></table>`
      : `<p class="muted">None provided.</p>`;

  const submitted = record.submitted_at ? new Date(record.submitted_at).toLocaleString("en-IN") : "";
  const seniors = ["senior_1", "senior_2"].map((key) => references[key] || {});

  return `<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Onboarding - ${escapeHtml(record.employee_id)}</title>
<style>
  * { box-sizing: border-box; }
  body { margin: 0; background: #f4f6fb; color: #0f172a; font: 14px/1.5 "Segoe UI", system-ui, sans-serif; }
  .page { max-width: 900px; margin: 24px auto; background: #fff; border: 1px solid #e2e8f0; border-radius: 16px; overflow: hidden; }
  header { display: flex; gap: 20px; align-items: center; padding: 28px 32px; background: #0f172a; color: #fff; }
  header img { width: 96px; height: 120px; object-fit: cover; border-radius: 10px; border: 3px solid rgba(255,255,255,.2); }
  header h1 { margin: 0 0 4px; font-size: 24px; }
  header p { margin: 2px 0; color: #cbd5e1; }
  .id { display: inline-block; margin-top: 8px; padding: 4px 12px; border-radius: 8px; background: rgba(255,255,255,.12); font: 600 15px ui-monospace, Consolas, monospace; letter-spacing: .04em; }
  section { padding: 22px 32px; border-top: 1px solid #e2e8f0; }
  h2 { margin: 0 0 14px; font-size: 15px; color: #4338ca; text-transform: uppercase; letter-spacing: .05em; }
  h3 { margin: 18px 0 10px; font-size: 13.5px; color: #334155; }
  .grid { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 12px 20px; }
  .info { display: flex; flex-direction: column; min-width: 0; }
  .info.wide { grid-column: 1 / -1; }
  .info span { font-size: 11px; font-weight: 600; text-transform: uppercase; letter-spacing: .05em; color: #64748b; }
  .info strong { font-weight: 500; overflow-wrap: anywhere; white-space: pre-wrap; }
  table { width: 100%; border-collapse: collapse; font-size: 13px; }
  th { text-align: left; padding: 8px; background: #f8fafc; color: #64748b; font-size: 11px; text-transform: uppercase; letter-spacing: .04em; border-bottom: 1px solid #e2e8f0; }
  td { padding: 8px; border-bottom: 1px solid #e2e8f0; }
  .muted { color: #64748b; margin: 0; }
  .docs { display: flex; flex-wrap: wrap; gap: 8px; }
  .docs span { padding: 5px 10px; border: 1px solid #e2e8f0; border-radius: 8px; font-size: 13px; }
  .declaration { color: #065f46; background: #ecfdf5; border: 1px solid #a7f3d0; padding: 10px 14px; border-radius: 10px; margin: 0; }
  @media (max-width: 640px) { .grid { grid-template-columns: 1fr; } header { flex-direction: column; align-items: flex-start; } section, header { padding: 18px; } }
  @media print { body { background: #fff; } .page { margin: 0; border: none; border-radius: 0; } section { break-inside: avoid; } }
</style></head>
<body><div class="page">
<header>
  ${photoUrl ? `<img src="${photoUrl}" alt="Employee photograph">` : ""}
  <div>
    <h1>${escapeHtml(personal.name)}</h1>
    <p>Employee Onboarding Application</p>
    <p>Status: ${escapeHtml(record.application_status)}${submitted ? ` · Submitted ${escapeHtml(submitted)}` : ""}</p>
    <span class="id">${escapeHtml(record.employee_id)}</span>
  </div>
</header>
${section("Personal Information", grid(
  info("Full Name", personal.name),
  info("Father's Name", personal.father_name),
  info("Date of Birth", personal.date_of_birth),
  info("Age", personal.age),
  info("Gender", personal.gender),
  info("PAN Number", personal.pan_number),
  info("Aadhaar Number", personal.aadhaar_number),
  info("Mobile Number", personal.mobile),
  info("Passport Number", personal.passport_number),
  info("Personal Email", personal.email),
  info("Languages Known", personal.languages),
  info("Hobbies and Interests", personal.hobbies),
) + "<h3>Address</h3>" + grid(
  info("Permanent Address", address.permanent_address, true),
  info("Current Address", address.current_address, true),
) + "<h3>Emergency Contact</h3>" + grid(
  info("Name", emergency.name),
  info("Relation", emergency.relation),
  info("Phone Number", emergency.phone),
))}
${section("Family Details", table(record.family_details))}
${section("Education", table(record.education_details))}
${section("Professional Experience", grid(
  info("Total Experience (Years)", professional.total_experience),
  info("Last Organisation", job.organisation),
  info("Period", `${(job.period || {}).from || "—"} to ${(job.period || {}).to || "—"}`),
  info("Designation at Joining", (job.designation || {}).at_joining),
  info("Last Position Held", (job.designation || {}).last_position_held),
  info("Gross Salary at Joining", (job.gross_salary_drawn || {}).at_joining),
  info("Gross Salary Last Drawn", (job.gross_salary_drawn || {}).last_drawn),
  info("Job Responsibility", job.job_responsibility, true),
  info("Reason for Leaving", job.reason_for_leaving, true),
))}
${section("References", seniors.map((senior, index) =>
  `<h3>Senior Reference ${index + 1}</h3>` + grid(
    info("Full Name", senior.name),
    info("Designation", senior.designation),
    info("Contact Number", senior.contact),
  )).join(""))}
${section("Documents Uploaded", `<div class="docs">${Object.keys(record.documents || {})
  .map((key) => `<span>✓ ${escapeHtml(documentLabels[key] || key)}</span>`).join("")}</div>`)}
${record.bank_details ? section("Bank Details", grid(
  info("Account Holder", record.bank_details.account_holder),
  info("Account Number", record.bank_details.account_number),
  info("IFSC Code", record.bank_details.ifsc),
  info("Bank Name", record.bank_details.bank_name),
  info("Branch Address", record.bank_details.branch_address, true),
  info("Current Address", record.bank_details.current_address, true),
)) : ""}
${record.policies ? section("Company Policies", grid(
  info("Designation Offered", record.policies.designation),
  info("E-signature", record.policies.signature),
  info("Signed On", record.policies.signed_on),
) + `<h3>Accepted</h3><div class="docs">${Object.values(record.policies.accepted || {})
  .map((policy) => `<span>✓ ${escapeHtml(policy.title)}</span>`).join("")}</div>` +
  "<h3>Statutory Declaration</h3>" +
  table(Object.entries((record.policies.statutory_declaration || {}).answers || {})
    .map(([point, answer]) => ({ Point: point, Answer: answer }))) +
  ((record.policies.statutory_declaration || {}).details
    ? grid(info("Details", record.policies.statutory_declaration.details, true))
    : "")
) : ""}
${section("Declaration", `<p class="declaration">✓ The employee confirmed that all the information provided is correct and complete.</p>`)}
</div></body></html>`;
}

const readBlobAsDataUrl = (blob) =>
  new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(reader.result);
    reader.onerror = reject;
    reader.readAsDataURL(blob);
  });

function DataTable({ rows, rowStatus }) {
  if (!rows || !rows.length) return <p className="caption">Not provided.</p>;
  const columns = Object.keys(rows[0]);
  return (
    <div className="table-wrap">
      <table>
        <thead>
          <tr>{columns.map((column) => <th key={column}>{column}</th>)}</tr>
        </thead>
        <tbody>
          {rows.map((row, index) => (
            <tr key={index} className={rowStatus ? `check-row ${rowStatus[index] || ""}` : undefined}>
              {columns.map((column) => <td key={column}>{row[column] || "—"}</td>)}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

function Sidebar({ employees, selectedId, onSelect, loading }) {
  const [query, setQuery] = useState("");
  const [status, setStatus] = useState("All");

  const visible = useMemo(() => {
    const text = query.trim().toLowerCase();
    return employees.filter((employee) =>
      (status === "All" || (status === UPDATED_FILTER ? isUpdated(employee) : employee.application_status === status)) &&
      (!text || [employee.name, employee.employee_id, employee.email]
        .some((value) => (value || "").toLowerCase().includes(text)))
    );
  }, [employees, query, status]);

  return (
    <aside className="card sidebar">
      <div className="filters">
        <input
          type="search"
          placeholder="Search name, ID or email"
          aria-label="Search employees"
          value={query}
          onChange={(event) => setQuery(event.target.value)}
        />
        <select aria-label="Filter by status" value={status} onChange={(event) => setStatus(event.target.value)}>
          {["All", UPDATED_FILTER, ...STATUSES].map((option) => <option key={option}>{option}</option>)}
        </select>
      </div>

      <div className="count">
        {loading ? "Loading..." : `${visible.length} of ${employees.length} submissions`}
      </div>

      <ul className="employee-list">
        {visible.map((employee) => (
          <li key={employee.employee_id}>
            <button
              type="button"
              className={employee.employee_id === selectedId ? "active" : ""}
              onClick={() => onSelect(employee.employee_id)}
            >
              <div className="employee-name">
                {employee.name || "Unnamed"}
                {isUpdated(employee) && <span className="tag">Updated application</span>}
              </div>
              <div className="employee-meta">
                <span>{employee.employee_id}</span>
                <StatusBadge status={employee.application_status} />
              </div>
              <div className="employee-meta">
                <span>{employee.last_designation}</span>
                <span>{formatDateTime(employee.resubmitted_at || employee.submitted_at)}</span>
              </div>
            </button>
          </li>
        ))}
      </ul>
    </aside>
  );
}

// ---------------------------------------------------------------
// Guided review: one step at a time, the details next to the document
// ---------------------------------------------------------------

const CHECK_TEXT = { match: "✓ Matches", mismatch: "✕ Does not match", missing: "– Not found" };

// HR's marks while reviewing: "verified" ticks are saved on the record, flag notes are drafts
// until HR sends them back to the employee.
const ReviewContext = React.createContext({
  canFlag: false, verified: new Set(), drafts: {}, flagByKey: {}, documents: [],
  toggleVerified() {}, setDraft() {}, removeDraft() {}, dismissAgentFlag: async () => null,
});

// PAN, Aadhaar and bank numbers are hidden in flag text (the server hides them again before anything
// reaches the employee): EMCPK****G, XXXX XXXX 1234, XXXXXXXXXX6789. Same rules as flagging.mask_sensitive.
function maskSensitive(text) {
  return String(text ?? "")
    .replace(/\b([A-Za-z]{5})\d{4}([A-Za-z])\b/g, "$1****$2")
    .replace(/(?<!\d)\d{4}[ -]?\d{4}[ -]?(\d{4})(?!\d)/g, "XXXX XXXX $1")
    .replace(/(?<!\d)\d{9,18}(?!\d)/g, (digits) => "X".repeat(digits.length - 4) + digits.slice(-4));
}

// The AI checks (bank_details.verification) that belong to a field or a document
function aiChecksFor(key, checks) {
  const pick = (pattern) => checks.filter((item) => pattern.test(item.check));
  if (key === "bank.account_holder") return pick(/^Account holder/i);
  if (key.startsWith("payslip_")) return pick(/^Payslip/i);
  if (key === "relieving_letter") return pick(/^Relieving letter/i);
  if (key === "organisation") return pick(/^Relieving letter organisation/i);
  if (key === "period_to") return pick(/^Last working/i);
  return [];
}

// The uploaded document a check's "document" value was actually read from, with its file name
// (bank_details.flagging.document_of in the server): {label, key, type} or just {label} if not uploaded
function documentFor(checkName, documents) {
  const find = (key) => documents.find((doc) => doc.key === key);
  if (checkName === "Account holder name") return find("bank_proof") || { label: "Bank Proof (Cheque / Passbook)" };
  if (checkName.startsWith("Payslip")) return documents.find((doc) => doc.key.startsWith("payslip_")) || { label: "Payslip 1" };
  return find("relieving_letter") || { label: "Relieving Letter" };
}

// A ready-made flag note for what the AI could not match: names the document (with its file name,
// when uploaded) and, when a value was expected, where that expected value came from
function aiSuggestion(checks, documents) {
  return maskSensitive(checks.filter((item) => item.status !== "match").map((item) => {
    const found = documentFor(item.check, documents);
    const doc = found.type ? `${found.label} (${found.key}.${found.type})` : found.label;
    const check = item.check[0].toLowerCase() + item.check.slice(1);
    if (item.status === "mismatch") return `${doc}: ${check} shows "${item.document}" but "${item.expected}" was expected (from ${item.source}).`;
    if (item.document && !item.expected) return `${doc}: ${check} shows "${item.document}" but nothing was entered for ${item.source}.`;
    return `${doc}: ${check} could not be found on the document.`;
  }).join(" "));
}

// "Remove AI flag": HR says why the AI was wrong; the reason, HR user, time and check are saved
function AgentFlagRemoval({ itemKey, asking, setAsking }) {
  const { dismissAgentFlag } = React.useContext(ReviewContext);
  const [reason, setReason] = useState("");
  const [error, setError] = useState(null);
  const [busy, setBusy] = useState(false);

  async function confirm() {
    if (reason.trim().length < 3) { setError("Please give a short reason."); return; }
    setBusy(true);
    setError(null);
    const problem = await dismissAgentFlag(itemKey, reason.trim());
    setBusy(false);
    if (problem) setError(problem);
  }

  if (!asking) {
    return <button type="button" className="mark remove" onClick={() => setAsking(true)}>✕ Remove AI flag</button>;
  }
  return (
    <div className="remove-ai">
      <label>
        Why is this not a problem? <small>(saved with your name and the time, to improve the AI checks)</small>
        <input autoFocus maxLength={300} value={reason} placeholder="e.g. same company, written differently"
          onChange={(event) => setReason(event.target.value)}
          onKeyDown={(event) => { if (event.key === "Enter") { event.preventDefault(); confirm(); } }} />
      </label>
      {error && <div className="alert error" role="alert">{error}</div>}
      <div className="row">
        <ActionButton className="btn neutral" busy={busy} busyText="Removing…" onClick={confirm}>Remove flag</ActionButton>
        <button type="button" className="btn neutral" disabled={busy} onClick={() => { setAsking(false); setError(null); }}>Cancel</button>
      </div>
    </div>
  );
}

// The same control with its own open/closed state, for the Decision list
function AgentFlagRemove({ itemKey }) {
  const [asking, setAsking] = useState(false);
  return <AgentFlagRemoval itemKey={itemKey} asking={asking} setAsking={setAsking} />;
}

function AiChecks({ checks, bare }) {
  if (!checks.length) return null;
  return (
    <div className="ai-box">
      {!bare && (
        <div className="ai-title">
          {checks.some((item) => item.status !== "match") ? "⚠ Need to reconsider" : "✓ Checked, no concerns"}
        </div>
      )}
      {checks.map((item, index) => (
        <div key={index} className={`ai-row ${item.status}`}>
          <span className={`check-badge ${item.status}`}>{CHECK_TEXT[item.status] || item.status}</span>
          <div>
            <strong>{item.check}</strong>
            <div className="ai-detail">On the document: {item.document || "—"}</div>
            <div className="ai-detail">Expected: {item.expected || "—"} ({item.source})</div>
          </div>
        </div>
      ))}
    </div>
  );
}

// ✓ Matches / ⚑ Flag for one field or document
function ReviewControls({ itemKey, label, suggestion }) {
  const { canFlag, verified, drafts, flagByKey, toggleVerified, setDraft, removeDraft } = React.useContext(ReviewContext);
  const draft = drafts[itemKey];
  const previous = flagByKey[itemKey];
  const [asking, setAsking] = useState(false);
  return (
    <div className="review-controls">
      {previous && (
        <div className={`flag-chip ${previous.status}`}>
          ⚑ {previous.status === "open" ? "Flagged, waiting for the employee" : "Employee updated this, please re-check"}: {previous.note}
        </div>
      )}
      <div className="mark-buttons">
        <button type="button" className={"mark ok" + (verified.has(itemKey) ? " on" : "")} onClick={() => toggleVerified(itemKey)}>
          ✓ Matches
        </button>
        {canFlag && (
          <button
            type="button"
            className={"mark bad" + (draft ? " on" : "")}
            onClick={() => (draft ? (draft.fromAgent ? setAsking(true) : removeDraft(itemKey)) : setDraft(itemKey, label, suggestion || ""))}
          >⚑ Flag</button>
        )}
        {canFlag && draft && draft.fromAgent && <AgentFlagRemoval itemKey={itemKey} asking={asking} setAsking={setAsking} />}
      </div>
      {draft && (
        <div className="flag-edit">
          <textarea
            autoFocus={!draft.note}
            aria-label={`What is wrong with ${label}`}
            placeholder="What is wrong? The employee will see this note."
            value={draft.note}
            onChange={(event) => setDraft(itemKey, label, event.target.value)}
          />
        </div>
      )}
    </div>
  );
}

function ReviewRow({ item, checks }) {
  const { verified, drafts, documents } = React.useContext(ReviewContext);
  const state = drafts[item.key] ? "flagged" : verified.has(item.key) ? "verified" : "";
  const related = aiChecksFor(item.key, checks);
  const skipped = item.optional && item.empty;
  return (
    <div className={`review-row ${state}${item.wide ? " wide" : ""}${skipped ? " skipped" : ""}`}>
      <div className="review-value">
        <span className="info-label">{item.label}{skipped && " (optional, not provided)"}</span>
        <div className="info-value big">{item.node}</div>
        {item.hint && <span className="hint">{item.hint}</span>}
      </div>
      {!skipped && <ReviewControls itemKey={item.key} label={item.label} suggestion={aiSuggestion(related, documents)} />}
      {related.length > 0 && <div className="review-ai"><AiChecks checks={related} /></div>}
    </div>
  );
}

// ---------------------------------------------------------------
// Document viewer: tabs, zoom, rotate, drag to pan, full screen
// ---------------------------------------------------------------

// A picture you move with the mouse: the wheel zooms in and out at the pointer, dragging moves it,
// a double click fits it again. It is placed with a transform, so nothing reflows while it moves.
function ImageView({ url, label, view, rotation, onView }) {
  const box = useRef(null);
  const latest = useRef({});
  const drag = useRef(null);
  const [natural, setNatural] = useState(null);
  const [size, setSize] = useState({ w: 0, h: 0 });
  const [dragging, setDragging] = useState(false);

  useEffect(() => { setNatural(null); }, [url]);

  useEffect(() => {
    const element = box.current;
    if (!element) return undefined;
    const measure = () => setSize({ w: element.clientWidth, h: element.clientHeight });
    const observer = new ResizeObserver(measure);
    observer.observe(element);
    measure();
    return () => observer.disconnect();
  }, []);

  const sideways = rotation % 180 !== 0;
  const naturalWidth = natural ? natural.w : 1;
  const naturalHeight = natural ? natural.h : 1;
  const fit = natural && size.w
    ? Math.min(size.w / (sideways ? naturalHeight : naturalWidth), size.h / (sideways ? naturalWidth : naturalHeight))
    : 1;
  const scale = fit * view.mul;
  latest.current = { view, size, onView };

  useEffect(() => {
    const element = box.current;
    if (!element) return undefined;
    const onWheel = (event) => {
      event.preventDefault();
      const { view: current, size: box_, onView: change } = latest.current;
      const rect = element.getBoundingClientRect();
      const px = event.clientX - rect.left - box_.w / 2;
      const py = event.clientY - rect.top - box_.h / 2;
      const mul = Math.min(10, Math.max(0.5, current.mul * (event.deltaY < 0 ? 1.2 : 1 / 1.2)));
      const ratio = mul / current.mul;
      const next = { mul, ox: px - (px - current.ox) * ratio, oy: py - (py - current.oy) * ratio };
      latest.current.view = next;
      change(next);
    };
    element.addEventListener("wheel", onWheel, { passive: false });
    return () => element.removeEventListener("wheel", onWheel);
  }, []);

  const onDown = (event) => {
    box.current.setPointerCapture(event.pointerId);
    drag.current = { x: event.clientX, y: event.clientY, ox: view.ox, oy: view.oy };
    setDragging(true);
  };
  const onMove = (event) => {
    if (!drag.current) return;
    onView({ ...view, ox: drag.current.ox + event.clientX - drag.current.x, oy: drag.current.oy + event.clientY - drag.current.y });
  };
  const onUp = () => { drag.current = null; setDragging(false); };

  return (
    <div
      className={"viewer-scroll" + (dragging ? " dragging" : "")}
      ref={box}
      onPointerDown={onDown}
      onPointerMove={onMove}
      onPointerUp={onUp}
      onPointerCancel={onUp}
      onDoubleClick={() => onView({ mul: 1, ox: 0, oy: 0 })}
    >
      <img
        src={url}
        alt={label}
        draggable={false}
        onLoad={(event) => setNatural({ w: event.target.naturalWidth, h: event.target.naturalHeight })}
        style={{
          position: "absolute",
          left: 0,
          top: 0,
          width: natural ? naturalWidth : "auto",
          height: natural ? naturalHeight : "auto",
          maxWidth: "none",
          opacity: natural ? 1 : 0,
          transformOrigin: "50% 50%",
          transform: `translate(${size.w / 2 + view.ox - naturalWidth / 2}px, ${size.h / 2 + view.oy - naturalHeight / 2}px) scale(${scale}) rotate(${rotation}deg)`,
        }}
      />
    </div>
  );
}

function DocViewer({ docs, activeKey, onActive, employeeId, statusOf, children }) {
  // mul: zoom on top of "fit the panel"; ox, oy: how far the picture was moved
  const [view, setView] = useState({ mul: 1, ox: 0, oy: 0 });
  const [rotation, setRotation] = useState(0);
  const [full, setFull] = useState(false);
  const active = docs.find((item) => item.key === activeKey) || docs[0];

  useEffect(() => { setView({ mul: 1, ox: 0, oy: 0 }); setRotation(0); }, [active && active.key]);
  useEffect(() => {
    if (!full) return undefined;
    const close = (event) => { if (event.key === "Escape") setFull(false); };
    window.addEventListener("keydown", close);
    return () => window.removeEventListener("keydown", close);
  }, [full]);

  if (!active) return null;
  const isImage = active.type !== "pdf";

  // The + and − buttons zoom about the middle of the panel
  const zoomBy = (factor) => setView((current) => {
    const mul = Math.min(10, Math.max(0.5, current.mul * factor));
    const ratio = mul / current.mul;
    return { mul, ox: current.ox * ratio, oy: current.oy * ratio };
  });

  return (
    <div className={"viewer" + (full ? " full" : "")}>
      <div className={"viewer-title " + (statusOf(active.key) || "")}>
        <span>{active.type === "pdf" ? "📄" : "🖼️"} {active.label}{active.reference ? " (for comparison)" : ""}</span>
        <span className="viewer-title-state">
          {statusOf(active.key) === "verified" && "✓ Matches"}
          {statusOf(active.key) === "flagged" && "⚑ Flagged"}
        </span>
      </div>
      <div className="viewer-tabs" role="tablist">
        {docs.map((item) => (
          <button
            key={item.key}
            type="button"
            role="tab"
            aria-selected={item.key === active.key}
            className={"viewer-tab " + (statusOf(item.key) || "") + (item.key === active.key ? " active" : "")}
            onClick={() => onActive(item.key)}
          >
            {statusOf(item.key) === "verified" && "✓ "}{statusOf(item.key) === "flagged" && "⚑ "}{item.label}
          </button>
        ))}
      </div>

      <div className="viewer-toolbar">
        {isImage && (
          <>
            <button type="button" onClick={() => zoomBy(1 / 1.25)} aria-label="Zoom out">−</button>
            <span className="zoom-label">{Math.round(view.mul * 100)}%</span>
            <button type="button" onClick={() => zoomBy(1.25)} aria-label="Zoom in">+</button>
            <button type="button" onClick={() => setView({ mul: 1, ox: 0, oy: 0 })}>Fit</button>
            <button type="button" onClick={() => { setRotation((value) => (value + 90) % 360); setView({ mul: 1, ox: 0, oy: 0 }); }}>⟳ Rotate</button>
          </>
        )}
        <span className="toolbar-spacer" />
        <button type="button" onClick={() => setFull((value) => !value)}>{full ? "✕ Close" : "⤢ Full screen"}</button>
        <a href={active.url} target="_blank" rel="noopener">Open ↗</a>
        <a href={active.url} download={`${employeeId}-${active.key}.${active.type}`}>Download</a>
      </div>

      <div className="viewer-body">
        {isImage
          ? <ImageView url={active.url} label={active.label} view={view} rotation={rotation} onView={setView} />
          : <iframe className="viewer-frame" src={`${active.url}#view=FitH`} title={active.label} />}
      </div>

      {isImage && <div className="viewer-hint">Mouse wheel zooms in and out. Drag to move the picture. Double-click to fit it again.</div>}
      {children}
    </div>
  );
}

// ---------------------------------------------------------------
// Employee detail: the seven-step review
// ---------------------------------------------------------------

// Work details HR sets: the real employee ID, department, designation and "Report to" (saved into the employee's row; the HR assistant reads them as they are).
function WorkDetails({ employeeId, assignedEmployeeId, work, setWork, onSaved, updating }) {
  const [options, setOptions] = useState(null);
  const [error, setError] = useState(null);
  const [saving, setSaving] = useState(false);
  const [saved, setSaved] = useState(null);

  useEffect(() => {
    request("/api/work-details/options").then(setOptions).catch((e) => setError(e.message));
  }, []);

  // A live suggestion fills the field once, only while nothing has been set yet (no draft and not
  // already approved) - HR can still change it; nothing is claimed until Approve.
  useEffect(() => {
    if (options && options.suggested_employee_id && !work.employee_id && !assignedEmployeeId) {
      setWork((current) => ({ ...current, employee_id: options.suggested_employee_id }));
    }
  }, [options]);

  const people = (options && options.employees) || [];
  const others = people.filter((p) => p.employee_id !== employeeId);
  const label = (p) => `${p.employee_id} — ${p.name}${p.designation ? " — " + p.designation : ""}`;
  const current = people.find((p) => p.employee_id === work.manager_id);
  const [managerText, setManagerText] = useState("");
  useEffect(() => { if (current && !managerText) setManagerText(label(current)); }, [current]);

  const pickManager = (text) => {
    setManagerText(text);
    const id = (text.trim().split(/[\s—-]+/)[0] || "").toUpperCase();
    setWork({ ...work, manager_id: people.some((p) => p.employee_id === id) ? id : "" });
  };

  async function save() {
    if (assignedEmployeeId && work.employee_id && work.employee_id !== assignedEmployeeId) {
      const confirmed = window.confirm(
        `This employee is already approved as ${assignedEmployeeId}. Changing it to ${work.employee_id} moves all of their data to the new ID. Continue?`
      );
      if (!confirmed) return;
    }
    setSaving(true); setError(null); setSaved(null);
    try {
      const data = await request(`/api/employees/${encodeURIComponent(employeeId)}/work-details`, {
        method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(work),
      });
      onSaved(data);
      setSaved("Work details saved.");
    } catch (e) {
      setError(e.message);
    } finally {
      setSaving(false);
    }
  }

  return (
    <div className="card inner work-details">
      <div className="sub" style={{ marginTop: 0 }}>💼 Work details</div>
      <p className="caption">Set before approving, or change them later. "Report to" decides who sees this employee's track record in the HR assistant.</p>
      <label className="wd-field">Employee ID
        <input value={work.employee_id} maxLength={20} placeholder="e.g. IGTPL007"
               onChange={(e) => setWork({ ...work, employee_id: e.target.value.toUpperCase() })} />
      </label>
      <label className="wd-field">Department
        <select value={work.department} onChange={(e) => setWork({ ...work, department: e.target.value })}>
          <option value="">(not set)</option>
          {((options && options.departments) || []).map((d) => <option key={d} value={d}>{d}</option>)}
        </select>
      </label>
      <label className="wd-field">Designation
        <input list="wd-designations" value={work.designation} maxLength={80} placeholder="e.g. AI Developer"
               onChange={(e) => setWork({ ...work, designation: e.target.value })} />
        <datalist id="wd-designations">{((options && options.designations) || []).map((d) => <option key={d} value={d} />)}</datalist>
      </label>
      <label className="wd-field">Report to
        <input list="wd-managers" value={managerText} placeholder="Type a name, ID or designation" onChange={(e) => pickManager(e.target.value)} />
        <datalist id="wd-managers">{others.map((p) => <option key={p.employee_id} value={label(p)} />)}</datalist>
      </label>
      {managerText && !work.manager_id && <p className="caption">Choose a person from the list.</p>}
      <div className="actions" style={{ marginTop: 8 }}>
        <ActionButton className="btn neutral" busy={saving} busyText="Updating…" disabled={updating} onClick={save}>Update</ActionButton>
      </div>
      {error && <div className="alert error" role="alert">{error}</div>}
      {saved && <div className="alert success" role="status">{saved}</div>}
    </div>
  );
}

function EmployeeDetail({ detail, onStatusChange, onRequestChanges, onDismissAgentFlag, onSaveVerification, onDetail, updating, message }) {
  const { record, documents } = detail;
  const [work, setWork] = useState(() => {
    const saved = record.work_details || {};
    return {
      employee_id: saved.employee_id || "", department: saved.department || "",
      designation: saved.designation || "", manager_id: saved.manager_id || "",
    };
  });

  const [stepIndex, setStepIndex] = useState(0);
  const [activeDocs, setActiveDocs] = useState({});
  // The AI agent raises the first flags: what it could not match becomes a DRAFT flag (the server works it
  // out from this record only, so opening it twice gives the same flags once). Nothing is sent to the
  // employee until HR presses Send back; HR edits a note, removes a flag (with a reason) or adds its own.
  const [drafts, setDrafts] = useState(() => Object.fromEntries(
    (detail.can_flag ? detail.agent_flags || [] : []).map((flag) => [flag.key, { label: flag.label, note: flag.note, fromAgent: true }])
  ));
  const [verified, setVerified] = useState(() => new Set((record.hr_verification && record.hr_verification.verified) || []));
  const [copied, setCopied] = useState(false);
  const [actionHint, setActionHint] = useState(null);

  const flagByKey = {};
  (record.flags || []).forEach((flag) => { flagByKey[flag.key] = flag; });
  const openFlags = (record.flags || []).filter((flag) => flag.status === "open");

  const setDraft = (key, label, note) => {
    setDrafts((current) => ({ ...current, [key]: { label, note, fromAgent: current[key] && current[key].fromAgent } }));
    setVerified((current) => { const next = new Set(current); next.delete(key); return next; });
  };
  const removeDraft = (key) => setDrafts((current) => {
    const { [key]: removed, ...rest } = current;
    return rest;
  });
  const toggleVerified = (key) => {
    setVerified((current) => {
      const next = new Set(current);
      if (next.has(key)) next.delete(key); else next.add(key);
      return next;
    });
    removeDraft(key);
  };
  const dismissAgentFlag = async (key, reason) => {
    const problem = await onDismissAgentFlag(key, reason);
    if (!problem) removeDraft(key);
    return problem;
  };
  const reviewContext = { canFlag: detail.can_flag, verified, drafts, flagByKey, documents, toggleVerified, setDraft, removeDraft, dismissAgentFlag };

  // Ticks are saved on the record shortly after HR makes them, so a review can be continued later
  const firstRun = useRef(true);
  const unsaved = useRef(false);
  const latest = useRef(verified);
  latest.current = verified;
  useEffect(() => {
    if (firstRun.current) { firstRun.current = false; return undefined; }
    unsaved.current = true;
    const timer = setTimeout(() => {
      unsaved.current = false;
      onSaveVerification(record.employee_id, [...verified]);
    }, 700);
    return () => clearTimeout(timer);
  }, [verified]);
  useEffect(() => () => {
    if (unsaved.current) onSaveVerification(record.employee_id, [...latest.current]);
  }, []);

  const personal = record.personal_information || {};
  const emergency = personal.emergency_contact || {};
  const address = record.address || {};
  const professional = record.professional_details || {};
  const employment = professional.employment_history || {};
  const period = employment.period || {};
  const designation = employment.designation || {};
  const salary = employment.gross_salary_drawn || {};
  const references = record.references || {};
  const bankDetails = record.bank_details;
  const signed = record.policies;
  const statutory = (signed && signed.statutory_declaration) || {};
  const aiChecks = (bankDetails && bankDetails.verification) || [];
  const photo = documents.find((item) => item.key === "photo");

  const isBlank = (value) => value === undefined || value === null || value === "";
  const field = (key, label, value, extra) => ({ key, label, node: isBlank(value) ? "—" : String(value), empty: isBlank(value), ...extra });
  const docsOf = (keys) => documents.filter((item) => keys.includes(item.key));
  const docItems = (list) => list.map((item) => ({ key: item.key, label: item.label, kind: "doc", doc: true }));

  const identityDocs = docsOf(["pan", "aadhaar_front", "aadhaar", "photo"]);
  const addressDocs = docsOf(["aadhaar_back"]);
  const educationDocs = docsOf(["education_certificate"]);
  const experienceDocs = docsOf(["relieving_letter", "payslip_1", "payslip_2", "payslip_3", "payslip_4", "payslip_5", "payslip_6", "resume"]);
  const bankDocs = docsOf(["bank_proof"]);
  const reference = (keys) => docsOf(keys).map((item) => ({ ...item, reference: true }));

  const steps = [
    {
      id: "identity", title: "Identity", icon: "🪪",
      help: "Compare each detail with the PAN card, the Aadhaar and the photograph. The name, mobile number and email also come from the resume, which is in the last tab. Tick ✓ when it matches, or flag it.",
      docs: identityDocs, refDocs: reference(["aadhaar_back", "resume"]),
      order: ["aadhaar_front", "aadhaar", "aadhaar_back", "pan", "photo", "resume"],
      otherTitle: "Other details (compare with the resume)",
      items: [
        field("name", "Full Name", personal.name),
        field("dob", "Date of Birth", personal.date_of_birth, { hint: personal.age ? `Age ${personal.age}` : "" }),
        field("gender", "Gender", personal.gender),
        field("aadhaar_number", "Aadhaar Number", personal.aadhaar_number),
        field("father_name", "Father's Name", personal.father_name),
        field("pan_number", "PAN Number", personal.pan_number),
        ...docItems(identityDocs),
        field("mobile", "Mobile Number", personal.mobile, { noDoc: true }),
        field("email", "Personal Email", personal.email, { noDoc: true }),
        field("passport_number", "Passport Number", personal.passport_number, { noDoc: true, optional: true }),
        field("languages", "Languages Known", personal.languages, { noDoc: true }),
        field("hobbies", "Hobbies and Interests", personal.hobbies, { noDoc: true, optional: true }),
      ],
    },
    {
      id: "address", title: "Address and family", icon: "📍",
      help: "The permanent address should match the Aadhaar back. Check the emergency contact and family members too.",
      docs: addressDocs, refDocs: reference(["aadhaar_front"]),
      items: [
        field("permanent_address", "Permanent Address", address.permanent_address, { wide: true }),
        field("current_address", "Current Address", address.current_address, { wide: true }),
        ...docItems(addressDocs),
        field("emergency_name", "Emergency Contact: Name", emergency.name, { noDoc: true }),
        field("emergency_relation", "Emergency Contact: Relation", emergency.relation, { noDoc: true }),
        field("emergency_phone", "Emergency Contact: Phone", emergency.phone, { noDoc: true }),
        { key: "family", label: "Family Member Details", wide: true, noDoc: true, node: <DataTable rows={record.family_details} /> },
      ],
    },
    {
      id: "education", title: "Education", icon: "🎓",
      help: "Compare the qualifications table with the highest education certificate.",
      docs: educationDocs, refDocs: [],
      items: [
        { key: "education", label: "Education Details", wide: true, node: <DataTable rows={record.education_details} /> },
        ...docItems(educationDocs),
      ],
    },
    {
      id: "experience", title: "Experience", icon: "💼",
      help: "Check the last employer against the relieving letter, the payslips and the resume. The PAN card and Aadhaar are beside them for the name.",
      docs: experienceDocs, refDocs: reference(["pan", "aadhaar_front"]),
      items: [
        field("total_experience", "Total Experience (Years)", professional.total_experience),
        field("organisation", "Organisation", employment.organisation),
        field("period_from", "Period From", period.from),
        field("period_to", "Period To", period.to),
        field("joining_designation", "Designation at Joining", designation.at_joining),
        field("last_designation", "Last Position Held", designation.last_position_held),
        field("joining_salary", "Gross Salary at Joining", salary.at_joining),
        field("last_salary", "Gross Salary Last Drawn", salary.last_drawn),
        field("job_responsibility", "Job Responsibility", employment.job_responsibility, { wide: true }),
        field("reason_for_leaving", "Reason for Leaving", employment.reason_for_leaving, { wide: true, optional: true }),
        ...docItems(experienceDocs),
      ],
    },
    {
      id: "bank", title: "Bank details", icon: "🏦",
      help: "The bank proof has already been compared with the PAN and Aadhaar. Items marked \"Need to reconsider\" are the ones to look at first.",
      docs: bankDocs, refDocs: reference(["pan", "aadhaar_front"]),
      items: bankDetails ? [
        field("bank.account_holder", "Account Holder", bankDetails.account_holder),
        field("bank.account_number", "Account Number", bankDetails.account_number),
        field("bank.ifsc", "IFSC Code", bankDetails.ifsc),
        field("bank.bank_name", "Bank Name", bankDetails.bank_name),
        field("bank.branch_address", "Branch Address", bankDetails.branch_address, { wide: true }),
        field("bank.current_address", "Current Address (as per bank)", bankDetails.current_address, { wide: true }),
        ...docItems(bankDocs),
      ] : [],
    },
    {
      id: "references", title: "References and policies", icon: "📝",
      help: "No document to compare here. Read through the references and the signed policies.",
      docs: [], refDocs: [],
      items: [
        ...["senior_1", "senior_2"].flatMap((key, index) => {
          const senior = references[key] || {};
          return [
            field(`ref${index + 1}_name`, `Reference ${index + 1}: Name`, senior.name, { noDoc: true }),
            field(`ref${index + 1}_designation`, `Reference ${index + 1}: Designation`, senior.designation, { noDoc: true }),
            field(`ref${index + 1}_contact`, `Reference ${index + 1}: Contact`, senior.contact, { noDoc: true }),
          ];
        }),
        signed ? {
          key: "policies", label: "Company Policies", wide: true, noDoc: true,
          node: (
            <div>
              <div>Designation offered: <strong>{signed.designation || "—"}</strong> · E-signature: <strong>{signed.signature || "—"}</strong> · Signed on {signed.signed_on || "—"}</div>
              <div style={{ margin: "8px 0" }}>{Object.values(signed.accepted || {}).map((policy) => <div key={policy.title}>✓ {policy.title}</div>)}</div>
              <DataTable rows={Object.entries(statutory.answers || {}).map(([point, answer]) => ({ Point: point, Answer: answer }))} />
              {statutory.details && <p><strong>Details for points answered Yes:</strong> {statutory.details}</p>}
            </div>
          ),
        } : { key: "policies", label: "Company Policies", noDoc: true, optional: true, empty: true, node: "Submitted before the policies step was added." },
      ],
    },
  ];

  const decisionIndex = steps.length;
  const countable = (item) => !(item.optional && item.empty);
  const stateOf = (key) => (drafts[key] ? "flagged" : verified.has(key) ? "verified" : "");
  const stepStats = steps.map((step) => {
    const items = step.items.filter(countable);
    return {
      total: items.length,
      done: items.filter((item) => verified.has(item.key)).length,
      flagged: items.filter((item) => drafts[item.key]).length,
    };
  });
  const totals = stepStats.reduce((sum, item) => ({ total: sum.total + item.total, done: sum.done + item.done, flagged: sum.flagged + item.flagged }), { total: 0, done: 0, flagged: 0 });
  const allItems = steps.flatMap((step, index) => step.items.filter(countable).map((item) => ({ ...item, step: index })));
  const notChecked = allItems.filter((item) => !stateOf(item.key));
  const draftList = Object.entries(drafts);
  const aiBad = aiChecks.filter((item) => item.status !== "match");

  useEffect(() => {
    const onKey = (event) => {
      if (/^(INPUT|TEXTAREA|SELECT)$/.test((event.target.tagName || "")) || event.altKey || event.ctrlKey || event.metaKey) return;
      if (event.key === "ArrowRight") setStepIndex((value) => Math.min(decisionIndex, value + 1));
      if (event.key === "ArrowLeft") setStepIndex((value) => Math.max(0, value - 1));
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [decisionIndex]);

  const sendFlags = async () => {
    // The button is always there; if something is missing, say exactly what
    if (!draftList.length) {
      setActionHint("Nothing to send yet. Flag a field or document in any step (the flag icon), write what is wrong, then send it back.");
      return;
    }
    const noNote = draftList.filter(([, { note }]) => !note.trim()).map(([, { label }]) => label);
    if (noNote.length) {
      setActionHint(`Write what is wrong for: ${noNote.join(", ")}. Then press Send back again.`);
      return;
    }
    setActionHint(null);
    const sent = await onRequestChanges(draftList.map(([key, { label, note }]) => ({ key, label, note })));
    if (sent) setDrafts({});
  };
  const copyLink = () => {
    navigator.clipboard?.writeText(detail.application_link);
    setCopied(true);
    setTimeout(() => setCopied(false), 2000);
  };
  // The same standalone, printable page the employee can download, built from the saved record
  const downloadApplication = async () => {
    let photoUrl = null;
    if (photo) {
      try {
        const response = await fetch(`/api/employees/${encodeURIComponent(record.employee_id)}/photo`);
        if (response.ok) photoUrl = await readBlobAsDataUrl(await response.blob());
      } catch (error) { /* the page is still complete without the photograph */ }
    }
    const labels = Object.fromEntries(documents.map((item) => [item.key, item.label]));
    const blob = new Blob([applicationPage(record, photoUrl, labels)], { type: "text/html" });
    const url = URL.createObjectURL(blob);
    const link = document.createElement("a");
    link.href = url;
    link.download = `${record.employee_id}-onboarding-form.html`;
    link.click();
    URL.revokeObjectURL(url);
  };
  const approve = () => {
    if (draftList.length) { setActionHint("Send the flags back to the employee first (or discard them), then approve."); return; }
    if (openFlags.length) { setActionHint("Waiting for the employee to fix the flagged items before this can be approved."); return; }
    setActionHint(null);
    if (notChecked.length && !window.confirm(`${notChecked.length} item${notChecked.length === 1 ? " is" : "s are"} not ticked as matching yet. Approve anyway?`)) return;
    // The work details filled in on this page go with the approval (checked by the server first).
    return onStatusChange("Approved", work.employee_id || work.department || work.designation || work.manager_id ? work : undefined);
  };
  const reject = () => {
    if (window.confirm("Reject this application?")) return onStatusChange("Rejected");
  };

  const percent = totals.total ? Math.round((totals.done / totals.total) * 100) : 0;

  const renderStep = (step, index) => {
    const mainItems = step.items.filter((item) => !item.noDoc && !item.doc);
    const otherItems = step.items.filter((item) => item.noDoc);
    let viewerDocs = [...step.docs, ...step.refDocs];
    if (step.order) {
      const rank = (item) => (step.order.includes(item.key) ? step.order.indexOf(item.key) : step.order.length);
      viewerDocs = [...viewerDocs].sort((a, b) => rank(a) - rank(b));
    }
    const activeKey = activeDocs[step.id] || (viewerDocs[0] && viewerDocs[0].key);
    const activeDoc = viewerDocs.find((item) => item.key === activeKey);
    const viewerStatus = (key) => stateOf(key);
    const stepDone = stepStats[index].total > 0 && stepStats[index].done === stepStats[index].total;

    const markAll = () => {
      const keys = step.items.filter(countable).map((item) => item.key).filter((key) => !drafts[key]);
      setVerified((current) => new Set([...current, ...keys]));
    };

    return (
      <div className={"review-split" + (viewerDocs.length ? "" : " no-docs")}>
        <div className="review-fields">
          <p className="step-help">{step.help}</p>
          {step.id === "bank" && !bankDetails && <p className="caption">This submission was made before the bank details step was added.</p>}
          {mainItems.map((item) => <ReviewRow key={item.key} item={item} checks={aiChecks} />)}
          {otherItems.length > 0 && (
            <>
              {mainItems.length > 0 && <div className="sub">{step.otherTitle || "Other details (no document to compare)"}</div>}
              {otherItems.map((item) => <ReviewRow key={item.key} item={item} checks={aiChecks} />)}
            </>
          )}
          {step.items.some(countable) && (
            <button type="button" className="btn neutral" disabled={stepDone} onClick={markAll}>
              {stepDone ? "✓ Everything in this step is ticked" : "✓ Everything in this step matches"}
            </button>
          )}
        </div>

        {viewerDocs.length > 0 && (
          <div className="review-viewer">
            <DocViewer
              docs={viewerDocs}
              activeKey={activeKey}
              onActive={(key) => setActiveDocs((current) => ({ ...current, [step.id]: key }))}
              employeeId={record.employee_id}
              statusOf={viewerStatus}
            >
              {activeDoc && !activeDoc.reference && (
                <div className={`doc-review ${stateOf(activeDoc.key)}`}>
                  <span className="info-label">Is this document clear and correct?</span>
                  <ReviewControls
                    itemKey={activeDoc.key}
                    label={activeDoc.label}
                    suggestion={aiSuggestion(aiChecksFor(activeDoc.key, aiChecks), documents)}
                  />
                  <AiChecks checks={aiChecksFor(activeDoc.key, aiChecks)} />
                </div>
              )}
              {activeDoc && activeDoc.reference && (
                <p className="caption" style={{ marginTop: 8 }}>Shown for comparison only. This document is ticked or flagged in the step it belongs to.</p>
              )}
            </DocViewer>
          </div>
        )}
      </div>
    );
  };

  const renderDecision = () => (
    <div className="decision">
      <p className="step-help">Everything you ticked or flagged is below. Send the flags back, approve, or reject.</p>

      <div className="decision-grid">
        <div className="card inner">
          <div className="sub" style={{ marginTop: 0 }}>Progress</div>
          {steps.map((step, index) => (
            <button key={step.id} type="button" className="progress-line" onClick={() => setStepIndex(index)}>
              <span>{step.icon} {step.title}</span>
              <span>{stepStats[index].total ? `${stepStats[index].done}/${stepStats[index].total}` : "—"}{stepStats[index].flagged ? ` · ⚑ ${stepStats[index].flagged}` : ""}</span>
            </button>
          ))}
          {notChecked.length > 0 && (
            <p className="caption" style={{ marginTop: 10 }}>
              {notChecked.length} item{notChecked.length === 1 ? "" : "s"} not ticked yet:{" "}
              {notChecked.slice(0, 6).map((item, position) => (
                <span key={item.key}>
                  {position > 0 && ", "}
                  <a href="#review" onClick={(event) => { event.preventDefault(); setStepIndex(item.step); }}>{item.label}</a>
                </span>
              ))}
              {notChecked.length > 6 && ` and ${notChecked.length - 6} more`}
            </p>
          )}
        </div>

        <div className="card inner">
          <div className="sub" style={{ marginTop: 0 }}>⚠ Need to reconsider</div>
          {aiChecks.length === 0 && <p className="caption">No automatic checks are stored for this submission.</p>}
          {aiChecks.length > 0 && aiBad.length === 0 && <p className="caption">Nothing to reconsider: all {aiChecks.length} checks matched.</p>}
          {aiBad.length > 0 && <AiChecks checks={aiBad} bare />}

          <div className="sub">⚑ Flags to send ({draftList.length})</div>
          {draftList.length === 0 && <p className="caption">No flags written. Flag a field or document in any step.</p>}
          {draftList.some(([, { fromAgent }]) => fromAgent) && <p className="caption">The AI agent raised the flags marked above for what it could not match. Edit a note, remove a flag you disagree with (open it and press Flag again), or add your own, then send back, approve or reject.</p>}
          {draftList.length > 0 && (
            <ul className="flag-list">
              {draftList.map(([key, { label, note, fromAgent }]) => (
                <li key={key}><strong>{label}</strong>: {note.trim() || <em>write what is wrong</em>}{fromAgent && <small> (raised by the AI agent)</small>}{fromAgent && detail.can_flag && <AgentFlagRemove itemKey={key} />}</li>
              ))}
            </ul>
          )}
        </div>
      </div>

      <WorkDetails employeeId={record.employee_id} assignedEmployeeId={detail.approved_employee_id} work={work} setWork={setWork} onSaved={onDetail} updating={updating} />

      <div className="actions">
        <ActionButton className="btn send" busyText="Sending…" disabled={updating} onClick={sendFlags}>
          ⚑ Send back to employee{draftList.length ? ` (${draftList.length})` : ""}
        </ActionButton>
        <ActionButton className="btn approve" busyText="Approving…" disabled={updating || record.application_status === "Approved"} onClick={approve}>✓ Approve</ActionButton>
        <ActionButton className="btn reject" busyText="Rejecting…" disabled={updating || record.application_status === "Rejected"} onClick={reject}>✕ Reject</ActionButton>
        {record.application_status !== "Pending" && (
          <ActionButton className="btn neutral" busyText="Saving…" disabled={updating} onClick={() => onStatusChange("Pending")}>⏸ Mark as Pending</ActionButton>
        )}
        {draftList.length > 0 && <button type="button" className="btn neutral" onClick={() => setDrafts({})}>Discard flags</button>}
        <ActionButton className="btn neutral" busyText="Downloading…" onClick={downloadApplication}>⬇ Download Application</ActionButton>
      </div>
      {actionHint && <div className="alert error" role="alert">{actionHint}</div>}

      {detail.application_link && (
        <div className="link-row">
          <span className="info-label">Employee link</span>
          <input readOnly value={detail.application_link} onFocus={(event) => event.target.select()} aria-label="Employee link" />
          <button type="button" className="btn neutral" onClick={copyLink}>{copied ? "Copied" : "Copy link"}</button>
        </div>
      )}

      {(record.flags || []).length > 0 && (
        <>
          <div className="sub">⚑ Flags raised so far</div>
          <DataTable rows={[...record.flags].reverse().map((flag) => ({
            Item: flag.label,
            Note: flag.note,
            Raised: formatDateTime(flag.raised_at),
            Status: flag.status === "open" ? "Waiting for employee" : `Updated ${formatDateTime(flag.resolved_at)}`,
          }))} />
        </>
      )}

      <details>
        <summary>View raw submission JSON</summary>
        <pre>{JSON.stringify(record, null, 4)}</pre>
      </details>
    </div>
  );

  return (
    <ReviewContext.Provider value={reviewContext}>
      <section>
        <div className="card">
          {message && <div className={`alert ${message.type}`} role="status">{message.text}</div>}

          {record.resubmitted_at && record.application_status === "New" && (
            <div className="alert update" role="status">
              🔔 <strong>Updated application.</strong> {personal.name || "The employee"} sent changes on {formatDateTime(record.resubmitted_at)}.
              Re-check the items marked "Employee updated this, please re-check", then approve or flag again.
            </div>
          )}

          <div className="profile">
            {photo
              ? <img className="avatar" src={photo.url} alt="Employee photograph" />
              : <div className="avatar empty">👤</div>}
            <div className="profile-main">
              <h2>{personal.name || "Unnamed"}</h2>
              <div className="profile-meta">
                <span>
                  <strong>{record.employee_id}</strong> · <StatusBadge status={record.application_status} />
                  {record.resubmitted_at && record.application_status === "New" && <span className="tag">Updated application</span>}
                </span>
                <span>Submitted: {formatDateTime(record.submitted_at)}</span>
                {record.resubmitted_at && <span>Sent back by employee: {formatDateTime(record.resubmitted_at)}</span>}
                {record.reviewed_at && <span>Last reviewed: {formatDateTime(record.reviewed_at)}</span>}
              </div>
            </div>
            <div className="profile-progress">
              <div className="progress-top"><strong>{percent}%</strong> reviewed ({totals.done} of {totals.total} ticked{totals.flagged ? `, ${totals.flagged} flagged` : ""})</div>
              <div className="progress-bar"><span style={{ width: `${percent}%` }} /></div>
              {aiBad.length > 0 && (
                <button type="button" className="ai-chip" onClick={() => setStepIndex(aiBad.some((item) => /^(Account|Bank)/i.test(item.check)) ? 4 : 3)}>
                  ⚠ {aiBad.length} item{aiBad.length === 1 ? "" : "s"} need{aiBad.length === 1 ? "s" : ""} to be reconsidered. Look at {aiBad.length === 1 ? "it" : "them"} first
                </button>
              )}
              {openFlags.length > 0 && <span className="flag-chip open">⚑ {openFlags.length} flag{openFlags.length === 1 ? "" : "s"} waiting for the employee</span>}
            </div>
          </div>

          {!detail.can_flag && (
            <p className="caption" style={{ marginTop: 12 }}>
              This application was submitted before flags were added, so fields cannot be flagged for the employee.
            </p>
          )}
        </div>

        <nav className="stepper" aria-label="Review steps">
          {[...steps.map((step, index) => ({ id: step.id, title: step.title, icon: step.icon, stat: stepStats[index] })),
            { id: "decision", title: "Decision", icon: "✅", stat: null }].map((tab, index) => {
            const complete = tab.stat && tab.stat.total > 0 && tab.stat.done === tab.stat.total;
            return (
              <button
                key={tab.id}
                type="button"
                className={"step-tab" + (index === stepIndex ? " active" : "") + (complete ? " complete" : "") + (tab.stat && tab.stat.flagged ? " has-flag" : "")}
                aria-current={index === stepIndex ? "step" : undefined}
                onClick={() => setStepIndex(index)}
              >
                <span className="step-num">{complete ? "✓" : tab.stat && tab.stat.flagged ? "⚑" : index + 1}</span>
                <span className="step-text">
                  <span className="step-title">{tab.title}</span>
                  <span className="step-count">{tab.stat ? (tab.stat.total ? `${tab.stat.done}/${tab.stat.total}` : "nothing to check") : `${notChecked.length} left`}</span>
                </span>
              </button>
            );
          })}
        </nav>

        <div className="card step-card">
          <h2 className="step-heading">{stepIndex === decisionIndex ? "✅ Decision" : `${steps[stepIndex].icon} Step ${stepIndex + 1}: ${steps[stepIndex].title}`}</h2>
          {stepIndex === decisionIndex ? renderDecision() : renderStep(steps[stepIndex], stepIndex)}

          <div className="step-nav">
            <button type="button" className="btn neutral" disabled={stepIndex === 0} onClick={() => setStepIndex(stepIndex - 1)}>← Back</button>
            <span className="caption">Tip: the ← and → keys also change step.</span>
            {stepIndex < decisionIndex && (
              <button type="button" className="btn primary" onClick={() => setStepIndex(stepIndex + 1)}>
                {stepIndex === decisionIndex - 1 ? "Go to decision →" : `Next: ${(steps[stepIndex + 1] || {}).title} →`}
              </button>
            )}
          </div>
        </div>
      </section>
    </ReviewContext.Provider>
  );
}

// ---------------------------------------------------------------
// Main app
// ---------------------------------------------------------------

function App() {
  const [employees, setEmployees] = useState([]);
  const [loading, setLoading] = useState(true);
  const [listError, setListError] = useState(null);
  const [selectedId, setSelectedId] = useState(() => location.hash.slice(1) || null);
  const [detail, setDetail] = useState(null);
  const [detailError, setDetailError] = useState(null);
  const [updating, setUpdating] = useState(false);
  const [message, setMessage] = useState(null);
  const [listHidden, setListHidden] = useState(false);

  async function loadEmployees(silent) {
    if (!silent) {
      setLoading(true);
      setListError(null);
    }
    try {
      const data = await request("/api/employees");
      setEmployees(data);
    } catch (error) {
      if (!silent) setListError(error.message);
    } finally {
      if (!silent) setLoading(false);
    }
  }

  useEffect(() => { loadEmployees(); }, []);

  // New updates from employees show up without pressing Refresh
  useEffect(() => {
    const timer = setInterval(() => { if (!document.hidden) loadEmployees(true); }, 30000);
    return () => clearInterval(timer);
  }, []);

  const updatedApplications = employees.filter(isUpdated);
  useEffect(() => {
    document.title = updatedApplications.length ? `(${updatedApplications.length}) Updated application · HR Review Portal` : "HR Review Portal";
  }, [updatedApplications.length]);

  useEffect(() => {
    // Home: nobody selected, only the company logo is shown
    if (!selectedId) {
      history.replaceState(null, "", location.pathname + location.search);
      setDetail(null);
      setDetailError(null);
      setMessage(null);
      return;
    }
    history.replaceState(null, "", `#${selectedId}`);
    setDetail(null);
    setDetailError(null);
    setMessage(null);
    request(`/api/employees/${encodeURIComponent(selectedId)}`)
      .then(setDetail)
      .catch((error) => setDetailError(error.message));
  }, [selectedId]);

  // Approving for the first time (or correcting an already-approved ID from Work details) moves the
  // application onto a new key: the list and the selection follow it here, so later actions on this
  // same employee keep addressing the right place.
  function applyDetail(data, extra = {}) {
    const newId = data.record.employee_id;
    setDetail(data);
    setEmployees((current) => current.map((employee) =>
      employee.employee_id === selectedId ? { ...employee, employee_id: newId, ...extra } : employee
    ));
    if (newId !== selectedId) setSelectedId(newId);
  }

  async function changeStatus(status, workDetails) {
    setUpdating(true);
    setMessage(null);
    try {
      const data = await request(`/api/employees/${encodeURIComponent(selectedId)}/status`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(workDetails ? { status, work_details: workDetails } : { status }),
      });
      applyDetail(data, { application_status: status });
      setMessage({ type: "success", text: `Status updated to "${status}".` });
    } catch (error) {
      setMessage({ type: "error", text: error.message });
    } finally {
      setUpdating(false);
    }
  }

  // Remember which items HR has ticked as matching, so a review can be continued later
  async function saveVerification(employeeId, keys) {
    try {
      await request(`/api/employees/${encodeURIComponent(employeeId)}/verification`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ verified: keys }),
      });
    } catch (error) {
      setMessage({ type: "error", text: `Your ticks could not be saved: ${error.message}` });
    }
  }

  // Send HR's flags to the employee; true when they were saved
  // Remove an AI-raised flag with a reason. Returns null, or the error text.
  async function dismissAgentFlag(key, reason) {
    try {
      const data = await request(`/api/employees/${encodeURIComponent(selectedId)}/flag-dismissals`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ key, reason }),
      });
      setDetail(data);
      return null;
    } catch (error) {
      return error.message;
    }
  }

  async function requestChanges(flags) {
    setUpdating(true);
    setMessage(null);
    try {
      const data = await request(`/api/employees/${encodeURIComponent(selectedId)}/flags`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ flags }),
      });
      setDetail(data);
      setEmployees((current) => current.map((employee) =>
        employee.employee_id === selectedId
          ? { ...employee, application_status: "Changes Requested", open_flags: flags.length }
          : employee
      ));
      setMessage({
        type: "success",
        text: "Sent to the employee. Share the employee link below so they can fix the flagged items.",
      });
      return true;
    } catch (error) {
      setMessage({ type: "error", text: error.message });
      return false;
    } finally {
      setUpdating(false);
    }
  }

  return (
    <div className="page">
      <header className="hero">
        <div className="hero-brand" role="button" tabIndex={0} title="Home" style={{ cursor: "pointer" }}
          onClick={() => setSelectedId(null)} onKeyDown={(event) => { if (event.key === "Enter") setSelectedId(null); }}>
          <img className="hero-logo" src="/assets/vendor/intensity-logo-v1.png" width="169" height="56" alt="Intensity: You First. Great Place To Work Certified 2026, India" />
          <div>
            <h1>HR Review Portal</h1>
            <p>Review each submission step by step, with the details next to the document they come from.</p>
          </div>
        </div>
        <div className="hero-actions">
          <ThemeToggle onDark />
          <a className="btn light" href={HR_ASSISTANT_URL} target="_blank" rel="noopener noreferrer">🤖 HR Assistant</a>
          <ActionButton className="btn light" busy={loading} busyText="Refreshing…" onClick={() => loadEmployees()}>
            ⟳ Refresh
          </ActionButton>
          {AUTH_ON && <button type="button" className="btn light" onClick={signOut}>Sign out</button>}
        </div>
      </header>

      {listError && <div className="alert error" role="alert">{listError}</div>}

      {updatedApplications.length > 0 && (
        <div className="update-banner" role="status">
          <strong>🔔 Updated application{updatedApplications.length === 1 ? "" : "s"} ({updatedApplications.length})</strong>
          <span>The employee sent changes back after you flagged something:</span>
          {updatedApplications.map((employee) => (
            <button key={employee.employee_id} type="button" onClick={() => setSelectedId(employee.employee_id)}>
              {employee.name || employee.employee_id} · {employee.employee_id}
            </button>
          ))}
        </div>
      )}

      <div className={"layout" + (listHidden ? " collapsed" : "")}>
        <Sidebar
          employees={employees}
          selectedId={selectedId}
          onSelect={setSelectedId}
          loading={loading}
        />

        <main>
          <button type="button" className="btn neutral list-toggle" onClick={() => setListHidden((value) => !value)}>
            {listHidden ? "☰ Show employee list" : "⇤ Hide list for more room"}
          </button>

          {detailError && <div className="alert error" role="alert">{detailError}</div>}

          {!selectedId && (
            <div className="home">
              <img className="home-logo" src="/assets/vendor/intensity-logo-v1.png" width="338" height="112" alt="Intensity: You First. Great Place To Work Certified 2026, India" />
            </div>
          )}

          {selectedId && !detail && !detailError && employees.length > 0 && (
            <div className="card empty-state"><p>Loading employee details...</p></div>
          )}

          {/* The key uses application_id (permanent, never changes on a rename) rather than employee_id,
              so saving a renamed Employee ID does not reset the view back to the first step. */}
          {detail && (
            <EmployeeDetail
              key={`${detail.record.application_id || detail.record.employee_id}:${detail.record.resubmitted_at || detail.record.submitted_at}`}
              detail={detail}
              onStatusChange={changeStatus}
              onDetail={applyDetail}
              onRequestChanges={requestChanges}
              onDismissAgentFlag={dismissAgentFlag}
              onSaveVerification={saveVerification}
              updating={updating}
              message={message}
            />
          )}
        </main>
      </div>
    </div>
  );
}

ReactDOM.createRoot(document.getElementById("root")).render(<App />);
</script>
</body>
</html>
"""


# ==========================================================
# 5. SERVER
# ==========================================================

# The HR users: HR_USERS, a JSON map of user name -> password hash (one SSM SecureString on AWS), or the
# single pair HR_USER + HR_PASSWORD_HASH. The sign-in is on when there is at least one (always on AWS: see
# storage.check_config); it is off only on a laptop with none.
try:
    USERS = hr_login.load_users()
except ValueError as error:
    raise RuntimeError(f"{error}.") from None

AUTH_ON = bool(USERS)
SESSION_SECRET = os.environ.get("SESSION_SECRET", "")
COOKIE_SECURE = os.environ.get("HR_COOKIE_SECURE", "1") != "0"  # "0" only for http://localhost in a browser that refuses it

# Where the HR RAG assistant (a separate app) lives; the header's "HR Assistant" button links there.
# Defaults to the local dev instance; set this on AWS to the assistant's real URL.
HR_ASSISTANT_URL = os.environ.get("HR_ASSISTANT_URL", "http://localhost:6001")

if AUTH_ON and len(SESSION_SECRET) < hr_login.MIN_SECRET_LENGTH:
    raise RuntimeError(f"SESSION_SECRET is missing or shorter than {hr_login.MIN_SECRET_LENGTH} characters.")

_throttle = None


def get_throttle():
    """Wrong-password counting. On AWS it lives in DynamoDB (the counters table, key login#<user>, TTL 5
    minutes), so it holds across every Lambda copy; on a laptop it is in memory."""

    global _throttle

    if _throttle is None:
        store = storage.get_store()
        if hasattr(store, "ddb"):
            _throttle = hr_login.DynamoThrottle(store.ddb, store.tables["counter"], USERS)
        else:
            _throttle = hr_login.Throttle()

    return _throttle


def throttle_key(user):
    return user if user in USERS else hr_login.UNKNOWN_USER


# A password check is slow on purpose; a user name that does not exist is checked against this so both take as long
DUMMY_HASH = hr_login.hash_password("not the password")
DUMMY_TOTP = hr_login.generate_totp_secret()

OPEN_PATHS = ("/health", "/login")

# Only a request carrying this exact secret may reach the HR portal. CloudFront adds it as a
# custom header on the origin request (console: the HR distribution's origin settings, "Add
# custom header"; see docs/AWS_SETUP_GUIDE.md Step 18f) - a browser calling the Function URL or
# CloudFront directly has no way to set it. On by default: HR_ORIGIN_CHECK=off is a local-only
# escape hatch for development, never meant to be set on AWS.
HR_ORIGIN_SECRET = os.environ.get("HR_ORIGIN_SECRET", "")
HR_ORIGIN_CHECK_OFF = os.environ.get("HR_ORIGIN_CHECK", "").strip().lower() == "off"
ORIGIN_HEADER = b"x-origin-verify"

# Optional extra, on top of the origin secret above: when HR_ALLOWED_IP is set, only that IP may
# in; empty (the default) runs no check at all. Most deployments should rely on the origin secret
# alone - behind CloudFront, requestContext.http.sourceIp is CloudFront's own IP, not the
# visitor's, so this is only meaningful if the Function URL can also be reached some other way.
HR_ALLOWED_IP = os.environ.get("HR_ALLOWED_IP", "").strip()

BLOCKED_HTML = (
    "<!doctype html><html lang=\"en\"><head><meta charset=\"utf-8\">"
    "<meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">"
    "<meta name=\"robots\" content=\"noindex\"><title>Access denied</title></head>"
    "<body style=\"font:16px/1.5 system-ui,sans-serif;display:flex;align-items:center;"
    "justify-content:center;height:100vh;margin:0;background:#f5f6f8;color:#1a1d23\">"
    "<main style=\"max-width:420px;text-align:center\"><h1 style=\"margin:0 0 8px;font-size:20px\">"
    "Access denied</h1><p style=\"margin:0;color:#5b6270\">This page is not available from your network.</p>"
    "</main></body></html>"
)


async def deny(scope, receive, send):
    response = Response(BLOCKED_HTML, status_code=403, media_type="text/html", headers={"Cache-Control": "no-store"})
    await response(scope, receive, send)


class HrOriginGuard:
    """The very first check on every HR request: it must carry x-origin-verify equal to
    HR_ORIGIN_SECRET. /health is exempt (the Lambda Web Adapter calls it directly on localhost to
    see if the function is ready, not through CloudFront, so it never carries the header and must
    never be blocked)."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and not HR_ORIGIN_CHECK_OFF and scope["path"] != "/health":
            sent = dict(scope.get("headers") or []).get(ORIGIN_HEADER, b"").decode(errors="replace")

            if not HR_ORIGIN_SECRET or not hmac.compare_digest(sent, HR_ORIGIN_SECRET):
                log.warning("HR portal blocked: path=%s", scope["path"])
                return await deny(scope, receive, send)

        await self.app(scope, receive, send)


def real_source_ip(scope):
    """The IP Lambda itself saw making the request (requestContext.http.sourceIp), or None off
    Lambda or if it is missing. The Lambda Web Adapter forwards the original event's request
    context in the x-amzn-request-context header as JSON, and (unlike X-Forwarded-For) a visitor
    cannot set this header themselves: Lambda's own adapter overwrites any copy they send."""

    headers = dict(scope.get("headers") or [])
    raw = headers.get(b"x-amzn-request-context")

    if not raw:
        return None

    try:
        return json.loads(raw).get("http", {}).get("sourceIp") or None
    except (ValueError, AttributeError, TypeError):
        return None


class HrIpGuard:
    """Optional extra: only runs when HR_ALLOWED_IP is set (see above); does nothing at all when
    it is empty. /health is exempt, same reason as HrOriginGuard."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and HR_ALLOWED_IP and scope["path"] != "/health":
            ip = real_source_ip(scope)

            if ip != HR_ALLOWED_IP:
                log.warning("HR portal blocked: ip=%s", ip or "unknown")
                return await deny(scope, receive, send)

        await self.app(scope, receive, send)


class SessionAuth:
    """Everything except /health, /login and /assets/ needs the signed session cookie from a successful sign-in.

    No cookie, a forged or an expired one, or one for a user who is no longer in HR_USERS: an API call gets
    401 JSON, a page is sent to /login. The user's login name is put on every log line of the request.
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        # /assets/ holds only the pages' own code (no data); the sign-in form needs it before there is a cookie
        if scope["type"] == "http" and AUTH_ON and scope["path"] not in OPEN_PATHS and not scope["path"].startswith("/assets/"):
            cookies = http.cookies.SimpleCookie(dict(scope["headers"]).get(b"cookie", b"").decode())
            morsel = cookies.get(hr_login.COOKIE_NAME)
            user = hr_login.read_session(morsel.value if morsel else "", SESSION_SECRET)

            if user not in USERS:
                if scope["path"].startswith("/api/"):
                    denied = JSONResponse({"error": "Please sign in again."}, status_code=401)
                else:
                    denied = RedirectResponse("/login", status_code=302)
                return await denied(scope, receive, send)

            jsonlog.set_hr_user(user)

        await self.app(scope, receive, send)


async def login_page(request: Request):
    return ASSETS.page("login")


async def login(request: Request):

    try:
        body = await request.json()
    except json.JSONDecodeError:
        body = None

    user = str(body.get("user") or "") if isinstance(body, dict) else ""
    password = str(body.get("password") or "") if isinstance(body, dict) else ""
    code = str(body.get("code") or "") if isinstance(body, dict) else ""
    throttle = get_throttle()

    try:
        if throttle.blocked(throttle_key(user)):
            log.warning("HR sign-in refused: too many wrong attempts")
            return JSONResponse({"error": "Too many wrong attempts. Wait a few minutes and try again."}, status_code=429)
    except Exception:
        # Fail closed: without the counter there is no protection against guessing
        log.exception("HR sign-in counter unavailable")
        return JSONResponse({"error": "Sign-in is temporarily unavailable. Please try again in a minute."}, status_code=503)

    # Password and one-time code are both always checked, so neither the time taken nor the answer
    # shows which of the user name, the password or the code was wrong
    entry = USERS.get(user)
    password_ok = hr_login.verify_password(password, entry["hash"] if entry else DUMMY_HASH)
    secret = entry["totp"] if entry else None
    step = hr_login.check_totp(secret or DUMMY_TOTP, code)
    code_ok = step is not None if secret else True  # a user with no secret exists only on a laptop (see storage.check_config)
    good = AUTH_ON and bool(entry) and password_ok and code_ok

    if good and secret:
        try:
            good = throttle.use_step(user, step)  # a code works once: the same one again is refused
        except Exception:
            log.exception("HR sign-in counter unavailable")
            return JSONResponse({"error": "Sign-in is temporarily unavailable. Please try again in a minute."}, status_code=503)

    if not good:
        # The tried name is not logged: someone may type a password or an e-mail address into it.
        # A wrong code counts toward the lock-out exactly like a wrong password.
        log.warning("HR sign-in failed")
        try:
            throttle.fail(throttle_key(user))
        except Exception:
            log.exception("HR sign-in counter unavailable")
        return JSONResponse({"error": "Wrong user name, password or code."}, status_code=401)

    try:
        throttle.clear(throttle_key(user))
    except Exception:
        log.exception("HR sign-in counter unavailable")

    jsonlog.set_hr_user(user)
    log.info("HR sign-in")
    response = JSONResponse({"ok": True})
    response.headers["Set-Cookie"] = hr_login.cookie_header(hr_login.make_session(user, SESSION_SECRET), COOKIE_SECURE)
    response.headers["Cache-Control"] = "no-store"
    return response


async def logout(request: Request):
    log.info("HR sign-out")
    response = JSONResponse({"ok": True})
    response.headers["Set-Cookie"] = hr_login.cookie_header("", COOKIE_SECURE)
    return response


LOGIN_PAGE = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex">
<title>HR Review Portal: sign in</title>
<!-- __THEME_HEAD__ -->
<style>
  :root { --bg: #f5f6f8; --card: #fff; --ink: #1a1d23; --muted: #5b6270; --line: #dfe3ea; --accent: #4f46e5; --error: #b42318; }
  :root[data-theme="dark"] { --bg: #13151a; --card: #1c1f26; --ink: #eef0f4; --muted: #9aa2b1; --line: #2c313b; --accent: #818cf8; --error: #f97066; }
  html, body { height: 100%; margin: 0; }
  body { display: flex; align-items: center; justify-content: center; padding: 16px; background: var(--bg); color: var(--ink); font: 16px/1.5 system-ui, -apple-system, "Segoe UI", Roboto, sans-serif; }
  form { width: 100%; max-width: 360px; background: var(--card); border: 1px solid var(--line); border-radius: 12px; padding: 28px 24px; display: flex; flex-direction: column; gap: 14px; }
  .logo { display: block; align-self: center; height: 60px; width: auto; background: #fff; border-radius: 10px; padding: 4px 10px; box-sizing: border-box; }
  h1 { margin: 0; font-size: 20px; }
  p { margin: 0; color: var(--muted); font-size: 14px; }
  label { display: flex; flex-direction: column; gap: 4px; font-size: 14px; font-weight: 600; }
  input { font: inherit; padding: 10px 12px; border-radius: 8px; border: 1px solid var(--line); background: var(--bg); color: var(--ink); }
  button { font: inherit; font-weight: 600; padding: 10px 12px; border: 0; border-radius: 8px; background: var(--accent); color: #fff; cursor: pointer; }
  button:disabled { opacity: .6; cursor: default; }
  #error { color: var(--error); font-size: 14px; min-height: 1.2em; }
  /* __THEME_CSS__ */
</style>
</head>
<body>
<form id="form" autocomplete="on">
  <img class="logo" src="/assets/vendor/intensity-logo-v1.png" width="181" height="60" alt="Intensity: You First">
  <h1>HR Review Portal</h1>
  <p>Sign in to review onboarding applications. Enter the 6-digit code from your authenticator app.</p>
  <label>User name <input name="user" id="user" autocomplete="username" required autofocus></label>
  <label>Password <input name="password" id="password" type="password" autocomplete="current-password" required></label>
  <label>Authenticator code <input name="code" id="code" inputmode="numeric" autocomplete="one-time-code" maxlength="8" placeholder="6 digits"></label>
  <div id="error" role="alert"></div>
  <button id="go" type="submit">Sign in</button>
</form>
<script>
// Behind CloudFront's origin access control a POST must carry the SHA-256 of its body in x-amz-content-sha256
async function postJson(url, payload) {
  const body = JSON.stringify(payload);
  const headers = { "Content-Type": "application/json" };
  if (window.crypto && crypto.subtle) {
    const digest = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(body));
    headers["x-amz-content-sha256"] = [...new Uint8Array(digest)].map((b) => b.toString(16).padStart(2, "0")).join("");
  }
  return fetch(url, { method: "POST", headers, body });
}
document.getElementById("form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const error = document.getElementById("error"), button = document.getElementById("go");
  error.textContent = "";
  button.disabled = true;
  button.classList.add("action-button", "is-busy");
  button.innerHTML = '<span class="action-spinner" aria-hidden="true"></span>Signing in…';
  try {
    const response = await postJson("/login", { user: document.getElementById("user").value, password: document.getElementById("password").value, code: document.getElementById("code").value });
    if (response.ok) { location.href = "/"; return; }
    const data = await response.json().catch(() => ({}));
    error.textContent = data.error || "Could not sign in.";
  } catch {
    error.textContent = "Could not reach the server. Please try again.";
  }
  button.disabled = false;
  button.classList.remove("is-busy");
  button.textContent = "Sign in";
});
</script>
</body>
</html>
"""


async def health(request: Request):
    return JSONResponse({"ok": True})


# The pages' CSS and JavaScript are files of our own (compiled once, see assets.py): no inline code, no CDN
ASSETS = assets.AssetSet("hr", {
    "hr": lambda: theme.inject(PAGE),
    "login": lambda: theme.inject(LOGIN_PAGE),
})
ASSETS.tokens = lambda: {"__AUTH_ON__": "true" if AUTH_ON else "false", "__HR_ASSISTANT_URL__": json.dumps(HR_ASSISTANT_URL)}

app = Starlette(
    routes=[
        *ASSETS.routes(),
        Route("/", index),
        Route("/health", health),
        Route("/login", login_page),
        Route("/login", login, methods=["POST"]),
        Route("/logout", logout, methods=["POST"]),
        Route("/api/employees", employees),
        Route("/api/employees/{employee_id}", employee_detail),
        Route("/api/employees/{employee_id}/documents/{document}", employee_document),
        Route("/api/employees/{employee_id}/photo", employee_photo),
        Route("/api/employees/{employee_id}/status", update_status, methods=["POST"]),
        Route("/api/employees/{employee_id}/flags", request_changes, methods=["POST"]),
        Route("/api/employees/{employee_id}/flag-dismissals", dismiss_agent_flag, methods=["POST"]),
        Route("/api/employees/{employee_id}/verification", save_verification, methods=["POST"]),
        Route("/api/employees/{employee_id}/work-details", save_work_details, methods=["POST"]),
        Route("/api/work-details/options", work_details_options),
    ],
    middleware=[Middleware(SecurityHeaders, portal="hr"), Middleware(AllowedHosts), Middleware(HrOriginGuard),
                Middleware(HrIpGuard), Middleware(SessionAuth), Middleware(GZipMiddleware, minimum_size=1024)],
)


if __name__ == "__main__":
    print(f"HR Review Portal running at http://localhost:{PORT}")
    # access_log off: the employee's edit link carries a secret token in the URL
    uvicorn.run(app, host=HOST, port=PORT, access_log=False)
