"""AI draft flags, masking, removing an AI flag, cleaner comparisons, and flags staying with their employee."""

import importlib
import json
import os
import re
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from py_mini_racer import MiniRacer

from hr_onboarding import bank_details as bank
from hr_onboarding import flagging, storage

PAN_CHECK = {"check": "Payslip PAN", "status": "mismatch", "document": "EMCPK9480G (dummy)",
             "expected": "EMCPK9480G", "source": "PAN card"}


def verification(**changes):
    """The seven checks of a submission; every one matches unless changed."""

    base = {
        "Account holder name": ("ANKIT KUMAR", "Ankit Kumar", "PAN / Aadhaar name"),
        "Payslip name": ("Ankit Kumar", "Ankit Kumar", "PAN / Aadhaar name"),
        "Payslip PAN": ("EMCPK9480G", "EMCPK9480G", "PAN card"),
        "Payslip date of birth": ("13/12/1995", "13/12/1995", "PAN / Aadhaar DOB"),
        "Relieving letter name": ("Ankit Kumar", "Ankit Kumar", "PAN / Aadhaar name"),
        "Relieving letter organisation": ("Acme Pvt Ltd", "Acme Pvt Ltd", "Last organisation"),
        "Last working day": ("31/10/2026", "31/10/2026", "Employment period 'To'"),
    }
    base.update(changes)
    return [bank.check(name, found, expected, bank.RECHECK.get(name, bank.same_text), source)
            for name, (found, expected, source) in base.items()]


def record_with(checks, employee_id="IGTPL001", **extra):
    return {
        "employee_id": employee_id, "application_status": "New", "access_token": "tok",
        "personal_information": {"name": "Ankit Kumar"},
        "documents": {"payslip_1": "payslip_1.pdf", "relieving_letter": "relieving_letter.pdf"},
        "bank_details": {"verification": checks}, "flags": [], **extra,
    }


class MaskingTests(unittest.TestCase):

    def test_pan_aadhaar_and_bank_numbers_are_hidden(self):
        self.assertEqual(flagging.mask_sensitive("PAN EMCPK9480G is wrong"), "PAN EMCPK****G is wrong")
        self.assertEqual(flagging.mask_sensitive("Aadhaar 1234 5678 9012"), "Aadhaar XXXX XXXX 9012")
        self.assertEqual(flagging.mask_sensitive("Aadhaar 123456789012"), "Aadhaar XXXX XXXX 9012")
        self.assertEqual(flagging.mask_sensitive("account 50100123456789"), "account XXXXXXXXXX6789")

    def test_other_text_is_left_alone_and_masking_twice_changes_nothing(self):
        text = "Date of birth 13/12/1995, PIN 110044, name Ankit Kumar"
        self.assertEqual(flagging.mask_sensitive(text), text)
        once = flagging.mask_sensitive("EMCPK9480G 1234 5678 9012 50100123456789")
        self.assertEqual(flagging.mask_sensitive(once), once)

    def test_the_page_masks_exactly_like_the_server(self):
        with mock.patch.dict(os.environ, {"STORAGE_BACKEND": "local"}):
            sys.modules.pop("hr_onboarding.hr_portal", None)
            page = importlib.import_module("hr_onboarding.hr_portal").PAGE
            sys.modules.pop("hr_onboarding.hr_portal", None)
        source = page[page.index("function maskSensitive"):]
        source = source[:source.index("\n}\n") + 3]
        engine = MiniRacer()
        engine.eval(source)

        for sample in ("PAN EMCPK9480G ok", "1234 5678 9012", "1234-5678-9012", "123456789012",
                       "50100123456789", "no numbers here", "13/12/1995 and 110044", ""):
            self.assertEqual(engine.eval(f"maskSensitive({json.dumps(sample)})"), flagging.mask_sensitive(sample), sample)

    def test_the_page_prefills_the_flag_box_exactly_like_the_server_note(self):
        """hr_portal.py's aiSuggestion (JS, fills the Flag box) must read exactly like
        flagging.describe (Python, the saved note) for the same check and documents."""

        with mock.patch.dict(os.environ, {"STORAGE_BACKEND": "local"}):
            sys.modules.pop("hr_onboarding.hr_portal", None)
            page = importlib.import_module("hr_onboarding.hr_portal").PAGE
            sys.modules.pop("hr_onboarding.hr_portal", None)
        start = page.index("function maskSensitive")
        source = page[start:page.index("\n}\n", page.index("function aiSuggestion", start)) + 3]
        engine = MiniRacer()
        engine.eval(source)

        record = record_with([])
        documents = [{"key": "payslip_1", "label": "Payslip 1", "type": "pdf"},
                     {"key": "relieving_letter", "label": "Relieving Letter", "type": "pdf"}]
        samples = [
            {"check": "Last working day", "status": "mismatch", "document": "02/10/2026",
             "expected": "01/10/2026", "source": "Employment period 'To'"},
            {"check": "Payslip PAN", "status": "missing", "document": "",
             "expected": "EMCPK9480G", "source": "PAN card"},
            {"check": "Account holder name", "status": "mismatch", "document": "RAJ KUMAR",
             "expected": "Ankit Kumar", "source": "PAN / Aadhaar name"},
            {"check": "Last working day", "status": "missing", "document": "02/10/2026",
             "expected": "", "source": "Employment period 'To'"},
        ]
        for item in samples:
            python_note = flagging.mask_sensitive(flagging.describe(item, record))
            js_note = engine.eval(f"aiSuggestion({json.dumps([item])}, {json.dumps(documents)})")
            self.assertEqual(js_note, python_note, item["check"])


