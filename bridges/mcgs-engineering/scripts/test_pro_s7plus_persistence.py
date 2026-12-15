"""Pro S7Plus direct receipts and synthetic MCP files. No editor or PLC is used."""
import hashlib
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock

import pro_s7plus_persistence as persistence


DOCUMENT = "0x01234000"


def _digest(project):
    return hashlib.sha256(project.read_bytes()).hexdigest()


def _batch(project, actions):
    direct = []
    saving = len(actions) == 3
    for action in actions:
        kind = action["kind"]
        result = {"ok": True, "explicit_child_flushes_requested": saving, "root_save_requested": kind == "root-flush",
                  "actions": [{"unit": kind, "apply": {"kind": kind, "ok": True}}]}
        if saving:
            result["actions"].append({"unit": kind, "flush": {"ok": True, "root_save_called": False}})
        direct.append({"action_id": action["action_id"], "result": result,
                       "direct_summary": {"project_path": str(project), "disk_sha256": _digest(project),
                                          "root_modified": 0, "root": DOCUMENT}})
    return {"ok": True, "op": "engineering-edit-batch", "execution_mode": "direct",
            "requested_action_count": len(actions), "completed_action_count": len(actions),
            "native_result_may_be_partial": False, "direct_action_results": direct,
            "actions": [row["result"]["actions"][i] for i in range(2 if saving else 1) for row in direct],
            "root_save_requested": saving, "actual_project": str(project)}


def save_receipt(project, *, dirty=1, output=None):
    receipt = _batch(project, persistence.save_actions())
    device, data, root = [row["result"] for row in receipt["direct_action_results"]]
    digest = _digest(project)
    device["actions"][1]["flush"].update(
        module_id=1, native_save_called_once=True, native_save_normally_returned=True,
        complete_native_save_postimage_verified=True, unrelated_storage_rebase=False,
        own_persistence_storage_sha256=digest, storage_sha256_immediately_after_native_return=digest,
        storage_sha256_after_complete_postimage=digest)
    data["actions"][1]["flush"].update(module_id=2, dirty_before=dirty, dirty_after=0,
                                       native_save_called=bool(dirty), native_return=bool(dirty))
    if output is not None:
        project.write_bytes(output)
    receipt["root_save"] = root["root_save"] = {
        "ok": True, "path": str(project), "root_document": DOCUMENT,
        "native_save_return_verified": True, "write_attempted": True,
        "root_modified": 0, "native_return": 1, "sha256_before": digest, "sha256_after": _digest(project)}
    return receipt


def check_receipt(project, *, warnings=0, output=None):
    receipt = _batch(project, persistence.check_actions())
    result = receipt["direct_action_results"][0]["result"]
    check = result["actions"][0]["apply"]
    before = {"actual_project": str(project), "root": DOCUMENT, "root_modified": 0,
              "project_sha256": _digest(project)}
    if output is not None:
        project.write_bytes(output)
    counts = dict(error_warning_counts_known=True, error_count=0, warning_count=warnings)
    for row in (result, receipt):
        row.update(**counts, native_configuration_check_completed=True, native_configuration_check_passed=True,
                   native_configuration_check_verified=True, native_configuration_check_return_int32=0)
    result["all_error_warning_records_covered"] = True
    diagnostics = {"source": "original-Root85-ObjectErrorDlg-completed-report", "same_check_operation_verified": True,
                   "error_count": 0, "warning_count": warnings,
                   "all_native_rows": [{"severity": "warning", "native_cells": ["警告", str(i)]} for i in range(warnings)]}
    check.update(**counts, original_full_project_worker_called=True, original_worker_call_entered=True,
                 original_worker_returned=True, original_worker_return_int32=0, native_check_passed=True,
                 bridge_flush_or_root_save_called=False, all_error_warning_records_covered=True,
                 original_diagnostic_report=diagnostics, state_before=before, project_sha256_before_worker=before["project_sha256"],
                 project_sha256_after_worker=_digest(project),
                 state_after={**before, **counts, "root_compile_valid_raw": 1, "project_sha256": _digest(project)})
    return receipt


def reopen_receipt(project, closed_copy, *, output=None):
    before = {"actual_project": str(project), "root": DOCUMENT, "root_modified": 0,
              "project_sha256": _digest(project)}
    with closed_copy.open("xb") as stream:
        stream.write(project.read_bytes())
    if output is not None:
        project.write_bytes(output)
    root = "0x012AD000"
    return dict(ok=True, op="engineering-project-close-reopen-original", actual_project=str(project),
                close_entered=True, close_returned=True, close_confirmed_empty=True, open_entered=True,
                open_returned=True, open_confirmed_same_project=True, lifecycle_completed=True,
                normal_project_closed_then_reopened_verified=True, native_outcome_unknown=False,
                old_context_used_after_close=False, state_before=before, open_returned_document=root,
                closed_globals={"current_root": "0x00000000", "canonical_root": "0x00000000"},
                closed_snapshot={"file": str(closed_copy), "source_opened_with_write_delete_denied": True,
                                 "copy_created_new_and_flushed": True, "sha256": _digest(closed_copy),
                                 "byte_length": closed_copy.stat().st_size},
                original_open_changed_physical_sha=_digest(project) != before["project_sha256"],
                original_open_disk_sha256=_digest(project), project_sha256_after_summary=_digest(project),
                state_after={**before, "project_sha256": _digest(project), "root": root, "object_root": root,
                             "globals": {"current_root": root, "canonical_root": root}})


