"""Synthetic Stu catalogs and receipts. No connected bridge or project file."""
from dataclasses import replace
from types import SimpleNamespace as NS
import unittest
from unittest.mock import Mock, patch

from engine.adapters.hmi import mcgs_stu_batch as batch, mcgs_stu_bridge as bridge
from engine.adapters.hmi.mcgs_stu import McgsStuAdapter, StuBridge
from engine.adapters.hmi.stu_bindings import cpu_key, root_alias, status_id
from engine.adapters.hmi.stu_inventory import business_edges
from engine.adapters.hmi.stu_lifecycle import _Session
from engine.adapters.hmi.stu_python import check_reuse
from engine.ir.models import BindingConfig, CanonicalTagIR, DiffAction, DiffItem, HmiChannelSnapshot


class FlexibleInventoryTests(unittest.TestCase):
    def setUp(self):
        self.binding = BindingConfig(hmi_mode="online_stu", hmi_device="--dev", plc_cpu="Station/CPU-02",
                                     hmi_project_path="local.mcs",
                                     hmi_options=dict(full_path=["TCP", "--dev"], connection="local.json",
                                                      aglink_cache="tree.aglink", device_row=0))
        self.rows = [dict(ch_index=i, vector_index=n, var_type=2, var_name=name, rw_dir=rw,
                          data_type=1, tag_name=tag) for n, (i, name, rw, tag) in enumerate([
                              (17, "Mix通信状态", 2, "Line.A.bLoCks.T.X"),
                              (-2, "旧槽", 0, "自由命名"),
                              (95, "", 1, "Line.A.TaGs.表.指令")])]
        dev = dict(name="--Dev", ui_path="Siemens S7Plus.ui", window="0", full_path=["TCP", "--Dev"],
                   is_tag_device=True, has_doc_owner=True, modified=True, channel_count=3,
                   bound_channel_count=2, channels=self.rows)
        peer = dict(dev, full_path=["COM", "--Dev"], status_variable_id=3,
                    channels=[], channel_count=0, bound_channel_count=0)
        self.device = dict(devices=[peer, dev], read_only=True, device_doc_dirty=0,
                           device_count=2, total_device_count=2)
        self.data = dict(data_module_dirty=0, records=[
            dict(native_id=i, name=name, native_type=2, index=i) for i, name in enumerate(
                ["mix通信状态", "旧槽", "$Sys", "Peer", "@通信状态", "!通讯状态"])])
        self.session = _Session.from_binding(self.binding, runner=Mock(side_effect=AssertionError))
        self.session._verify_ui = Mock()

    def test_sparse_unbound_and_renamed_status_with_sticky_neighbor(self):
        channels, variables, peers = self.session._decode_inventory(self.device, self.data, clean=True)
        self.assertEqual(channels, [("Line.A.bLoCks.T.X", "mix通信状态", 0, 2, 2),
                                    ("Line.A.TaGs.表.指令", "", None, 2, 1)])
        self.assertEqual(self.session.protected_ids, {1, 2, 3})
        self.assertEqual(len(variables), len(self.data["records"]))
        self.assertEqual(peers[-1][2], [self.rows[1]])
        self.rows[1]["var_name"] = ""
        self.session._decode_inventory(self.device, self.data, clean=True)
        self.assertEqual(self.session.protected_ids, {2, 3})
        self.rows[2]["ch_index"] = 17
        with self.assertRaisesRegex(ValueError, "通道顺序"):
            self.session._decode_inventory(self.device, self.data, clean=True)

    def test_sparse_vectors_preserve_physical_positions_and_reject_duplicates(self):
        self.rows[2]["vector_index"] = 12
        self.session._decode_inventory(self.device, self.data, clean=True)
        self.rows[1]["vector_index"] = 12
        with self.assertRaisesRegex(ValueError, "位置重复"):
            self.session._decode_inventory(self.device, self.data, clean=True)

    def test_catalog_isolates_parent_and_preserves_user_names(self):
        records = []
        channels, _ = bridge._online_catalog(self.binding, None, None, records=records,
                                              catalogs=(self.device, self.data))
        self.assertEqual([c.symbolic_path for c in channels], ["bLoCks.T.X", "TaGs.表.指令"])
        self.assertEqual([r["name"] for r in records if r.get("is_system")], ["旧槽", "$Sys", "Peer"])
        self.assertFalse(any(r.get("is_system") for r in self.data["records"]))
        with self.assertRaises(ValueError):
            McgsStuAdapter.from_catalogs(self.device, self.data, "--dev")
        self.session._validate_device_catalog(self.device)
        with patch("engine.adapters.hmi.mcgs_stu.bridge_command", return_value=["bridge"]):
            command = self.session.build_command(self.session.SYNC, ".")
        self.assertIn("--device=TCP/--Dev", command)

    def test_low_ids_reusable_except_for_protected_slots(self):
        rows = self.data["records"]
        check_reuse({"mix通信状态": (0, 0, 2)}, rows, {"mix通信状态": 2})
        for i in (1, 2, 3):
            key = rows[i]["name"]
            with self.assertRaises(RuntimeError):
                check_reuse({key: (i, i, 2)}, rows, {key: 2}, self.device["devices"])
        obj = NS(kind=2, name=NS(value="State"), id=1)
        ch = NS(obj_kind=2, hmi_name=NS(value="STATE"), obj_id=0xffffffff, bound_flag=-1)
        self.assertEqual(status_id(ch, {"state": obj}), 1)
        ch.obj_id = 4
        with self.assertRaises(ValueError):
            status_id(ch, {"state": obj})

    def test_localized_nested_device_links_are_not_business_links(self):
        source, target = "Editor.Devices.TCP.--DEV", "Data.Tag"
        sources = [source, source.lower(), "Editor.Devices.COM.--Dev", "Editor.Screen.--Dev"]
        proof = dict(before_reference=dict(status=4, target_linker=target, first_reference_linker=source),
                     registered_incoming_edges=[dict(source=s, target=target.lower()) for s in sources])
        self.assertEqual(business_edges(proof, ["TCP", "--Dev"], "tag", verified_binding=True), tuple(sources[2:]))
        self.assertEqual(business_edges(proof, "--Dev", "tag", verified_binding=True), tuple(sources))
        self.assertEqual(business_edges(proof, "--Dev", "tag", verified_binding=False), tuple(sources))

    def test_cpu_selector_and_alias_scope(self):
        aliases = {"CPU-02": "Line.A", "备用": "Line.B"}
        self.assertEqual(root_alias(aliases, "Station/cpu-02"), "Line.A")
        self.assertIsNone(cpu_key(["A/CPU", "B/CPU"], "cpu"))
        self.assertEqual(cpu_key(["A/CPU", "B/CPU"], "B/cpu"), "B/CPU")
        rows = [HmiChannelSnapshot(hmi_channel_path=f"{alias}.Tags.T.X") for alias in aliases.values()]
        selected = [dict(tag="CPU-02.BLOCKS.D.X")]
        self.assertEqual(bridge._selector_root("CPU-02", rows, selected, "line.a"), {"CPU-02": "Line.A"})
        self.assertEqual(selected[0]["tag"], "Line.A.BLOCKS.D.X")
        with self.assertRaises(ValueError):
            bridge._selector_root("CPU-02", rows, [dict(tag="Line.B.Tags.T.X")], "Line.A")

    def test_dotted_root_does_not_displace_quoted_db_group(self):
        path = 'Line.A.BLOCKS."Folder.1".DB.X'
        codec = NS(_index_manifest=lambda _: (), _match_manifest=Mock(return_value=[{"plc_tag": "DB.X"}]))
        self.assertEqual(bridge._match_catalog(codec, [path], {}), {path: "DB.X"})
        codec._match_manifest.assert_called_once_with(["Line.A", "BLOCKS", '"Folder.1"', "DB", "X"])

    def test_compile_delta_checks_individual_diagnostics(self):
        prior = dict(ok=True, native_compile_verified=True, errors=1, diagnostics=[{"line": 8}])
        delta = dict(errors_before=1, errors_after=1, new_errors=0)
        StuBridge._check_compile(dict(prior), prior, delta)
        with self.assertRaises(RuntimeError):
            StuBridge._check_compile(dict(prior, diagnostics=[{"line": 9}]), prior, delta)
        with self.assertRaises(RuntimeError):
            StuBridge._check_compile(prior)

    def test_unsaved_preview_does_not_borrow_disk_type_or_reference_proof(self):
        from engine.adapters.hmi import stu_inventory
        self.device["device_doc_dirty"] = 1
        session = Mock()
        session.catalogs.return_value = self.device, self.data
        with (patch.object(bridge, "_verify_stu_project", return_value=self.binding),
              patch.object(StuBridge, "from_binding", return_value=session),
              patch.object(stu_inventory, "_saved_types", side_effect=AssertionError),
              patch.object(stu_inventory, "_candidate_evidence", side_effect=AssertionError)):
            channels, _, refs = stu_inventory._online(self.binding, None, [], None, "sha", [])
        self.assertEqual(channels[0].canonical_type, "Unknown")
        self.assertFalse(refs["mix通信状态"].scan_complete)
        session.references.assert_not_called()
        with self.assertRaisesRegex(ValueError, "未保存"):
            self.session._decode_inventory(self.device, self.data, clean=True)