class CleanComparisonTests(unittest.TestCase):
    """Spaces, case and legal endings never become flags; real differences still do."""

    def test_company_names_that_only_differ_in_form_match(self):
        for first, second in (
            ("Acme Pvt Ltd", "ACME PRIVATE LIMITED"),
            ("  Acme   Pvt.  Ltd.  ", "acme private limited"),
            ("SHRIRAM CONSTRUCTIONS PVT. LTD.", "Shri Ram Construction Pvt. Ltd."),
            ("Tata & Sons Ltd", "Tata and Sons Limited"),
        ):
            self.assertTrue(bank.same_company(first, second), (first, second))

    def test_company_names_that_really_differ_do_not_match(self):
        self.assertFalse(bank.same_company("Acme Pvt Ltd", "Zenith Pvt Ltd"))
        self.assertFalse(bank.same_company("Infosys Limited", "Wipro Limited"))

    def test_names_ignore_case_extra_spaces_and_where_the_spaces_fall(self):
        self.assertTrue(bank.same_name("  ANKIT   KUMAR ", "ankit kumar"))
        self.assertTrue(bank.same_name("Anil Kumar", "Anilkumar"))
        self.assertTrue(bank.same_name("A Kumar", "Ankit Kumar"))
        self.assertFalse(bank.same_name("Ankit Kumar", "Rohit Sharma"))

    def test_pan_and_dates_ignore_spaces_and_case_but_not_digits(self):
        self.assertTrue(bank.same_text("emcpk 9480 g", "EMCPK9480G"))
        self.assertTrue(bank.same_text("13-12-1995", "13/12/1995"))
        self.assertFalse(bank.same_text("EMCPK9480G", "EMCPK9481G"))
        self.assertFalse(bank.same_text("13/12/1995", "14/12/1995"))

    def test_only_real_differences_become_draft_flags(self):
        checks = verification(**{
            "Relieving letter organisation": ("SHRIRAM CONSTRUCTIONS PVT. LTD.", "Shri Ram Construction Pvt. Ltd.", "Last organisation"),
            "Account holder name": ("  ANKIT   KUMAR ", "Ankit Kumar", "PAN / Aadhaar name"),
            "Payslip PAN": ("EMCPK9480G", "EMCPK9481G", "PAN card"),
        })

        drafts = flagging.agent_drafts(record_with(checks))

        self.assertEqual([draft["key"] for draft in drafts], ["payslip_1"])
        self.assertEqual(drafts[0]["checks"], ["Payslip PAN"])

    def test_an_old_record_saved_with_a_strict_rule_is_checked_again(self):
        stale = [{"check": "Relieving letter organisation", "status": "mismatch", "source": "Last organisation",
                  "document": "SHRIRAM CONSTRUCTIONS PVT. LTD.", "expected": "Shri Ram Construction Pvt. Ltd."}]

        self.assertEqual(bank.recheck(stale)[0]["status"], "match")
        self.assertEqual(flagging.agent_drafts(record_with(stale)), [])