class PersistenceTests(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.project = Path(work.name).resolve() / "副本.MCP"
        self.copy = self.project.with_name("closed.mcp")
        self.project.write_bytes(b"test preimage")
        self.digest = _digest(self.project)

    def test_explicit_child_flushes_then_one_root(self):
        execute = Mock(side_effect=lambda *_: save_receipt(self.project, output=b"saved"))
        saved = persistence.save_project(execute, self.project)
        execute.assert_called_once_with("save", persistence.save_actions())
        actions = execute.call_args.args[1]
        self.assertEqual([a["kind"] for a in actions], ["device-tree-flush", "data-flush", "root-flush"])
        self.assertEqual([a["target"] for a in actions], [{"module_id": 1}, {"module_id": 2}, {}])
        self.assertEqual(actions[0]["after"], dict(allow_original_native_save_projection=True, configuration_unchanged=True))
        self.assertTrue(saved["data_save_called"])
        self.assertEqual(saved["project_sha256"], _digest(self.project))
        self.assertEqual(saved["byte_length"], 5)

    def test_deferred_store_requires_exact_native_boundary_and_matching_next_preimage(self):
        receipt = save_receipt(self.project)
        rows = receipt["direct_action_results"]
        flush = rows[0]["result"]["actions"][1]["flush"]
        flush["storage_sha256_immediately_after_native_return"] = "1" * 64
        with self.assertRaises(ValueError):
            persistence.save_project(Mock(return_value=receipt), self.project)
        flush["own_save_boundary_completion"] = (
            "normal C0DocDev.SaveData return plus complete exact tree/cache postimage, before any cleanup/setter")
        self.assertTrue(persistence.save_project(Mock(return_value=receipt), self.project)[
            "device_write_settled_during_verification"])
        rows[1]["direct_summary"]["disk_sha256"] = "1" * 64
        with self.assertRaises(ValueError):
            persistence.save_project(Mock(return_value=receipt), self.project)

    def test_clean_data_is_not_saved_twice(self):
        saved = persistence.save_project(Mock(return_value=save_receipt(self.project, dirty=0)), self.project)
        self.assertFalse(saved["data_save_called"])

    def test_flushes_cannot_cross_document_boundaries(self):
        for field in ("project", "data", "root"):
            with self.subTest(field=field):
                receipt = save_receipt(self.project)
                if field == "project":
                    receipt["actual_project"] = str(self.copy)
                elif field == "data":
                    receipt["direct_action_results"][1]["direct_summary"]["root"] = "0x00010001"
                else:
                    receipt["root_save"]["root_document"] = "0x00010001"
                with self.assertRaises(ValueError):
                    persistence.save_project(Mock(return_value=receipt), self.project)

    def test_partial_or_inconsistent_save_fails(self):
        for index, key, wrong in ((0, "module_id", True), (0, "native_save_normally_returned", False),
                                  (0, "native_save_called_once", False), (0, "complete_native_save_postimage_verified", False),
                                  (0, "storage_sha256_after_complete_postimage", "0" * 64),
                                  (1, "native_return", False), (1, "dirty_before", False), (1, "dirty_after", 1),
                                  (2, "native_return", 0), (2, "root_modified", 1), (2, "sha256_after", "1" * 64)):
            with self.subTest(index=index, key=key):
                receipt = save_receipt(self.project)
                result = receipt["direct_action_results"][index]["result"]
                target = result["actions"][1]["flush"] if index < 2 else result["root_save"]
                target[key] = wrong
                with self.assertRaises(ValueError):
                    persistence.save_project(Mock(return_value=receipt), self.project)

    def test_no_replay_on_unknown_or_partial_result(self):
        receipt = save_receipt(self.project)
        receipt["completed_action_count"] = 2
        for execute, exc in ((Mock(return_value=receipt), ValueError), (Mock(side_effect=TimeoutError), TimeoutError)):
            with self.assertRaises(exc):
                persistence.save_project(execute, self.project)
            execute.assert_called_once()

    def test_wrong_action_id_or_unsolicited_child_root_save(self):
        for field in ("action_id", "root_save"):
            receipt = save_receipt(self.project)
            device = receipt["direct_action_results"][0]
            if field == "action_id":
                device["action_id"] = "other"
            else:
                device["result"][field] = receipt["root_save"]
            with self.assertRaises(ValueError):
                persistence.save_project(Mock(return_value=receipt), self.project)

    def test_save_zero_byte_file_refused_even_when_receipt_matches(self):
        with self.assertRaises(ValueError):
            persistence.save_project(lambda *_: save_receipt(self.project, output=b""), self.project)

    def test_fresh_root85_counts_and_worker_compaction(self):
        execute = Mock(side_effect=lambda *_: check_receipt(self.project, warnings=2, output=b"compacted"))
        checked = persistence.check_project(execute, self.project, self.digest)
        execute.assert_called_once_with("root85", persistence.check_actions())
        [action] = execute.call_args.args[1]
        self.assertEqual(action["kind"], "project-check-original-root85")
        self.assertEqual(action["target"], {"whole_project": True})
        self.assertEqual(len(action["after"]), 6)
        self.assertTrue(all(value is True for value in action["after"].values()))
        self.assertEqual(checked["error_count"], 0)
        self.assertEqual(len(checked["warnings"]), 2)
        self.assertEqual(checked["project_sha256"], _digest(self.project))

    def test_cached_success_cannot_replace_worker_or_diagnostics(self):
        for key, wrong in (("original_worker_call_entered", False), ("original_worker_returned", False),
                           ("original_worker_return_int32", False), ("original_worker_return_int32", 1),
                           ("native_check_passed", False), ("error_count", 1), ("error_count", None),
                           ("error_warning_counts_known", False), ("all_error_warning_records_covered", False),
                           ("warning_count", -1), ("warning_count", False), ("original_diagnostic_report", None),
                           ("state_after.root_compile_valid_raw", True), ("state_after.root_compile_valid_raw", 0),
                           ("state_after.root_modified", 1), ("state_after.root", "0x00010000"),
                           ("state_before.root_modified", 1), ("original_diagnostic_report.same_check_operation_verified", False),
                           ("original_diagnostic_report.all_native_rows", []), ("state_after.project_sha256", "f" * 64)):
            with self.subTest(key=key, wrong=wrong):
                receipt = check_receipt(self.project, warnings=1)
                target = receipt["actions"][0]["apply"]
                parts = key.split(".")
                for part in parts[:-1]:
                    target = target[part]
                target[parts[-1]] = wrong
                with self.assertRaises(ValueError):
                    persistence.check_project(Mock(return_value=receipt), self.project, self.digest)

    def test_warning_count_without_native_detail_is_incomplete(self):
        receipt = check_receipt(self.project, warnings=1)
        diagnostic = receipt["actions"][0]["apply"]["original_diagnostic_report"]
        del diagnostic["all_native_rows"][0]["native_cells"]
        with self.assertRaisesRegex(ValueError, "warning details"):
            persistence.check_project(Mock(return_value=receipt), self.project, self.digest)

    def test_changed_preimage_blocks_submission(self):
        execute = Mock()
        self.project.write_bytes(b"different")
        with self.assertRaises(ValueError):
            persistence.check_project(execute, self.project, self.digest)
        with self.assertRaises(ValueError):
            persistence.reopen_project(execute, self.project, self.copy, self.digest)
        execute.assert_not_called()

    def test_reopen_validates_closed_and_open_disk_images(self):
        reopen = Mock(side_effect=lambda _, path: reopen_receipt(self.project, path, output=b"opened"))
        result = persistence.reopen_project(reopen, self.project, self.copy, self.digest)
        reopen.assert_called_once_with("reopen", self.copy)
        self.assertEqual(result["closed_copy_sha256"], self.digest)
        self.assertTrue(result["closed_copy_matches_before_close"])
        self.assertTrue(result["original_open_changed_physical_sha"])
        self.assertEqual(result["project_sha256"], _digest(self.project))

    def test_closed_copy_cannot_replace_existing_file(self):
        reopen = Mock()
        self.copy.write_bytes(b"existing")
        for path in (self.project, self.copy, self.copy.with_suffix(".MCS")):
            with self.assertRaises(ValueError):
                persistence.reopen_project(reopen, self.project, path, self.digest)
        reopen.assert_not_called()
        self.assertEqual(self.copy.read_bytes(), b"existing")

    def test_incomplete_lifecycle_fails_without_replay(self):
        for index, key in enumerate(("close_confirmed_empty", "open_confirmed_same_project", "open_returned",
                                     "normal_project_closed_then_reopened_verified", "mismatched_snapshot",
                                     "wrong_project", "wrong_document", "wrong_object_root", "unexpected_postimage")):
            def respond(_, path):
                receipt = reopen_receipt(self.project, path)
                if key == "mismatched_snapshot":
                    path.write_bytes(b"wrong")
                elif key == "wrong_project":
                    receipt["state_after"]["actual_project"] = str(self.copy)
                elif key == "wrong_document":
                    receipt["open_returned_document"] = "0x00FF0000"
                elif key == "wrong_object_root":
                    receipt["state_after"]["object_root"] = DOCUMENT
                elif key == "unexpected_postimage":
                    receipt["project_sha256_after_summary"] = "0" * 64
                else:
                    receipt[key] = False
                return receipt

            with self.subTest(key=key):
                reopen = Mock(side_effect=respond)
                with self.assertRaises(ValueError):
                    persistence.reopen_project(reopen, self.project, self.copy.with_stem(str(index)), self.digest)
                reopen.assert_called_once()


if __name__ == "__main__":
    unittest.main()
