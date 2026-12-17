"""Pure Python Pro plans, tree ownership and serialized ADD path checks."""
from dataclasses import replace
from hashlib import sha256
import json
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from engine.adapters.hmi import mcgs_pro_bridge as pro, native_aliases
from engine.core.mapping_rules import name_plan_additions
from engine.core.naming import native_name, pro_paths
from engine.core.reconciler import HmiVariableRecord
from engine.core.unified import plan_inventory
from engine.ir.models import BindingConfig, CanonicalTagIR, DiffItem, SyncPlan
from tests.test_pro_s7_compat import CPU, SCRIPTS, TypeMember, multi_cpu_inputs, wire


class VerifiedProAliases(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(sys, "path", [str(SCRIPTS), str(SCRIPTS / "native"), *sys.path]))

    def check_adds(self, root, *, source="Peer", mixed_case=False, locked=False):
        owner, incoming = multi_cpu_inputs()
        owner.select_cpu("Peer")
        owner.indices = (7,)
        wire.codec.select_root(owner.tree, "Peer").name = root
        wire.codec.select_root(incoming, "Peer").name = source
        if not mixed_case:
            for group in incoming.by_name()["Peer"].members:
                group.name = group.name.swapcase()
        incoming.by_name()["data"].members += (TypeMember("New", "Bool", "", 0),)
        incoming.by_name()["table"].members += (TypeMember("Y", "Bool", "", 0),)
        tags = [CanonicalTagIR(canonical_key="tia::" + symbol, symbolic_path=symbol, symbol_parts=symbol.split("."),
                               mcgs_kind=1, access="RW", canonical_type="Bool", container_name=container,
                               container_kind=kind, alias_locked=locked and symbol == "Y",
                               hmi_var_name="自定名" if locked and symbol == "Y" else "")
                for symbol, container, kind in (("输入", "新表", "plc_tag_table"), ("Y", "新表", "plc_tag_table"),
                                                ("DB.New", "DB", "global_db"))]
        manifest = dict(wire.manifest(), plc=dict(name="Peer"), tags=[
            dict(plc_tag=t.symbolic_path, gvl=t.container_name, symbol_parts=t.symbol_parts,
                 container_kind=t.container_kind) for t in tags])
        proof = pro._project_selected_paths(owner, incoming, manifest, [t.symbolic_path for t in tags])
        paths = {symbol: entry["raw"] for symbol, entry in proof.items()}
        binding = BindingConfig(plc_cpu="Peer", hmi_device="Dev", hmi_driver="siemens_s7plus", hmi_platform="mcgs_pro",
                                hmi_options=dict(native_paths_file="synthetic", native_paths=paths, saved_root_alias="stale"))
        roots = {m.name: m.type_name for m in wire.codec.plc_roots(owner.tree)}
        owners = {p: roots[parts[0]] for p, parts in wire.codec._tree_paths(owner.tree)[0].items()}
        old = root + ".Tags.旧表.输入"
        row = dict(symbolic_path=old, hmi_channel_path=old, hmi_var_name="原名", hmi_var_id=10,
                   mcgs_kind=1, access="RW", canonical_type="Bool")
        bridge = SimpleNamespace(cpu="Peer", root_aliases={v: k for k, v in roots.items()},
                                 available_project_keys=owners, available_paths=list(owners), _empty_root_aliases=None,
                                 catalog=lambda: ([dict(row)], {}, {old: {}}))
        with patch.object(pro, "_worker_map", return_value={old: "输入"}):
            channels, _, _ = pro._catalog(bridge, manifest)
        self.assertEqual(channels.root_alias, root)
        variables = [HmiVariableRecord("原名", 10, 1), HmiVariableRecord("未绑定", 11, 1)]
        plan, adopted = plan_inventory(binding, "anonymous", [], tags, channels, variables, {})
        self.assertEqual([r.hmi_var_id for r in adopted], [10])
        additions = [i for i in SyncPlan.from_dict(json.loads(plan.to_json())).items if i.action == "ADD"]
        expected = {"DB.New": root + ".Blocks.DB.New", "Y": root + ".Tags.旧表.Y"}
        self.assertEqual({i.symbolic_path: i.native_channel_path for i in additions}, expected)
        self.assertEqual(len(additions), 2)
        self.assertEqual(binding.hmi_options["saved_root_alias"], "stale")
        self.assertEqual(paths["Y"], proof["Y"]["raw"])
        selected = pro._select_online(binding, additions)
        bridge.incoming_paths = proof
        with patch.object(pro, "_worker_map", return_value={old: "输入"}):
            pro._catalog(bridge, manifest, selected, paths)
        for item, selected_row in zip(additions, selected, strict=True):
            path = expected[item.symbolic_path]
            self.assertEqual(selected_row["tag"], path)
            name = pro._add_name(binding, item, item.new_tag)
            self.assertEqual(name, "自定名" if item.alias_locked else native_name(
                "mcgs_pro", "siemens_s7plus", "Dev", path))
            native_aliases.check_selection("mcgs_pro", "Dev", selected_row["tag"], name,
                                           item.alias_locked, item.native_channel_path)
            with self.assertRaisesRegex(ValueError, "原厂通道"):
                native_aliases.check_selection("mcgs_pro", "Dev", "Line-A" + path[len(root):], name,
                                               item.alias_locked, item.native_channel_path)
            with self.assertRaises(ValueError):
                pro._add_name(binding, replace(item, native_channel_path=path + "Wrong"), item.new_tag)

    def test_unified_overlapping_root_adds_survive_native_alias_checks(self):
        self.check_adds("Line-A.Blocks")

    def test_unified_line_b_control_adds_survive_native_alias_checks(self):
        self.check_adds("Line-B")

    def test_unified_projected_case_and_locked_alias_keep_saved_root(self):
        self.check_adds("Line-A.Blocks", source="raw-Peer", mixed_case=True, locked=True)

    def test_repeated_branch_in_detached_and_saved_alias_resolved_before_table_projection(self):
        for source in ("Line-A.Blocks", "raw-Peer.Blocks"):
            with self.subTest(source=source):
                self.check_adds("Line-A.Blocks", source=source)

    def test_mixed_detached_roots_never_transfer_an_alias_or_localized_table_to_peer(self):
        root = "Line-A.Blocks"
        rows = [dict(symbolic_path="X", hmi_channel_path=root + ".Tags.旧表.X")]
        channels = pro._channels(rows, root, ("Tags",))
        paths = {"X": "Peer.Tags.新表.X", "Y": "Peer.Tags.新表.Y", "Z": "Other.tags.新表.Z"}
        tags = [CanonicalTagIR(symbolic_path=name, symbol_parts=[name], container_kind="plc_tag_table",
                               container_name="新表") for name in paths]
        projected = pro_paths(paths, channels, tags=tags)
        self.assertEqual(projected["Y"], "Peer.Tags.旧表.Y")
        self.assertEqual(projected["Z"], paths["Z"])

    def test_empty_catalog_supplies_verified_root_before_list_conversion(self):
        binding = BindingConfig(plc_cpu="Peer", hmi_device="Dev", hmi_platform="mcgs_pro",
                                hmi_driver="siemens_s7plus")
        tag = CanonicalTagIR(canonical_key="tia::DB.New", symbolic_path="DB.New", symbol_parts=["DB", "New"])
        plan = SyncPlan(items=[DiffItem(canonical_key=tag.canonical_key, new_tag=tag)])
        named = name_plan_additions(plan, {}, binding=binding, hmi_channels=pro._channels([], "Line-A.Blocks"))
        self.assertEqual(named.items[0].native_channel_path, "Line-A.Blocks.Blocks.DB.New")

    def test_alias_readback_still_accepts_verified_cpu_rename(self):
        import sync_plc_to_hmi_offline as offline

        wd = wire.wnd()
        doc = wire.decode(wd)
        old = doc.require_selection_source()
        source = replace(wire.selection(), tree=wire.codec.SymbolTree.parse(wire.symbol_tree(cpu="Migrated")))
        grant = dict(old_cpu=old.cpu, new_cpu="Migrated", old_cache_sha256=sha256(old.cache).hexdigest(),
                     new_cache_sha256=sha256(source.cache).hexdigest(),
                     old_identity=wire.codec.cpu_identity(old.cache, old.tree, old.cpu),
                     new_identity=wire.codec.cpu_identity(source.cache, source.tree, "Migrated"))
        plan = wire.plan(wd, native=source, cpu="Migrated", direction_policy="native", explicit_tags=[wire.TEMP1],
                         approved_cpu_rename=grant)
        pro._verify_allocations(offline, plan, doc.target(), {}, cpu="Migrated", approved_cpu_rename=grant)
        with self.assertRaisesRegex(ValueError, "CPU 根别名"):
            pro._verify_allocations(offline, plan, doc.target(), {}, cpu="Migrated")

    def test_rebind_readback_rejects_swapped_cpu_aliases_even_with_matching_postimage(self):
        import sync_plc_to_hmi_offline as offline

        owner, _ = multi_cpu_inputs()
        owner.indices = (9,)
        keys = owner.scalar_paths()
        wd = wire.wnd(channels=[wire.channel(keys[9], "温度", 9, 2)], private=owner.encode())
        od = wire.database(wire.record("温度", 9, 2))
        sample = wire.selection()
        source = replace(sample, tree=owner.tree, channels=tuple(
            replace(r, path=p) for r, p in zip(sample.channels, keys[6:], strict=True)))
        moves = {keys[10]: keys[9]}
        plan = wire.plan(wd, od, native=source, cpu="Peer", direction_policy="native", explicit_tags=[keys[10]],
                         rebindings=moves, reuse_existing_obj=True)
        old = wire.decode(wd).target()
        pro._verify_allocations(offline, plan, old, moves, cpu="Peer")
        doc = wire.decode(plan["new_wd_raw"])
        saved = doc.require_selection_source()
        first, second = wire.codec.plc_roots(saved.tree)
        first.name, second.name = second.name, first.name
        saved.indices = (4,)
        doc.target().payload = saved.encode()
        plan.update(root_aliases={first.type_name: first.name, second.type_name: second.name},
                    selected_project_key=CPU, new_wd_raw=doc.encode())
        plan["allocated_objects"][0]["scalar_index"] = 4
        plan["after_stats"] = wire.audit(plan["new_wd_raw"], plan["new_od_raw"])
        with self.assertRaisesRegex(ValueError, "CPU 根别名"):
            pro._verify_allocations(offline, plan, old, moves, cpu=CPU)
