import argparse
import csv
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import cleanupapprovals as cleanup


class FakeResponse:
    def __init__(self, body, status=200, content_type="application/json"):
        self.body = body
        self.status = status
        self.headers = {"Content-Type": content_type}

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def read(self):
        return self.body


def card(decision="In progress", review_link="https://upandup.ziflow.io/proof/personal-token", card_id="12345"):
    fields = [
        ("review_card", "[\"Yes\"]"),
        ("ziflow_proof_id", "proof-1"),
        ("ziflow_proof_stage_id", "stage-1"),
        ("ziflow_proof_stage_name", "Internal Review"),
        ("ziflow_review_link", review_link),
        ("ziflow_decision", decision),
        ("reviewer", "[\"Test Reviewer\"]"),
    ]
    return {
        "id": card_id,
        "title": "Review task",
        "url": f"https://app.pipefy.com/pipes/999#cards/{card_id}",
        "finished_at": None,
        "current_phase": {"id": "phase-1", "name": "Internal Review"},
        "fields": [
            {
                "field": {"id": field_id, "label": field_id, "type": "short_text", "options": []},
                "value": value,
                "array_value": None,
            }
            for field_id, value in fields
        ],
    }


def card_with_parent(parent_phase="Completed", parent_finished=False, card_id="12345"):
    value = card(card_id=card_id)
    value["pipe"] = {"id": "999", "name": "Creative"}
    value["parent_relations"] = [{
        "id": "relation-1",
        "name": "Review tasks",
        "cards": [{
            "id": "98765",
            "title": "Parent job",
            "url": "https://app.pipefy.com/pipes/999#cards/98765",
            "finished_at": "2026-08-01T00:00:00Z" if parent_finished else None,
            "current_phase": {"id": "terminal-1" if parent_phase == "Completed" else "active-1", "name": parent_phase},
            "pipe": {"id": "999", "name": "Creative"},
        }],
    }]
    return value


TEST_BOARD_CONFIG = {
    "review_parent_relation_id": "relation-1",
    "review_parent_relation_name": "Review tasks",
    "completed_review_phase_id": "999001",
    "completed_review_phase_name": "Completed Review Tasks",
    "parent_terminal_phase_ids": ["terminal-1"],
    "parent_terminal_phase_names": ["Completed", "Job Closure", "Recon and Billing", "Cancelled"],
    "parent_terminal_phase_contains": ["Finance Recon"],
}


def proof(member_status="approved", decision=True, proof_complete=False, stage_complete=True):
    return {
        "id": "proof-1",
        "status": "completed" if proof_complete else "in_progress",
        "progress": {"completed": proof_complete},
        "stages": [
            {
                "id": "stage-1",
                "name": "Internal Review",
                "status": {
                    "status": "completed" if stage_complete else "in_progress",
                    "progress": {"completed": stage_complete},
                },
                "members": [
                    {
                        "id": "member-1",
                        "proof_url": "https://upandup.ziflow.io/proof/personal-token",
                        "decision": decision,
                        "decision_status": member_status,
                        "decision_status_label": member_status.replace("_", " ").title(),
                    }
                ],
            }
        ],
    }


