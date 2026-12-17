"""End-to-end integration of the unified engine. All writes target disposable copies."""
from __future__ import annotations

from contextlib import redirect_stdout
from dataclasses import replace
from http.client import HTTPConnection
from io import StringIO
import json
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
import threading
import time
import unittest
from unittest.mock import patch

from engine import cli
from tests.fake_hmi import install_fakes
from engine.adapters.hmi.mcgs_pro import ProBindingConfig
from engine.adapters.plc.codesys_plcopen import CodesysPlcopenAdapter
from engine.core.hmi_reference_scanner import VariableReferenceReport
from engine.core.ifa_watcher import IfaProjectWatcher
from engine.core.orchestrator import Orchestrator
from engine.core.reconciler import HmiVariableRecord
from engine.core.registry_db import RegistryDB
from engine.core.rollback import create_backup
from engine.core.watcher import ProjectWatcher, SingleFileWatcher
from engine.ir.models import BindingConfig
from engine.server import EngineServer, dispatch

FIXTURES = Path(__file__).parent / "fixtures"
SOURCES = {"tia_portal": FIXTURES, "inovance_ifa": FIXTURES / "ifa/raw",
           "tabular_plc": FIXTURES / "generic_plc/siemens.csv",
           "codesys_plcopen": FIXTURES / "generic_plc/codesys.xml"}


