"""Work details HR sets for a new or existing employee: the real employee ID, department, designation and "Report to" (manager_id).

They are saved in the same employees table row the portal already writes (employees/<id>.parquet, the same columns and types), so Athena
and the HR assistant read them with no other change (that table only ever holds approved employees - see storage.save_record). HR only
(the HR portal is behind its sign-in); employees never see or send these.

The employee ID is special: it is the record's own storage key, not just another column. HR's "Update" button (hr_portal.py's
save_work_details) applies a changed Employee ID right away, for a pending application exactly as for an approved one: the next
free one is claimed (or, if HR typed her own, that one, once checked free) and rename_employee_id below moves everything - the
application, its documents, its own HR table rows and any other employee's "Report to" that pointed at the old ID - onto the new
key. Safe order throughout: copy and check first, only then retire the old key (as a forwarding marker, so the employee's private
link keeps working - see employee_portal.load_application); anything going wrong after the copy undoes itself and leaves the old
ID exactly as it was. update_status (Approve/Reject/Pending) goes through the very same path when work details come with the
decision.

Checks before saving: the employee ID (if final) is not already used by someone else and is IGTPL + digits, the department is one that
exists, the designation is short plain text, the manager exists, nobody reports to themselves, and the change makes no reporting loop.
Every change is recorded with who, when, and the old and new values: in the record (work_details_history) and as one line in the
portal's JSON log.
"""

import datetime
import logging
import re

from hr_onboarding import jsonlog, storage

log = logging.getLogger(__name__)

FIELDS = ("employee_id", "department", "designation", "manager_id")
# New IDs are IGTPL001, IGTPL002, ... (more digits once past 999)
EMPLOYEE_ID_PREFIX = "IGTPL"
EMPLOYEE_ID_FORMAT = re.compile(rf"{EMPLOYEE_ID_PREFIX}\d{{3,}}")
# The Department field is a closed list (problems() below refuses anything not in it), so unlike designation it needs its own
# starting set - otherwise the very first department (e.g. "Data & AI") could never be chosen: nobody would have it yet to seed it.
DEPARTMENT_SUGGESTIONS = ("Data & AI", "Engineering", "HR", "Finance", "Sales", "Marketing", "Operations", "IT")
DESIGNATION_SUGGESTIONS = ("AI Manager", "AI/ML Lead", "AI Developer", "AI Cloud Engineer", "Data Scientist", "Data Analyst", "Software Engineer",
                           "QA Engineer", "HR Executive", "Accountant", "Sales Executive")
EMPLOYEE_ID = re.compile(r"[A-Z0-9_-]{2,20}")  # loose: any existing employee id, for "Report to"
DESIGNATION = re.compile(r"[A-Za-z0-9 &/().,'+-]{2,80}")


def directory(store) -> list[dict]:
    """Every APPROVED employee (this table is only ever synced after Approve - see storage.save_record):
    id, name, designation, department, manager_id (the dropdowns and the checks)."""

    columns = ["employee_id", "full_name", "designation", "department", "manager_id"]
    rows = store.read_table("employees", columns)

    return [{c: (str(r.get(c) or "").strip()) for c in columns} for r in rows if r.get("employee_id")]


def options(store) -> dict:
    people = directory(store)

    return {
        "departments": sorted(set(DEPARTMENT_SUGGESTIONS) | {p["department"] for p in people if p["department"]}),
        "designations": sorted(set(DESIGNATION_SUGGESTIONS) | {p["designation"] for p in people if p["designation"]}),
        "employees": sorted(({"employee_id": p["employee_id"], "name": p["full_name"], "designation": p["designation"]} for p in people),
                            key=lambda p: (p["name"].lower(), p["employee_id"])),
        "suggested_employee_id": peek_next_employee_id(store),
    }


def problems(employee_id: str, details: dict, people: list[dict]) -> list[str]:
    """Why these work details cannot be saved (empty: they can)."""

    out = []
    by_id = {p["employee_id"].upper(): p for p in people}
    departments = set(DEPARTMENT_SUGGESTIONS) | {p["department"] for p in people if p["department"]}
    candidate_id = str(details.get("employee_id") or "").strip().upper()
    department = str(details.get("department") or "").strip()
    designation = str(details.get("designation") or "").strip()
    manager = str(details.get("manager_id") or "").strip().upper()
    me = str(employee_id or "").upper()

    if candidate_id:
        if not EMPLOYEE_ID_FORMAT.fullmatch(candidate_id):
            out.append(f"The employee ID must be {EMPLOYEE_ID_PREFIX} followed by digits, for example {EMPLOYEE_ID_PREFIX}007.")
        else:
            clash = next((p for p in people if p["employee_id"].upper() != me and p["employee_id"].upper() == candidate_id), None)
            if clash:
                out.append(f"Employee ID '{candidate_id}' is already used by {clash['full_name'] or clash['employee_id']}.")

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
        "employee_id": str(details.get("employee_id") or "").strip().upper(),
        "department": str(details.get("department") or "").strip(),
        "designation": " ".join(str(details.get("designation") or "").split()),
        "manager_id": str(details.get("manager_id") or "").strip().upper(),
    }