class FlagNoteTests(unittest.TestCase):
    """A flag note names the actual document (with its file name) and where the expected value came from."""

    def test_a_mismatch_names_the_document_file_and_source(self):
        checks = verification(**{"Last working day": ("02/10/2026", "01/10/2026", "Employment period 'To'")})

        note = flagging.agent_drafts(record_with(checks))[0]["note"]

        self.assertEqual(
            note,
            'Relieving Letter (relieving_letter.pdf): last working day shows "02/10/2026" '
            'but "01/10/2026" was expected (from Employment period \'To\').',
        )

    def test_a_document_that_was_not_uploaded_is_named_without_a_file(self):
        checks = verification(**{"Account holder name": ("RAJ KUMAR", "Ankit Kumar", "PAN / Aadhaar name")})

        note = flagging.agent_drafts(record_with(checks))[0]["note"]

        self.assertTrue(note.startswith("Bank Proof (Cheque / Passbook): account holder name shows"), note)

    def test_nothing_found_on_the_document_still_names_it(self):
        checks = verification(**{"Payslip PAN": ("", "EMCPK9480G", "PAN card")})

        note = flagging.agent_drafts(record_with(checks))[0]["note"]

        self.assertEqual(note, "Payslip 1 (payslip_1.pdf): payslip PAN could not be found on the document.")

    def test_a_document_value_with_nothing_entered_names_where_it_was_expected(self):
        checks = verification(**{"Last working day": ("02/10/2026", "", "Employment period 'To'")})

        note = flagging.agent_drafts(record_with(checks))[0]["note"]

        self.assertEqual(
            note,
            'Relieving Letter (relieving_letter.pdf): last working day shows "02/10/2026" '
            "but nothing was entered for Employment period 'To'.",
        )


class AgentDraftTests(unittest.TestCase):

    def test_the_same_record_always_gives_the_same_drafts_once_each(self):
        checks = verification(**{
            "Payslip PAN": ("EMCPK9480G", "EMCPK9481G", "PAN card"),
            "Payslip name": ("Rohit Sharma", "Ankit Kumar", "PAN / Aadhaar name"),
            "Last working day": ("31/10/2026", "", "Employment period 'To'"),
        })
        record = record_with(checks)

        first, second = flagging.agent_drafts(record), flagging.agent_drafts(record)

        self.assertEqual(first, second)
        self.assertEqual(sorted(draft["key"] for draft in first), ["payslip_1", "period_to"])  # both payslip checks: one flag
        self.assertEqual(len(first), len({draft["key"] for draft in first}))

    def test_draft_text_never_holds_a_full_pan_or_aadhaar(self):
        record = record_with(verification(**{"Payslip PAN": ("EMCPK9480G", "EMCPK9481G", "PAN card")}))

        note = flagging.agent_drafts(record)[0]["note"]

        self.assertIn("EMCPK****G", note)
        self.assertNotIn("9480", note)

    def test_an_item_with_an_open_flag_gets_no_second_draft(self):
        record = record_with(verification(**{"Payslip PAN": ("EMCPK9480G", "EMCPK9481G", "PAN card")}),
                             flags=[{"key": "payslip_1", "status": "open", "note": "x"}])

        self.assertEqual(flagging.agent_drafts(record), [])


