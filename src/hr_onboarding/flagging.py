"""
Flags: what the AI agent could not match, and what HR does with it.

  1. mask_sensitive    PAN, Aadhaar and bank numbers are hidden in anything written to or sent to the employee
  2. agent_drafts      the AI checks that did not match become DRAFT flags (nothing is sent to anyone)
  3. dismiss           HR removes an AI flag and says why; who, when and which check are kept

Only HR's "Send back" (hr_portal.request_changes) sends anything to the employee.
"""

import datetime
import hashlib
import re
import secrets

from hr_onboarding import bank_details as bank

PAN = re.compile(r"\b([A-Za-z]{5})\d{4}([A-Za-z])\b")
AADHAAR = re.compile(r"(?<!\d)\d{4}[ -]?\d{4}[ -]?(\d{4})(?!\d)")
ACCOUNT = re.compile(r"(?<!\d)\d{9,18}(?!\d)")

MIN_REASON, MAX_REASON = 3, 300


def mask_sensitive(text):
    """EMCPK9480G -> EMCPK****G, 1234 5678 9012 -> XXXX XXXX 9012, 50100123456789 -> XXXXXXXXXX6789."""

    text = PAN.sub(lambda m: f"{m.group(1)}****{m.group(2)}", str(text or ""))
    text = AADHAAR.sub(lambda m: f"XXXX XXXX {m.group(1)}", text)
    return ACCOUNT.sub(lambda m: "X" * (len(m.group()) - 4) + m.group()[-4:], text)


def payslip_key(record):
    """Which uploaded payslip a "Payslip ..." check was read from (the first one, if any)."""

    shown = record.get("documents") or {}
    return next((f"payslip_{n}" for n in range(1, bank.PAYSLIP_COUNT + 1) if f"payslip_{n}" in shown), "payslip_1")


def target(check_name, record):
    """The field or document of the review that a check belongs to: (key, label)."""

    if check_name == "Account holder name":
        return "bank.account_holder", "Account Holder"
    if check_name.startswith("Payslip"):
        key = payslip_key(record)
        return key, bank.DOCUMENTS[key][0]
    if check_name == "Relieving letter organisation":
        return "organisation", "Organisation"
    if check_name.startswith("Relieving letter"):
        return "relieving_letter", "Relieving Letter"
    if check_name.startswith("Last working"):
        return "period_to", "Period To"
    return check_name, check_name


def document_of(check_name, record):
    """The uploaded document a check's "document" value was actually read from: (key, label).

    Unlike target(), this never remaps to a form field: every check here comes from reading
    the bank proof, a payslip or the relieving letter, and the note should name that document.
    """

    if check_name == "Account holder name":
        return "bank_proof", bank.DOCUMENTS["bank_proof"][0]
    if check_name.startswith("Payslip"):
        key = payslip_key(record)
        return key, bank.DOCUMENTS[key][0]
    return "relieving_letter", bank.DOCUMENTS["relieving_letter"][0]


def fingerprint(item):
    """The same finding (check and both values) always gives the same fingerprint."""

    text = "|".join(str(item.get(name) or "").strip().lower() for name in ("check", "document", "expected"))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def describe(item, record):
    """What is wrong, naming the actual document (with its file name, when uploaded) and, when a
    value was expected, where that expected value came from (the form, PAN, Aadhaar, ...)."""

    key, label = document_of(item["check"], record)
    filename = (record.get("documents") or {}).get(key)
    doc = f"{label} ({filename})" if filename else label
    check = item["check"][0].lower() + item["check"][1:]

    if item["status"] == "mismatch":
        return f'{doc}: {check} shows "{item["document"]}" but "{item["expected"]}" was expected (from {item["source"]}).'
    if item["document"] and not item["expected"]:
        return f'{doc}: {check} shows "{item["document"]}" but nothing was entered for {item["source"]}.'
    return f'{doc}: {check} could not be found on the document.'


def checks_of(record):
    """The stored AI checks, compared again with today's rules (see bank_details.recheck)."""

    return bank.recheck(((record.get("bank_details") or {}).get("verification")) or [])


def agent_drafts(record):
    """Draft flags for the checks that really differ, one per field or document, in a fixed order.

    The same record always gives the same drafts, so opening an application twice cannot make
    the same flag twice. Nothing is left out silently: a finding is skipped only when HR already has
    an open flag on that item, or HR removed this exact finding (same check, same values).
    """

    open_keys = {flag["key"] for flag in record.get("flags", []) if flag.get("status") == "open"}
    removed = {
        check.get("fingerprint")
        for entry in record.get("dismissed_ai_flags", []) for check in entry.get("checks", [])
    }
    drafts = {}

    for item in checks_of(record):
        if item["status"] == "match" or fingerprint(item) in removed:
            continue
        key, label = target(item["check"], record)
        if key in open_keys:
            continue
        draft = drafts.setdefault(key, {"key": key, "label": label, "items": []})
        draft["items"].append(item)

    return [
        {
            "key": draft["key"],
            "label": draft["label"],
            "note": mask_sensitive(" ".join(describe(item, record) for item in draft["items"])),
            "checks": [item["check"] for item in draft["items"]],
        }
        for draft in drafts.values()
    ]


def dismiss(record, key, reason, user):
    """Remove the AI flag on `key`, keeping the reason, who, when and which checks. Returns the saved
    entry, or an error text. The checks come from the record, never from the browser."""

    reason = str(reason or "").strip()

    if not MIN_REASON <= len(reason) <= MAX_REASON:
        return f"Please give a short reason ({MIN_REASON} to {MAX_REASON} characters)."

    raised = next((draft for draft in agent_drafts(record) if draft["key"] == key), None)

    if raised is None:
        return "There is no AI flag on this item to remove."

    items = [item for item in checks_of(record) if item["status"] != "match" and item["check"] in raised["checks"]]
    entry = {
        "id": secrets.token_hex(4),
        "key": key,
        "label": raised["label"],
        "reason": reason,
        "by": user or "local",
        "at": datetime.datetime.now().isoformat(),
        # Values are masked: this log is read to improve the AI checks, it is not a copy of the documents
        "checks": [
            {
                "check": item["check"], "status": item["status"], "source": item.get("source"),
                "document": mask_sensitive(item["document"]), "expected": mask_sensitive(item["expected"]),
                "fingerprint": fingerprint(item),
            }
            for item in items
        ],
    }
    record["dismissed_ai_flags"] = record.get("dismissed_ai_flags", []) + [entry]

    return entry


def masked_flag(flag):
    """A flag as the employee may see it."""

    return {**flag, "label": mask_sensitive(flag.get("label")), "note": mask_sensitive(flag.get("note"))}