def _id_counter_args():
    pattern = re.compile(rf"{EMPLOYEE_ID_PREFIX}(\d+)")

    def numbers(ids):
        return [int(match.group(1)) for employee_id in ids if (match := pattern.fullmatch(employee_id))]

    return (lambda number: f"{EMPLOYEE_ID_PREFIX}{number:03d}"), numbers


def peek_next_employee_id(store) -> str:
    """The employee ID that would be claimed next, as a suggestion only - nothing is reserved."""

    make_id, numbers = _id_counter_args()
    return store.peek_next_id(make_id, numbers)


def claim_employee_id(store) -> str:
    """Actually claim the next free employee ID from the shared counter (atomic; see storage.claim_id)."""

    make_id, numbers = _id_counter_args()
    return store.claim_id(make_id, numbers)


def finalize_employee_id(store, candidate: str) -> str:
    """Turn a suggested or HR-typed employee ID into a claimed, final one - called whenever HR saves
    a changed Employee ID (Update), whatever the application's status, and also when one comes with
    an Approve/Reject/Pending decision.

    If `candidate` is still today's suggestion, the next number is claimed from the shared counter
    (claim_employee_id: atomic, and skips ahead on its own if that exact number was taken meanwhile,
    so it never burns a number for nothing). Otherwise HR typed their own value: it is used exactly as
    typed, and the counter is left untouched - but only if nothing is saved there already.
    """

    candidate = (candidate or "").strip().upper()

    if not candidate:
        raise ValueError("Assign an Employee ID before approving.")

    if candidate == peek_next_employee_id(store):
        return claim_employee_id(store)

    if not EMPLOYEE_ID_FORMAT.fullmatch(candidate):
        raise ValueError(f"The employee ID must be {EMPLOYEE_ID_PREFIX} followed by digits, for example {EMPLOYEE_ID_PREFIX}007.")

    if store.get_json("submission", candidate) is not None:
        raise ValueError(f"Employee ID '{candidate}' is already in use.")

    return candidate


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
    jsonlog.set_employee(storage.record_key(record))
    # Work details are not personal data: department, title and an employee id. They are logged in full, as the change record.
    log.info("HR changed work details: %s", "; ".join(f"{c['field']} '{c['old']}' -> '{c['new']}'" for c in changes))

    return changes


def rename_employee_id(store, record: dict, new_id: str) -> list[str]:
    """Move `record`'s employee from its current key to new_id, everywhere: the application
    (submission, form, documents - store.copy_application), this employee's own rows in every HR
    table, and the "Report to" of any other employee who pointed at the old ID.

    Safe order: copy_application already checked new_id was free and copied + verified everything,
    touching nothing at the old key. From here, record is saved at new_id (which also regenerates its
    HR table rows from the record's own data - correct either way, first assignment or correction),
    the old key's now-orphaned HR table rows are removed, and other employees' Report to is updated.
    If any of that fails, new_id is wiped back out and the old key is left exactly as it was - nothing
    at the old key is retired until every one of these has succeeded. Raises on failure.

    Returns the ids of the other employees whose Report to was updated.
    """

    old_id = storage.record_key(record)
    had_real_id = storage.has_employee_id(record)

    store.copy_application(old_id, new_id)

    try:
        record["employee_id"] = new_id
        storage.save_record(record)

        for table, schema in storage.TABLE_SCHEMAS.items():
            columns = [name for name, _ in schema]
            if store.read_rows(table, columns, old_id):
                store.write_rows(table, columns, old_id, [])

        columns = [name for name, _ in storage.TABLE_SCHEMAS["employees"]]
        moved_others = []

        for person in directory(store):
            if person["employee_id"].upper() in (new_id.upper(), old_id.upper()):
                continue
            if person["manager_id"].upper() != old_id.upper():
                continue
            existing = next(iter(store.read_rows("employees", columns, person["employee_id"])), None)
            if existing:
                store.write_rows("employees", columns, person["employee_id"], [{**existing, "manager_id": new_id}])
                moved_others.append(person["employee_id"])
    except Exception:
        if had_real_id:
            record["employee_id"] = old_id
        else:
            record.pop("employee_id", None)
        try:
            store.delete_application(new_id)
            for table, schema in storage.TABLE_SCHEMAS.items():
                columns = [name for name, _ in schema]
                if store.read_rows(table, columns, new_id):
                    store.write_rows(table, columns, new_id, [])
        except Exception:
            log.error("Rollback itself failed while undoing a rename from %s to %s", old_id, new_id)
        raise

    store.tombstone_application(old_id, new_id)
    jsonlog.set_employee(new_id)
    # No personal data: the two ids, who did it, and (a count only) how many other reporting lines moved.
    log.info("HR renamed the employee from %s to %s (%d other Report to updated)", old_id, new_id, len(moved_others))

    return moved_others