class DismissTests(unittest.TestCase):

    def mismatch(self):
        return record_with(verification(**{"Payslip PAN": ("EMCPK9480G", "EMCPK9481G", "PAN card")}))

    def test_removing_needs_a_reason(self):
        record = self.mismatch()

        self.assertIsInstance(flagging.dismiss(record, "payslip_1", "  ", "priya"), str)
        self.assertNotIn("dismissed_ai_flags", record)

    def test_removing_keeps_who_when_which_check_and_why_and_masks_the_values(self):
        record = self.mismatch()

        entry = flagging.dismiss(record, "payslip_1", "dummy PAN on a sample payslip", "priya")

        self.assertEqual(record["dismissed_ai_flags"], [entry])
        self.assertEqual((entry["by"], entry["key"], entry["reason"]), ("priya", "payslip_1", "dummy PAN on a sample payslip"))
        self.assertTrue(entry["at"])
        self.assertEqual(entry["checks"][0]["check"], "Payslip PAN")
        self.assertEqual(entry["checks"][0]["document"], "EMCPK****G")
        self.assertEqual(entry["checks"][0]["expected"], "EMCPK****G")

    def test_a_removed_flag_does_not_come_back_but_a_new_difference_does(self):
        record = self.mismatch()
        flagging.dismiss(record, "payslip_1", "dummy PAN on a sample payslip", "priya")

        self.assertEqual(flagging.agent_drafts(record), [])

        record["bank_details"]["verification"] = verification(**{"Payslip PAN": ("EMCPK9480G", "ZZZZZ0000Z", "PAN card")})
        self.assertEqual([draft["key"] for draft in flagging.agent_drafts(record)], ["payslip_1"])

    def test_there_is_nothing_to_remove_where_the_agent_raised_no_flag(self):
        self.assertIsInstance(flagging.dismiss(self.mismatch(), "organisation", "reason here", "priya"), str)