class SharedAliasTests(unittest.TestCase):
    def setUp(self):
        self.binding = BindingConfig(hmi_mode="offline_mcs", hmi_device="Dev2", plc_cpu="CPU-02",
                                     hmi_options={"device_row": "0"})
        self.name = "共同温度"
        self.items, self.rows, self.allocations = [], [], []
        for key in ("A", "B"):
            path = "Line-A.Blocks.DB." + key
            tag = CanonicalTagIR(canonical_key="tia::DB." + key, symbolic_path="DB." + key,
                                 mcgs_kind=2, canonical_type="Int16", access="RW", iec_type="INT",
                                 alias_locked=True, hmi_var_name=self.name, comment="温度")
            self.items.append(DiffItem(action=DiffAction.ADD, item_id=key, new_tag=tag, alias_locked=True,
                                       hmi_var_name=self.name, canonical_key=tag.canonical_key,
                                       symbolic_path=tag.symbolic_path))
            self.rows.append(HmiChannelSnapshot(canonical_key=tag.canonical_key, symbolic_path=tag.symbolic_path,
                                                hmi_channel_path=path, hmi_var_name=self.name, mcgs_kind=2,
                                                canonical_type="Int16", rw_dir=2, hmi_var_id=1, comment="温度"))
            self.allocations.append(dict(path=path, name=self.name, kind=2, access=2, id=1, symbol=tag.symbolic_path))

    def test_multiple_paths_one_object_prepare_and_independent_readback(self):
        inv = NS(channels=[], variables=[], receipt=dict(project_sha256="sha", source_sha256="sha",
                 device_name="Dev2", table_count=14, channel_count=0, variable_count=0, device_row="0",
                 driver="siemens-s7plus", simulated=False, roundtrip_equal=True))
        _, req = batch.prepare(self.binding, self.items, inv, "sha", None, None)
        self.assertEqual(len(req["adds"]), 2)
        receipt = dict(allocated_object_count=1, added_channel_count=2, variable_count=1, channel_count=2,
                       changed_paths={}, zero_dangling_channels=True, dangling_channel_count=0,
                       removed_paths=[], renamed_variables=[], removed_var_names=[], removed_var_ids=[])
        result = batch.result(self.items, inv, receipt, [ch.to_dict() for ch in self.rows], False)
        self.assertEqual([t.hmi_var_id for t in result.upserts], [1, 1])
        self.assertEqual([t.symbolic_path for t in result.upserts], ["DB.A", "DB.B"])
        self.assertEqual(bridge._verified_adds(self.items, [], self.allocations, True), [])
        saved = bridge._verified_adds(self.items, self.rows, self.allocations[::-1], False)
        self.assertEqual([t.hmi_channel_path for t in saved], [ch.hmi_channel_path for ch in self.rows])
        self.allocations[1]["id"] = 2
        with self.assertRaises(ValueError):
            bridge._verified_adds(self.items, self.rows, self.allocations, False)

    def test_conflicting_shared_kind_and_notes_are_rejected(self):
        for change in (dict(mcgs_kind=1), dict(comment="不同注释")):
            second = replace(self.items[1], new_tag=replace(self.items[1].new_tag, **change))
            with self.assertRaises(ValueError):
                bridge._approved_aliases(self.binding, [self.items[0], second])

    def test_online_plan_counts_channels_separately_from_variables(self):
        tags = [dict(tag=a["path"], var_name=self.name, rw_dir=2) for a in self.allocations]
        plan = dict(channels=[dict(row, native_type=2, existing_channel=False, create_variable=True)
                              for row in tags], channels_before_count=0, selected_count=2,
                    planned_channels_added=2, planned_variables_created=1)
        bridge._check_add_plan(plan, tags, self.items, 0)
        plan["channels"][1]["create_variable"] = False
        bridge._check_add_plan(plan, tags, self.items, 0)
        with self.assertRaises(ValueError):
            bridge._check_add_plan(dict(plan, planned_variables_created=2), tags, self.items, 0)
        plan["channels"][0]["create_variable"] = False
        with self.assertRaises(ValueError):
            bridge._check_add_plan(plan, tags, self.items, 0)

    def test_staged_links_cannot_reuse_existing_or_conflicting_objdata(self):
        selection = NS(channels=[NS(path=r["path"], hmi_name=r["name"]) for r in self.allocations])
        paths = [c.path for c in selection.channels]
        first, second = self.allocations
        proof = dict(allocated_objects=[first, dict(second, reused=True)], allocated_object_count=1,
                     added_channel_count=2, retired_channels=[])
        for retirement in (None, [dict(path=paths[0], id=first["id"])]):
            with patch.object(bridge, "exact_s7_plan", return_value=dict(proof, retired_channels=retirement)):
                with self.assertRaisesRegex(ValueError, "退役"):
                    bridge._shared_s7_plan(None, selection=selection, explicit_tags=paths)
        with patch.object(bridge, "exact_s7_plan", return_value=proof) as run:
            plan = bridge._shared_s7_plan(None, selection=selection, explicit_tags=paths)
            self.assertTrue(run.call_args.kwargs["reuse_existing_obj"])
            self.assertEqual((plan["added_channel_count"], plan["allocated_object_count"]), (2, 1))
        for field, value in [("id", 9), ("kind", 1)]:
            changed = [first, dict(second, reused=True, **{field: value})]
            with patch.object(bridge, "exact_s7_plan", return_value=dict(proof, allocated_objects=changed)):
                with self.assertRaises(ValueError):
                    bridge._shared_s7_plan(None, selection=selection, explicit_tags=paths)
        with patch.object(bridge, "exact_s7_plan", return_value=dict(proof, allocated_object_count=0)):
            with self.assertRaises(ValueError):
                bridge._shared_s7_plan(None, selection=selection, explicit_tags=paths)

    def test_same_tree_string_without_subtype_template(self):
        path = "Line-A.Blocks.DB.Ω한"
        tag = replace(self.items[0].new_tag, mcgs_kind=3, access="RO", canonical_type="String", string_length=100)
        item = replace(self.items[0], new_tag=tag)
        dev = NS(channels=[NS(ch_index=17)])
        codec = NS(checked_archive=lambda raw: NS(device=dev), native_import_record=lambda **kw: NS(**kw))
        pre = NS(prefix=b"xx", s7=codec, device=NS(encode=lambda: b"dev"), empty_symbols=False,
                 s7_path=lambda t: path, leaves={path: (path.split("."), NS(name="STRING[100]", access=0))})
        device, wanted, _ = batch._s7plus(pre, [item], dict(options={}, manifest=None, policy="tia"), None)
        row = device.channels[-1]
        self.assertEqual((row.index, row.plc_tag, row.access, row.kind), (18, path, 0, 3))
        self.assertEqual(wanted[path], item)
