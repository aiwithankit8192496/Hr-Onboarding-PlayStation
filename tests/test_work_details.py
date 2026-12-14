"""Work details HR sets (the real employee ID, department, designation, Report to): the checks, the ID
suggestion/claim/finalize flow, the change record, and that they land in the employees row in the same
columns. No AWS: a fake store."""

import datetime
import logging

import pytest

from hr_onboarding import hr_tables, jsonlog, work_details

PEOPLE = [
    {"employee_id": "EMP001", "full_name": "Aarav Banerjee", "designation": "Chief Executive Officer", "department": "Leadership", "manager_id": ""},
    {"employee_id": "EMP026", "full_name": "Lakshmi Sinha", "designation": "Head of Data & AI", "department": "Data & AI", "manager_id": "EMP001"},
    {"employee_id": "EMP027", "full_name": "Nikhil Verma", "designation": "AI/ML Lead", "department": "Data & AI", "manager_id": "EMP026"},
    {"employee_id": "IGTPL005", "full_name": "New Joiner", "designation": "", "department": "", "manager_id": ""},
    {"employee_id": "IGTPL010", "full_name": "Priya Shah", "designation": "AI Developer", "department": "Data & AI", "manager_id": "EMP026"},
]


class Store:
    """A fake "employees" table (PEOPLE) plus a fake submissions store (`submissions`), for the
    suggestion/claim/finalize flow - no AWS, no real counter."""

    def __init__(self, submissions=None):
        self.submissions = dict(submissions or {})

    def read_table(self, table, columns):
        assert table == "employees"
        return [dict(p) for p in PEOPLE]

    def list_ids(self):
        return [p["employee_id"] for p in PEOPLE] + list(self.submissions)

    def claim_id(self, make_id, numbers):
        return make_id(max(numbers(self.list_ids()), default=0) + 1)

    def peek_next_id(self, make_id, numbers):
        return make_id(max(numbers(self.list_ids()), default=0) + 1)

    def get_json(self, kind, key):
        return self.submissions.get(key) if kind == "submission" else None


def test_the_dropdowns():
    out = work_details.options(Store())

    assert {"Data & AI", "Leadership", "Engineering", "HR"} <= set(out["departments"])  # standard suggestions, even unused ones
    assert {"AI Manager", "AI/ML Lead", "AI Developer"} <= set(out["designations"])
    assert {"employee_id": "EMP027", "name": "Nikhil Verma", "designation": "AI/ML Lead"} in out["employees"]
    assert out["suggested_employee_id"] == "IGTPL011"  # one past the highest IGTPL number in PEOPLE


def test_a_department_nobody_has_yet_can_still_be_chosen():
    # Data & AI is a standard suggestion, so HR can assign it to the very first person even though
    # nobody in PEOPLE has it yet (the closed list would otherwise never admit a department's first use).
    assert work_details.problems("IGTPL005", {"department": "Data & AI"}, [
        {"employee_id": "IGTPL005", "full_name": "New Joiner", "designation": "", "department": "", "manager_id": ""},
    ]) == []


def test_good_details_pass():
    assert work_details.problems("IGTPL005", {"department": "Data & AI", "designation": "AI Developer", "manager_id": "emp027"}, PEOPLE) == []


def test_a_good_employee_id_passes():
    assert work_details.problems("IGTPL005", {"employee_id": "IGTPL011"}, PEOPLE) == []


def test_an_employee_id_already_used_by_someone_else_is_refused():
    problems = work_details.problems("IGTPL005", {"employee_id": "IGTPL010"}, PEOPLE)
    assert any("IGTPL010" in p and "Priya Shah" in p for p in problems)


def test_an_employee_id_already_used_by_someone_else_is_refused_case_insensitively():
    assert any("Priya Shah" in p for p in work_details.problems("IGTPL005", {"employee_id": "igtpl010"}, PEOPLE))


def test_keeping_your_own_employee_id_is_not_a_clash():
    assert work_details.problems("IGTPL010", {"employee_id": "IGTPL010", "designation": "AI Developer"}, PEOPLE) == []