class PortalFlagTests(unittest.TestCase):
    """The HR portal over a throw-away local store: drafts, sending, removing, and employees kept apart."""

    def setUp(self):
        from starlette.testclient import TestClient

        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        for patcher in (
            mock.patch.dict(os.environ, {"STORAGE_BACKEND": "local", "HR_ORIGIN_CHECK": "off"}),
            mock.patch.object(storage, "BASE_DIR", Path(folder.name)),
            mock.patch.object(storage, "_store", None),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        for name in ("HR_USERS", "SESSION_SECRET"):
            patcher = mock.patch.dict(os.environ)
            patcher.start()
            self.addCleanup(patcher.stop)
            os.environ.pop(name, None)

        sys.modules.pop("hr_onboarding.hr_portal", None)
        self.hr = importlib.import_module("hr_onboarding.hr_portal")
        self.addCleanup(sys.modules.pop, "hr_onboarding.hr_portal", None)
        self.client = TestClient(self.hr.app)
        self.store = storage.get_store()

        bad = verification(**{"Payslip PAN": ("EMCPK9480G", "EMCPK9481G", "PAN card")})
        for employee_id in ("IGTPL001", "IGTPL002"):
            self.store.put_json("submission", employee_id, record_with(bad, employee_id))
            self.store.put_json("form", employee_id, {"name": "A"})

    def detail(self, employee_id):
        reply = self.client.get(f"/api/employees/{employee_id}")
        self.assertEqual(reply.status_code, 200, reply.text)
        return reply.json()

    def send(self, employee_id, note="PAN EMCPK9480G does not match 1234 5678 9012"):
        return self.client.post(f"/api/employees/{employee_id}/flags",
                                json={"flags": [{"key": "payslip_1", "label": "Payslip 1", "note": note}]})

    def test_opening_the_same_application_twice_gives_the_same_single_draft(self):
        first, second = self.detail("IGTPL001"), self.detail("IGTPL001")

        self.assertEqual(first["agent_flags"], second["agent_flags"])
        self.assertEqual([flag["key"] for flag in first["agent_flags"]], ["payslip_1"])
        self.assertEqual(first["record"].get("flags"), [])  # a draft is not a flag: nothing was saved or sent

    def test_a_decided_application_gets_no_drafts(self):
        for status in ("Approved", "Rejected", "Changes Requested"):
            record = self.store.get_json("submission", "IGTPL001")
            record["application_status"] = status
            self.store.put_json("submission", "IGTPL001", record)

            self.assertEqual(self.detail("IGTPL001")["agent_flags"], [], status)

    def test_sending_twice_keeps_one_open_flag_and_no_more_drafts(self):
        self.assertEqual(self.send("IGTPL001").status_code, 200)
        self.assertEqual(self.send("IGTPL001").status_code, 200)

        after = self.detail("IGTPL001")
        self.assertEqual(len([flag for flag in after["record"]["flags"] if flag["status"] == "open"]), 1)
        self.assertEqual(after["agent_flags"], [])

    def test_what_is_sent_to_the_employee_is_masked(self):
        self.send("IGTPL001")

        stored = self.store.get_json("submission", "IGTPL001")["flags"][0]["note"]

        self.assertEqual(stored, "PAN EMCPK****G does not match XXXX XXXX 9012")

    def test_flags_never_move_from_one_employee_to_another(self):
        self.send("IGTPL001", "wrong payslip")

        other = self.detail("IGTPL002")

        self.assertEqual(other["record"].get("flags"), [])
        self.assertEqual(self.store.get_json("submission", "IGTPL002").get("flags"), [])
        self.assertEqual(self.store.get_json("submission", "IGTPL002")["application_status"], "New")
        self.assertEqual([flag["key"] for flag in other["agent_flags"]], ["payslip_1"])  # its own draft, still unsent
        self.assertEqual(len(self.detail("IGTPL001")["record"]["flags"]), 1)
        self.assertEqual(self.client.post("/api/employees/IGTPL003/flags", json={"flags": []}).status_code, 404)

    def test_removing_an_ai_flag_saves_the_reason_only_on_that_employee(self):
        reply = self.client.post("/api/employees/IGTPL001/flag-dismissals", json={"key": "payslip_1", "reason": "dummy payslip"})

        self.assertEqual(reply.status_code, 200, reply.text)
        self.assertEqual(reply.json()["agent_flags"], [])
        saved = self.store.get_json("submission", "IGTPL001")["dismissed_ai_flags"]
        self.assertEqual((saved[0]["reason"], saved[0]["by"], saved[0]["key"]), ("dummy payslip", "local", "payslip_1"))
        self.assertNotIn("dismissed_ai_flags", self.store.get_json("submission", "IGTPL002"))
        self.assertEqual(len(self.detail("IGTPL002")["agent_flags"]), 1)
        self.assertEqual(self.detail("IGTPL001")["agent_flags"], [])  # and it stays removed when opened again

    def test_removing_without_a_reason_or_without_an_ai_flag_is_refused(self):
        url = "/api/employees/IGTPL001/flag-dismissals"

        self.assertEqual(self.client.post(url, json={"key": "payslip_1", "reason": ""}).status_code, 400)
        self.assertEqual(self.client.post(url, json={"key": "organisation", "reason": "not needed"}).status_code, 400)
        self.assertEqual(self.client.post(url, data="not json").status_code, 400)
        self.assertNotIn("dismissed_ai_flags", self.store.get_json("submission", "IGTPL001"))

    def test_the_employee_page_gets_masked_flags(self):
        # an older flag saved before masking existed is also masked on its way out
        record = self.store.get_json("submission", "IGTPL001")
        record["flags"] = [{"id": "a", "key": "pan", "label": "PAN", "note": "EMCPK9480G is wrong", "status": "open"}]
        record["application_status"] = "Changes Requested"
        self.store.put_json("submission", "IGTPL001", record)
        with mock.patch.dict(os.environ, {"STORAGE_BACKEND": "local"}):
            sys.modules.pop("hr_onboarding.employee_portal", None)
            portal = importlib.import_module("hr_onboarding.employee_portal")
            self.addCleanup(sys.modules.pop, "hr_onboarding.employee_portal", None)
        from starlette.testclient import TestClient

        reply = TestClient(portal.app).get("/api/application/IGTPL001?token=tok")

        self.assertEqual(reply.status_code, 200, reply.text)
        self.assertEqual(reply.json()["flags"][0]["note"], "EMCPK****G is wrong")


if __name__ == "__main__":
    unittest.main()
