"""Synthetic iFA projects and read-only RPC doubles. No editor or tool required."""
from dataclasses import replace
import gzip
from hashlib import sha256
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch
import xml.etree.ElementTree as ET

from engine.adapters.plc import inovance_ifa as ifa
from engine.adapters.plc.cpu_inspection import inspect_plc_cpus
from engine.core.ifa_watcher import IfaProjectWatcher, discover_ifa_files
from engine.ir.models import BindingConfig


def synthetic_ifa_tool(case, folder):
    """Inert image. Substitute only the administrator ACL decision for a user temp folder."""
    tool = folder / "iFA接口工具.exe"
    tool.write_bytes(b"inert synthetic client")
    case.enterContext(patch.dict(os.environ, MCGS_IFA_TOOL_SHA256=sha256(tool.read_bytes()).hexdigest()))
    scope = ifa._exporter(ifa._live_root())["configured_ifa_tool"].__globals__
    case.enterContext(patch.dict(scope, {"_check_ifa_acl": Mock()}))
    return tool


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


def compiled_with_signal(**metadata):
    """Write tagged dictionaries and lists understood by the real compiler reader."""
    strings = {}

    def sid(text):
        return varint(strings.setdefault(text.encode(), len(strings)))

    def encode(value):
        if isinstance(value, str):
            return b"\x0e" + sid(value)
        if isinstance(value, list):
            return b"\x41" + varint(len(value)) + b"".join(map(encode, value))
        return b"\x43" + varint(len(value)) + b"\x0e" + b"".join(
            sid(key) + encode(item) for key, item in value.items())

    metadata["GlobalSignaturesArray"] = [dict(Operator="VarGlobal", NameExp=dict(Name="G"),
        VariableArray=[dict(Name="Run", Type=dict(IecName="BOOL"), Attributes=dict(NetAccess="readonly"))])]
    payload = encode(metadata)
    table = b"".join(varint(i) + varint(len(text)) + text for text, i in strings.items())
    return gzip.compress(bytes(20) + varint(len(strings)) + table + b"\0" + payload)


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

    def test_compiled_controller_mismatch_rejected_before_discovery_or_export(self):
        project = self.folder / "station.fasln"
        project.write_bytes(solution(("Slot1", "CPU-A")))
        source = self.folder / "application.inoapp"
        source.write_bytes(compiled_with_signal(DeviceName="CPU-B"))
        binding = replace(self.binding, plc_cpu="CPU-A", plc_project_path=str(project))
        with self.assertRaisesRegex(ValueError, "控制器.*不一致"):
            self.exporter["load_model_from_inoapp"](source, device_name="CPU-A")
        for nested in (False, True):
            if nested:
                (self.folder / "Slot1").mkdir()
                source = source.rename(self.folder / "Slot1" / source.name)
                project.write_bytes(solution(("Slot1", "CPU-A"), ("Slot2", "CPU-B")))
            for root in (project, self.folder):
                with self.subTest(root=root.name, nested=nested), patch.object(self.adapter, "runner") as run:
                    with self.assertRaisesRegex(ValueError, "CPU-B.*CPU-A.*不一致"):
                        ifa.inspect_ifa_cpus(root)
                    with self.assertRaisesRegex(ValueError, "CPU-B.*CPU-A.*不一致"):
                        self.exporter["find_latest_inoapp_in_project"](str(root))
                    with self.assertRaisesRegex(ValueError, "CPU-B.*CPU-A.*不一致"):
                        self.adapter.build_command(binding, self.work, raw_root=root)
                    with self.assertRaisesRegex(ValueError, "CPU-B.*CPU-A.*不一致"):
                        self.adapter.collect(binding, raw_root=root)
                    self.assertIs(self.adapter.last_receipt["complete"], False)
                    run.assert_not_called()
        with self.assertRaisesRegex(ValueError, "未找到控制器"):
            self.adapter.collect(binding, raw_root=source)
        source.write_bytes(compiled_with_signal(DeviceName="CPU-A", PLC_Name="CPU-B"))
        with self.assertRaisesRegex(ValueError, "元数据不一致"):
            self.adapter.collect(binding)
        self.assertFalse(self.adapter._cached)

    def test_project_cli_does_not_treat_controller_selection_as_an_inoapp_alias(self):
        project = self.folder / "station.fasln"
        project.write_bytes(solution(("Slot", "CPU-A")))
        source = self.folder / "app.inoapp"
        source.write_bytes(compiled_with_signal(DeviceName="CPU-B"))
        output = self.work / "out"
        args = self.adapter.build_command(self.binding, output, raw_root=source)
        self.assertEqual(args[-3:], ["--expected-device-name=CPU-B", "--inoapp", str(source)])
        for options, expected in (
                (["--project", str(project)], "不一致"),
                (["--project", str(project), "--device-name", "CPU-A"], "不一致"),
                (["--inoapp", str(source), "--expected-device-name=CPU-A"], "不一致"),
                (["--inoapp", str(source), "--expected-device-name=CPU-B", "--device-name=CPU-A"], "别名")):
            with self.subTest(options=options):
                result = self.adapter.runner(args[:-3] + options, cwd=self.work, capture_output=True, encoding="utf-8")
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(expected, result.stderr)
                self.assertFalse((output / ifa._MANIFEST).exists())
                self.assertFalse((output / ifa._SYMBOLS).exists())

    def test_compiled_device_is_separate_from_application_label_and_rechecked_after_export(self):
        project = self.folder / "station.fasln"
        project.write_bytes(solution(("Unit", "CPU-A")))
        for app in ("Run-A", "Run-B"):
            (self.folder / f"Line.{app}.00000000.11111111.inoapp").write_bytes(
                compiled_with_signal(Device=dict(Name="cpu-a"), PLCName="CPU-A", ApplicationName=app))
        binding = replace(self.binding, plc_cpu="CPU-A/Run-B")
        command = self.adapter.build_command(binding, self.work)
        self.assertIn("--expected-device-name=CPU-A", command)
        self.assertFalse(any(flag.startswith("--device-name") for flag in command))
        tag, = self.adapter.collect(binding)
        receipt = self.adapter.last_receipt
        self.assertEqual((tag.symbolic_path, receipt["resolved_cpu"]), ("Run-B.G.Run", "CPU-A/Run-B"))
        self.assertIs(receipt["complete"], True)
        self.assertIs(receipt["program_instances_complete"], False)
        self.assertEqual(receipt["program_instances"], [])
        self.assertEqual(json.loads(Path(receipt["manifest_path"]).read_bytes())["project"]["device_name"], "CPU-A")
        run = self.adapter.runner

        def swapped(command, **kwargs):
            result = run(command, **kwargs)
            out = Path(kwargs["cwd"])
            xml, manifest = out / ifa._SYMBOLS, out / ifa._MANIFEST
            xml.write_bytes(xml.read_bytes().replace(b"CPU-A", b"CPU-B"))
            data = json.loads(manifest.read_bytes())
            data["project"]["device_name"] = "CPU-B"
            data["xml_sha256"] = sha256(xml.read_bytes()).hexdigest()
            manifest.write_text(json.dumps(data), encoding="utf-8")
            return result

        with patch.object(self.adapter, "runner", swapped), self.assertRaisesRegex(ValueError, "控制器不一致"):
            self.adapter.collect(binding, force_full=True)
        self.assertIs(self.adapter.last_receipt["complete"], False)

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
        self.assertIs(self.adapter.last_receipt["complete"], False)
        self.assertIn("export_warnings", self.adapter.last_receipt["incomplete_reasons"])
        replay = Path(self.adapter.last_receipt["manifest_path"])
        replayed, = self.adapter.collect(self.binding, raw_root=replay)
        self.assertEqual(replayed.symbolic_path, first.symbolic_path)
        self.assertIs(self.adapter.last_receipt["complete"], False)
        for field in ("xml_path", "manifest_path"):
            self.adapter.collect(self.binding, raw_root=self.adapter.last_receipt[field])
            self.assertIs(self.adapter.last_receipt["complete"], False)
            self.assertTrue(self.adapter.last_receipt["warnings"])
        opts = dict(app_name='Namespace.运行', project_name='A & "B"', ifa_addr="unused offline")
        second, = self.adapter.collect(replace(self.binding, plc_filter=opts), raw_root=source)
        self.assertEqual(second.symbolic_path, "Namespace.运行.Cell.Pressure")
        self.assertEqual(second.comment, first.comment)
        self.assertEqual(self.adapter.last_receipt["reused_count"], 0)
        data = json.loads(Path(self.adapter.last_receipt["manifest_path"]).read_bytes())
        self.assertEqual(data["project"]["name"], opts["project_name"])

    @staticmethod
    def multi_plcopen(*, resources=False):
        def resource(unit, dtype, count, address):
            return f"""<resource name="{unit if resources else 'Main'}">
              <types><dataTypes><dataType name="Local"><baseType><{dtype}/></baseType></dataType>
              </dataTypes></types>
              <globalVars name="Limits" constant="true"><variable name="N">
                <type><INT/></type><initialValue><simpleValue value="{count}"/></initialValue>
              </variable></globalVars>
              <globalVars name="G">
                <variable name="Same" address="{address}"><type><derived name="Local"/></type>
                  <documentation>PV {unit}</documentation><attribute name="symbol" value="readonly"/></variable>
                <variable name="Samples"><type><array><dimension lower="1" upper="Limits.N"/>
                  <baseType><derived name="Local"/></baseType></array></type>
                  <attribute name="symbol" value="readwrite"/></variable>
                <variable name="Only_{unit}"><type><BOOL/></type><attribute name="symbol" value="0"/></variable>
              </globalVars><task><pouInstance name="Task_{unit}" typeName="Program_{unit}"/></task>
            </resource>"""

        a, b = resource("A", "INT", 1, "%MW8"), resource("B", "REAL", 3, "%MD16")
        configs = (f'<configuration name="Cell">{a}{b}</configuration>' if resources else
                   f'<configuration name="CPU_A">{a}</configuration><configuration name="CPU_B">{b}</configuration>')
        programs = "".join(f"""<pou name="Program_{unit}" pouType="program"><interface><localVars>
            <variable name="Run"><type><BOOL/></type><documentation>PRG {unit}</documentation>
            <attribute name="symbol" value="readwrite"/></variable>
            </localVars></interface></pou>""" for unit in "AB")
        return f"""<project xmlns="http://www.plcopen.org/xml/tc6_0201">
          <contentHeader name="Line" deviceName="CPU_A"/>
          <types><pous>{programs}</pous></types>
          <instances><configurations>{configs}</configurations></instances></project>"""

    @classmethod
    def single_plcopen(cls):
        root = ET.fromstring(cls.multi_plcopen())
        for group in (root.find(".//{*}pous"), root.find(".//{*}configurations")):
            group.remove(group[1])
        return root

    def test_missing_program_preserves_complete_sqlite_blocks_and_reports_scoped_omissions(self):
        from engine.core.registry_db import RegistryDB
        db = RegistryDB(self.work / "blocks.sqlite")
        self.addCleanup(db.close)
        source = self.folder / "scope.xml"
        adapter = ifa.InovanceIfaAdapter(db=db, cache_root=self.cache)
        for cpu, root in (("CPU_A", self.single_plcopen()), ("CPU_A", ET.fromstring(self.multi_plcopen())),
                          ("Cell/A", ET.fromstring(self.multi_plcopen(resources=True)))):
            shared = len(root.findall(".//{*}resource")) > 1
            with self.subTest(cpu=cpu, shared=shared):
                binding = db.save_binding(replace(self.binding, binding_id=f"{cpu.replace('/', '-')}-{shared}",
                                                  plc_cpu=cpu, plc_project_path=str(source)))
                source.write_bytes(ET.tostring(root))
                baseline = adapter.collect(binding)
                self.assertEqual(len(baseline), 4)
                self.assertIs(adapter.last_receipt["complete"], True)
                old, = db.list_blocks(binding.binding_id)
                self.assertEqual(old["xml_sha256"], adapter.last_receipt["xml_sha256"])
                group = root.find(".//{*}pous")
                group.remove(group[0])
                source.write_bytes(ET.tostring(root))
                for hit in (0, 1):
                    tags = adapter.collect(binding, baseline_tags=baseline)
                    receipt = adapter.last_receipt
                    self.assertEqual(receipt["reused_count"], hit)
                    self.assertIs(receipt["complete"], False)
                    self.assertIs(receipt["partial_export"], True)
                    self.assertIn("unresolved_program_instance", receipt["incomplete_reasons"])
                    self.assertEqual(receipt["unresolved_program_instances"],
                                     [dict(program_type="Program_A", instance="Task_A")])
                    self.assertEqual(receipt["program_instances"], [])
                    self.assertIs(receipt["program_instances_complete"], False)
                    self.assertTrue(any("Program_A" in msg and "Task_A" in msg for msg in receipt["warnings"]))
                    self.assertEqual([t.symbolic_path for t in tags if t.container_kind == "prg"],
                                     [] if shared else ["Application.Task_A.Run"])
                    if not shared:
                        self.assertEqual(tags[-1].eligibility, "pending_validation")
                    self.assertEqual(len([t for t in tags if t.container_kind == "gvl"]), 3)
                    self.assertNotEqual(receipt["xml_sha256"], old["xml_sha256"])
                    self.assertEqual(db.list_blocks(binding.binding_id), [old])
                if shared:
                    other = "Cell/B" if cpu == "Cell/A" else "CPU_B"
                    foreign = self.adapter.collect(replace(binding, plc_cpu=other))
                    self.assertIs(self.adapter.last_receipt["complete"], True)
                    self.assertEqual(self.adapter.last_receipt["program_instances"][0]["device"], other)
                    with self.assertRaisesRegex(ValueError, "导出不完整"):
                        adapter.collect(binding, baseline_tags=foreign)
                    self.assertEqual(db.list_blocks(binding.binding_id), [old])

    def test_program_declaration_duplicates_missing_interfaces_and_instance_collisions_are_partial(self):
        source = self.folder / "partial.xml"
        for problem in ("duplicate", "missing_interface", "conflicting_type", "missing_name"):
            with self.subTest(problem=problem):
                root = self.single_plcopen()
                programs = root.find(".//{*}pous")
                instance = root.find(".//{*}pouInstance")
                if problem == "duplicate":
                    programs.append(ET.fromstring(ET.tostring(programs[0])))
                    programs[1].set("name", "program_a")
                elif problem == "missing_interface":
                    programs[0].remove(programs[0][0])
                elif problem == "conflicting_type":
                    programs.append(ET.fromstring(ET.tostring(programs[0])))
                    programs[1].set("name", "Other")
                    ET.SubElement(root.find(".//{*}task"), instance.tag, name="task_a", typeName="Other")
                else:
                    del instance.attrib["name"]
                source.write_bytes(ET.tostring(root))
                tags = self.adapter.collect(self.binding, raw_root=source)
                self.assertIs(self.adapter.last_receipt["complete"], False)
                self.assertIn("unresolved_program_instance", self.adapter.last_receipt["incomplete_reasons"])
                self.assertIs(self.adapter.last_receipt["program_instances_complete"], False)
                self.assertEqual(self.adapter.last_receipt["program_instances"], [])
                self.assertTrue(any(t.symbolic_path == "Application.G.Same" for t in tags))
                if problem != "missing_name":
                    self.assertFalse(any(t.container_kind == "prg" for t in tags))

    def test_gvl_unknown_never_authorizes_missing_and_denial_wins_in_both_orders(self):
        from engine.core.orchestrator import Orchestrator
        from engine.core.registry_db import RegistryDB
        from tests.fake_hmi import install_fakes
        from tests.test_source_upgrade import binding, program_xml, store_history
        import sys

        native = Path(__file__).resolve().parents[1] / "bridges/mcgs-engineering/scripts/native"
        with patch.object(sys, "path", [str(native), *sys.path]):
            from mcs_device_freetag import parse_symbolconfiguration_xml

        db = RegistryDB(self.work / "safety.sqlite")
        self.addCleanup(db.close)
        engine = install_fakes(Orchestrator(db))
        self.addCleanup(engine.close)
        text = program_xml()
        b = binding(self.work, engine, text)
        source = Path(b.plc_project_path)
        baseline = store_history(engine, b, engine._plc(b).collect(b, raw_root=source))
        before = engine.hmi.fingerprint(b)
        old = '<attribute name="symbol" value="readonly"/>'
        rw = '<attribute name="symbol" value="readwrite"/>'
        ro = '<attribute name="NetAccess" value="readonly"/>'
        unknown = '<attribute name="symbol" value="unresolved"/>'
        with patch.object(engine, "_executor", side_effect=AssertionError("unexpected write")):
            for attrs in (unknown, rw + unknown, unknown + rw, rw + ro, ro + rw):
                with self.subTest(attributes=attrs):
                    source.write_text(text.replace(old, attrs), encoding="utf8")
                    adapter = engine._plc(b)
                    rows = adapter.collect(b, raw_root=source)
                    receipt = adapter.last_receipt
                    self.assertFalse(receipt["complete"])
                    self.assertTrue(receipt["partial_export"])
                    self.assertTrue(any("G.Speed" in w for w in receipt["warnings"]))
                    _, access = parse_symbolconfiguration_xml(Path(receipt["xml_path"]))
                    self.assertEqual(access["Application.Task_A.Run"], 2)
                    if unknown in attrs:
                        self.assertNotIn("Application.G.Speed", access)
                    else:
                        speed, = [t for t in rows if t.symbolic_path == "Application.G.Speed"]
                        self.assertEqual(speed.access, "RO")
                        self.assertEqual(access[speed.symbolic_path], 0)
                    result = engine.scan(b.binding_id, auto_execute_safe=True)
                    row = db.get_run(b.binding_id, result["run_id"])
                    self.assertTrue(row["context"]["partial_export"])
                    self.assertIsNone(result["auto_applied_result"])
                    for i in row["plan"].items:
                        self.assertNotIn(i.action, ("DELETE", "VISIBILITY_REVOKED", "RENAME_CANDIDATE"))
                        self.assertNotEqual(i.execution_tier, "auto_apply")
                        self.assertFalse(i.approved_channel_paths)
                    self.assertEqual(db.list_mappings(b.binding_id), baseline)
                    self.assertEqual(engine.hmi.fingerprint(b), before)
        source.write_text(text.replace(old, old + ro), encoding="utf8")
        result = engine.scan(b.binding_id, auto_execute_safe=False)
        self.assertTrue(result["collection"]["complete"])
        self.assertFalse(db.get_run(b.binding_id, result["run_id"])["plan"].items)

    def test_program_unknown_export_marker_and_duplicate_member_are_not_silent_omissions(self):
        source = self.folder / "symbols.xml"
        for case in ("unknown", "conflict", "duplicate", "private", "empty"):
            with self.subTest(case=case):
                root = self.single_plcopen()
                interface = root.find(".//{*}pou/{*}interface")
                group = interface[0]
                variable = group[0]
                marker = variable.find(".//{*}attribute")
                if case == "unknown":
                    marker.set("value", "unresolved")
                elif case == "conflict":
                    ET.SubElement(variable, marker.tag, name="NetAccess", value="readonly")
                elif case == "duplicate":
                    group.append(ET.fromstring(ET.tostring(variable)))
                    group[1].set("name", "run")
                elif case == "private":
                    variable.remove(marker)
                else:
                    interface.clear()
                source.write_bytes(ET.tostring(root))
                tags = self.adapter.collect(self.binding, raw_root=source)
                self.assertEqual(len(tags), 3)
                self.assertTrue(all(t.container_kind == "gvl" for t in tags))
                complete = case in {"private", "empty"}
                self.assertIs(self.adapter.last_receipt["complete"], complete)
                self.assertIs(self.adapter.last_receipt["program_instances_complete"], complete)
                if not complete:
                    self.assertTrue(any("Task_A.Run" in msg for msg in self.adapter.last_receipt["warnings"]))

    def test_program_instance_receipt_verifies_scope_cache_multiple_instances_and_replay(self):
        source = self.folder / "line.xml"
        root = self.single_plcopen()
        source.write_bytes(ET.tostring(root))
        binding = replace(self.binding, plc_cpu="cpu_a", plc_project_path=str(source))
        expected = dict(device="CPU_A", app_name="Application", program_type="Program_A", instance="Task_A",
                        old_prefix="Application.Program_A", new_prefix="Application.Task_A")
        for hit in (0, 1):
            tags = self.adapter.collect(binding)
            receipt = self.adapter.last_receipt
            self.assertEqual(receipt["reused_count"], hit)
            self.assertIs(receipt["program_instances_complete"], True)
            self.assertEqual(receipt["program_instances"], [expected])
            self.assertEqual(json.loads(Path(receipt["receipt_path"]).read_bytes())["program_instances"], [expected])
            self.assertIn("Application.Task_A.Run", {t.symbolic_path for t in tags})
        self.adapter.collect(replace(binding, plc_filter={"include_gvls": ["G"]}))
        self.assertIs(self.adapter.last_receipt["complete"], False)
        self.assertIs(self.adapter.last_receipt["program_instances_complete"], False)
        for replay in ("manifest_path", "xml_path"):
            self.adapter.collect(binding, raw_root=receipt[replay])
            self.assertIs(self.adapter.last_receipt["program_instances_complete"], False)
            self.assertEqual(self.adapter.last_receipt["program_instances"], [])
        task = root.find(".//{*}task")
        ET.SubElement(task, task[0].tag, name="Task_A", typeName="program_a")
        ET.SubElement(task, task[0].tag, name="Second", typeName="Program_A")
        source.write_bytes(ET.tostring(root))
        self.adapter.collect(binding)
        self.assertIs(self.adapter.last_receipt["program_instances_complete"], True)
        self.assertEqual(self.adapter.last_receipt["program_instances"],
                         [expected, dict(expected, instance="Second", new_prefix="Application.Second")])

    def test_program_identity_survives_single_multi_single_and_duplicate_task_references(self):
        from engine.core.diff_engine import build_plan
        source = self.folder / "scope.xml"
        binding = replace(self.binding, plc_cpu="CPU_A", plc_project_path=str(source))
        multi = self.multi_plcopen()
        root = ET.fromstring(multi)
        for parent in root.iter():
            for node in list(parent):
                if node.get("name") == "CPU_B":
                    parent.remove(node)
        # Unused program types can remain in the project after a CPU is removed.
        single = ET.tostring(root, encoding="unicode")
        previous = []
        programs = root.find(".//{*}pous")
        programs.remove(programs[-1])
        without_b = ET.tostring(root, encoding="unicode")
        for text in (without_b, multi, single, multi, without_b):
            source.write_text(text, encoding="utf-8")
            tags = self.adapter.collect(binding, baseline_tags=previous)
            task, = [t for t in tags if t.container_kind == "prg"]
            self.assertEqual((task.symbolic_path, task.comment), ("Application.Task_A.Run", "PRG A"))
            self.assertIs(self.adapter.last_receipt["complete"], True)
            if previous:
                self.assertEqual(build_plan(previous, tags).items, [])
            previous = tags
        instance = root.find(".//{*}pouInstance")
        task = root.find(".//{*}task")
        ET.SubElement(task, instance.tag, instance.attrib)
        ET.SubElement(task, instance.tag, dict(instance.attrib, name="Second"))
        source.write_text(ET.tostring(root, encoding="unicode"), encoding="utf-8")
        self.assertEqual({t.symbolic_path for t in self.adapter.collect(binding) if t.container_kind == "prg"},
                         {"Application.Task_A.Run", "Application.Second.Run"})

    def test_manifest_completeness_requires_evidence_and_survives_cache_filters(self):
        source = self.folder / "old.json"
        tag = dict(plc_tag="App.Cell.X", gvl="Cell", iec_type="INT", access="readwrite")
        binding = replace(self.binding, plc_project_path=str(source))
        for details, expected in (({}, False), ({"summary": {"flat_tag_count": 1}}, False),
                                  ({"complete": "true"}, False), ({"complete": 1}, False),
                                  ({"complete": True, "summary": {"complete": False}}, False),
                                  ({"complete": True, "partial_export": True}, False),
                                  ({"complete": True, "summary": {"filtered_count": 1}}, False),
                                  ({"complete": True, "warnings": ["skipped"]}, False),
                                  ({"complete": True}, True)):
            with self.subTest(details=details):
                source.write_text(json.dumps(dict(tags=[tag], **details)), encoding="utf-8")
                leaf, = self.adapter.collect(binding)
                self.assertIs(self.adapter.last_receipt["complete"], expected)
        for name, expected in (("Other", False), ("Cell", True)):
            self.adapter.collect(replace(binding, plc_filter={"include_gvls": name}))
            self.assertEqual(self.adapter.last_receipt["reused_count"], 1)
            self.assertIs(self.adapter.last_receipt["complete"], expected)
        source.write_text(json.dumps(dict(tags=[], summary=dict(flat_tag_count=0, complete=True))), encoding="utf-8")
        held, = self.adapter.collect(binding, baseline_tags=[leaf])
        self.assertEqual((held.canonical_key, held.eligibility), (leaf.canonical_key, "pending_validation"))
        self.assertIs(self.adapter.last_receipt["complete"], False)
        self.assertIn("empty_source", self.adapter.last_receipt["incomplete_reasons"])

    def test_exported_variable_without_a_type_invalidates_coverage(self):
        source = self.folder / "missing.xml"
        source.write_text(self.multi_plcopen().replace("<type><BOOL/></type>", "<type/>"), encoding="utf-8")
        tags = self.adapter.collect(replace(self.binding, plc_cpu="CPU_A"), raw_root=source)
        self.assertTrue(tags)
        self.assertIs(self.adapter.last_receipt["complete"], False)
        self.assertTrue(any("Run" in msg for msg in self.adapter.last_receipt["warnings"]))

    def test_detached_partial_xml_cannot_lose_omission_evidence(self):
        source = self.folder / "partial.xml"
        source.write_text(self.multi_plcopen().replace("<type><BOOL/></type>", "<type/>"), encoding="utf-8")
        binding = replace(self.binding, plc_cpu="CPU_A")
        self.adapter.collect(binding, raw_root=source)
        copy = self.folder / "detached.xml"
        copy.write_bytes(Path(self.adapter.last_receipt["xml_path"]).read_bytes())
        self.assertTrue(self.adapter.collect(binding, raw_root=copy))
        self.assertIs(self.adapter.last_receipt["complete"], False)
        with self.assertRaisesRegex(ValueError, "不完整导出"):
            ifa.check_ifa_symbol_source(copy, "CPU_A")
        source.write_text(self.multi_plcopen(), encoding="utf-8")
        self.adapter.collect(binding, raw_root=source)
        copy.write_bytes(Path(self.adapter.last_receipt["xml_path"]).read_bytes())
        ifa.check_ifa_symbol_source(copy, "CPU_A")
        self.adapter.collect(binding, raw_root=copy)
        self.assertIs(self.adapter.last_receipt["complete"], True)

    def test_plcopen_selection_isolates_declarations_comments_addresses_and_cache(self):
        source = self.folder / "dual.xml"
        for resource_mode, prefix in ((False, "CPU_"), (True, "Cell/")):
            text = self.multi_plcopen(resources=resource_mode)
            source.write_text(text, encoding="utf-8")
            result = inspect_plc_cpus(source, plc_platform="inovance_ifa")
            self.assertEqual(result["recommended_cpu"], "")
            self.assertEqual([(cpu["name"], cpu["tag_table_count"]) for cpu in result["cpus"]],
                             [(prefix + "A", 1), (prefix + "B", 1)])
            self.assertIn("4 个标签", result["cpus"][0]["summary"])
            self.assertIn("6 个标签", result["cpus"][1]["summary"])
            with self.assertRaisesRegex(ValueError, "多个"):
                self.exporter["load_model_from_plcopen_xml"](text)
            with patch.object(self.adapter, "runner") as run:
                for invalid in ("", "Unknown", "Cell"):
                    with self.assertRaisesRegex(ValueError, "控制器"):
                        self.adapter.collect(replace(self.binding, plc_cpu=invalid), raw_root=source)
                run.assert_not_called()
            for unit, dtype, count, address in (("A", "INT", 1, "%MW8"), ("B", "REAL", 3, "%MD16")):
                cpu = prefix + unit
                binding = replace(self.binding, plc_cpu=cpu.lower(), plc_project_path=str(source))
                with self.subTest(cpu=cpu):
                    tags = self.adapter.collect(binding)
                    receipt = self.adapter.last_receipt
                    self.assertEqual((receipt["resolved_cpu"], receipt["reused_count"]), (cpu, 0))
                    self.assertTrue(receipt["complete"])
                    paths = {t.symbolic_path: t for t in tags}
                    self.assertEqual(set(paths), {"Application.G.Same", f"Application.G.Only_{unit}",
                                                  f"Application.Task_{unit}.Run"} |
                                     {f"Application.G.Samples[{i}]" for i in range(1, count + 1)})
                    same = paths["Application.G.Same"]
                    self.assertEqual((same.iec_type, same.logical_address, same.comment, same.access),
                                     (dtype, address, "PV " + unit, "RO"))
                    self.assertEqual(paths[f"Application.Task_{unit}.Run"].comment, "PRG " + unit)
                    self.assertEqual(paths["Application.G.Samples[1]"].iec_type, dtype)
                    manifest = json.loads(Path(receipt["manifest_path"]).read_bytes())
                    self.assertEqual(manifest["project"]["device_name"], cpu)
                    self.assertEqual({row["plc_tag"] for row in manifest["tags"]}, set(paths))
                    root = ET.parse(receipt["xml_path"]).getroot()
                    self.assertEqual(root.find("Header/ProjectInfo").get("devicename"), cpu)
                    self.assertEqual({node.get("name") for node in root.findall("NodeList/Node/Node")},
                                     {"G", "Task_" + unit})
                    self.assertEqual(root.find(".//Node[@name='Same']").get("type"), "T_" + dtype)
                    self.assertEqual(self.adapter.collect(binding, raw_root=source), tags)
                    self.assertEqual(self.adapter.last_receipt["reused_count"], 1)
            self.assertEqual(source.read_text(encoding="utf-8"), text)

    def test_plcopen_fresh_reader_does_not_borrow_unscoped_baseline(self):
        source = self.folder / "dual.xml"
        text = self.multi_plcopen().replace("<documentation>PV B</documentation>", "")
        source.write_text(text, encoding="utf-8")
        a = replace(self.binding, plc_cpu="CPU_A")
        b = replace(self.binding, plc_cpu="CPU_B")
        baseline = self.adapter.collect(a, raw_root=source)
        fresh = ifa.InovanceIfaAdapter(cache_root=self.cache)
        tags = fresh.collect(b, raw_root=source, baseline_tags=baseline)
        same = next(t for t in tags if t.symbolic_path == "Application.G.Same")
        self.assertEqual((same.comment, same.comment_available), ("", False))
        source.write_text(text.replace("<REAL/>", '<derived name="Missing"/>'), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "导出不完整"):
            fresh.collect(b, raw_root=source, baseline_tags=baseline)
        self.assertEqual(fresh.last_receipt, {"ok": False, "complete": False})

    def test_configuration_programs_are_filtered_by_resource_instance(self):
        root = ET.fromstring(self.multi_plcopen(resources=True))
        shared = root.find("{*}types")
        root.remove(shared)
        root.find(".//{*}configuration").append(shared)
        parse = self.exporter["load_model_from_plcopen_xml"]
        for unit in "AB":
            model = parse(ET.tostring(root, encoding="unicode"), device_name=f"Cell/{unit}")
            self.assertEqual({c.name for c in model.containers}, {"G", "Task_" + unit})

    def test_plcopen_ambiguous_declarations_and_foreign_offsets_rejected(self):
        parse = self.exporter["load_model_from_plcopen_xml"]
        text = self.multi_plcopen()
        for broken in (text.replace('name="CPU_B"', 'name="cpu_a"'),
                       text.replace("<instances>", '<globalVars name="Unscoped"/><instances>'),
                       text.replace('typeName="Program_B"', 'typeName="Missing"'),
                       text.replace('<resource name="Main">', '<globalVars name="Limits" constant="true">'
                                    '<variable name="N"/></globalVars><resource name="Main">', 1),
                       text.replace("</configurations>", '<configuration/></configurations>')):
            with self.subTest(xml=broken[-100:]), self.assertRaises(ValueError):
                parse(broken, device_name="CPU_A")
        with self.assertRaisesRegex(ValueError, "未找到"):
            parse(text, device_name="CPU_C")
        compiled_b = self.exporter["SymbolModel"](device_name="CPU_B")
        with self.assertRaisesRegex(ValueError, "inoapp"):
            parse(text, device_name="CPU_A", inoapp_model=compiled_b)

    def test_openapi_response_uses_matched_device_scope(self):
        live = self.exporter["load_model_from_live_ifa"]
        foreign = self.folder / "Other.inoapp"
        foreign.write_bytes(compiled(DeviceName="CPU_A"))
        rpc = Mock(side_effect=[json.dumps({"data": [{"Identity": "id-B", "Name": "CPU_B"}]}),
                                json.dumps({"data": self.multi_plcopen()})])
        with patch.dict(live.__globals__, {"_run_ifa_cli": rpc}):
            model = live("https://server.invalid", "unused", device_id="id-B", explicit_inoapp=str(foreign))
        self.assertEqual((model.device_name, model.live_device_id), ("CPU_B", "id-B"))
        self.assertIn("所选控制器", model.warnings[0])
        self.assertNotIn("inoapp:", model.source)
        self.assertEqual({c.name for c in model.containers}, {"G", "Task_B"})
        self.assertEqual(rpc.call_count, 2)

    def test_plcopen_manifest_and_symbols_must_identify_the_same_cpu(self):
        source = self.folder / "dual.xml"
        source.write_text(self.multi_plcopen(), encoding="utf-8")
        runner = self.adapter.runner

        def mismatched(command, **kwargs):
            result = runner(command, **kwargs)
            path = Path(kwargs["cwd"]) / "plc_symbols.xml"
            xml = ET.parse(path)
            xml.find("Header/ProjectInfo").set("devicename", "CPU_A")
            xml.write(path, encoding="utf-8")
            return result

        self.adapter.runner = mismatched
        with self.assertRaisesRegex(ValueError, "控制器不一致"):
            self.adapter.collect(replace(self.binding, plc_cpu="CPU_B"), raw_root=source)
        self.assertEqual(self.adapter.last_receipt, {"ok": False, "complete": False})
        self.assertFalse(self.adapter._cached)

    def test_manifest_replay_pins_cpu_project_hash_and_legacy_inventory(self):
        source = self.folder / "dual.xml"
        source.write_text(self.multi_plcopen(), encoding="utf-8")
        binding = replace(self.binding, plc_cpu="CPU_A")
        tags = self.adapter.collect(binding, raw_root=source)
        xml = Path(self.adapter.last_receipt["xml_path"])
        original = xml.read_bytes()
        manifest = Path(self.adapter.last_receipt["manifest_path"])
        data = json.loads(manifest.read_bytes())
        self.assertEqual(data["xml_sha256"], sha256(original).hexdigest())
        self.assertIs(data["summary"]["complete"], True)
        self.assertEqual([t.symbolic_path for t in self.adapter.collect(binding, raw_root=manifest)],
                         [t.symbolic_path for t in tags])
        self.adapter.collect(binding, raw_root=xml)
        self.assertIs(self.adapter.last_receipt["complete"], True)
        manifest.write_text(json.dumps(dict(data, complete=False)), encoding="utf-8")
        self.adapter.collect(binding, raw_root=xml)
        self.assertIs(self.adapter.last_receipt["complete"], False)
        self.assertEqual(self.adapter.last_receipt["reused_count"], 0)
        manifest.write_text(json.dumps(data), encoding="utf-8")
        for old, new, error in ((b'devicename="CPU_A"', b'devicename="CPU_B"', "控制器不一致"),
                                (b'name="Line"', b'name="Other"', "工程标识"),
                                (b'name="Run"', b'name="Changed"', "摘要")):
            self.assertIn(old, original)
            xml.write_bytes(original.replace(old, new))
            with self.subTest(error=error), self.assertRaisesRegex(ValueError, error):
                self.adapter.collect(binding, raw_root=manifest.parent)
            self.assertIs(self.adapter.last_receipt["complete"], False)
        data.pop("xml_sha256")
        data["summary"].pop("complete")
        manifest.write_text(json.dumps(data), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "变量清单"):
            self.adapter.collect(binding, raw_root=manifest)
        xml.write_bytes(original)
        self.adapter.collect(binding, raw_root=manifest)
        self.assertIs(self.adapter.last_receipt["complete"], True)
        xml.unlink()
        self.adapter.collect(binding, raw_root=manifest)
        self.assertIs(self.adapter.last_receipt["complete"], False)
        (manifest.parent / "generated_plc.CPU_B.xml").write_bytes(original.replace(b"CPU_A", b"CPU_B"))
        with self.assertRaisesRegex(ValueError, "控制器不一致"):
            self.adapter.collect(binding, raw_root=manifest)

    def test_freetag_staging_rejects_mismatched_cpu_before_worker(self):
        from engine.adapters.hmi import mcgs_stu_freetag as ft
        from engine.ir.models import DiffItem
        target = self.work / "inert"
        target.write_bytes(b"inert")
        source = self.work / "symbols.xml"
        source.write_text('<Symbolconfiguration><Header><ProjectInfo devicename="CPU_B"/>'
                          '</Header></Symbolconfiguration>', encoding="utf-8")
        bridge = ft.McgsStuFreeTagBridge(work_root=self.work, runner=Mock())
        with (patch.object(bridge, "_target", return_value=target), patch.object(bridge, "_worker") as worker):
            for online in (True, False):
                item = DiffItem(action=ft.DiffAction.UPDATE_METADATA)
                with self.assertRaisesRegex(ValueError, "控制器不一致"):
                    bridge._stage(replace(self.binding, plc_cpu="CPU_A"), [item], self.folder, source,
                                  sha256(b"inert").hexdigest(), None, True, online=online)
            worker.assert_not_called()
            bridge.runner.assert_not_called()
        with patch("engine.adapters.hmi.stu_comments.comment_executor") as comments:
            with self.assertRaisesRegex(ValueError, "控制器不一致"):
                bridge.execute_online(replace(self.binding, plc_cpu="CPU_A"), [item], xml_path=source,
                                      expected_sha256=sha256(b"inert").hexdigest(), dry_run=True)
            comments.assert_not_called()

    def test_explicit_endpoint_inspection_and_probe_only(self):
        options = dict(ifa_mode="openapi", ifa_addr="https://[::1]:8123/ifa")
        tool = synthetic_ifa_tool(self, self.work)
        replies = [dict(data=[dict(Name="Unit-A", Identity="A"), dict(Name="Unit-B", Identity="B")]),
                   dict(data={"revision": 1}), dict(data={"revision": 2})]
        with patch.dict(self.exporter, {"_run_ifa_cli": Mock(side_effect=[json.dumps(x) for x in replies])}):
            probe = ifa.make_ifa_probe(options, ifa_tool=tool)
            rpc = self.exporter["_run_ifa_cli"]
            rpc.assert_not_called()
            units = inspect_plc_cpus(None, plc_platform="inovance_ifa", plc_filter=options, ifa_tool=tool)["cpus"]
            self.assertEqual([d["name"] for d in units], ["Unit-A", "Unit-B"])
            watcher = IfaProjectWatcher("", Mock(), openapi_probe=probe, probe_interval=0)
            self.assertEqual(watcher.targets, ())
            self.assertNotEqual(watcher._sample(), watcher._sample())
            self.assertEqual([c.args[1] for c in rpc.call_args_list], [["devices"], ["summary"], ["summary"]])
            self.assertTrue(all(c.args[2] == options["ifa_addr"] for c in rpc.call_args_list))
            self.assertTrue(all(c.args[0] == str(tool) for c in rpc.call_args_list))

    def test_owner_tool_and_explicit_local_enrichment(self):
        file = self.folder / "logic.inoapp"
        file.write_bytes(compiled(DeviceName="A"))
        options = dict(ifa_mode="openapi", ifa_addr="https://host.invalid:7755")
        binding = replace(self.binding, plc_filter=options, plc_cpu="A")
        tool = synthetic_ifa_tool(self, self.work)
        with patch.dict(os.environ, MCGS_IFA_TOOL=str(tool)):
            args = self.adapter.build_command(binding, self.work)
        self.assertEqual(args[args.index("--ifa-tool") + 1], str(tool))
        self.assertEqual(args[args.index("--inoapp") + 1], str(file))
        self.assertIn("--device-name=A", args)
        self.assertNotIn("--no-inoapp", args)
        self.adapter.ifa_tool = tool
        binding.plc_filter = {**options, "no_inoapp": True}
        args = self.adapter.build_command(binding, self.work)
        self.assertIn("--no-inoapp", args)
        self.assertNotIn("--inoapp", args)
        for addr in ("file://not-an-api", "http://", "http://bad:98765", "http://bad name:82"):
            with self.assertRaises(ValueError):
                ifa._address(dict(ifa_addr=addr))

    def test_same_name_tool_override_rejected_before_any_dispatch(self):
        trusted = self.work / "iFA接口工具.exe"
        untrusted = self.folder / trusted.name
        trusted.touch()
        untrusted.touch()
        self.adapter.runner = Mock()
        rpc = Mock()
        with (patch.dict(os.environ, MCGS_IFA_TOOL=str(trusted)),
              patch.dict(self.exporter, {"_run_ifa_cli": rpc}), patch("subprocess.run") as run):
            for key in ("ifa_tool", "ifa_tool_path", "--IFA-Tool-Path", "IfA-Tool",
                        "ifa_tool_sha256", "MCGS_IFA_TOOL", "MCGS_IFA_TOOL_SHA256"):
                for value in (str(untrusted), str(trusted), "", None):
                    options = {"ifa_mode": "openapi", key: value}
                    binding = replace(self.binding, plc_filter=options)
                    with self.subTest(key=key, value=value):
                        with self.assertRaisesRegex(ValueError, "ifa_tool"):
                            self.adapter.collect(binding)
                        with self.assertRaisesRegex(ValueError, "ifa_tool"):
                            inspect_plc_cpus(None, plc_platform="inovance_ifa", plc_filter=options)
                        with self.assertRaisesRegex(ValueError, "ifa_tool"):
                            ifa.inspect_ifa_cpus(None, plc_filter=options, ifa_tool=trusted)
                        with self.assertRaisesRegex(ValueError, "ifa_tool"):
                            ifa.make_ifa_probe(options, ifa_tool=trusted)
            self.adapter.runner.assert_not_called()
            rpc.assert_not_called()
            run.assert_not_called()
        self.assertFalse(self.cache.exists())

    def test_bridge_and_adapter_never_search_path_or_follow_redirects(self):
        rpc = self.exporter["_run_ifa_cli"]
        tool = synthetic_ifa_tool(self, self.work)
        endpoint = "https://example.invalid"
        with (patch.dict(os.environ, MCGS_IFA_TOOL="", PATH=str(self.work), SystemRoot=str(self.work),
                         WINDIR=str(self.work), DOTNET_STARTUP_HOOKS=str(tool)),
              patch("shutil.which") as which, patch("subprocess.run") as run):
            for value in ("", tool.name, "tools/" + tool.name, r"\\host.invalid\share\iFA接口工具.exe",
                          r"\\?\C:\files\iFA接口工具.exe", r"C:iFA接口工具.exe", str(self.work / "other.exe"),
                          str(self.work / "dir." / tool.name), str(self.work / "dir" / ".." / tool.name),
                          str(self.work) + "/./" + tool.name,
                          str(tool) + ":stream.exe", str(tool) + ".cmd", str(tool) + " --arg"):
                with self.subTest(value=value):
                    with self.assertRaises(ValueError):
                        ifa._tool({}, value)
                    with self.assertRaises(ValueError):
                        rpc(value, ["devices"], endpoint)
            with patch.object(Path, "resolve", return_value=self.folder / tool.name):
                with self.assertRaisesRegex(ValueError, "重定向"):
                    rpc(str(tool), ["devices"], endpoint)
            which.assert_not_called()
            run.assert_not_called()
            run.return_value = Mock(returncode=0, stdout="{}")
            self.assertEqual(rpc(str(tool), ["devices"], endpoint), "{}")
            self.assertEqual(run.call_args.args[0][0], str(tool))
            self.assertEqual(run.call_args.kwargs["executable"], str(tool))
            self.assertEqual(run.call_args.kwargs["cwd"], tool.parent)
            env = run.call_args.kwargs["env"]
            self.assertEqual(env["PATH"], "")
            self.assertNotIn("DOTNET_STARTUP_HOOKS", env)
            self.assertNotIn("MCGS_IFA_TOOL_SHA256", env)
            if os.name == "nt":
                self.assertEqual(env["SystemRoot"], env["WINDIR"])
                self.assertNotEqual(Path(env["SystemRoot"]), self.work)

    @unittest.skipUnless(os.name == "nt", "Windows NTFS junction and sharing semantics")
    def test_junction_and_replacement_blocked_by_live_file_handles(self):
        import _winapi
        tool = synthetic_ifa_tool(self, self.folder)
        alias = self.work / "redirect"
        _winapi.CreateJunction(str(self.folder), str(alias))
        self.addCleanup(alias.rmdir)
        rpc = self.exporter["_run_ifa_cli"]
        with patch("subprocess.run") as run:
            with self.assertRaisesRegex(ValueError, "重解析"):
                rpc(str(alias / tool.name), ["devices"], "https://example.invalid")
            run.assert_not_called()

            def attempt_replace(*args, **kwargs):
                with self.assertRaises(PermissionError):
                    tool.write_bytes(b"replaced")
                with self.assertRaises(PermissionError):
                    tool.rename(self.folder / "moved.exe")
                return Mock(returncode=0, stdout="{}")

            run.side_effect = attempt_replace
            self.assertEqual(rpc(str(tool), ["devices"], "https://example.invalid"), "{}")
            self.assertEqual(tool.read_bytes(), b"inert synthetic client")
            tool.write_bytes(b"handle closed")

    def test_path_alone_and_stale_digest_never_authorize_a_client(self):
        tool = synthetic_ifa_tool(self, self.work)
        binding = replace(self.binding, plc_filter={"ifa_mode": "openapi"})
        self.adapter.runner = Mock()
        with patch.dict(os.environ, MCGS_IFA_TOOL=str(tool)), patch("subprocess.run") as run:
            cmd = self.adapter.build_command(binding, self.work)
            checked = cmd[cmd.index("--ifa-tool") + 1]
            probe = ifa.make_ifa_probe(binding.plc_filter)
            tool.write_bytes(b"different file at same path")
            for pin in (os.environ["MCGS_IFA_TOOL_SHA256"], "", "invalid"):
                with patch.dict(os.environ, MCGS_IFA_TOOL_SHA256=pin):
                    with self.assertRaisesRegex(ValueError, "摘要"):
                        self.adapter.collect(binding)
                    with self.assertRaisesRegex(ValueError, "摘要"):
                        ifa.inspect_ifa_cpus(None, plc_filter=binding.plc_filter)
                    with self.assertRaisesRegex(ValueError, "摘要"):
                        probe()
                    with self.assertRaisesRegex(ValueError, "摘要"):
                        self.exporter["_run_ifa_cli"](checked, ["devices"], "https://example.invalid")
            self.adapter.runner.assert_not_called()
            run.assert_not_called()

    def test_hardlink_and_bridge_root_redirect_fail_before_execution(self):
        tool = synthetic_ifa_tool(self, self.work)
        (self.folder / tool.name).hardlink_to(tool)
        with patch("subprocess.run") as run:
            with self.assertRaisesRegex(ValueError, "硬链接"):
                self.exporter["_run_ifa_cli"](str(tool), ["summary"], "https://example.invalid")
            run.assert_not_called()
        with patch.object(ifa, "_exporter") as load:
            for root in ("relative-root", str(self.folder), r"\\host.invalid\share\bridge"):
                with patch.dict(os.environ, MCGS_ENGINEERING_ROOT=root):
                    with self.assertRaisesRegex(ValueError, "桥接目录"):
                        ifa.inspect_ifa_cpus(None, plc_filter={"ifa_mode": "openapi"}, ifa_tool=tool)
                    with self.assertRaisesRegex(ValueError, "桥接目录"):
                        self.adapter.build_command(replace(self.binding, plc_filter={"ifa_mode": "openapi"}), self.work)
            load.assert_not_called()

    def test_script_is_read_only_and_discovery_does_not_authorize_live_export(self):
        binding = replace(self.binding, plc_filter={"ifa_mode": "openapi"})
        explicit = ifa.InovanceIfaAdapter(skill_root=self.folder)
        with (patch.dict(os.environ, MCGS_ENGINEERING_ROOT=str(self.work)),
              patch.object(ifa, "_exporter") as load, patch("subprocess.run") as run):
            self.assertEqual(self.adapter.script, self.work / "scripts/plc_export_tags.py")
            self.assertEqual(explicit.script, self.folder / "scripts/plc_export_tags.py")
            with self.assertRaises(AttributeError):
                self.adapter.script = explicit.script
            for adapter in (self.adapter, explicit):
                with self.assertRaisesRegex(ValueError, "桥接目录"):
                    adapter.build_command(binding, self.work)
            load.assert_not_called()
            run.assert_not_called()
        self.assertEqual(self.adapter.script, ifa._live_root() / "scripts/plc_export_tags.py")

    def test_ifa_owner_and_directory_acl_are_independent_of_digest(self):
        check = self.exporter["_check_ifa_acl"]
        trusted = {"SYSTEM", "Administrators"}
        check("SYSTEM", [("Users", 0x1200A9), ("Administrators", 0x1F01FF)], trusted, direct=True)
        with self.assertRaises(ValueError):
            check("Other", [], trusted, direct=True)
        for mask in (2, 4, 0x10, 0x40, 0x100, 0x10000, 0x40000, 0x80000, 0x10000000, 0x40000000):
            with self.subTest(mask=mask), self.assertRaises(ValueError):
                check("SYSTEM", [("Other", mask)], trusted, direct=True)
        with self.assertRaises(ValueError):
            check("SYSTEM", [("Other", 0x40)], trusted, direct=False)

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
        options = dict(ifa_mode="openapi", ifa_addr=addr, ifa_device_id=ident)
        self.adapter.ifa_tool = synthetic_ifa_tool(self, self.work)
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
