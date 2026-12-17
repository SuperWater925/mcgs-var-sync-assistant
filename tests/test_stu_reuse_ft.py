"""FreeTag native import replay after a verified in-place detach/rename."""
from dataclasses import replace
import json
import subprocess
from unittest import TestCase
from unittest.mock import Mock, patch

from engine.adapters.hmi import mcgs_stu_freetag as ft, stu_comments, stu_daemon
from engine.adapters.hmi.stu_delete_capability import ENGINE_SHA256
from engine.core.diff_engine import build_plan
from tests import test_inovance_ifa as ifa


class FreeTagReuse(TestCase):
    def setUp(self):
        f = self.f = ifa.OnlineContractTests()
        self.addCleanup(f.doCleanups)
        f.setUp()
        f.identity.update(engine_sha256=ENGINE_SHA256)
        self.scope = "Application.触摸屏保持."
        self.prefix = "设备0_Application_触摸屏保持_"

        def tag(key):
            path = self.scope + key
            return replace(f.item.new_tag, canonical_key="ifa::" + path, symbolic_path=path,
                           symbol_parts=path.split("."), content_hash="")

        self.items = build_plan([], [tag("dddd"), tag("eeee")], [], binding=f.binding).items
        self.name = self.prefix + "dddd"
        self.reuse = {self.name: (7, 1, 1)}
        f.records = [dict(index=0, native_id=6, name="设备0_通讯状态", native_type=2, comment=""),
                     dict(index=1, native_id=7, name=self.name, native_type=1, comment="原注释"),
                     dict(index=2, native_id=9, name=self.prefix + "bbbb", native_type=1, comment="")]
        f.rows = [dict(tag_name="通讯状态", var_name="设备0_通讯状态", var_type=2, data_type=3,
                       vector_index=0, ch_index=-2, rw_dir=2),
                  dict(tag_name=self.scope + "bbbb", var_name=self.prefix + "bbbb", var_type=1,
                       data_type=0, vector_index=1, ch_index=5, rw_dir=2)]
        self.leaves = [dict(f.leaf, path=self.scope + k) for k in ("dddd", "bbbb", "eeee")]
        f.bridge._worker.return_value = self.leaves
        f.bridge.runner = self.reply

    def reply(self, argv, *, cwd):
        f = self.f
        if "--op" in argv:
            result = f.reply(argv, cwd=cwd)
            if result["op"] == "project-save":
                result.update(channel_obj_ids_verified=True, ids_reindexed=False)
                if f.fault == "swapped":
                    a, b = f.records[1:]
                    f.records[1:] = [dict(b, index=1), dict(a, index=2)]
            return result
        f.calls.append("sync")
        self.assertIn("--no-save", argv)
        specs = json.loads((cwd / "tags.json").read_bytes())
        expected = self.items[0].new_tag
        self.assertEqual(specs[0], dict(tag=expected.symbolic_path, var_name=self.name, native_type=expected.mcgs_kind))
        for spec in specs:
            n = len(f.rows)
            leaf = next(r for r in self.leaves if r["path"] == spec["tag"])
            f.rows.append(dict(f.rows[1], vector_index=n, ch_index=n + 6,
                               var_type=spec["native_type"], data_type=leaf["tcode"],
                               tag_name=spec["tag"], var_name=spec["var_name"], rw_dir=leaf["rw_dir"]))
            if spec["var_name"] != self.name:
                f.records.append(dict(index=3, name=spec["var_name"], native_id=10, native_type=1,
                                      comment=spec["comment"]))
        n = len(specs)
        f.expect_save_data = n > 1
        imported = dict(f.identity, op="device-freetag-import", status="imported_unsaved",
                        operation_phase="complete", device_name=f.binding.hmi_device,
                        ui_path=ft.DRIVER + ".ui", write_attempted=True, read_only=False,
                        automatic_retry=False, xml_loaded_and_parsed=True, tag_tree_updated=True,
                        project_saved=False, device_module_saved=False, data_module_saved=False,
                        requested_tag_count=n, added_or_updated_channel_request_count=n,
                        created_variable_count=n - 1, skipped_existing_channel_count=0,
                        preserved_binding_count=2, reused_variable_count=3, channels_before_count=2,
                        channels_after_add_count=2 + n, channels_after_count=2 + n,
                        bound_channels_after_count=2 + n, total_data_count=len(f.records))
        if f.fault == "reused":
            imported["reused_variable_count"] = 1
        elif f.fault == "created":
            imported["created_variable_count"] = n
        elif f.fault == "identity":
            f.records[1]["native_id"] = 42
        check = dict(ok=True, native_compile_verified=True, errors=0)
        full = {**f.identity, "op": "compile", **check}
        (cwd / "05_compile.json").write_text(json.dumps(full), encoding="utf-8")
        verify = dict(readback_ok=True, channels_before=2, channels_after=n + 2, bound_channels_after=n + 2,
                      total_variables_after=len(f.records), missing_requested_tags=[], unbound_requested_tags=[],
                      missing_bound_variables=[], broken_old_bindings=[])
        stages = dict(capabilities=dict(ok=True), device_freetag_import=imported, compile=check,
                      readback_verify=verify)
        return dict(ok=True, device=f.binding.hmi_device, errors=[], project=str(f.project), stages=stages)

    def commit(self, *, mixed=False):
        f = self.f
        return f.bridge.execute_online(f.binding, self.items if mixed else self.items[:1],
                                       **f.args, dry_run=False, backup=f.backup(), reuse=self.reuse)

    def test_warm_rebind_and_fresh_add_preserve_first_row_and_original_comment(self):
        f = self.f
        f.bridge.runner = ft._run

        def worker(argv, *, cwd, env, timeout):
            self.assertEqual(argv[7], "sync-plc-online")
            return subprocess.CompletedProcess(argv, 0, json.dumps(self.reply(argv, cwd=cwd)), "")

        with (patch.object(stu_daemon, "run_stu", side_effect=worker),
              patch.object(stu_daemon, "read_stu_data", return_value=self.leaves)):
            result = self.commit(mixed=True)
        self.assertEqual([r["name"] for r in f.records[1:]], [self.prefix + k for k in ("dddd", "bbbb", "eeee")])
        self.assertEqual([(t.hmi_var_id, t.comment) for t in result.upserts], [(7, "原注释"), (10, "")])
        self.assertEqual(result.receipt["created_variable_count"], 1)
        self.assertEqual(result.receipt["reused_variable_count"], 1)
        self.assertTrue(result.receipt["channel_obj_ids_verified"])
        self.assertFalse(result.receipt["project_closed"] or result.receipt["project_reopened"])
        self.assertEqual(f.calls.count("sync"), 1)
        self.assertEqual(f.calls.count("project-save"), 1)

    def test_reused_comment_patched_only_after_unchanged_id_and_order(self):
        item = self.items[0]
        item.new_tag = replace(item.new_tag, comment="新注释", comment_available=True, content_hash="")

        def edit(bridge, before, edits, offline, work, current_sha, backup, ro):
            (tag, requested), = edits
            self.assertEqual((tag.hmi_var_id, tag.comment, requested), (7, "原注释", "新注释"))
            self.assertEqual(self.f.calls[-3:], ["project-save", "device-catalog", "data-catalog"])
            return current_sha

        with (patch.object(stu_comments._Notes, "from_binding", return_value=Mock()),
              patch.object(stu_comments, "_preimage", return_value=Mock()),
              patch.object(stu_comments, "_edit", side_effect=edit) as repair):
            result = self.commit()
        repair.assert_called_once()
        self.assertEqual(result.upserts[0].comment, "新注释")
        self.assertEqual(result.receipt["created_variable_count"], 0)

    def test_keep_alias_and_rebind_numeric_type_with_native_direction(self):
        self.name = self.prefix + "aaaa"
        self.reuse = {self.name: (7, 1, 2)}
        self.f.records[1].update(name=self.name, native_type=2)
        item = self.items[0]
        item.alias_locked, item.hmi_var_name = True, self.name
        item.new_tag = replace(item.new_tag, alias_locked=True, hmi_var_name=self.name,
                               mcgs_kind=2, canonical_type="Float32", iec_type="REAL",
                               access="RO", external_writable=False, content_hash="")
        self.leaves[0].update(kind=2, type_name="T_REAL", tcode=9, rw_dir=0)
        result = self.commit()
        tag, = result.upserts
        self.assertEqual((tag.hmi_var_id, tag.hmi_var_name, tag.hmi_channel_path),
                         (7, self.name, self.scope + "dddd"))
        self.assertEqual((tag.access, tag.rw_dir, tag.canonical_type), ("RO", 0, "Float32"))
        self.assertEqual(result.receipt["created_variable_count"], 0)
        self.assertEqual(result.receipt["reused_variable_count"], 1)

    def test_wrong_id_position_kind_spelling_or_unreviewed_collision_blocked(self):
        f = self.f
        for reuse in (None, {self.name: (8, 1, 1)}, {self.name: (7, 2, 1)},
                      {self.name: (7, 1, 2)}, {self.name.upper(): (7, 1, 1)}):
            with self.subTest(reuse=reuse), self.assertRaises((RuntimeError, ValueError)):
                f.bridge.execute_online(f.binding, self.items, reuse=reuse, **f.args)
        f.rows[1]["var_name"] = self.name
        with self.assertRaisesRegex(RuntimeError, "仍有设备通道绑定"):
            self.commit()
        self.assertNotIn("sync", f.calls)

    def test_unexpected_reuse_count_blocks_save(self):
        self.f.fault = "reused"
        with self.assertRaisesRegex(RuntimeError, "禁止重放"):
            self.commit()
        self.assertNotIn("project-save", self.f.calls)

    def test_accidental_append_blocks_save(self):
        self.f.fault = "created"
        with self.assertRaisesRegex(RuntimeError, "禁止重放"):
            self.commit()
        self.assertNotIn("project-save", self.f.calls)

    def test_id_drift_blocks_save(self):
        self.f.fault = "identity"
        with self.assertRaisesRegex(RuntimeError, "禁止重放"):
            self.commit()
        self.assertNotIn("project-save", self.f.calls)

    def test_order_drift_after_save_blocks_publication(self):
        self.f.fault = "swapped"
        with self.assertRaisesRegex(RuntimeError, "禁止重放"):
            self.commit()
        self.assertEqual(self.f.calls.count("project-save"), 1)