class DecisionMappingTests(unittest.TestCase):
    @staticmethod
    def two_stage_card(stage_id, stage_name):
        value = card()
        for field in value["fields"]:
            if field["field"]["id"] == "ziflow_proof_stage_id":
                field["value"] = stage_id
            elif field["field"]["id"] == "ziflow_proof_stage_name":
                field["value"] = stage_name
        return value

    @staticmethod
    def two_stage_proof(proof_complete=False):
        data = proof(proof_complete=proof_complete, stage_complete=True)
        data["stages"].append({
            "id": "stage-2",
            "name": "Client Review",
            "status": {"status": "in_progress", "progress": {"completed": False}},
            "members": [{
                "id": "member-2",
                "proof_url": "https://upandup.ziflow.io/proof/personal-token",
                "decision": True,
                "decision_status": "in_progress",
                "decision_status_label": "in_progress",
            }],
        })
        return data

    def test_approved_maps_to_approved(self):
        row = cleanup.candidate_row({"id": "999", "name": "Creative"}, card(), proof("approved"))
        self.assertEqual(row["Target Decision"], "Approved")
        self.assertEqual(row["Ziflow Proof Link"], "https://upandup.ziflow.io/proof/personal-token")

    def test_changes_required_maps_to_pipefy_option(self):
        row = cleanup.candidate_row({"id": "999", "name": "Creative"}, card(), proof("changes_required"))
        self.assertEqual(row["Target Decision"], "Changes Required")

    def test_pending_maps_to_no_decision(self):
        row = cleanup.candidate_row({"id": "999", "name": "Creative"}, card(), proof("in_progress"))
        self.assertEqual(row["Target Decision"], "No decision")
        self.assertEqual(row["Ziflow User Status"], "Decision pending")

    def test_view_only_maps_to_no_decision(self):
        row = cleanup.candidate_row(
            {"id": "999", "name": "Creative"},
            card(),
            proof("in_progress", decision=False),
        )
        self.assertEqual(row["Target Decision"], "No decision")
        self.assertEqual(row["Ziflow User Role"], "View only")

    def test_incomplete_proof_and_stage_are_not_candidates(self):
        row = cleanup.candidate_row(
            {"id": "999", "name": "Creative"},
            card(),
            proof(proof_complete=False, stage_complete=False),
        )
        self.assertIsNone(row)

    def test_whole_proof_completion_is_enough(self):
        row = cleanup.candidate_row(
            {"id": "999", "name": "Creative"},
            card(),
            proof(proof_complete=True, stage_complete=False),
        )
        self.assertEqual(row["Completion Scope"], "Proof completed")

    def test_active_proof_processes_only_completed_stage(self):
        data = self.two_stage_proof(proof_complete=False)
        completed = cleanup.candidate_row(
            {"id": "999", "name": "Creative"}, self.two_stage_card("stage-1", "Internal Review"), data
        )
        active = cleanup.candidate_row(
            {"id": "999", "name": "Creative"}, self.two_stage_card("stage-2", "Client Review"), data
        )
        self.assertIsNotNone(completed)
        self.assertIsNone(active)

    def test_completed_proof_processes_cards_from_all_stages(self):
        data = self.two_stage_proof(proof_complete=True)
        row = cleanup.candidate_row(
            {"id": "999", "name": "Creative"}, self.two_stage_card("stage-2", "Client Review"), data
        )
        self.assertEqual(row["Completion Scope"], "Proof completed")
        self.assertEqual(row["Target Decision"], "No decision")

    def test_unmatched_member_is_reported_but_not_eligible(self):
        row = cleanup.candidate_row(
            {"id": "999", "name": "Creative"},
            card(review_link="https://upandup.ziflow.io/proof/unknown-token"),
            proof(),
        )
        self.assertEqual(row["Cleanup Eligibility"], "Manual review required")
        self.assertEqual(row["Target Decision"], "")

    def test_member_match_never_falls_back_to_another_stage(self):
        data = proof()
        data["stages"][0]["members"][0]["proof_url"] = "https://upandup.ziflow.io/proof/other"
        data["stages"].append({
            "id": "stage-2",
            "name": "Client Review",
            "status": {"status": "completed", "progress": {"completed": True}},
            "members": [{
                "id": "member-2",
                "proof_url": "https://upandup.ziflow.io/proof/personal-token",
                "decision": True,
                "decision_status": "approved",
                "decision_status_label": "Approved",
            }],
        })
        row = cleanup.candidate_row({"id": "999", "name": "Creative"}, card(), data)
        self.assertEqual(row["Cleanup Eligibility"], "Manual review required")

    def test_raw_decision_status_is_authoritative_over_custom_label(self):
        data = proof("approved")
        data["stages"][0]["members"][0]["decision_status_label"] = "Looks good"
        row = cleanup.candidate_row({"id": "999", "name": "Creative"}, card(), data)
        self.assertEqual(row["Target Decision"], "Approved")
        self.assertEqual(row["Ziflow User Status"], "Looks good")

    def test_unsupported_ziflow_decision_requires_manual_review(self):
        row = cleanup.candidate_row(
            {"id": "999", "name": "Creative"},
            card(),
            proof("approved_with_changes"),
        )
        self.assertEqual(row["Cleanup Eligibility"], "Manual review required")