@pytest.mark.parametrize("details,message", [
    ({"manager_id": "EMP999"}, "choose an existing employee"),
    ({"manager_id": "IGTPL005"}, "can't report to themselves"),
    ({"department": "Space"}, "department from the list"),
    ({"designation": "<script>"}, "designation must be"),
    ({"employee_id": "no spaces here"}, "employee id must be"),
    ({"employee_id": "IGTPL5"}, "employee id must be"),      # too few digits
    ({"employee_id": "ACME007"}, "employee id must be"),     # wrong prefix
])
def test_bad_details_are_refused(details, message):
    assert any(message in p.lower() for p in work_details.problems("IGTPL005", details, PEOPLE))


def test_a_reporting_loop_is_refused():
    # Making the Head report to the AI/ML Lead (who reports to the Head) would be a loop.
    assert any("loop" in p for p in work_details.problems("EMP026", {"manager_id": "EMP027"}, PEOPLE))


def test_every_change_is_recorded_with_who_when_old_and_new(caplog):
    caplog.set_level(logging.INFO, logger="hr_onboarding.work_details")
    jsonlog.set_hr_user("hr.admin")
    record = {"employee_id": "IGTPL005"}
    when = datetime.datetime(2026, 12, 6, 15, 0)

    changes = work_details.apply(
        record, {"employee_id": " igtpl011 ", "department": "Data & AI", "designation": " AI  Developer ", "manager_id": "emp027"}, when,
    )

    assert changes == [{"field": "employee_id", "old": "", "new": "IGTPL011"}, {"field": "department", "old": "", "new": "Data & AI"},
                       {"field": "designation", "old": "", "new": "AI Developer"}, {"field": "manager_id", "old": "", "new": "EMP027"}]
    assert record["work_details"]["updated_by"] == "hr.admin" and record["work_details_history"][0]["time"] == when.isoformat()
    assert "manager_id '' -> 'EMP027'" in caplog.text

    assert work_details.apply(
        record, {"employee_id": "IGTPL011", "department": "Data & AI", "designation": "AI Developer", "manager_id": "EMP027"}, when,
    ) == []      # no change, no new entry
    assert len(record["work_details_history"]) == 1


# ---------------------------------------------------------------- the suggestion/claim/finalize flow

def test_peek_never_claims_anything():
    store = Store()
    assert work_details.peek_next_employee_id(store) == "IGTPL011"
    assert work_details.peek_next_employee_id(store) == "IGTPL011"  # unchanged: nothing was reserved


def test_claim_advances_past_the_suggestion():
    store = Store()
    assert work_details.claim_employee_id(store) == "IGTPL011"
    # Local's claim_id has no side effect of its own (the real reservation is the caller's rename +
    # save), so this fake store needs the claimed id added to see the next one move on
    store.submissions["IGTPL011"] = {}
    assert work_details.peek_next_employee_id(store) == "IGTPL012"


def test_finalize_keeps_the_suggestion_without_asking_hr_to_retype_it():
    store = Store()
    assert work_details.finalize_employee_id(store, "IGTPL011") == "IGTPL011"


def test_finalize_accepts_a_custom_id_not_already_in_use():
    store = Store()
    assert work_details.finalize_employee_id(store, "IGTPL050") == "IGTPL050"


def test_finalize_refuses_a_custom_id_already_in_use():
    store = Store({"IGTPL050": {"personal_information": {"name": "Someone Else"}}})
    with pytest.raises(ValueError, match="already in use"):
        work_details.finalize_employee_id(store, "IGTPL050")


def test_finalize_refuses_a_badly_formatted_custom_id():
    store = Store()
    with pytest.raises(ValueError, match="must be"):
        work_details.finalize_employee_id(store, "NOT-AN-ID")


def test_finalize_refuses_an_empty_candidate():
    store = Store()
    with pytest.raises(ValueError, match="Assign an Employee ID"):
        work_details.finalize_employee_id(store, "")


# ---------------------------------------------------------------- the details land in the employees row

def test_the_details_go_into_the_same_employees_columns():
    record = {"employee_id": "IGTPL005", "personal_information": {"name": "New Joiner"}, "application_status": "Approved",
              "policies": {"designation": "Trainee"},
              "work_details": {"employee_id": "IGTPL005", "department": "Data & AI", "designation": "AI Developer", "manager_id": "EMP027"}}
    row = hr_tables.build_rows(record)["employees"][0][0]

    assert (row["department"], row["designation"], row["manager_id"]) == ("Data & AI", "AI Developer", "EMP027")
    assert set(row) <= {name for name, _ in __import__("hr_onboarding.storage", fromlist=["TABLE_SCHEMAS"]).TABLE_SCHEMAS["employees"]}


