"""Add Pro S7Plus channels with verified CDevDll bindings and DFS selection indices."""
from __future__ import annotations

from collections import Counter
from hashlib import sha256

import mcgs_native_zip as envelope
from mcs_device_freetag import CodecError, MfcString
from mcs_device_s7plus import AGLINK_HEADER, SymbolTree, _select_channels, _tree_paths, allocate_hmi_name
from pro_host_leaf import ProChannel
from pro_s7plus_objdata import checked_objdata, make_device_objdata_record, serialize_objdata_blob


def protected(doc, driver):
    # Exclude the channel vector and its adjacent variable-size private block.
    # The remaining bytes include all device headers, parents, peers and status.
    leaf = doc.target()
    plain = doc.original_plain
    outer = tuple((e.entry_id, e.payload) for e in driver.outer.entries if e.entry_id not in {5, 65534, 65535})
    inner = tuple((e.entry_id, e.payload) for e in driver.inner.entries if e.entry_id != 3)
    return plain[:leaf.channels_start - 4], plain[leaf.end:], outer, inner


def verify_cpu(driver, tree, manifest):
    roots = tree.by_name()[tree.root].members
    if len(roots) != 1 or [p.name for p in driver.project_list] != [roots[0].type_name]:
        raise CodecError("Pro G2 target must match a single native PLC")
    if manifest is not None:
        plc = manifest.get("plc") or {}
        names = {plc[key] for key in ("name", "app_name", "device_name", "software_name") if plc.get(key)}
        if names and roots[0].type_name not in names:
            raise CodecError("Pro G2 target and TIA manifest CPU differ")


