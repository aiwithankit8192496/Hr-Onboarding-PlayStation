"""
Turn an onboarding record into rows of the HR tables in samples/hr_tables
(employees, employee_education, employee_bank_details, employee_sensitive_details) and
keep them in step with the record: called on every save, including HR's decisions and flags.

Not written, because the portal does not collect them: employee_compensation (what the
employee drew before is not their CTC here), employment_details, leave_records, attendance.
Columns the portal does not own (work_email, work_location ...) are left as they are: a resave only overwrites the columns built
below. Department, designation and manager_id ("Report to") are written when HR has set them in the portal (work_details.py).

Only ever called for an approved application (see storage.save_record): the employee_id used as every row's key is the real one
HR assigned at Approve, never the random application reference a submission starts out under.
"""

import datetime
import logging
import re

from hr_onboarding.storage import TABLE_SCHEMAS, has_employee_id


log = logging.getLogger(__name__)


def iso_date(text):
    """DD/MM/YYYY (the form's format) -> date, or None."""

    try:
        return datetime.datetime.strptime(str(text).strip(), "%d/%m/%Y").date()
    except ValueError:
        return None


def employment_status(application_status):
    return {"Approved": "Approved - Joining", "Rejected": "Rejected"}.get(application_status, "Onboarding")


def verification_status(checks):
    statuses = {check.get("status") for check in checks}
    if "mismatch" in statuses:
        return "Mismatch"
    return "Verified" if statuses == {"match"} else "Pending"


# Designation, department and manager_id ("Report to"): once HR's Work details box has a value for this
# employee at all, it wins outright for all three, blanks included (a re-save must not undo a deliberate
# clear). Only while HR has never used the box are these columns left as the employees row already has them.
KEPT_WORK_COLUMNS = ("designation", "department", "manager_id")


def build_rows(record):
    """{table: (rows, replace)}; `replace` means the rows are the employee's whole set."""

    employee_id = record["employee_id"]
    personal = record.get("personal_information", {})
    professional = record.get("professional_details", {})
    emergency = personal.get("emergency_contact", {})
    submitted = (record.get("submitted_at") or "")[:10]

    work_details = record.get("work_details")
    work = {k: work_details.get(k, "") for k in KEPT_WORK_COLUMNS} if work_details else {}
    tables = {
        "employees": ([{
            "employee_id": employee_id,
            "full_name": personal.get("name", ""),
            "designation": record.get("policies", {}).get("designation") or professional.get("last_designation", ""),
            "employment_status": employment_status(record.get("application_status")),
            "date_of_birth": iso_date(personal.get("date_of_birth")),
            "gender": personal.get("gender", ""),
            **work,                         # HR's work details win over what the form said
        }], False),
        "employee_sensitive_details": ([{
            "employee_id": employee_id,
            "personal_email": personal.get("email", ""),
            "personal_phone_placeholder": personal.get("mobile", ""),
            "current_address": record.get("address", {}).get("current_address", ""),
            "pan_placeholder": personal.get("pan_number", ""),
            "aadhaar_placeholder": personal.get("aadhaar_number", ""),
            "emergency_contact_name": emergency.get("name", ""),
            "emergency_contact_phone_placeholder": emergency.get("phone", ""),
            "sensitive_data_note": "Collected through the onboarding portal",
        }], False),
        # One row per qualification (the 10th, the degree, each certification ...)
        "employee_education": ([
            {
                "education_id": f"EDU-{employee_id}-{number}",
                "employee_id": employee_id,
                "highest_qualification": entry.get("Qualification", ""),
                "specialization": entry.get("Major Subject", ""),
                "institution": entry.get("University/Institute", ""),
                "graduation_year": re.sub(r"\D", "", str(entry.get("Year of Passing", ""))) or None,
                "certifications": entry.get("Major Subject", "") if entry.get("Qualification") == "Certification" else "",
            }
            for number, entry in enumerate(record.get("education_details", []), start=1)
        ], True),
    }

    bank = record.get("bank_details")
    if bank:
        tables["employee_bank_details"] = ([{
            "employee_id": employee_id,
            "bank_name": bank.get("bank_name", ""),
            "account_number_placeholder": bank.get("account_number", ""),
            "ifsc_placeholder": bank.get("ifsc", ""),
            "verification_status": verification_status(bank.get("verification", [])),
            "effective_from": submitted,
        }], False)

    return tables


def coerce(kind, value):

    if kind == "string":
        return "" if value is None else str(value)

    if value in (None, ""):
        return None

    if kind == "date":
        if isinstance(value, datetime.date):
            return value
        try:
            return datetime.date.fromisoformat(str(value))
        except ValueError:
            return None

    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def merged_row(table, existing, row, record):
    """The row to write: what is there, overwritten by what the record says, except the work columns that
    are already filled and that HR has never used the Work details box to set (a re-save must not put the
    form's original designation back). Once the box has been used, its values win outright, blanks included."""

    merged = {**existing, **row}

    if table == "employees" and not record.get("work_details"):
        for column in KEPT_WORK_COLUMNS:
            if existing.get(column) not in (None, ""):
                merged[column] = existing[column]

    return merged


def sync_tables(store, record):
    """Write the record's rows into every table it has data for.

    Nothing is written for somebody the HR assistant has moved to the left employees (LEFT_EMP_CHECK=true): a resave must
    not bring them back. The application record itself is not touched. If that cannot be checked, nothing is written either.

    Nothing is written either for an application that has no real employee_id yet (HR has not approved it): storage.save_record
    already skips this call in that case, but this guard also protects a direct caller such as a migration script."""

    if not has_employee_id(record):
        return

    try:
        gone = store.has_left(record["employee_id"])
    except Exception as error:                     # the id and the kind of error only
        log.warning("HR tables not written for %s: could not check the left employees (%s)", record["employee_id"], type(error).__name__)
        return

    if gone:
        log.warning("HR tables not written for %s: marked as left", record["employee_id"])
        return

    for table, (rows, replace) in build_rows(record).items():
        schema = TABLE_SCHEMAS[table]
        columns = [name for name, _ in schema]
        existing = {} if replace or not rows else next(
            iter(store.read_rows(table, columns, record["employee_id"])), {}
        )

        final = [
            {name: coerce(kind, merged_row(table, existing, row, record).get(name)) for name, kind in schema}
            for row in rows
        ]
        store.write_rows(table, columns, record["employee_id"], final)