class ApplySafetyTests(unittest.TestCase):
    def test_guard_rejects_decision_changed_since_report(self):
        row = {
            "Ziflow Proof ID": "proof-1",
            "Ziflow Stage ID": "stage-1",
            "Current Decision": "In progress",
        }
        _values, result = cleanup.guard_card(row, card(decision="Approved"))
        self.assertEqual(result, "decision_changed_since_report")

    def test_guard_allows_finished_review_task_outside_completed_review_phase(self):
        row = {
            "Ziflow Proof ID": "proof-1",
            "Ziflow Stage ID": "stage-1",
            "Current Decision": "In progress",
        }
        live_card = card()
        live_card["finished_at"] = "2026-08-01T00:00:00Z"
        live_card["current_phase"] = {"id": "finance-1", "name": "Finance Recon"}
        _values, result = cleanup.guard_card(row, live_card)
        self.assertEqual(result, "ok")

    def test_guard_marks_completed_review_tasks_as_already_completed(self):
        row = {
            "Ziflow Proof ID": "proof-1",
            "Ziflow Stage ID": "stage-1",
            "Current Decision": "In progress",
        }
        live_card = card()
        live_card["current_phase"] = {"id": "complete-1", "name": "Completed Review Tasks"}
        _values, result = cleanup.guard_card(row, live_card)
        self.assertEqual(result, "already_completed")

    def test_report_rejects_duplicate_card_ids(self):
        sample = cleanup.candidate_row({"id": "999", "name": "Creative"}, card(), proof())
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "report.csv"
            with path.open("w", newline="", encoding="utf-8") as handle:
                writer = csv.DictWriter(handle, fieldnames=cleanup.REPORT_COLUMNS)
                writer.writeheader()
                writer.writerow(sample)
                writer.writerow(sample)
            with self.assertRaisesRegex(ValueError, "duplicate Review Card ID"):
                cleanup.read_report(path)

    def test_apply_uses_only_reported_card_and_exact_pipefy_option(self):
        sample = cleanup.candidate_row(
            {"id": "999", "name": "Creative"},
            card(),
            proof("changes_required"),
        )
        with tempfile.TemporaryDirectory() as temp_dir:
            source = Path(temp_dir) / "report.csv"
            output = Path(temp_dir) / "updates.csv"
            cleanup.write_csv(source, [sample], cleanup.REPORT_COLUMNS)
            args = argparse.Namespace(
                from_report=str(source),
                output=str(output),
                yes=True,
                sleep=0,
            )
            after = card(decision="Changes required")
            with mock.patch.object(cleanup, "get_ziflow_proof", return_value=proof("changes_required")), mock.patch.object(
                cleanup, "get_card", return_value=card()
            ), mock.patch.object(cleanup, "set_card_field", return_value=after) as update:
                cleanup.apply_report(args)
            update.assert_called_once_with("12345", "ziflow_decision", "Changes required")
            with output.open(newline="", encoding="utf-8") as handle:
                result = next(csv.DictReader(handle))
            self.assertEqual(result["Apply Status"], "UPDATED")
            self.assertEqual(result["Review Card URL"], sample["Review Card URL"])

    def test_apply_updates_finished_review_task_in_job_closure(self):
        sample = cleanup.candidate_row({"id": "999", "name": "Creative"}, card(), proof("approved"))
        live_card = card()
        live_card["finished_at"] = "2026-08-01T00:00:00Z"
        live_card["current_phase"] = {"id": "job-closure-1", "name": "Job Closure"}
        after = card(decision="Approved")
        after["finished_at"] = live_card["finished_at"]
        after["current_phase"] = live_card["current_phase"]
        with tempfile.TemporaryDirectory() as temp_dir:
            source = Path(temp_dir) / "report.csv"
            output = Path(temp_dir) / "updates.csv"
            cleanup.write_csv(source, [sample], cleanup.REPORT_COLUMNS)
            args = argparse.Namespace(from_report=str(source), output=str(output), yes=True, sleep=0)
            with mock.patch.object(cleanup, "get_ziflow_proof", return_value=proof("approved")), mock.patch.object(
                cleanup, "get_card", return_value=live_card
            ), mock.patch.object(cleanup, "set_card_field", return_value=after) as update:
                cleanup.apply_report(args)
            update.assert_called_once_with("12345", "ziflow_decision", "Approved")
            with output.open(newline="", encoding="utf-8") as handle:
                result = next(csv.DictReader(handle))
            self.assertEqual(result["Apply Status"], "UPDATED")
            self.assertEqual(result["Card Phase After"], "Job Closure")

    def test_apply_skips_when_ziflow_decision_changed(self):
        sample = cleanup.candidate_row({"id": "999", "name": "Creative"}, card(), proof("approved"))
        with tempfile.TemporaryDirectory() as temp_dir:
            source = Path(temp_dir) / "report.csv"
            output = Path(temp_dir) / "updates.csv"
            cleanup.write_csv(source, [sample], cleanup.REPORT_COLUMNS)
            args = argparse.Namespace(from_report=str(source), output=str(output), yes=True, sleep=0)
            with mock.patch.object(cleanup, "get_ziflow_proof", return_value=proof("changes_required")), mock.patch.object(
                cleanup, "get_card"
            ) as card_read, mock.patch.object(cleanup, "set_card_field") as update:
                cleanup.apply_report(args)
            card_read.assert_not_called()
            update.assert_not_called()
            with output.open(newline="", encoding="utf-8") as handle:
                result = next(csv.DictReader(handle))
            self.assertEqual(result["Apply Status"], "SKIPPED - ZIFLOW CHANGED")

    def test_apply_revalidates_and_updates_decision_before_closing_stale_task(self):
        source_card = card()
        sample = cleanup.parent_closure_row(
            {"id": "999", "name": "Creative"},
            source_card,
            proof(stage_complete=False),
            card_with_parent()["parent_relations"][0]["cards"][0],
            TEST_BOARD_CONFIG,
            "Parent phase is Completed",
        )
        after = card()
        after["current_phase"] = {"id": "999001", "name": "Completed Review Tasks"}
        with tempfile.TemporaryDirectory() as temp_dir:
            source = Path(temp_dir) / "report.csv"
            output = Path(temp_dir) / "updates.csv"
            cleanup.write_csv(source, [sample], cleanup.REPORT_COLUMNS)
            args = argparse.Namespace(from_report=str(source), output=str(output), yes=True, sleep=0)
            decision_after = card(decision="Approved")
            with mock.patch.dict(cleanup.BOARD_REPORTS, {"999": TEST_BOARD_CONFIG}, clear=True), mock.patch.object(
                cleanup, "get_ziflow_proof", return_value=proof(stage_complete=False)
            ) as get_proof, mock.patch.object(
                cleanup, "get_card", return_value=card_with_parent()
            ), mock.patch.object(
                cleanup, "set_card_field", return_value=decision_after
            ) as update, mock.patch.object(
                cleanup, "move_card_to_phase", return_value=after
            ) as move:
                cleanup.apply_report(args)
            get_proof.assert_called_once_with("proof-1")
            update.assert_called_once_with("12345", "ziflow_decision", "Approved")
            move.assert_called_once_with("12345", "999001")
            with output.open(newline="", encoding="utf-8") as handle:
                result = next(csv.DictReader(handle))
            self.assertEqual(result["Apply Status"], "CLOSED - PARENT TERMINAL")

    def test_apply_uses_configured_route_from_finished_finance_recon(self):
        source_card = card()
        sample = cleanup.parent_closure_row(
            {"id": "999", "name": "Creative"},
            source_card,
            proof(stage_complete=False),
            card_with_parent()["parent_relations"][0]["cards"][0],
            TEST_BOARD_CONFIG,
            "Parent phase is Completed",
        )
        live_card = card_with_parent()
        live_card["finished_at"] = "2026-08-01T00:00:00Z"
        live_card["current_phase"] = {"id": "finance-1", "name": "Finance Recon"}
        job_closure = card()
        job_closure["finished_at"] = live_card["finished_at"]
        job_closure["current_phase"] = {"id": "job-closure-1", "name": "Job Closure"}
        completed = card()
        completed["finished_at"] = live_card["finished_at"]
        completed["current_phase"] = {"id": "999001", "name": "Completed Review Tasks"}
        config = dict(TEST_BOARD_CONFIG)
        config["completed_review_phase_routes"] = {
            "finance-1": ["job-closure-1", "999001"],
        }
        with tempfile.TemporaryDirectory() as temp_dir:
            source = Path(temp_dir) / "report.csv"
            output = Path(temp_dir) / "updates.csv"
            cleanup.write_csv(source, [sample], cleanup.REPORT_COLUMNS)
            args = argparse.Namespace(from_report=str(source), output=str(output), yes=True, sleep=0)
            with mock.patch.dict(cleanup.BOARD_REPORTS, {"999": config}, clear=True), mock.patch.object(
                cleanup, "get_ziflow_proof", return_value=proof(stage_complete=False)
            ), mock.patch.object(
                cleanup, "get_card", return_value=live_card
            ), mock.patch.object(
                cleanup, "set_card_field", return_value=job_closure
            ), mock.patch.object(
                cleanup, "move_card_to_phase", side_effect=[job_closure, completed]
            ) as move:
                cleanup.apply_report(args)
            self.assertEqual(
                move.call_args_list,
                [mock.call("12345", "job-closure-1"), mock.call("12345", "999001")],
            )
            with output.open(newline="", encoding="utf-8") as handle:
                result = next(csv.DictReader(handle))
            self.assertEqual(result["Apply Status"], "CLOSED - PARENT TERMINAL")
            self.assertEqual(result["Card Phase After"], "Completed Review Tasks")

    def test_close_failure_reports_that_decision_was_updated(self):
        sample = cleanup.parent_closure_row(
            {"id": "999", "name": "Creative"},
            card(),
            proof(stage_complete=False),
            card_with_parent()["parent_relations"][0]["cards"][0],
            TEST_BOARD_CONFIG,
            "Parent phase is Completed",
        )
        decision_after = card(decision="Approved")
        with tempfile.TemporaryDirectory() as temp_dir:
            source = Path(temp_dir) / "report.csv"
            output = Path(temp_dir) / "updates.csv"
            cleanup.write_csv(source, [sample], cleanup.REPORT_COLUMNS)
            args = argparse.Namespace(from_report=str(source), output=str(output), yes=True, sleep=0)
            with mock.patch.dict(cleanup.BOARD_REPORTS, {"999": TEST_BOARD_CONFIG}, clear=True), mock.patch.object(
                cleanup, "get_ziflow_proof", return_value=proof(stage_complete=False)
            ), mock.patch.object(
                cleanup, "get_card", return_value=card_with_parent()
            ), mock.patch.object(
                cleanup, "set_card_field", return_value=decision_after
            ) as update, mock.patch.object(
                cleanup, "move_card_to_phase", side_effect=RuntimeError("invalid target phase")
            ):
                cleanup.apply_report(args)
            update.assert_called_once_with("12345", "ziflow_decision", "Approved")
            with output.open(newline="", encoding="utf-8") as handle:
                result = next(csv.DictReader(handle))
            self.assertEqual(result["Apply Status"], "ERROR - DECISION UPDATED, CLOSE FAILED")
            self.assertEqual(result["Decision After"], "Approved")

    def test_parent_closure_guard_rejects_parent_that_moved_back(self):
        row = {
            "Pipe ID": "999",
            "Parent Card ID": "98765",
            "Destination Phase ID": "999001",
            "Destination Phase Name": "Completed Review Tasks",
        }
        with mock.patch.dict(cleanup.BOARD_REPORTS, {"999": TEST_BOARD_CONFIG}, clear=True):
            result = cleanup.guard_parent_closure(row, card_with_parent(parent_phase="Internal Review"))
        self.assertEqual(result, "parent_card_no_longer_terminal")