def plan(before, *, od_raw, selection, manifest=None, include_udts=False, explicit_tags=None,
         prefixes=None, globs=None, regexes=None, direction_policy="tia"):
    # A saved zero-channel marker is not an external source for a new selection.
    if not selection.cache.startswith(AGLINK_HEADER) or len(selection.cache) == len(AGLINK_HEADER):
        raise CodecError("Pro S7Plus replacement requires an AGLINK cache with data")
    original = before.target()
    original_payload = before.require_selection_source()
    before_stats = before.s7plus_audit(od_raw)
    version, objects = checked_objdata(od_raw)
    tree = SymbolTree.parse(selection.tree.encode())
    verify_cpu(original_payload, tree, manifest)
    available, placeholders = _tree_paths(tree)
    selected, excluded, coverage, physical_io, groups = _select_channels(
        selection, (available, placeholders), manifest, include_udts, explicit_tags,
        prefixes or [], globs or [], regexes or [], direction_policy,
    )
    # A caller's subset cannot hide a revoked or incompatible existing binding.
    # Check those paths against the complete catalog, including UDTs already
    # present in an older import, without adding anything to the user's selection.
    existing_exclusions = excluded
    if original.channels and (explicit_tags is not None or prefixes or globs or regexes or not include_udts):
        _, existing_exclusions, _, _, _ = _select_channels(
            selection, (available, placeholders), manifest, True, None, [], [], [], direction_policy,
        )
    native = {row.path: row for row in selection.channels}
    requested = {row.path for row, _, _ in selected}
    old_paths = {channel.plc_tag.value for channel in original.channels}
    for channel in original.channels:
        path = channel.plc_tag.value
        if path not in native or native[path].kind != channel.obj_kind:
            raise CodecError(f"Pro G2 replacement would invalidate an existing channel: {path!r}")
        if path in existing_exclusions:
            raise CodecError(f"Pro G2 replacement conflicts with an existing channel: {path!r}")
        if path in requested and not channel.hmi_name.value:
            raise CodecError(f"Existing Pro channel has no bound ObjData object: {path!r}")

    indices = {path: n for n, path in enumerate(available)}
    names = {obj.name.value.casefold() for obj in objects}
    next_id = max((obj.id for obj in objects), default=-1) + 1
    new_objects = []
    new_channels = []
    rows = []
    for row, group, requested_direction in selected:
        if row.path in old_paths:
            continue
        if next_id >= 0xffffffff:
            raise CodecError("Pro ObjData exhausted IDs below the unbound sentinel")
        name = allocate_hmi_name(row.hmi_name or row.path, row.path, names, project_family="Pro")
        obj = make_device_objdata_record(name, row.kind, next_id)
        channel = ProChannel(
            0, 0, MfcString.new(row.path), MfcString.new(name), MfcString.new(""), MfcString.new(""),
            next_id, row.kind, 0xffffffff, 1, None,
        )
        new_objects.append(obj)
        new_channels.append(channel)
        rows.append({
            "path": row.path, "hmi_name": name, "objdata_id": next_id, "kind": row.kind,
            "ch_index": len(original.channels) + len(new_channels) - 1,
            "scalar_index": indices[row.path], "group": group, "native_access": row.access,
            "planned_access": requested_direction,
        })
        next_id += 1

    proposed = type(before).parse(before.original_blob)
    target = proposed.target()
    payload = proposed.require_selection_source()
    target.channels = (*target.channels, *new_channels)
    payload.tree = tree
    payload.cache = selection.cache
    payload.indices = tuple(indices[ch.plc_tag.value] for ch in target.channels)
    payload.verify_channels(target.channels)
    target.payload = payload.encode()
    new_wd = proposed.encode()
    new_od = serialize_objdata_blob(od_raw, version, [*objects, *new_objects])

    after = type(before).parse(new_wd)
    after_version, after_objects = checked_objdata(new_od)
    after_stats = after.s7plus_audit(new_od)
    new_leaf = after.target()
    readback = after.require_selection_source()
    if protected(after, readback) != protected(before, original_payload):
        raise CodecError("Non-target device, status, configuration or network bytes changed")
    if (readback.cache != selection.cache or readback.tree.encode() != tree.encode()
            or readback.indices != payload.indices):
        raise CodecError("Pro S7Plus cache, tree or scalar index differs after readback")
    if [obj.encode() for obj in after_objects] != [obj.encode() for obj in (*objects, *new_objects)]:
        raise CodecError("Pro ObjData object bytes changed during reassembly")
    if [c.encode() for c in new_leaf.channels] != [c.encode() for c in target.channels]:
        raise CodecError("Pro host channel bytes differ from the plan")
    for r, c, o in zip(rows, new_leaf.channels[len(original.channels):], after_objects[len(objects):], strict=True):
        if (c.plc_tag.value != r["path"] or c.obj_id != o.id or o.id != r["objdata_id"]
                or c.obj_kind != o.kind or o.kind != r["kind"] or c.hmi_name.value != o.name.value
                or o.name.value != r["hmi_name"] or o.suffix[4] != 1 or c.lookup_field != 0xffffffff
                or c.enable_field != 1 or c.processing is not None):
            raise CodecError(f"Unexpected Pro channel or binding for {r['path']!r}")

    new_leaf.channels = new_leaf.channels[:len(original.channels)]
    readback.cache = original_payload.cache
    readback.tree = original_payload.tree
    readback.indices = original_payload.indices
    new_leaf.payload = readback.encode()
    inverse_plain = after.encode_plain()
    inverse_od = serialize_objdata_blob(od_raw, after_version, after_objects[:len(objects)])
    if (inverse_plain != before.original_plain or envelope.pack_like(before.original_blob, inverse_plain)
            != before.original_blob or inverse_od != od_raw):
        raise CodecError("Pro S7Plus inverse reconstruction differs from input")

    return {
        "project_family": "Pro", "changed": new_wd != before.original_blob or new_od != od_raw,
        "new_wd_raw": new_wd, "new_od_raw": new_od,
        "driver_name": original.driver_name.value, "device_name": original.name.value,
        "bind_mode": "prebound", "before_stats": before_stats, "after_stats": after_stats,
        "before_obj_count": len(objects), "after_obj_count": len(after_objects),
        "added_channel_count": len(rows), "allocated_object_count": len(new_objects),
        "skipped_existing_count": len(selected) - len(rows),
        "allocated_objects": rows, "allocated_objects_sample": rows[:20],
        "eligible_catalog_by_group": dict(groups),
        "added_channels_by_group": dict(Counter(row["group"] for row in rows)),
        "selected_channels_by_group": dict(Counter(group for _, group, _ in selected)),
        "skipped_udts": sum(value == "udt_definition" for value in excluded.values()),
        "placeholder_count": len(placeholders), "excluded_by_reason": dict(Counter(excluded.values())),
        "manifest_coverage": dict(coverage), "physical_io": physical_io, "physical_io_count": len(physical_io),
        "source_provenance": selection.provenance, "direction_policy": direction_policy,
        "wire_direction_field": None, "runtime_direction_verified": False,
        "driver_configuration_sha256": sha256(original_payload.outer.get(1).payload).hexdigest(),
        "proofs": {
            "before_roundtrip_exact": True, "after_roundtrip_exact": True, "inverse_exact": True,
            "tail_preserved": True, "protected_device_fields_exact": True,
            "existing_channel_and_objdata_records_exact": True,
        },
    }
