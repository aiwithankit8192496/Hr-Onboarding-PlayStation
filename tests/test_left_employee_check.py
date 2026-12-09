"""A person the HR assistant moved to the former employees is not written back into the HR tables. Fake S3 only."""

import json

import pytest

from hr_onboarding import hr_tables, storage

RECORD = {"employee_id": "IGTPL001", "application_status": "Approved", "personal_information": {"name": "Test Person"}}
LOCK = "hr/_state/move.lock"


class Store(storage.S3Store):
    def __init__(self, keys=(), lock=None, broken=False):
        self.keys, self.lock, self.broken, self.written, self.asked = list(keys), lock, broken, [], set()

    def _list(self, prefix, bucket=None, **options):
        self.asked.add(bucket)

        if self.broken:
            raise PermissionError("denied")

        keys = self.keys + ([LOCK] if self.lock else [])
        yield {"Contents": [{"Key": k} for k in keys if k.startswith(prefix)]}

    def _get(self, key, bucket=None):
        self.asked.add(bucket)
        return json.dumps({"employee_id": self.lock}).encode() if self.lock else None

    def read_rows(self, table, columns, employee_id):
        return []

    def write_rows(self, table, columns, employee_id, rows):
        self.written.append(table)


@pytest.fixture(autouse=True)
def check_on(monkeypatch):
    monkeypatch.setenv("LEFT_EMP_CHECK", "true")
    monkeypatch.setenv("LEFT_EMP_BUCKET", "former-test")
    monkeypatch.setenv("LEFT_EMP_PREFIX", "hr")


@pytest.mark.parametrize("store", [Store(keys=["hr/_audit/moves/20261204T100000000000Z__IGTPL001.json"]), Store(lock="IGTPL001"), Store(broken=True)])
def test_nothing_is_written_for_a_leaver_a_running_move_or_an_unknown_answer(store, caplog):
    hr_tables.sync_tables(store, RECORD)

    assert store.written == [] and "IGTPL001" in caplog.text and "Test Person" not in caplog.text and store.asked == {"former-test"}


@pytest.mark.parametrize("store", [Store(), Store(keys=["hr/_audit/moves/x__IGTPL002.json"]), Store(lock="IGTPL002")])
def test_everybody_else_is_written_as_before(store):
    store.written.clear()
    hr_tables.sync_tables(store, RECORD)

    assert "employees" in store.written


def test_with_no_destination_named_nothing_is_written(monkeypatch):
    monkeypatch.delenv("LEFT_EMP_BUCKET")
    store = Store()
    hr_tables.sync_tables(store, RECORD)

    assert store.written == [] and store.asked == set()


def test_switched_off_no_bucket_is_asked(monkeypatch):
    monkeypatch.delenv("LEFT_EMP_CHECK")
    store = Store(broken=True)
    hr_tables.sync_tables(store, RECORD)

    assert "employees" in store.written and store.asked == set()