class UnifiedIntegration(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.db = RegistryDB(self.root / "registry.db")
        self.addCleanup(self.db.close)
        self.engine = install_fakes(Orchestrator(self.db, debounce_seconds=0.03, poll_interval=0.01))
        self.addCleanup(self.engine.close)

    def binding(self, plc="tia_portal", hmi="mcgs_stu", **changes):
        source = SOURCES[plc]
        options = dict(hmi_device="设备0", plc_platform=plc, hmi_platform=hmi, name=plc + hmi,
                       plc_project_path=str(source), plc_cpu="PLC_1",
                       hmi_project_path=str(self.root / ("source.MCP" if hmi == "mcgs_pro" else "source.MCS")))
        if source.is_dir():
            options["plc_filter"] = {"raw_root": str(source)}
            options["plc_project_path"] = str(self.root / ("test.fasln" if plc == "inovance_ifa" else "test.ap21"))
        options.update(changes)
        return self.engine.save_binding(BindingConfig(**options))

    def seed_existing(self, b):
        """A pre-existing catalogue for read-only comparisons. Never call production apply."""
        scan = self.engine.scan(b.binding_id)
        self.assertFalse(scan["real_write_supported"])
        plan = self.db.get_run(b.binding_id, scan["run_id"])["plan"]
        result = self.engine._hmi(b).execute(b, plan.items, dry_run=False)
        self.assertTrue(result.upserts)
        self.db.save_mappings(b.binding_id, result.upserts)

    def test_ifa_missing_type_never_authorizes_cleanup_or_adoption(self):
        from engine.ir.models import HmiChannelSnapshot
        source = self.root / "input.xml"
        source.write_text("""<project><contentHeader name="Line" appName="Run" deviceName="CPU-A"/>
            <instances><configurations><configuration><resource><globalVars name="Cell">
            <variable name="Pressure"><type><INT/></type><attribute name="NetAccess" value="0"/></variable>
            <variable name="Missing"><type><derived name="Uninstalled"/></type>
            <attribute name="symbol" value="public"/></variable></globalVars></resource></configuration>
            </configurations></instances></project>""", encoding="utf-8")
        for tracked in (False, True):
            b = self.binding("inovance_ifa", plc_project_path=str(source), plc_cpu="CPU-A",
                             hmi_project_path=str(self.root / f"target-{tracked}.MCS"),
                             plc_filter={"raw_root": str(source)}, hmi_mode="offline_mcs",
                             hmi_driver="inovance_freetag")
            bid = b.binding_id
            adapter = self.engine._plc(b)
            pressure, = adapter.collect(b, raw_root=source)
            self.assertIs(adapter.last_receipt["complete"], False)
            self.assertTrue(adapter.last_receipt["warnings"])
            def mapped(name, ident):
                path = "Run.Cell." + name
                return replace(pressure, symbolic_path=path, hmi_channel_path=path, hmi_var_id=ident,
                               canonical_key=pressure.canonical_key.replace("Pressure", name).replace(
                                   "pressure", name.lower()), hmi_var_name=name, content_hash="")
            saved = [mapped("Pressure", 31), mapped("Missing", 32)]
            self.engine.hmi.store(b, [HmiChannelSnapshot(canonical_key=t.canonical_key,
                symbolic_path=t.symbolic_path, hmi_channel_path=t.hmi_channel_path, hmi_var_name=t.hmi_var_name,
                hmi_var_id=t.hmi_var_id, mcgs_kind=t.mcgs_kind, canonical_type=t.canonical_type,
                rw_dir=0, references=[]) for t in saved])
            if tracked:
                self.db.save_mappings(bid, [saved[0]])
            prior = self.db.list_mappings(bid)
            digest = self.engine.hmi.fingerprint(b)
            with self.subTest(tracked=tracked), patch.object(self.engine, "_executor",
                    side_effect=AssertionError("unexpected write")), patch.object(self.db,
                    "archive_retired_mappings", side_effect=AssertionError("unexpected archive")):
                for auto in (False, True):
                    result = self.engine.scan(bid, auto_execute_safe=auto)
                    self.assertTrue(result["collection"]["partial_export"])
                    self.assertFalse(result["collection"]["complete"])
                    self.assertEqual(result["adoptable_count"], 0)
                    self.assertIsNone(result["auto_applied_result"])
                    run = result["run_id"]
                    row = self.db.get_run(bid, run)
                    self.assertTrue(row["context"]["partial_export"])
                    changes = row["plan"].items
                    self.assertTrue(any(i.hmi_var_id == 32 or "Missing" in i.symbolic_path for i in changes))
                    self.assertFalse(any(i.action in ("DELETE", "VISIBILITY_REVOKED", "RENAME_CANDIDATE")
                                         or i.approved_channel_paths for i in changes))
                    with self.assertRaisesRegex(ValueError, "预览|不完整"):
                        self.engine.apply(bid, run, item_ids=[i.item_id for i in changes])
                    with self.assertRaisesRegex(ValueError, "预览|不完整"):
                        self.engine.adopt_baseline(bid, run_id=run)
                    self.assertEqual(self.db.list_mappings(bid), prior)
                    self.assertEqual(self.engine.hmi.fingerprint(b), digest)

    def test_partial_export_cannot_authorize_visibility_revocation_or_manual_replay(self):
        binding = self.binding()
        bid = binding.binding_id
        self.engine.scan(bid, auto_execute_safe=True)
        saved = self.db.list_mappings(bid)
        self.assertTrue(saved)
        plc = self.engine._plc(binding)
        revoked = [replace(t, external_visible=False, content_hash="") for t in saved]
        with patch.object(plc, "collect", return_value=revoked), patch.object(plc, "last_receipt",
                dict(resolved_cpu=binding.plc_cpu, partial_export=True, complete=False, raw_root=str(FIXTURES))), \
                patch.object(self.engine, "_executor", side_effect=AssertionError("write")):
            result = self.engine.scan(bid, auto_execute_safe=True)
            self.assertTrue(result["collection"]["partial_export"])
            self.assertIsNone(result["auto_applied_result"])
            run = result["run_id"]
            blocked = self.db.get_run(bid, run)["plan"].items
            self.assertTrue(blocked)
            for item in blocked:
                self.assertEqual(item.action, "CONFLICT_HMI_DRIFT")
                self.assertEqual(item.execution_tier, "require_confirm")
                self.assertFalse(item.approved_channel_paths)
                self.assertEqual(item.cleanup_mode, "review_only")
            with self.assertRaisesRegex(ValueError, "预览"):
                self.engine.apply(bid, run, item_ids=[blocked[0].item_id])
            with self.assertRaisesRegex(ValueError, "预览"):
                self.engine.adopt_baseline(bid, run_id=run)
        self.assertEqual(self.db.list_mappings(bid), saved)

    def test_all_eight_routes_plan_apply_rescan_rollback(self):
        for platform in SOURCES:
            for target in ("mcgs_stu", "mcgs_pro"):
                with self.subTest(platform=platform, target=target):
                    b = self.binding(platform, target)
                    bid = b.binding_id
                    plc = self.engine._plc(b)
                    self.assertEqual(plc.capabilities.platform, platform)
                    hmi = self.engine._hmi(b)
                    self.assertEqual(hmi.capabilities.platform, target)
                    with patch.object(plc, "collect", wraps=plc.collect) as read:
                        scan = self.engine.scan(bid)
                        read.assert_called_once()
                    if platform in ("tabular_plc", "codesys_plcopen") or (
                            platform == "inovance_ifa" and target == "mcgs_pro"):
                        self.assertEqual(scan["execution_mode"], "read_only")
                        self.assertGreater(scan["plan"]["summary"]["total_items"], 0)
                        self.assertFalse(scan["real_write_supported"])
                        with self.assertRaisesRegex(ValueError, "仅支持只读比对"):
                            self.engine.apply(bid, scan["run_id"])
                        with self.assertRaisesRegex(ValueError, "仅支持只读比对"):
                            self.engine.rollback(bid, scan["run_id"])
                        self.assertEqual(self.db.list_backups(bid), [])
                        continue
                    self.assertEqual(scan["execution_mode"], "offline_mcp" if target == "mcgs_pro" else
                                     "offline_mcs_freetag" if platform == "inovance_ifa" else "offline_mcs")
                    count = scan["plan"]["summary"]["auto_apply_count"]
                    self.assertGreater(count, 0)
                    self.assertEqual(scan["plan"]["summary"]["by_action"], {"ADD": count})
                    applied = self.engine.apply(bid, scan["run_id"])
                    self.assertEqual(applied["applied_count"], count)
                    self.assertFalse(applied["native_compile_verified"])
                    self.assertEqual(len(self.db.list_mappings(bid)), count)
                    self.assertEqual(self.engine.scan(bid)["plan"]["items"], [])
                    self.engine.rollback(bid, applied["backup_id"])
                    self.assertEqual(self.db.list_mappings(bid), [])
                    self.assertEqual(hmi.snapshot_full(b), ([], [], {}))
                    self.assertFalse(Path(b.hmi_project_path).exists())

    def _mixed(self, target):
        raw = shutil.copytree(FIXTURES, self.root / target)
        b = self.binding(hmi=target, plc_filter={"raw_root": str(raw)})
        bid = b.binding_id
        hmi = self.engine._hmi(b)
        self.engine.scan(bid, auto_execute_safe=True)
        channels, variables, refs = hmi.snapshot_full(b)
        for i, name in enumerate(("孤儿", "画面内部变量", "缺少证据", "系统变量"), 51):
            variables.append(HmiVariableRecord(name, i, 2, is_system=i == 54))
            refs[name] = VariableReferenceReport(name, i, i == 54, (), ("画面/温度",) if i == 52 else (), i != 53)
        hmi.store(b, channels, variables, refs)
        shutil.copyfile(raw / "changed_DB.xml.input", raw / "db/DB_工艺.xml")
        return b, self.engine.scan(bid)

    def test_one_mixed_commit_per_target_and_exact_rollback(self):
        for target in ("mcgs_stu", "mcgs_pro"):
            with self.subTest(target=target):
                b, scan = self._mixed(target)
                bid = b.binding_id
                hmi = self.engine._hmi(b)
                before = hmi.path(b).read_bytes()
                history = self.db.list_mappings(bid)
                actions = ("DELETE", "ORPHAN_HMI_VARIABLE", "RENAME_CANDIDATE", "ADD")
                selected = {i["action"]: i for i in scan["plan"]["items"] if i["action"] in actions}
                self.assertEqual(set(selected), set(actions))
                self.assertEqual(scan["plan"]["summary"]["by_action"]["ORPHAN_HMI_VARIABLE"], 1)
                self.assertEqual(selected["ORPHAN_HMI_VARIABLE"]["hmi_var_name"], "孤儿")
                for key in actions[:2]:
                    self.assertTrue(selected[key]["requires_reference_check"])
                    self.assertEqual(selected[key]["execution_tier"], "auto_apply")
                rename = selected["RENAME_CANDIDATE"]
                old = next(t for t in history if t.symbolic_path == rename["old_symbolic_path"])
                opts = dict(item_ids=[selected[k]["item_id"] for k in reversed(actions)],
                            rename_modes={rename["item_id"]: "keep_hmi_alias"})
                with patch("engine.core.orchestrator.create_backup", wraps=create_backup) as backup, \
                        patch.object(hmi, "persist", wraps=hmi.persist) as publish:
                    preview = self.engine.apply(bid, scan["run_id"], dry_run=True, **opts)
                    self.assertEqual(preview["applied_count"], 4, preview)
                    self.assertEqual(before, hmi.path(b).read_bytes())
                    backup.assert_not_called()
                    publish.assert_not_called()
                    result = self.engine.apply(bid, scan["run_id"], **opts)
                    self.assertEqual(result["applied_count"], 4, result)
                    backup.assert_called_once()
                    publish.assert_called_once()
                channels, variables, _ = hmi.snapshot_full(b)
                current = next(c for c in channels if c.symbolic_path == rename["symbolic_path"])
                self.assertEqual((current.hmi_var_id, current.hmi_var_name), (old.hmi_var_id, old.hmi_var_name))
                names = {v.var_name for v in variables}
                self.assertFalse(names & {"孤儿", selected["DELETE"]["hmi_var_name"]})
                self.assertTrue({"画面内部变量", "缺少证据", "系统变量"} <= names)
                self.assertIn(selected["ADD"]["hmi_var_name"], names)
                self.assertFalse(self.engine.apply(bid, scan["run_id"], **opts)["applied_count"])
                self.engine.rollback(bid, result["backup_id"])
                self.assertEqual(hmi.path(b).read_bytes(), before)
                self.assertEqual(self.db.list_mappings(bid), history)

    def test_commit_failure_compensates_file_and_mappings(self):
        b, scan = self._mixed("mcgs_stu")
        bid = b.binding_id
        original = self.engine.hmi.path(b).read_bytes()
        history = self.db.list_mappings(bid)
        backups = self.db.list_backups(bid)
        with patch.object(self.db, "record_apply", side_effect=RuntimeError("rollback")):
            with self.assertRaisesRegex(RuntimeError, "rollback"):
                self.engine.apply(bid, scan["run_id"], item_ids=[i["item_id"] for i in scan["plan"]["items"]])
        self.assertEqual(self.engine.hmi.path(b).read_bytes(), original)
        self.assertEqual(self.db.list_mappings(bid), history)
        self.assertEqual(self.db.list_backups(bid), backups)

    def test_filter_retains_revocations_and_native_naming(self):
        naming = {"steps": [{"kind": "prefix", "pattern": "DB_工艺.", "replacement": "设备A_" + "炉" * 35}]}
        b = self.binding(hmi_options={"naming_rules": naming})
        bid = b.binding_id
        initial = next(i for i in self.engine.scan(bid)["plan"]["items"]
                       if i["symbolic_path"] == "DB_工艺.温度设定")
        self.assertEqual((initial["hmi_var_name"], initial["execution_tier"]),
                         ("设备A_" + "炉" * 35 + "温度设定", "auto_apply"))
        self.assertFalse(self.db.list_backups(bid))
        naming = {"steps": [{"kind": "prefix", "pattern": "DB_工艺.", "replacement": "设备A_"}]}
        b = self.engine.save_binding(replace(b, hmi_options={"naming_rules": naming}))
        first = self.engine.scan(bid, auto_execute_safe=True)
        alias = next(i["hmi_var_name"] for i in first["plan"]["items"]
                     if i["symbolic_path"] == "DB_工艺.温度设定")
        self.assertEqual(alias, "设备A_温度设定")

        filters = dict(b.plc_filter, filter_rules={"exclude_regex": ["温度设定$"]})
        self.engine.save_binding(replace(b, plc_filter=filters))
        item, = self.engine.scan(bid)["plan"]["items"]
        self.assertEqual((item["action"], item["execution_tier"]), ("VISIBILITY_REVOKED", "require_confirm"))
        self.assertEqual(item["hmi_var_name"], alias)

    def test_address_move_and_codesys_vendor_filter(self):
        source = self.root / "tags.csv"
        source.write_text("Name,Type,Address,Access\nTemp,REAL,DB10.DBD8,RW\n", encoding="utf8")
        b = self.binding("tabular_plc", plc_project_path=str(source))
        self.seed_existing(b)
        source.write_text("Name,Type,Address,Access\nTemp,DINT,DB10.DBD12,RW\n", encoding="utf8")
        changed = self.engine.scan(b.binding_id)
        self.assertGreater(changed["plan"]["summary"]["require_confirm_count"], 0)
        self.assertFalse(changed["plan"]["summary"]["auto_apply_count"])
        xml = self.binding("codesys_plcopen", plc_filter={"exclude_vendors": ["Codesys"]})
        self.assertFalse(CodesysPlcopenAdapter().collect(xml))

    def test_adopt_http_and_alias_table_with_stale_preview(self):
        b = self.binding("inovance_ifa", "mcgs_pro")
        bid = b.binding_id
        self.seed_existing(b)
        stored = self.db.list_mappings(bid)
        self.db.save_mappings(bid, [], replace_all=True)
        scan = self.engine.scan(bid)
        self.assertEqual(scan["adoptable_count"], len(stored))
        self.assertEqual(scan["plan"]["items"], [])
        server = EngineServer(self.db.path, port=0)
        install_fakes(server.engine)
        self.addCleanup(server.server_close)
        thread = threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True)
        thread.start()
        self.addCleanup(thread.join, 2)
        self.addCleanup(server.shutdown)

        def request(route, body=None, *, expect=200):
            conn = HTTPConnection(*server.server_address, timeout=8)
            try:
                conn.request("GET" if body is None else "POST", f"/api/bindings/{bid}/{route}",
                             json.dumps(body).encode() if body is not None else None,
                             {"Content-Type": "application/json"})
                response = conn.getresponse()
                result = json.loads(response.read())
                self.assertEqual(response.status, expect, result)
                return result
            finally:
                conn.close()

        self.assertNotIn("scan_context_json", request("runs")["runs"][0])
        adopted = request("adopt-baseline", {"run_id": scan["run_id"]})
        self.assertEqual(adopted["adopted_count"], len(stored))
        rows = request("aliases")["aliases"]
        rows[0]["alias_locked"] = True
        result = request("aliases/preview", {"aliases": rows})
        self.assertTrue(result["valid"])
        self.assertFalse(request("aliases")["aliases"][0]["alias_locked"])
        update = {"preview": result["preview"]}
        self.assertEqual(request("aliases/apply", update)["applied_count"], 1)
        self.assertTrue(request("aliases")["aliases"][0]["alias_locked"])
        request("aliases/apply", update, expect=400)
        request("aliases/preview", {"file": "local.csv"}, expect=400)
        self.assertFalse(self.engine.scan(bid)["plan"]["items"])

    def test_cli_import_export_preview_and_adopt(self):
        b = self.binding("tabular_plc")
        bid = b.binding_id
        self.seed_existing(b)
        self.db.save_mappings(bid, [], replace_all=True)
        self.engine.scan(bid)

        def invoke(command, *args):
            output = StringIO()
            with redirect_stdout(output), patch("engine.cli.Orchestrator", side_effect=lambda *a, **kw: install_fakes(Orchestrator(*a, **kw))):
                code = cli.main([command, bid, "--db", str(self.db.path), *map(str, args)])
            self.assertEqual(code, 0, output.getvalue())
            return json.loads(output.getvalue())

        self.assertGreater(invoke("adopt-baseline")["adopted_count"], 0)
        csv = self.root / "aliases.csv"
        invoke("aliases-export", "--output", csv)
        self.assertTrue(invoke("aliases-preview", "--file", csv)["valid"])
        rows = invoke("aliases")["aliases"]
        rows[0]["alias_locked"] = True
        out = self.root / "preview.json"
        invoke("aliases-preview", "--rows", json.dumps(rows), "--output", out)
        self.assertEqual(invoke("aliases-apply", "--preview-file", out)["applied_count"], 1)

    def test_native_modes_without_cli_grants_and_restricted_replay(self):
        for mode, target in (("offline_mcs", "mcgs_stu"), ("online_stu", "mcgs_stu"),
                             ("offline_mcp", "mcgs_pro"), ("online_pro", "mcgs_pro")):
            with self.subTest(mode=mode):
                b = self.binding(hmi=target, hmi_mode=mode)
                if target == "mcgs_pro":
                    self.assertIsInstance(b, ProBindingConfig)
                ipc = install_fakes(Orchestrator(self.db, allow_real_bindings=[]))
                self.addCleanup(ipc.close)
                path = f"/api/bindings/{b.binding_id}/scan"
                self.assertTrue(dispatch(ipc, "POST", path, {})["real_write_supported"])
                with self.assertRaisesRegex(ValueError, "采集目录"):
                    dispatch(ipc, "POST", path, {"raw_root": "override"})

    def test_watchers_and_saved_ifa_run(self):
        for name, expected in (("tia_portal", ProjectWatcher), ("tabular_plc", SingleFileWatcher),
                               ("codesys_plcopen", SingleFileWatcher), ("inovance_ifa", IfaProjectWatcher)):
            b = self.binding(name)
            source = Path(b.plc_project_path)
            if name == "inovance_ifa":
                source.write_bytes(b"initial")
            bid = b.binding_id
            self.engine.start_watch(bid)
            watcher = self.engine._watchers[bid]
            self.assertIs(type(watcher), expected)
            if expected is SingleFileWatcher:
                self.assertEqual(watcher.targets, (source,))
            if name == "inovance_ifa":
                time.sleep(0.08)
                source.write_bytes(b"saved project metadata")
                deadline = time.monotonic() + 6
                while not self.db.list_mappings(bid) and time.monotonic() < deadline:
                    time.sleep(0.02)
                run, = self.db.list_runs(bid)
                self.assertEqual((run["trigger"], run["status"]), ("watch", "applied"))
            self.engine.stop_watch(bid)

    def test_unproven_delete_blocked_even_with_static_opt_in(self):
        b = self.binding("tabular_plc")
        bid = b.binding_id
        self.seed_existing(b)
        channels, variables, refs = self.engine.hmi.snapshot_full(b)
        victim = next(c for c in channels if c.symbolic_path.endswith("Enable"))
        refs.pop(victim.hmi_var_name.casefold())
        self.engine.hmi.store(b, channels, variables, refs)
        changed = self.root / "fewer.csv"
        source = SOURCES["tabular_plc"].read_text("utf-8-sig").splitlines()
        changed.write_text("\n".join([source[0], *source[2:]]), encoding="utf8")
        scan = self.engine.scan(bid, raw_root=changed)
        deletion, = [i for i in scan["plan"]["items"] if i["action"] == "DELETE"]
        self.assertEqual(deletion["cleanup_mode"], "review_only")
        self.assertIsNone(deletion["hmi_references"])
        with self.assertRaisesRegex(ValueError, "只读"):
            self.engine.apply(bid, scan["run_id"], item_ids=[deletion["item_id"]], allow_static_cleanup=True)
        self.assertFalse(self.db.list_backups(bid))

    def test_filtered_table_and_codesys_cannot_authorize_revocation(self):
        for platform in ("tabular_plc", "codesys_plcopen"):
            with self.subTest(platform=platform):
                b = self.binding(platform)
                self.seed_existing(b)
                count = len(self.db.list_mappings(b.binding_id))
                self.engine.save_binding(replace(b, plc_filter={"include_prefixes": ["not_these_points"],
                                                                "eligible_only": True}))
                result = self.engine.scan(b.binding_id, auto_execute_safe=True)
                self.assertGreater(count, 0)
                self.assertTrue(result["collection"]["partial_export"])
                self.assertTrue(result["collection"]["preview_only"])
                self.assertEqual(result["plan"]["summary"]["by_action"], {"CONFLICT_HMI_DRIFT": count})
                plan = self.db.get_run(b.binding_id, result["run_id"])["plan"]
                self.assertTrue(all(i.cleanup_mode == "review_only" and not i.approved_channel_paths
                                    for i in plan.items))
                with self.assertRaisesRegex(ValueError, "只读比对"):
                    self.engine.apply(b.binding_id, result["run_id"], item_ids=[plan.items[0].item_id])
                with self.assertRaisesRegex(ValueError, "预览"):
                    self.engine.adopt_baseline(b.binding_id, run_id=result["run_id"])
                self.assertEqual(len(self.db.list_mappings(b.binding_id)), count)
                self.assertIsNone(result["auto_applied_result"])

    def test_cold_rename_and_untracked_deletion(self):
        path = self.root / "old.csv"

        def source(temp, second):
            path.write_text("Name,Type,Address,Access,Comment,Group\n"
                            f"{temp},REAL,DB5.DBD4,RW,温区控制给定,Area\n"
                            f"{second}\n", encoding="utf8")

        source("TempOld", "Removed,BOOL,DB5.DBX0.0,RW,删除旧点,Area")
        b = self.binding("tabular_plc", plc_project_path=str(path))
        bid = b.binding_id
        self.seed_existing(b)
        self.db.save_mappings(bid, [], replace_all=True)
        source("TempNew", "New,INT,DB5.DBW12,RW,新增点位,Area")
        scan = self.engine.scan(bid)
        self.assertEqual(scan["plan"]["summary"]["by_action"], {"RENAME_CANDIDATE": 1, "DELETE": 1, "ADD": 1})
        with self.assertRaisesRegex(ValueError, "只读"):
            self.engine.apply(bid, scan["run_id"], item_ids=[i["item_id"] for i in scan["plan"]["items"]])
        self.assertEqual(self.engine.scan(bid)["plan"]["summary"], scan["plan"]["summary"])

    def test_stale_adoption_rejected_and_openapi_watcher_resumed(self):
        b = self.binding()
        bid = b.binding_id
        self.engine.scan(bid, auto_execute_safe=True)
        self.db.save_mappings(bid, [], replace_all=True)
        stale = self.engine.scan(bid)
        current = self.engine.scan(bid)
        with self.assertRaises(ValueError):
            self.engine.adopt_baseline(bid, run_id=stale["run_id"])
        channels = self.engine.hmi.snapshot(b)
        channels[0].hmi_var_name = "已改名"
        self.engine.hmi.store(b, channels)
        with self.assertRaises(ValueError):
            self.engine.adopt_baseline(bid, run_id=current["run_id"])
        self.assertEqual(self.db.list_mappings(bid), [])
        ipc = Orchestrator(self.db, allow_real_bindings=[])
        self.addCleanup(ipc.close)
        local = self.binding("inovance_ifa", plc_filter={"ifa_mode": "openapi"})
        self.db.set_watch(local.binding_id, True)
        with patch.object(ipc, "start_watch") as resume:
            ipc.resume_watchers()
            resume.assert_called_with(local.binding_id)
        with patch.object(ipc, "scan", return_value={"ok": True}) as scan:
            dispatch(ipc, "POST", f"/api/bindings/{local.binding_id}/scan", {})
            scan.assert_called_once()

    def test_static_rescan_never_clears_positive_evidence(self):
        from engine.adapters.hmi.mcgs_stu_cleanup import CleanupInventory
        from engine.adapters.hmi.stu_inventory import _supplement
        from engine.core.reconciler import validate_cleanup_references

        proof = dict(var_name="工艺点", var_id=41, is_system=False, scan_complete=True, uncovered_areas=[],
                     device_channels=[], external_references=[], project_sha256="before")
        inventory = CleanupInventory([], [], {"工艺点": proof}, {"project_sha256": "before"})
        v = HmiVariableRecord("工艺点", 41, 2)
        for allowed, hits, safe in ((False, (), True), (True, ("画面/控件",), False), (True, (), True)):
            refs = {"工艺点": VariableReferenceReport("工艺点", 41, False, (), hits, False, ("未覆盖",))}
            _supplement(refs, inventory, "before", allow_static=allowed)
            if safe:
                validate_cleanup_references(v, None, refs["工艺点"])
            else:
                with self.assertRaises(ValueError):
                    validate_cleanup_references(v, None, refs["工艺点"])
        with self.assertRaises(ValueError):
            _supplement(refs, inventory, "after", allow_static=True)
