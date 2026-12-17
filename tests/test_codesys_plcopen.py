"""Offline CODESYS and PLCopen declarations, generated without engineering tools."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from engine.adapters.plc.codesys_plcopen import CodesysPlcopenAdapter, access_mode, inspect_codesys_cpus
from engine.ir.models import BindingConfig


class CodesysPlcopenTests(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.adapter = CodesysPlcopenAdapter()

    def write(self, xml, filename="source.xml"):
        source = self.folder / filename
        source.parent.mkdir(exist_ok=True, parents=True)
        source.write_text(xml, encoding="utf-8")
        return source

    def collect(self, source, cpu="", raw_root=None, **filters):
        binding = BindingConfig(plc_platform="codesys_plcopen", plc_project_path=str(source),
                                plc_cpu=cpu, plc_filter=filters)
        return self.adapter.collect(binding, raw_root=raw_root)

    def test_receipt_distinguishes_actual_filtering_from_a_complete_controller(self):
        source = self.write("""<project><instances><configurations>
          <configuration name="A"><globalVars name="First"><variable name="X"><type><INT/></type></variable>
          </globalVars><globalVars name="Second"><variable name="Y"><type><BOOL/></type></variable></globalVars>
          </configuration><configuration name="B"><globalVars name="Other">
          <variable name="Z"><type><BOOL/></type></variable></globalVars></configuration>
          </configurations></instances></project>""")
        for retain in (False, True):
            self.adapter = CodesysPlcopenAdapter(retain_filtered=retain)
            self.assertEqual(len(self.collect(source, "A", include_containers=["First", "Second"])), 2)
            self.assertIs(self.adapter.last_receipt["complete"], True)
            for names, count in ((["First"], 1), (["Other"], 2)):
                self.collect(source, "A", include_containers=names)
                self.assertEqual(self.adapter.last_receipt["filtered_count"], count)
                self.assertIs(self.adapter.last_receipt["complete"], False)
                self.assertIn("binding_filter", self.adapter.last_receipt["incomplete_reasons"])

    def test_receipt_does_not_treat_unresolved_subtrees_or_empty_source_as_complete(self):
        path = self.write("""<project><globalVars name="Cell">
          <variable name="OK"><type><INT/></type></variable>
          <variable name="Unknown"><type><derived name="Missing"/></type></variable>
          </globalVars></project>""")
        self.assertEqual(len(self.collect(path)), 2)
        self.assertIs(self.adapter.last_receipt["complete"], False)
        self.assertIn("unresolved_declaration", self.adapter.last_receipt["incomplete_reasons"])
        self.assertEqual(len(self.collect(path, eligible_only=True)), 1)
        self.assertIs(self.adapter.last_receipt["complete"], False)
        with self.assertRaises(ValueError):
            self.collect(self.write("<project/>"))
        self.assertIs(self.adapter.last_receipt["complete"], False)

    def test_roles_override_conventional_names_and_survive_partial_members(self):
        source = self.write("""<SymbolConfiguration>
          <Header><ProjectInfo DeviceName="Line-A" AppName="Controller-α"/></Header>
          <NodeList><Node name="Controller-α">
            <Node name="Main" kind="globalVarList"><Node name="Count" type="DINT"/></Node>
            <Node name="调度" pouType="Program">
              <Node name="Pump[2]" type="Motor"><Node name="On" type="BOOL"/></Node>
            </Node>
            <Node name="Parameters.Pressure" type="REAL" container="Settings"/>
          </Node></NodeList></SymbolConfiguration>""")
        info, = inspect_codesys_cpus(source, plc_filter={})
        self.assertEqual((info["name"], info["tag_table_count"]), ("Line-A", 3))
        a, b, c = self.collect(source, "line-a")
        self.assertEqual((a.container_name, a.container_kind), ("Main", "gvl"))
        self.assertEqual((b.container_name, b.container_kind), ("调度", "program"))
        self.assertEqual(b.symbol_parts, ["Controller-α", "调度", "Pump", [2], "On"])
        self.assertEqual(c.container_name, "Settings")

    def test_scoped_struct_and_program_type_ids_do_not_cross_applications(self):
        apps = "".join(f"""<Application name="{name}"><TypeList>
          <TypeStruct name="Drive" id="17"><StructElements>
            <StructElement name="Ready"><Type refId="18"/></StructElement>
          </StructElements></TypeStruct><TypeSimple id="18" iecname="{dtype}"/>
          <TypeUserDef name="CycleType" id="19" pouType="program"><Members>
            <TypeMember name="Motor" typeId="17"/></Members></TypeUserDef></TypeList>
          <Node name="Cycle" typeId="19"/><Node name="Panel"><Node name="Motor">
            <Node name="Ready" typeId="18"/></Node></Node></Application>"""
                       for name, dtype in (("Cell-A", "BOOL"), ("Cell-B", "DINT")))
        source = self.write(f'<Symbols><Header><Device name="Rack"/></Header><Applications>{apps}</Applications></Symbols>')
        info, = inspect_codesys_cpus(source, plc_filter={})
        self.assertEqual((info["name"], info["tag_table_count"]), ("Rack", 4))
        tags = self.collect(source, "rack")
        self.assertEqual([(t.symbolic_path, t.container_name, t.container_kind, t.canonical_type) for t in tags],
                         [(f"{app}.{group}.Motor.Ready", group, kind, dtype)
                          for app, dtype in [("Cell-A", "Bool"), ("Cell-B", "Int32")]
                          for group, kind in [("Cycle", "program"), ("Panel", "gvl")]])

    def test_program_coverage_is_verified_per_resource_before_claiming_completeness(self):
        program = """<pou name="Drive" pouType="program"><interface><localVars>
          <variable name="Running" type="BOOL"/></localVars></interface></pou>"""
        reference = '<pouInstance name="Active" typeName="Drive"/>'
        for declarations, uses, issue in (
                ("", reference, "missing_program"),
                ("", '<pouInstance name="Active"/>', "missing_program"),
                (program + program.replace("Drive", "drive"), reference, "ambiguous_program"),
                ('<pou name="Drive" pouType="program"/>', reference, "missing_program_interface"),
                (program.replace("</pou>", "<interface/></pou>"), reference, "ambiguous_program_interface"),
                (program + program.replace("Drive", "Other"),
                 reference + '<pouInstance name="active" typeName="Other"/>', "ambiguous_instance"),
                (program, reference + reference, None)):
            with self.subTest(issue=issue, uses=uses):
                source = self.write(f"""<project><configuration name="Line">
                  <resource name="A"><globalVars name="G"><variable name="Good" type="BOOL"/></globalVars>
                  <types><pous>{declarations}</pous></types><task>{uses}</task></resource>
                  <resource name="B"><types><pous>{program}</pous></types><task>{reference}</task></resource>
                  </configuration></project>""")
                paths = [tag.symbolic_path for tag in self.collect(source, "A")]
                self.assertEqual(paths, ["G.Good"] if issue else ["G.Good", "Active.Running"])
                receipt = self.adapter.last_receipt
                self.assertIs(receipt["complete"], issue is None)
                if issue:
                    self.assertIn("unresolved_program_instance", receipt["incomplete_reasons"])
                    self.assertIn(issue, {item["code"] for item in receipt["diagnostics"]})
                other, = self.collect(source, "B")
                self.assertEqual(other.symbolic_path, "Active.Running")
                self.assertIs(self.adapter.last_receipt["complete"], True)

    def test_tc6_instances_and_application_local_constants(self):
        apps = "".join(f"""<application name="{app}"><globalVars name="State">
            <variable name="N" constant="true" type="INT" value="{count}"/>
            <variable name="Points" type="ARRAY[1..N] OF REAL"/></globalVars>
            <pou name="Worker" pouType="program"><interface><localVars>
            <variable name="Running" type="BOOL"/></localVars></interface></pou>
            <task><pouInstance name="Front" typeName="Worker"/></task>
            <pouInstance name="Front" typeName="Worker"/><pouInstance name="Rear" typeName="Worker"/>
            </application>""" for app, count in (("One", 1), ("Two", 2)))
        source = self.write(f"<project>{apps}</project>")
        info, = inspect_codesys_cpus(source, plc_filter={})
        self.assertEqual(info["tag_table_count"], 6)
        tags = self.collect(source)
        self.assertEqual([t.symbolic_path for t in tags if t.container_kind == "program"],
                         ["One.Front.Running", "One.Rear.Running", "Two.Front.Running", "Two.Rear.Running"])
        self.assertEqual([t.symbolic_path for t in tags if t.array_dimensions],
                         ["One.State.Points[1]", "Two.State.Points[1]", "Two.State.Points[2]"])
        self.assertEqual([t.container_name for t in self.collect(source, include_containers=["rear"])],
                         ["Rear", "Rear"])
        one, = self.collect(source, include_containers=["rear"], exclude_containers=["Two.Rear"])
        self.assertEqual((one.symbolic_path, one.member_order), ("One.Rear.Running", 0))
        two, = self.collect(source, include_containers=["two.rear"])
        self.assertEqual((two.symbolic_path, two.member_order), ("Two.Rear.Running", 0))

    def test_shared_tc6_program_runs_under_distinct_applications_and_resources(self):
        resources = "".join(f"""<resource name="{cpu}"><application name="{app}">
            <pouInstance name="Active" typeName="Common"/></application></resource>"""
                            for cpu, app in (("North", "Press"), ("South", "Rotate")))
        source = self.write(f"""<project><types><pous>
            <pou name="Common" pouType="program"><interface><localVars>
              <variable name="Permit" type="BOOL"/></localVars></interface></pou>
            </pous></types><configuration name="Line">{resources}</configuration></project>""")
        cpus = inspect_codesys_cpus(source, plc_filter={})
        self.assertEqual([(c["name"], c["tag_table_count"]) for c in cpus], [("North", 1), ("South", 1)])
        for cpu, app in (("North", "Press"), ("South", "Rotate")):
            tag, = self.collect(source, cpu)
            self.assertEqual((tag.symbolic_path, tag.container_kind), (f"{app}.Active.Permit", "program"))
            self.assertIn(f"{app}.Active", next(c["summary"] for c in cpus if c["name"] == cpu))

    def test_wrapped_dimensions_inline_struct_and_inherited_language(self):
        source = self.write("""<Symbols xml:lang="de-DE"><TypeList>
            <TypeString name="Label" id="7" isWide="1" length="44"/>
            <TypeArray name="Labels" elementTypeId="7"><ArrayDims>
              <ArrayDim lowerBound="-1" numElements="2"/><ArrayDim lowerBound="2" upperBound="2"/>
            </ArrayDims></TypeArray></TypeList>
            <Node name="Status"><Type><struct><variable name="Names" type="Labels">
            <documentation>Titel</documentation><addData><data xml:lang="en">
            <comment>Title</comment></data></addData></variable></struct></Type></Node></Symbols>""")
        tags = self.collect(source, language_priority="de")
        self.assertEqual([t.symbolic_path for t in tags], ["Status.Names[-1,2]", "Status.Names[0,2]"])
        for tag in tags:
            self.assertEqual((tag.canonical_type, tag.string_length, tag.comment), ("WString", 44, "Titel"))
            self.assertEqual(tag.comments_by_locale, {"de-DE": "Titel", "en": "Title"})

    def test_program_role_from_type_declaration(self):
        source = self.write("""<Symbols><TypeList>
          <TypeUserDef name="T_P" pouType="program"><Member name="Result" type="BOOL"/></TypeUserDef>
          </TypeList><NodeList><Node name="Control" type="T_P"/></NodeList></Symbols>""")
        result, = self.collect(source)
        self.assertEqual((result.symbolic_path, result.container_name, result.container_kind),
                         ("Control.Result", "Control", "program"))

    def test_multiple_devices_without_literal_application_marker(self):
        for named in (False, True):
            with self.subTest(explicit=named):
                tree = '<NodeList>' + ''.join(
                    f'<Node name="{name}"><Node name="Area-β"><Node name="Lines">'
                    f'<Node name="Size" type="{dtype}"/></Node></Node></Node>'
                    for name, dtype in [("West", "UINT"), ("East", "REAL")]) + '</NodeList>'
                if named:
                    tree = tree.replace('<Node name="Area-β"', '<Node kind="Application" name="Area-β"')
                source = self.write(tree)
                cpus = inspect_codesys_cpus(source, plc_filter={})
                self.assertEqual([i["name"] for i in cpus], ["West", "East"])
                with self.assertRaisesRegex(ValueError, "West.*East"):
                    self.collect(source)
                selected, = self.collect(source, "eAST")
                self.assertEqual(selected.symbolic_path, "East.Area-β.Lines.Size")
                self.assertEqual((selected.container_name, selected.canonical_type), ("Lines", "Float32"))

    def test_flat_nodes_use_app_metadata_and_explicit_groups(self):
        source = self.write("""<SymbolConfiguration>
          <Header><ProjectInfo AppName="Unit-E"/></Header><NodeList>
            <Node name="Cell.Unit-E.Stats.Motors[1].RPM" type="REAL"/>
            <Node name="Cell.Unit-E.Stats.Raw.Body.Speed" type="REAL"/>
            <Node name="Standalone" type="BOOL" pouName="周期"/>
          </NodeList></SymbolConfiguration>""")
        tags = self.collect(source)
        self.assertEqual([t.container_name for t in tags], ["Stats", "Stats", "周期"])
        self.assertEqual(tags[-1].container_kind, "program")
        self.assertEqual(len(self.collect(source, include_containers=["stats"])), 2)

    def test_access_aliases_effective_rights_and_unknown_extension(self):
        self.assertEqual([access_mode(i) for i in range(4)], ["NONE", "RO", "WO", "RW"])
        for value in ["public", "Full Control", "full_access", "read and write", "all", "0x03", "全权限"]:
            with self.subTest(value=value):
                self.assertEqual(access_mode(value), "RW")
        source = self.write("""<NodeList><Node name="IO" access="public">
          <Node name="Read" access_mode="1" type="INT"/>
          <Node name="Write" accessrights="2" type="BOOL"/>
          <Node name="Locked" access="0" type="BOOL"/>
          <Node name="Future" access="CustomAccess" type="BOOL"/>
          <Node name="Group" readonly="true"><Node name="Value" access="full" type="INT"/></Node>
        </Node></NodeList>""")
        ro, wo, denied, unknown, nested = self.collect(source)
        self.assertEqual((ro.access, wo.access, nested.access), ("RO", "WO", "RO"))
        self.assertFalse(denied.external_accessible)
        self.assertEqual(unknown.eligibility, "pending_validation")
        self.assertIn("unknown_access", unknown.exclusion_reasons)
        self.assertFalse(unknown.external_writable)

    def test_named_array_bounds_qualified_constants_and_integer_expressions(self):
        source = self.write("""<project><globalVars name="Readings">
          <variable name="Grid">
            <type><array><dimension lower="-1" upper="Limits.End - 1"/>
              <dimension lower="2" upper="(limits.Count + 3) DIV 2"/>
              <baseType><REAL/></baseType></array></type>
          </variable></globalVars>
          <globalVars name="Limits" constant="true">
            <variable name="Count" type="INT"><initialValue><simpleValue value="UINT#16#3"/></initialValue></variable>
            <variable name="End" type="INT"><initialValue><simpleValue value="Count - 1"/></initialValue></variable>
          </globalVars></project>""")
        tags = self.collect(source, include_containers=["Readings"])
        self.assertEqual([t.symbol_parts[-1] for t in tags],
                         [[i, j] for i in (-1, 0, 1) for j in (2, 3)])
        self.assertEqual(tags[-1].array_dimensions, [{"lower": -1, "upper": 1}, {"lower": 2, "upper": 3}])

    def test_open_arrays_unknown_constants_and_empty_struct_are_pending(self):
        source = self.write("""<project>
          <globalVars name="User">
          <variable name="Open" type="ARRAY [*] OF DINT"/>
          <variable name="Unknown" type="ARRAY [0..Dynamic] OF UINT"/>
          <variable name="Empty"><type><struct/></type></variable>
          <variable name="Real" type="REAL"/></globalVars></project>""")
        tags = self.collect(source)
        self.assertEqual([t.eligibility for t in tags], ["pending_validation"] * 3 + ["eligible"])
        self.assertEqual([t.exclusion_reasons[0] for t in tags[:-1]],
                         ["open_array", "unresolved_bounds", "empty_aggregate"])
        self.assertTrue(all(t.mcgs_kind is None for t in tags[:-1]))
        self.assertEqual([t.symbolic_path for t in self.collect(source, eligible_only=True)], ["User.Real"])

    def test_tc6_accessvars_enum_subrange_and_union(self):
        source = self.write("""<project><types><dataTypes>
          <dataType name="Mode"><baseType><enum><values><value name="Off"/></values></enum></baseType></dataType>
          <dataType name="Index"><baseType><subrangeUnsigned><range lower="0" upper="10"/>
              <baseType><USINT/></baseType></subrangeUnsigned></baseType></dataType>
          <dataType name="View"><baseType><union><variable name="A" type="Mode"/>
              <variable name="B" type="Index"/></union></baseType></dataType>
          </dataTypes><pous><pou name="任务" pouType="program"><interface>
              <accessVars><accessVariable name="Run" direction="read_only" type="BOOL"/></accessVars>
          </interface></pou></pous></types>
          <accessVars name="Link"><accessVariable name="Display" access="public">
             <type><derived name="View"/></type></accessVariable></accessVars></project>""")
        a, b, run = self.collect(source)
        self.assertEqual([a.symbolic_path, b.symbolic_path, run.symbolic_path],
                         ["Link.Display.A", "Link.Display.B", "任务.Run"])
        self.assertEqual((a.canonical_type, b.canonical_type), ("Int16", "UInt8"))
        self.assertEqual((run.access, run.container_kind), ("RO", "program"))

    def test_symbol_configuration_type_declarations_and_duplicate_iec_names(self):
        source = self.write("""<Symbols><TypeList>
          <TypeEnum name="T_State" iecname="State" basetype="UINT"/>
          <TypeSubrange name="T_S" basetype="DINT"/>
          <TypeUnion name="T_U"><UnionElement name="Value" type="T_S"/>
            <UnionElement name="Mode" type="State"/></TypeUnion>
          <TypeUserDef name="T_A" iecname="Record"><Member name="A" type="BOOL"/></TypeUserDef>
          <TypeUserDef name="T_B" iecname="Record"><Member name="B" type="REAL"/></TypeUserDef>
          </TypeList><NodeList><Node name="Panel">
          <Node name="U" type="T_U"/>
          <Node name="First" type="T_A"/><Node name="Second" type="T_B"/>
          <Node name="Unclear" type="Record"/>
          </Node></NodeList></Symbols>""")
        tags = self.collect(source)
        self.assertEqual([t.canonical_type for t in tags[:4]], ["Int32", "UInt16", "Bool", "Float32"])
        self.assertEqual([t.symbolic_path for t in tags[2:4]], ["Panel.First.A", "Panel.Second.B"])
        self.assertEqual(tags[-1].eligibility, "pending_validation")
        self.assertIn("ambiguous_type", tags[-1].exclusion_reasons)

    def test_higher_filter_limits_override_constructor_and_can_still_be_lowered(self):
        self.adapter = CodesysPlcopenAdapter(max_depth=2, max_elements=1)
        source = self.write('<NodeList>' + ''.join(f'<Node name="D{i}">' for i in range(70)) +
                            '<Node name="Values" type="ARRAY [0..3] OF BOOL"/>' + '</Node>' * 70 + '</NodeList>')
        with self.assertRaisesRegex(ValueError, "max_depth"):
            self.collect(source)
        self.assertEqual(len(self.collect(source, max_depth=128, max_elements=2_000_000)), 4)
        with self.assertRaisesRegex(ValueError, "max_elements"):
            self.collect(source, max_depth=128, max_elements=2)
        self.assertFalse(self.adapter.last_receipt["ok"])

    def test_multiple_files_nested_export_and_alternate_extensions(self):
        self.write('<project><globalVars name="Common"><variable name="A" type="Alias"/></globalVars></project>',
                   "input/tags.tc6")
        self.write("""<project><types><dataType name="Alias"><baseType><UINT/></baseType></dataType>
                      </types></project>""", "input/subfolder/defs.xml")
        self.write('<NodeList><Node name="Other.State" type="BOOL"/></NodeList>', "input/additional.export")
        self.write('<unrelated/>', "input/meta.xml")
        self.write('irrelevant', "input/notes.txt")
        tags = self.collect("", raw_root=self.folder / "input")
        self.assertEqual({t.symbolic_path: t.canonical_type for t in tags}, {"Common.A": "UInt16", "Other.State": "Bool"})
        self.assertEqual(self.adapter.last_receipt["format"], "mixed")
        self.assertEqual(len(self.adapter.last_receipt["source_files"]), 3)
        self.assertEqual(self.adapter.last_receipt["diagnostics"][0]["code"], "unsupported_xml")
        cpu, = inspect_codesys_cpus(self.folder / "input", plc_filter={})
        self.assertEqual((cpu["tag_table_count"], cpu["udt_count"]), (2, 1))

    def test_directory_respects_controller_selection(self):
        for cpu, kind in [("Start", "BOOL"), ("End", "REAL")]:
            self.write(f'<NodeList deviceName="{cpu}"><Node name="Cmd.Value" type="{kind}"/></NodeList>',
                       f"{cpu}.xml")
        self.assertEqual({x["name"] for x in inspect_codesys_cpus(self.folder, plc_filter={})}, {"Start", "End"})
        chosen, = self.collect(self.folder, cpu="END")
        self.assertEqual(chosen.canonical_type, "Float32")
        self.assertEqual(Path(chosen.source_file).name, "End.xml")

    def test_directory_shared_declarations_are_not_extra_cpus(self):
        self.write('<NodeList deviceName="Cell"><Node name="Recipe.Cmd" type="Alias"/></NodeList>',
                   "input/signals.xml")
        self.write("""<project><types><dataType name="Alias"><baseType><WORD/></baseType></dataType></types>
          <globalVars name="Shared"><variable name="Active" type="BOOL"/></globalVars></project>""",
                   "input/sub/types.xml")
        path = self.folder / "input"
        cpu, = inspect_codesys_cpus(path, plc_filter={})
        self.assertEqual((cpu["name"], cpu["tag_table_count"], cpu["udt_count"]), ("Cell", 2, 1))
        self.assertEqual([t.canonical_type for t in self.collect(path)], ["Word", "Bool"])
        self.assertEqual(self.adapter.last_receipt["resolved_cpu"], cpu["name"])

    def test_directory_boundaries_and_single_source_fallback(self):
        source = self.write('<NodeList><Node name="Line.Inside" type="INT"/></NodeList>', "input/Panel.export")
        link = self.write('<NodeList><Node name="Link" type="BOOL"/></NodeList>', "input/link.xml")
        outside = self.write('<NodeList><Node name="Outside" type="BOOL"/></NodeList>', "outside.xml")
        original = Path.resolve

        def redirected(path, *args, **kwargs):
            # Exercise link handling without requiring OS link creation privileges.
            if path == link:
                return outside
            return original(path, *args, **kwargs)

        with patch.object(Path, "resolve", redirected):
            cpu, = inspect_codesys_cpus(source.parent, plc_filter={})
            tag, = self.collect(source.parent)
        self.assertEqual(tag.symbolic_path, "Line.Inside")
        self.assertEqual(cpu["name"], source.stem)
        self.assertEqual(self.adapter.last_receipt["resolved_cpu"], cpu["name"])
        with self.assertRaisesRegex(ValueError, "invalid_source"):
            self.collect("")

    def test_multiple_resources_share_only_their_own_configuration(self):
        xml = "<project>" + "".join(
            f'<configuration name="{name}"><globalVars name="Data"><variable name="Enabled" type="{kind}"/>'
            f'</globalVars><resource name="Logic"><pouInstance typeName="Run{name}"/></resource></configuration>'
            for name, kind in (("A", "INT"), ("B", "UDINT"))) + "".join(
                f'<pou name="Run{name}" pouType="program"><interface><localVars>'
                f'<variable name="Count" type="DINT"/></localVars></interface></pou>' for name in ("A", "B")
            ) + "</project>"
        source = self.write(xml)
        controllers = inspect_codesys_cpus(source, plc_filter={})
        self.assertEqual([c["name"] for c in controllers], ["A.Logic", "B.Logic"])
        data, program = self.collect(source, "b.logic")
        self.assertEqual((data.canonical_type, program.symbolic_path), ("UInt32", "RunB.Count"))
        self.assertNotIn("RunA", controllers[1]["summary"])

    def test_no_legacy_size_cutoff_and_dtd_still_rejected(self):
        path = self.folder / "large.export"
        with path.open("wb") as stream:
            stream.write(b"<NodeList>")
            for _ in range(33):
                stream.write(b" " * 1024 * 1024)
            stream.write(b'<Node name="Unit.OK" type="BOOL"/></NodeList>')
        tag, = self.collect(path)
        self.assertEqual(tag.symbolic_path, "Unit.OK")
        unsafe = '<!DOCTYPE project [<!ENTITY a "text">]><project>&a;</project>'
        path.write_bytes(unsafe.encode("utf-16"))
        with self.assertRaisesRegex(ValueError, "DTD"):
            self.collect(path)

    def test_filter_controls_language_and_metadata_inheritance(self):
        source = self.write("""<project><globalVars name="Unit">
            <documentation xml:lang="en">Group</documentation>
            <variable name="Inherited" type="INT"/>
            <variable name="Clear" type="INT"><documentation/></variable>
            <variable name="Translated" type="INT"><documentation/><addData><data>
               <description lang="en">Level</description>
               <description lang="de-DE">Füllstand</description>
            </data></addData></variable>
            </globalVars></project>""")
        inherited, clear, translated = self.collect(source, comment_languages=["de", "en"])
        self.assertEqual((inherited.comment, inherited.comments_by_locale), ("Group", {"en": "Group"}))
        self.assertEqual((clear.comment, clear.comment_available, clear.comments_by_locale), ("", True, {}))
        self.assertEqual((translated.comment, translated.comments_by_locale["en"]), ("Füllstand", "Level"))


if __name__ == "__main__":
    unittest.main()