def test_without_work_details_the_columns_hr_set_elsewhere_are_kept():
    row = hr_tables.build_rows({"employee_id": "IGTPL005", "personal_information": {"name": "X"}})["employees"][0][0]

    assert "department" not in row and "manager_id" not in row


# ---------------------------------------------------------------- a re-save keeps the work details already in the employees row
class TableStore:
    """Holds one employees row; records what is written. Every other table starts empty."""

    def __init__(self, existing):
        self.existing, self.written = existing, {}

    def has_left(self, employee_id):
        return False

    def read_rows(self, table, columns, employee_id):
        return [dict(self.existing)] if table == "employees" and self.existing else []

    def write_rows(self, table, columns, employee_id, rows):
        self.written[table] = rows


SET_IN_DATA = {"employee_id": "IGTPL003", "full_name": "Ankit Kumar",
               "designation": "AI Cloud Engineer", "department": "Data & AI", "manager_id": "EMP027"}
FORM = {"employee_id": "IGTPL003", "personal_information": {"name": "Ankit Kumar"}, "application_status": "Approved", "policies": {"designation": "AI ENGINEER"}}


def employees_row(store):
    return store.written["employees"][0]


def test_a_resave_keeps_designation_department_and_manager_already_in_the_data():
    store = TableStore(SET_IN_DATA)
    hr_tables.sync_tables(store, dict(FORM))

    row = employees_row(store)
    assert (row["designation"], row["department"], row["manager_id"]) == ("AI Cloud Engineer", "Data & AI", "EMP027")


def test_work_details_set_by_hr_still_change_them():
    store = TableStore(SET_IN_DATA)
    hr_tables.sync_tables(store, {**FORM, "work_details": {"department": "Data & AI", "designation": "AI Developer", "manager_id": "EMP026"}})

    row = employees_row(store)
    assert (row["designation"], row["manager_id"]) == ("AI Developer", "EMP026")


def test_changing_only_report_to_still_updates_the_employees_row():
    store = TableStore(SET_IN_DATA)
    hr_tables.sync_tables(store, {**FORM, "work_details": {**SET_IN_DATA, "manager_id": "EMP001"}})

    assert employees_row(store)["manager_id"] == "EMP001"
    # Everything else HR had already set stays exactly as it was.
    assert employees_row(store)["department"] == "Data & AI"


def test_changing_only_department_still_updates_the_employees_row():
    store = TableStore(SET_IN_DATA)
    hr_tables.sync_tables(store, {**FORM, "work_details": {**SET_IN_DATA, "department": "Engineering"}})

    assert employees_row(store)["department"] == "Engineering"
    assert employees_row(store)["manager_id"] == "EMP027"


def test_a_new_joiner_gets_the_forms_designation():
    store = TableStore({})
    hr_tables.sync_tables(store, dict(FORM))

    assert employees_row(store)["designation"] == "AI ENGINEER" and employees_row(store)["manager_id"] in ("", None)


def test_other_columns_still_follow_the_record():
    store = TableStore({**SET_IN_DATA, "employment_status": "Onboarding"})
    hr_tables.sync_tables(store, dict(FORM))

    assert employees_row(store)["employment_status"] == "Approved - Joining"


def test_clearing_a_field_in_work_details_actually_clears_it():
    # Once HR's Work details box has a value for this employee, a re-save must not bring the
    # old designation back just because the employee was already set up with one.
    store = TableStore(SET_IN_DATA)
    hr_tables.sync_tables(store, {**FORM, "work_details": {"department": "Data & AI", "designation": "", "manager_id": "EMP026"}})

    row = employees_row(store)
    assert row["designation"] in ("", None)
    assert (row["department"], row["manager_id"]) == ("Data & AI", "EMP026")


def test_sync_tables_does_nothing_without_a_real_employee_id():
    store = TableStore({})
    hr_tables.sync_tables(store, {"application_id": "APP-ABCDEFGHIJ", "personal_information": {"name": "New Joiner"}})

    assert store.written == {}