class SavedReportTests(unittest.TestCase):
    def source_rows(self):
        return [{
            "ID": "12345",
            "Title": "Review task",
            "Current phase": "Internal Review",
            "Reviewer": "Test Reviewer",
            "ziflow_proof_id": "proof-1",
            "Online review proof stage id": "stage-1",
            "Online review proof stage name": "Internal Review",
            "Online review decision": "In progress",
            "Ziflow review link": "https://upandup.ziflow.io/proof/personal-token",
        }]

    def test_source_rows_map_to_review_cards(self):
        cards = cleanup.cards_from_source_rows({"id": "999", "name": "Creative"}, self.source_rows())
        self.assertEqual(cards[0]["id"], "12345")
        self.assertEqual(cards[0]["url"], "https://app.pipefy.com/pipes/999#cards/12345")
        self.assertTrue(cleanup.is_review_card(cards[0], cleanup.field_values(cards[0])))

    def test_duplicate_source_card_ids_are_rejected(self):
        rows = self.source_rows() * 2
        with self.assertRaisesRegex(ValueError, "duplicate card ID"):
            cleanup.cards_from_source_rows({"id": "999", "name": "Creative"}, rows)

    def test_missing_review_link_is_kept_for_manual_or_parent_cleanup(self):
        rows = self.source_rows()
        rows[0]["Ziflow review link"] = ""
        cards = cleanup.cards_from_source_rows({"id": "999", "name": "Creative"}, rows)
        candidate = cleanup.candidate_row({"id": "999", "name": "Creative"}, cards[0], proof())
        self.assertEqual(candidate["Cleanup Eligibility"], "Manual review required")
        self.assertIn("member", candidate["Mapping Note"].lower())

    def test_each_unique_proof_is_queried_once(self):
        rows = self.source_rows()
        second = dict(rows[0])
        second["ID"] = "12346"
        cards = cleanup.cards_from_source_rows({"id": "999", "name": "Creative"}, rows + [second])
        with mock.patch.object(cleanup, "get_ziflow_proof", return_value=proof()) as get_proof:
            candidates, stats = cleanup.build_candidate_rows(
                {"id": "999", "name": "Creative"}, cards, progress_every=0
            )
        self.assertEqual(get_proof.call_count, 1)
        self.assertEqual(len(candidates), 2)
        self.assertEqual(stats["unique_proofs"], 1)

    def test_remaining_proof_uses_one_parent_lookup_and_closes_all_related_tasks(self):
        rows = self.source_rows()
        second = dict(rows[0])
        second["ID"] = "12346"
        cards = cleanup.cards_from_source_rows({"id": "999", "name": "Creative"}, rows + [second])
        representative = card_with_parent()
        with mock.patch.object(
            cleanup, "get_ziflow_proof", return_value=proof(stage_complete=False)
        ), mock.patch.object(
            cleanup, "get_cards_with_parents", return_value={"12345": representative}
        ) as get_parents:
            candidates, stats = cleanup.build_candidate_rows(
                {"id": "999", "name": "Creative"},
                cards,
                board_config=TEST_BOARD_CONFIG,
                progress_every=0,
            )
        get_parents.assert_called_once_with(["12345"], 25)
        self.assertEqual(len(candidates), 2)
        self.assertTrue(all(row["Cleanup Action"] == cleanup.CLOSE_ACTION for row in candidates))
        self.assertTrue(all(row["Target Decision"] == "Approved" for row in candidates))
        self.assertTrue(all(row["Ziflow User Role"] == "Decision maker" for row in candidates))
        self.assertEqual(stats["parent_proofs_checked"], 1)
        self.assertEqual(stats["parent_closure_candidates"], 2)

    def test_completed_proof_does_not_need_parent_lookup(self):
        cards = cleanup.cards_from_source_rows({"id": "999", "name": "Creative"}, self.source_rows())
        with mock.patch.object(
            cleanup, "get_ziflow_proof", return_value=proof()
        ), mock.patch.object(cleanup, "get_cards_with_parents") as get_parents:
            candidates, stats = cleanup.build_candidate_rows(
                {"id": "999", "name": "Creative"},
                cards,
                board_config=TEST_BOARD_CONFIG,
                progress_every=0,
            )
        get_parents.assert_not_called()
        self.assertEqual(candidates[0]["Cleanup Action"], cleanup.DECISION_ACTION)
        self.assertEqual(stats["parent_proofs_checked"], 0)

    def test_non_terminal_parent_does_not_close_task(self):
        cards = cleanup.cards_from_source_rows({"id": "999", "name": "Creative"}, self.source_rows())
        with mock.patch.object(
            cleanup, "get_ziflow_proof", return_value=proof(stage_complete=False)
        ), mock.patch.object(
            cleanup, "get_cards_with_parents", return_value={"12345": card_with_parent(parent_phase="Internal Review")}
        ):
            candidates, stats = cleanup.build_candidate_rows(
                {"id": "999", "name": "Creative"}, cards, board_config=TEST_BOARD_CONFIG, progress_every=0
            )
        self.assertEqual(candidates, [])
        self.assertEqual(stats["parent_closure_candidates"], 0)


