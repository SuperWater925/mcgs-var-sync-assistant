"""Synthetic iFA projects and read-only RPC doubles. No editor or tool required."""
from dataclasses import replace
import gzip
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from engine.adapters.plc import inovance_ifa as ifa
from engine.core.ifa_watcher import IfaProjectWatcher, discover_ifa_files
from engine.ir.models import BindingConfig


def varint(n):
    return bytes([n]) if n < 128 else bytes([(n & 127) | 128]) + varint(n >> 7)


def field(index, value):
    payload = value.encode() if isinstance(value, str) else value
    return varint(index * 8 + 2) + varint(len(payload)) + payload


def solution(*devices):
    return b"".join(field(2, field(2, field(3, path) + field(4, name))) for path, name in devices)


def compiled(**metadata):
    # A real dictionary record: string table, no object classes, then a
    # typed map of string IDs. A project may have no exported symbols yet.
    strings = [item.encode() for pair in metadata.items() for item in pair]
    header = bytes(20) + varint(len(strings)) + b"".join(
        varint(i) + varint(len(text)) + text for i, text in enumerate(strings))
    return gzip.compress(header + b"\0\x42" + varint(len(metadata)) + b"\x0e\x0e" + bytes(range(len(strings))))


class IfaSyntheticTests(unittest.TestCase):
    def setUp(self):
        self.work = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.cache = self.work / "cache"
        self.folder = self.work / "Line 1.2"
        self.folder.mkdir()
        self.binding = BindingConfig(plc_platform="inovance_ifa", binding_id="站点." + "长" * 200,
                                     hmi_device="--自定义", plc_project_path=str(self.folder))
        self.adapter = ifa.InovanceIfaAdapter(cache_root=self.cache)
        self.exporter = ifa._exporter(ifa.bridge_root())

    def test_unicode_device_and_nested_rebuilds(self):
        project = self.folder / "工段" / "station.fasln"
        device = project.parent / "控制器" / "台架.α №2" / "输出" / "Debug"
        device.mkdir(parents=True)
        project.write_bytes(solution((r"控制器\台架.α №2", "Drive-A")))
        old = device / "车间.应用一.ab123456.ab123456.inoapp"
        latest = device / "车间.应用一.ab123456.cd123456.INOAPP"
        old.write_bytes(compiled(ProjectName="Old"))
        os.utime(old, (10, 10))
        latest.write_bytes(compiled(ProjectName="New", ApplicationName="编译器应用"))
        self.assertEqual(ifa._controllers(self.folder), {"Drive-A": latest})
        self.assertEqual(ifa._controllers(project), {"Drive-A": latest})
        self.assertEqual(ifa.inspect_ifa_cpus(project)[0]["name"], "Drive-A")
        self.assertEqual(self.exporter["find_latest_inoapp_in_project"](str(project)), str(latest))
        self.assertEqual(self.adapter.collect(replace(self.binding, plc_cpu="drive-a")), [])
        receipt = self.adapter.last_receipt
        self.assertEqual(receipt["binding_id"], self.binding.binding_id)
        self.assertEqual(Path(receipt["receipt_path"]).parent, self.cache / self.binding.cache_key)
        data = json.loads(Path(receipt["manifest_path"]).read_bytes())
        self.assertEqual((data["project"]["name"], data["project"]["app_name"]), ("New", "编译器应用"))
        self.assertEqual(receipt["source_path"], str(latest))

    def test_multiple_apps_never_selected_by_mtime(self):
        project = self.folder / "cell.fasln"
        project.write_bytes(solution(("nested/A", "Cell")))
        for app in ("Run-A", "Run-B"):
            (self.folder / f"plant.{app}.00000000.11111111.inoapp").write_bytes(compiled())
        cpus = ifa._controllers(project)
        self.assertEqual(set(cpus), {"Cell/Run-A", "Cell/Run-B"})
        with self.assertRaisesRegex(ValueError, "多个"):
            self.adapter.build_command(self.binding, self.work)
        self.assertEqual(self.adapter.build_command(replace(self.binding, plc_cpu="cell/run-B"),
                                                    self.work)[-1], str(cpus["Cell/Run-B"]))
        with self.assertRaisesRegex(ValueError, "多个"):
            self.exporter["find_latest_inoapp_in_project"](str(project))

    def test_metadata_direct_and_replaced_inoapp(self):
        original = self.folder / "Plant.Control.00000000.11111111.inoapp"
        original.write_bytes(compiled(DeviceName="Controller-α", ApplicationName="Cell-X"))
        self.assertEqual(ifa.inspect_ifa_cpus(original)[0]["name"], "Controller-α")
        changed = original.rename(self.folder / "Plant.Control.00000000.22222222.inoapp")
        self.assertEqual(ifa._controllers(original), {"Controller-α": changed})
        self.assertEqual(self.adapter.collect(replace(self.binding, plc_project_path=str(original))), [])
        self.assertEqual(self.adapter.last_receipt["resolved_cpu"], "Controller-α")

    def test_configurable_limits_and_explicit_targets(self):
        data = solution(*[(f"机组/接口 {i}", f"CPU-{i}") for i in range(150)])
        project = self.folder / "main.fasln"
        project.write_bytes(data)
        self.assertEqual(len(ifa._solution_devices(project)), 150)
        with patch.dict(os.environ, {"MCGS_IFA_MAX_BYTES": str(len(data) - 1)}):
            with self.assertRaisesRegex(ValueError, "MCGS_IFA_MAX_BYTES"):
                ifa._solution_devices(project)
        targets = [self.folder / f"build.{i}.inoapp" for i in range(520)]
        self.assertEqual(len(IfaProjectWatcher(project, Mock(), targets=targets).targets), len(targets))

    def test_discovery_confines_implicit_children_to_root(self):
        linked = self.folder / "alias"
        linked.mkdir()
        external = self.work / "unrelated"
        external.mkdir()
        (external / "private.inoapp").touch()
        original = Path.resolve
        def resolve(path, *args, **kwargs):
            return external if path == linked else original(path, *args, **kwargs)
        with patch.object(Path, "resolve", resolve):
            self.assertEqual(list(discover_ifa_files(self.folder)), [])
        self.assertEqual(ifa._local_path(linked / ".."), self.folder)

    def test_generated_symbol_aliases_nested_arrays_and_readonly(self):
        source = self.folder / "generated_plc.Unit.Custom.xml"
        source.write_text("""<Symbolconfiguration><Header><ProjectInfo devicename="Unit" appname="Run"/></Header>
        <TypeList>
          <TypeString name="Text" length="20"/>
          <TypeEnum name="State" basetype="USINT"/>
          <TypeSubrange name="Range" basetype="State"/>
          <TypeAlias name="Mode" basetype="Range"/>
          <TypeUserDef name="Block"><UserDefElement name="Msg" type="Text"/>
            <UserDefElement name="Value" type="Mode" access="public"/></TypeUserDef>
          <TypeArray name="Rows" basetype="Block"><ArrayDim minrange="-1" maxrange="0"/></TypeArray>
        </TypeList><NodeList><Node name="Line"><Node name="Run"><Node name="机组">
        <Node name="Data" type="Rows" access="readonly"/></Node></Node></Node></NodeList>
        </Symbolconfiguration>""", encoding="utf-8")
        (self.folder / "unrelated.json").write_text("{}", "utf-8")
        tags = self.adapter.collect(self.binding, raw_root=self.folder)
        self.assertEqual(len(tags), 4)
        self.assertEqual(tags[0].symbolic_path, "Line.Run.机组.Data[-1].Msg")
        self.assertEqual(tags[0].string_length, 20)
        self.assertEqual(tags[1].canonical_type, "UInt8")
        self.assertTrue(all(t.eligibility == "eligible" and t.container_name == "机组" and t.access == "RO"
                            for t in tags))
        self.assertEqual(ifa.inspect_ifa_cpus(source)[0]["name"], "Unit")
        self.assertEqual(IfaProjectWatcher(source, Mock()).targets, (source,))

    def test_short_names_foreign_gvl_temporal_types_and_zero_access(self):
        path = self.folder / "tags.json"
        types = ["BIT", "TIME", "LTIME", "DATE", "TOD", "DT", "CHAR", "WCHAR"]
        tags = [dict(plc_tag="X" if i == 0 else f"Plant.Scope.Cell.X{i}", gvl="Control",
                     iec_type=kind, rw_dir=0) for i, kind in enumerate(types)]
        path.write_text(json.dumps({"tags": tags}), encoding="utf-8")
        result = self.adapter.collect(self.binding, raw_root=path)
        self.assertEqual([t.canonical_type for t in result],
                         ["Bool", "Time", "Time", "Date", "Time", "DateTime", "UInt8", "UInt16"])
        self.assertTrue(all(t.access == "RO" and t.eligibility == "eligible" and
                            t.container_name == "Control" for t in result))
        self.assertEqual(ifa.inspect_ifa_cpus(path)[0]["name"], "tags")
        self.assertEqual(self.adapter.last_receipt["resolved_cpu"], "tags")

    def test_plcopen_metadata_overrides_and_partial_warnings(self):
        source = self.folder / "input.xml"
        source.write_text("""<project><contentHeader name="Line A" appName="Run" deviceName="CPU-A"/>
        <instances><configurations><configuration><resource><globalVars name="Cell">
        <variable name="Pressure"><type><INT/></type><documentation>Pressure value</documentation>
        <attribute name="NetAccess" value="0"/></variable>
        <variable name="Missing"><type><derived name="Uninstalled"/></type>
        <attribute name="symbol" value="public"/></variable>
        </globalVars></resource></configuration></configurations></instances></project>""", encoding="utf-8")
        self.assertEqual(ifa.inspect_ifa_cpus(source)[0]["name"], "CPU-A")
        first, = self.adapter.collect(self.binding, raw_root=source)
        self.assertEqual((first.symbolic_path, first.comment, first.access),
                         ("Run.Cell.Pressure", "Pressure value", "RO"))
        self.assertTrue(self.adapter.last_receipt["warnings"])
        opts = dict(app_name='Namespace.运行', project_name='A & "B"', ifa_addr="unused offline")
        second, = self.adapter.collect(replace(self.binding, plc_filter=opts), raw_root=source)
        self.assertEqual(second.symbolic_path, "Namespace.运行.Cell.Pressure")
        self.assertEqual(second.comment, first.comment)
        self.assertEqual(self.adapter.last_receipt["reused_count"], 0)
        data = json.loads(Path(self.adapter.last_receipt["manifest_path"]).read_bytes())
        self.assertEqual(data["project"]["name"], opts["project_name"])

    def test_explicit_endpoint_inspection_and_probe_only(self):
        options = dict(ifa_mode="openapi", ifa_tool_path=str(self.folder / "iFA接口工具.exe"),
                       ifa_addr="https://[::1]:8123/ifa")
        replies = [dict(data=[dict(Name="Unit-A", Identity="A"), dict(Name="Unit-B", Identity="B")]),
                   dict(data={"revision": 1}), dict(data={"revision": 2})]
        with patch.dict(self.exporter, {"_run_ifa_cli": Mock(side_effect=[json.dumps(x) for x in replies])}):
            probe = ifa.make_ifa_probe(options)
            rpc = self.exporter["_run_ifa_cli"]
            rpc.assert_not_called()
            units = ifa.inspect_ifa_cpus(None, plc_filter=options)
            self.assertEqual([d["name"] for d in units], ["Unit-A", "Unit-B"])
            watcher = IfaProjectWatcher("", Mock(), openapi_probe=probe, probe_interval=0)
            self.assertEqual(watcher.targets, ())
            self.assertNotEqual(watcher._sample(), watcher._sample())
            self.assertEqual([c.args[1] for c in rpc.call_args_list], [["devices"], ["summary"], ["summary"]])
            self.assertTrue(all(c.args[2] == options["ifa_addr"] for c in rpc.call_args_list))

    def test_which_tool_and_explicit_local_enrichment(self):
        file = self.folder / "logic.inoapp"
        file.write_bytes(compiled(DeviceName="A"))
        options = dict(ifa_mode="openapi", ifa_addr="https://host.invalid:7755")
        binding = replace(self.binding, plc_filter=options, plc_cpu="A")
        tool = str(self.folder / "iFA接口工具.exe")
        with patch.dict(os.environ, MCGS_IFA_TOOL=""), patch.object(ifa.shutil, "which", return_value=tool) as which:
            args = self.adapter.build_command(binding, self.work)
            which.assert_called_once_with("iFA接口工具.exe")
        self.assertEqual(args[args.index("--inoapp") + 1], str(file))
        self.assertIn("--device-name=A", args)
        self.assertNotIn("--no-inoapp", args)
        for key in ("ifa_tool", "ifa_tool_path"):
            binding.plc_filter = {**options, key: tool, "no_inoapp": True}
            args = self.adapter.build_command(binding, self.work)
            self.assertEqual(args[args.index("--ifa-tool") + 1], tool)
            self.assertIn("--no-inoapp", args)
            self.assertNotIn("--inoapp", args)
            binding.plc_filter[key] = str(self.folder / "shell.exe")
            with self.assertRaisesRegex(ValueError, "ifa_tool"):
                self.adapter.build_command(binding, self.work)
        for addr in ("file://not-an-api", "http://", "http://bad:98765", "http://bad name:82"):
            with self.assertRaises(ValueError):
                ifa._address(dict(ifa_addr=addr))

    def test_live_does_not_follow_remote_summary_or_guess_cpu(self):
        rpc = Mock(side_effect=[
            json.dumps({"data": [{"Identity": "a", "Name": "A"}, {"Identity": "b", "Name": "B"}]}),
            json.dumps({"data": [{"Identity": "a", "Name": "A"}, {"Identity": "b", "Name": "B"}]}),
            json.dumps({"data": '<project><contentHeader name="Line" appName="Run"/></project>'})])
        read = self.exporter["load_model_from_live_ifa"]
        with patch.dict(read.__globals__, {"_run_ifa_cli": rpc}):
            with self.assertRaisesRegex(RuntimeError, "唯一"):
                read("https://server.invalid", "unused")
            model = read("https://server.invalid", "unused", device_name="b")
        self.assertEqual((model.device_name, model.project_name, model.app_name), ("B", "Line", "Run"))
        self.assertEqual([c.args[1][0] for c in rpc.call_args_list], ["devices", "devices", "call"])
        self.assertEqual(json.loads(rpc.call_args.args[1][2]), {"deviceId": "b"})
        metadata = self.exporter["SymbolEmitter"](model).emit_manifest()["openapi"]
        self.assertEqual(metadata, {"addr": "https://server.invalid", "device_id": "b"})

    def test_pinned_live_identity_does_not_depend_on_a_log_string(self):
        addr = "https://api.invalid:9042/v2"
        name, ident = "Line A/CPU-α", "device/1"
        options = dict(ifa_mode="openapi", ifa_tool=str(self.folder / "iFA接口工具.exe"),
                       ifa_addr=addr, ifa_device_id=ident)
        binding = replace(self.binding, plc_cpu=name, plc_project_path="", plc_filter=options)
        manifest = dict(tags=[], source="localized description", project=dict(device_name=name),
                        openapi=dict(addr=addr, device_id=ident))

        def export(argv, cwd, **kw):
            Path(cwd, "plc_tags_manifest.json").write_text(json.dumps(manifest), "utf-8")
            Path(cwd, "plc_symbols.xml").write_text("<Symbolconfiguration/>", "utf-8")
            return Mock(returncode=0)

        self.adapter.runner = Mock(side_effect=export)
        self.assertEqual(self.adapter.collect(binding), [])
        self.assertEqual(self.adapter.last_receipt["ifa_device_id"], ident)
        manifest["openapi"]["addr"] = "https://other.invalid"
        with self.assertRaisesRegex(ValueError, "地址"):
            self.adapter.collect(binding)
        self.assertEqual(self.adapter.runner.call_count, 2)

    def test_no_implicit_rpc_and_reject_commands_before_dispatch(self):
        with patch.dict(self.exporter, {"_run_ifa_cli": Mock(side_effect=AssertionError("unexpected RPC"))}):
            with self.assertRaises(ValueError):
                ifa.inspect_ifa_cpus(None, plc_filter={"ifa_addr": "https://server.invalid"})
            for value in ("cmd.exe", "iFA接口工具.exe --arg", "bin/iFA接口工具.bat", "iFA接口工具.exe:other"):
                with self.assertRaises(ValueError):
                    ifa.inspect_ifa_cpus(None, plc_filter={"ifa_mode": "openapi", "ifa_tool": value})
            self.exporter["_run_ifa_cli"].assert_not_called()
        rpc = self.exporter["_run_ifa_cli"]
        with patch("subprocess.run") as run, self.assertRaises(ValueError):
            rpc("ignored", ["call", "Run", "{}"], "https://service.invalid")
        run.assert_not_called()
