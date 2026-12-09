"""Work details HR sets (department, designation, Report to): the checks, the change record, and that they land in the employees row
in the same columns. No AWS: a fake store."""

import datetime
import logging

import pytest

from hr_onboarding import hr_tables, jsonlog, work_details

PEOPLE = [
    {"employee_id": "EMP001", "full_name": "Aarav Banerjee", "designation": "Chief Executive Officer", "department": "Leadership", "manager_id": ""},
    {"employee_id": "EMP026", "full_name": "Lakshmi Sinha", "designation": "Head of Data & AI", "department": "Data & AI", "manager_id": "EMP001"},
    {"employee_id": "EMP027", "full_name": "Nikhil Verma", "designation": "AI/ML Lead", "department": "Data & AI", "manager_id": "EMP026"},
    {"employee_id": "IGTPL005", "full_name": "New Joiner", "designation": "", "department": "", "manager_id": ""},
]


class Store:
    def read_table(self, table, columns):
        assert table == "employees"
        return [dict(p) for p in PEOPLE]


def test_the_dropdowns():
    out = work_details.options(Store())

    assert out["departments"] == ["Data & AI", "Leadership"]
    assert {"AI Manager", "AI/ML Lead", "AI Developer"} <= set(out["designations"])
    assert {"employee_id": "EMP027", "name": "Nikhil Verma", "designation": "AI/ML Lead"} in out["employees"]


def test_good_details_pass():
    assert work_details.problems("IGTPL005", {"department": "Data & AI", "designation": "AI Developer", "manager_id": "emp027"}, PEOPLE) == []


@pytest.mark.parametrize("details,message", [
    ({"manager_id": "EMP999"}, "choose an existing employee"),
    ({"manager_id": "IGTPL005"}, "can't report to themselves"),
    ({"department": "Space"}, "department from the list"),
    ({"designation": "<script>"}, "designation must be"),
])
def test_bad_details_are_refused(details, message):
    assert any(message in p for p in work_details.problems("IGTPL005", details, PEOPLE))


def test_a_reporting_loop_is_refused():
    # Making the Head report to the AI/ML Lead (who reports to the Head) would be a loop.
    assert any("loop" in p for p in work_details.problems("EMP026", {"manager_id": "EMP027"}, PEOPLE))


def test_every_change_is_recorded_with_who_when_old_and_new(caplog):
    caplog.set_level(logging.INFO, logger="hr_onboarding.work_details")
    jsonlog.set_hr_user("hr.admin")
    record = {"employee_id": "IGTPL005"}
    when = datetime.datetime(2026, 12, 6, 15, 0)

    changes = work_details.apply(record, {"department": "Data & AI", "designation": " AI  Developer ", "manager_id": "emp027"}, when)

    assert changes == [{"field": "department", "old": "", "new": "Data & AI"}, {"field": "designation", "old": "", "new": "AI Developer"},
                       {"field": "manager_id", "old": "", "new": "EMP027"}]
    assert record["work_details"]["updated_by"] == "hr.admin" and record["work_details_history"][0]["time"] == when.isoformat()
    assert "manager_id '' -> 'EMP027'" in caplog.text

    assert work_details.apply(record, {"department": "Data & AI", "designation": "AI Developer", "manager_id": "EMP027"}, when) == []      # no change, no new entry
    assert len(record["work_details_history"]) == 1


def test_the_details_go_into_the_same_employees_columns():
    record = {"employee_id": "IGTPL005", "personal_information": {"name": "New Joiner"}, "application_status": "Approved",
              "policies": {"designation": "Trainee"}, "work_details": {"department": "Data & AI", "designation": "AI Developer", "manager_id": "EMP027"}}
    row = hr_tables.build_rows(record)["employees"][0][0]

    assert (row["department"], row["designation"], row["manager_id"]) == ("Data & AI", "AI Developer", "EMP027")
    assert set(row) <= {name for name, _ in __import__("hr_onboarding.storage", fromlist=["TABLE_SCHEMAS"]).TABLE_SCHEMAS["employees"]}


def test_without_work_details_the_columns_hr_set_elsewhere_are_kept():
    row = hr_tables.build_rows({"employee_id": "IGTPL005", "personal_information": {"name": "X"}})["employees"][0][0]

    assert "department" not in row and "manager_id" not in row          # sync_tables then keeps what the row already holds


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


SET_IN_DATA = {"employee_id": "IGTPL003", "full_name": "Ankit Kumar", "designation": "AI Cloud Engineer", "department": "Data & AI", "manager_id": "EMP027"}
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
