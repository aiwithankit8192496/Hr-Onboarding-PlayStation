"""Work details HR sets for a new or existing employee: department, designation and "Report to" (manager_id).

They are saved in the same employees table row the portal already writes (employees/<id>.parquet, the same columns and types), so Athena
and the HR assistant read them with no other change. HR only (the HR portal is behind its sign-in); employees never see or send these.

Checks before saving: the department is one that exists, the designation is short plain text, the manager exists, nobody reports to
themselves, and the change makes no reporting loop. Every change is recorded with who, when, and the old and new values: in the record
(work_details_history) and as one line in the portal's JSON log.
"""

import datetime
import logging
import re

from hr_onboarding import jsonlog

log = logging.getLogger(__name__)

FIELDS = ("department", "designation", "manager_id")
DESIGNATION_SUGGESTIONS = ("AI Manager", "AI/ML Lead", "AI Developer", "AI Cloud Engineer", "Data Scientist", "Data Analyst", "Software Engineer",
                           "QA Engineer", "HR Executive", "Accountant", "Sales Executive")
EMPLOYEE_ID = re.compile(r"[A-Z0-9_-]{2,20}")
DESIGNATION = re.compile(r"[A-Za-z0-9 &/().,'+-]{2,80}")


def directory(store) -> list[dict]:
    """Every employee in the HR data: id, name, designation, department, manager_id (the dropdowns and the checks)."""

    columns = ["employee_id", "full_name", "designation", "department", "manager_id"]
    rows = store.read_table("employees", columns)

    return [{c: (str(r.get(c) or "").strip()) for c in columns} for r in rows if r.get("employee_id")]


def options(store) -> dict:
    people = directory(store)

    return {
        "departments": sorted({p["department"] for p in people if p["department"]}),
        "designations": sorted(set(DESIGNATION_SUGGESTIONS) | {p["designation"] for p in people if p["designation"]}),
        "employees": sorted(({"employee_id": p["employee_id"], "name": p["full_name"], "designation": p["designation"]} for p in people),
                            key=lambda p: (p["name"].lower(), p["employee_id"])),
    }


def problems(employee_id: str, details: dict, people: list[dict]) -> list[str]:
    """Why these work details cannot be saved (empty: they can)."""

    out = []
    by_id = {p["employee_id"].upper(): p for p in people}
    departments = {p["department"] for p in people if p["department"]}
    department = str(details.get("department") or "").strip()
    designation = str(details.get("designation") or "").strip()
    manager = str(details.get("manager_id") or "").strip().upper()
    me = str(employee_id or "").upper()

    if department and department not in departments:
        out.append("Choose a department from the list.")

    if designation and not DESIGNATION.fullmatch(designation):
        out.append("The designation must be 2 to 80 letters, numbers or simple punctuation.")

    if manager:
        if not EMPLOYEE_ID.fullmatch(manager) or manager not in by_id:
            out.append("Report to: choose an existing employee.")
        elif manager == me:
            out.append("An employee can't report to themselves.")
        else:
            seen, current = {me}, manager

            while current:
                if current in seen:
                    out.append("This would make a reporting loop (someone in the chain above reports back to this employee).")
                    break

                seen.add(current)
                current = (by_id.get(current) or {}).get("manager_id", "").upper()

    return out


def clean(details: dict) -> dict:
    return {
        "department": str(details.get("department") or "").strip(),
        "designation": " ".join(str(details.get("designation") or "").split()),
        "manager_id": str(details.get("manager_id") or "").strip().upper(),
    }


def apply(record: dict, details: dict, now: datetime.datetime | None = None) -> list[dict]:
    """Put the details on the record and record the change. Returns the changes [{field, old, new}] (empty: nothing changed)."""

    now = now or datetime.datetime.now()
    new = clean(details)
    old = {f: (record.get("work_details") or {}).get(f, "") for f in FIELDS}
    changes = [{"field": f, "old": old[f], "new": new[f]} for f in FIELDS if old[f] != new[f]]

    if not changes:
        return []

    who = jsonlog.hr_user_var.get() or "hr"
    record["work_details"] = {**new, "updated_at": now.isoformat(), "updated_by": who}
    record.setdefault("work_details_history", []).append({"time": now.isoformat(), "hr_user": who, "changes": changes})
    jsonlog.set_employee(record.get("employee_id"))
    # Work details are not personal data: department, title and an employee id. They are logged in full, as the change record.
    log.info("HR changed work details: %s", "; ".join(f"{c['field']} '{c['old']}' -> '{c['new']}'" for c in changes))

    return changes