class ParentPhaseTests(unittest.TestCase):
    def test_finance_recon_phase_fragment_is_terminal(self):
        parent = card_with_parent(parent_phase="Finance Recon - Agency")["parent_relations"][0]["cards"][0]
        self.assertEqual(cleanup.parent_terminal_reason(parent, TEST_BOARD_CONFIG), "Parent phase is Finance Recon - Agency")

    def test_active_parent_is_not_terminal(self):
        parent = card_with_parent(parent_phase="Client Review")["parent_relations"][0]["cards"][0]
        self.assertEqual(cleanup.parent_terminal_reason(parent, TEST_BOARD_CONFIG), "")


class PipefyReadTests(unittest.TestCase):
    def test_empty_success_response_is_retried(self):
        valid = json.dumps({"data": {"pipe": {"id": "999"}}}).encode()
        with mock.patch.dict(os.environ, {"PIPEFY_TOKEN": "test-token"}), mock.patch.object(
            cleanup.urllib.request,
            "urlopen",
            side_effect=[FakeResponse(b""), FakeResponse(valid)],
        ) as request, mock.patch.object(cleanup.time, "sleep"):
            data = cleanup.pipefy_graphql("query { test }", attempts=2)
        self.assertEqual(data["pipe"]["id"], "999")
        self.assertEqual(request.call_count, 2)


if __name__ == "__main__":
    unittest.main()
