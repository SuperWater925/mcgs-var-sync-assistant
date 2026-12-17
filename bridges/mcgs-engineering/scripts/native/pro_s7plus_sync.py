"""Add Pro S7Plus channels with verified CDevDll bindings and DFS selection indices."""
from __future__ import annotations

from collections import Counter
from dataclasses import replace
from hashlib import sha256

import mcgs_native_zip as envelope
from mcs_device_freetag import CodecError, MfcString
from mcs_device_s7plus import (
    AGLINK_HEADER, SymbolTree, _select_channels, _tree_paths, allocate_hmi_name,
    project_list_for, reusable_object, selected_catalog, selection_cpu, checked_cpu_rename,
    plc_roots, select_root,
)
from pro_host_leaf import ProChannel
from pro_s7plus_objdata import checked_objdata, make_device_objdata_record, serialize_objdata_blob


def check_native_directions(rows):
    """SChlInfo cannot encode a direction override. Never publish a paper-only downgrade."""
    for row in rows:
        if not isinstance(row, dict):
            raise CodecError("Pro 通道缺少读写方向证据")
        requested, native = row.get("planned_access"), row.get("native_access")
        if (type(requested) is not int or type(native) is not int
                or requested not in (0, 1, 2) or requested != native):
            raise CodecError(f"Pro 通道无独立方向字段，原生读写方向与授权不符，请核验权限 {row.get('path')}")


def sibling_slots(old, new, original, readback, cpu, before, after):
    """The native probe only supplies direction DTOs for the selected root."""
    target = select_root(readback.tree, cpu)
    prior = {m.name: m.type_name for m in plc_roots(original.tree)}
    current = {m.name: m.type_name for m in plc_roots(readback.tree)}
    result = []
    for index, channel in enumerate(old):
        path = channel.plc_tag.value
        alias = before[path][0]
        if alias == target.name:
            continue
        if (index >= len(new) or before[path] != after.get(path)
                or prior[alias].casefold() != current[alias].casefold()):
            raise CodecError("Pro channel on another CPU changed: " + path)
        old_bytes, new_bytes = channel.encode(), new[index].encode()
        if old_bytes != new_bytes:
            raise CodecError("Pro channel bytes on another CPU changed: " + path)
        result.append(dict(ch_index=index, path=path, parts=list(before[path]), project_key=current[alias],
                           before_sha256=sha256(old_bytes).hexdigest(), after_sha256=sha256(new_bytes).hexdigest()))
    return result


def status_objects(documents, objects):
    """Join every CDevDll status record to its global ObjData row, including ID zero."""
    by_id = {obj.id: obj for obj in objects}
    status = {}
    for doc in documents:
        for leaf in doc.leaves():
            slot = leaf.status
            if slot.obj_id == 0xffffffff and not slot.hmi_name.value:
                continue
            obj = by_id.get(slot.obj_id)
            if obj is None or (slot.hmi_name.value and slot.hmi_name.value.casefold() != obj.name.value.casefold()):
                raise CodecError("Pro device status name or ID differs from ObjData")
            status[obj.id] = (obj.name.value.casefold(), obj.encode())
    return status


def window_status(export, raw):
    from pro_device_archive import ProWndDeviceArchive
    documents = (ProWndDeviceArchive.parse(export.blob(table, key, "lbObjects"))
                 for table, key in export.rows if table == "WndDevice")
    return status_objects(documents, checked_objdata(raw)[1])


def check_status(status, rows):
    names = {name for name, _ in status.values()}
    for row in rows:
        if (row.get("objdata_id", row.get("id")) in status or
                any(row.get(key, "").casefold() in names for key in ("alias", "old_alias", "hmi_name"))):
            raise CodecError("Pro 设备状态槽绑定的变量不能被复用、改绑或改写")


def protected(doc, driver):
    # Exclude the channel vector and its adjacent variable-size private block.
    # The remaining bytes include all device headers, parents, peers and status.
    leaf = doc.target()
    plain = doc.original_plain
    outer = tuple((e.entry_id, e.payload) for e in driver.outer.entries if e.entry_id not in {5, 10, 65534, 65535})
    inner = tuple((e.entry_id, e.payload) for e in driver.inner.entries if e.entry_id != 3)
    return plain[:leaf.channels_start - 4], plain[leaf.end:], outer, inner


def verify_cpu(driver, tree, manifest, cpu=None):
    from mcs_device_s7plus import S7PlusSelection
    name = selection_cpu(S7PlusSelection(b"", tree, ()), manifest, cpu or driver.selected_cpu)
    driver.select_cpu(name)


def plan(before, *, od_raw, selection, manifest=None, include_udts=False, explicit_tags=None,
         prefixes=None, globs=None, regexes=None, direction_policy="tia", cpu=None,
         reuse_existing_obj=False, var_prefix="", rebindings=None, renamed_od=None, approved_cpu_rename=None):
    # A saved zero-channel marker is not an external source for a new selection.
    if not selection.cache.startswith(AGLINK_HEADER) or len(selection.cache) == len(AGLINK_HEADER):
        raise CodecError("Pro S7Plus replacement requires an AGLINK cache with data")
    original = before.target()
    original_payload = before.require_selection_source()
    before_stats = before.s7plus_audit(od_raw)
    version, pristine = checked_objdata(od_raw)
    status = status_objects([before], pristine)
    objects = checked_objdata(renamed_od)[1] if renamed_od is not None else pristine
    tree = SymbolTree.parse(selection.tree.encode())
    requested_cpu = selection_cpu(selection, manifest, cpu, explicit_tags)
    from pro_s7plus_payload import align_tree, project_path, table_manifest
    moves, retired = {}, set()
    rename = checked_cpu_rename(original_payload, selection.cache, approved_cpu_rename, tree)
    tree = align_tree(original_payload, tree, moves, cpu=requested_cpu, allow_rename=rename,
                      retired=retired, manifest=manifest, cache=selection.cache, provenance=selection.provenance)
    selection, (available, placeholders) = selected_catalog(selection, tree, requested_cpu, moves)
    if explicit_tags is not None and moves:
        explicit_tags = [project_path(path, moves) for path in explicit_tags]
    # Only reviewed old paths may be replaced. Keep their vector positions and
    # MFC class definitions in place, even when a later method refers to them.
    rebindings = rebindings or {}
    changes = {project_path(path, moves): old for path, old in rebindings.items()}
    old_slots = {ch.plc_tag.value: i for i, ch in enumerate(original.channels)}
    replaced = set(changes.values())
    target_root = select_root(tree, requested_cpu)
    old_parts = _tree_paths(original_payload.tree)[0]
    owned = {path for path in old_slots if old_parts[path][0] == target_root.name}
    if not (replaced | retired) <= owned or not changes.keys() <= available.keys():
        raise CodecError("Pro rebind or removal outside selected CPU")
    if (len(changes) != len(rebindings) or len(replaced) != len(changes)
            or not replaced <= old_slots.keys() or (changes.keys() & old_slots.keys()) - replaced
            or (changes and (not reuse_existing_obj or retired - replaced))):
        raise CodecError("Pro rebind source, destination or retired channel is ambiguous")
    retired -= replaced
    manifest = table_manifest(manifest, available, moves or selection.provenance.get("projected_prefixes"),
                              cache=selection.cache, provenance=selection.provenance)
    if manifest:
        from mcs_device_s7plus import _index_manifest, _match_manifest
        indexes = _index_manifest(manifest)
        if any(len(_match_manifest(parts, *indexes)) > 1 for parts in available.values()):
            raise CodecError("Ambiguous Pro DB or table in source manifest")
    selected, excluded, coverage, physical_io, groups = _select_channels(
        selection, (available, placeholders), manifest, include_udts, explicit_tags,
        prefixes or [], globs or [], regexes or [], direction_policy,
    )
    # A caller's subset cannot hide a revoked or incompatible existing binding.
    # Check those paths against the complete catalog, including UDTs already
    # present in an older import, without adding anything to the user's selection.
    existing_selection, existing_exclusions = selected, excluded
    if original.channels and (explicit_tags is not None or prefixes or globs or regexes or not include_udts):
        existing_selection, existing_exclusions, _, _, _ = _select_channels(
            selection, (available, placeholders), manifest, True, None, [], [], [], direction_policy,
        )
    native = {row.path: row for row in selection.channels}
    requested = {row.path for row, _, _ in selected}
    if not changes.keys() <= requested:
        raise CodecError("A Pro rebind target was excluded")
    old_paths = old_slots.keys() - replaced
    kept = [ch for ch in original.channels if ch.plc_tag.value not in retired]
    bound_ids = Counter(ch.obj_id for ch in original.channels if ch.hmi_name.value)
    if any(bound_ids[original.channels[old_slots[path]].obj_id] > 1 for path in retired):
        raise CodecError("Cannot retire a channel sharing a Pro variable without group approval")
    for path in retired | replaced:
        if original.channels[old_slots[path]].obj_id in status:
            raise CodecError("Cannot retire or rebind a Pro status variable")
    retained_directions = []
    directions = {row.path: access for row, _, access in existing_selection if row.path in old_slots}
    for index, channel in enumerate(kept):
        path = channel.plc_tag.value
        if path in replaced or path not in owned:
            continue
        if path not in available or path not in native or native[path].kind != channel.obj_kind:
            raise CodecError(f"Pro G2 replacement would invalidate an existing channel: {path!r}")
        if path in existing_exclusions:
            raise CodecError(f"Pro G2 replacement conflicts with an existing channel: {path!r}")
        if path in requested and not channel.hmi_name.value:
            raise CodecError(f"Existing Pro channel has no bound ObjData object: {path!r}")
        retained_directions.append(dict(ch_index=index, path=path, native_access=native[path].access,
                                        planned_access=directions.get(path)))

    indices = {path: n for n, path in enumerate(_tree_paths(tree)[0])}
    objects_by_name = {obj.name.value.casefold(): obj for obj in objects}
    names = set(objects_by_name)
    next_id = max((obj.id for obj in objects), default=-1) + 1
    new_objects = []
    new_channels = []
    rows = []
    renamed = {}
    old_types = {'.'.join(parts): (node.name, node.type_code, node.byte_size)
                 for parts, node, _ in original_payload.tree.iter_members() if node is not None} if changes else {}
    new_types = {'.'.join(parts): (node.name, node.type_code, node.byte_size)
                 for parts, node, _ in tree.iter_members() if node is not None} if changes else {}
    for row, group, requested_direction in selected:
        if row.path in old_paths:
            continue
        preferred = var_prefix + (row.hmi_name or row.path)
        prior = reusable_object(objects_by_name, preferred, row.kind, original.status) if reuse_existing_obj else None
        if not prior and next_id >= 0xffffffff:
            raise CodecError("Pro ObjData exhausted IDs below the unbound sentinel")
        name = prior.name.value if prior else allocate_hmi_name(preferred, row.path, names, project_family="Pro")
        obj = prior or make_device_objdata_record(name, row.kind, next_id)
        if row.path in changes:
            index = old_slots[changes[row.path]]
            old = original.channels[index]
            if (not prior or old.obj_id != obj.id or row.kind != old.obj_kind or
                    old.processing is not None and old_types[old.plc_tag.value] != new_types[row.path]):
                raise CodecError("Cannot safely migrate this Pro channel or its processing parameters")
            kept[index] = replace(old, plc_tag=replace(old.plc_tag, value=row.path),
                                  hmi_name=replace(old.hmi_name, value=name))
            renamed[obj.id] = name
        else:
            index = len(kept) + len(new_channels)
            new_channels.append(ProChannel(
                0, 0, MfcString.new(row.path), MfcString.new(name), MfcString.new(""), MfcString.new(""),
                obj.id, row.kind, 0xffffffff, 1, None,
            ))
        if not prior:
            new_objects.append(obj)
            objects_by_name[obj.name.value.casefold()] = obj
        rows.append({
            "path": row.path, "hmi_name": name, "objdata_id": obj.id, "kind": row.kind, "reused": bool(prior),
            "ch_index": index,
            "scalar_index": indices[row.path], "group": group, "native_access": row.access,
            "planned_access": requested_direction,
        })
        next_id += int(prior is None)

    check_status(status, rows)
    proposed = before.reparse(before.original_blob)
    target = proposed.target()
    payload = proposed.require_selection_source()
    target.channels = (*kept, *new_channels)
    payload.project_list = project_list_for(original_payload, tree, rename=rename)
    payload.tree = tree
    payload.cache = selection.cache
    payload.indices = tuple(indices[ch.plc_tag.value] for ch in target.channels)
    payload.verify_channels(target.channels)
    target.payload = payload.encode()
    new_wd = proposed.encode()
    new_od = serialize_objdata_blob(od_raw, version, [*objects, *new_objects])

    after = before.reparse(new_wd)
    after_version, after_objects = checked_objdata(new_od)
    after_stats = after.s7plus_audit(new_od)
    new_leaf = after.target()
    readback = after.require_selection_source()
    if protected(after, readback) != protected(before, original_payload):
        raise CodecError("Non-target device, status, configuration or network bytes changed")
    if (readback.project_list != payload.project_list or readback.cache != selection.cache or readback.tree.encode() != tree.encode()
            or readback.indices != payload.indices):
        raise CodecError("Pro S7Plus cache, tree or scalar index differs after readback")
    if [obj.encode() for obj in after_objects] != [obj.encode() for obj in (*objects, *new_objects)]:
        raise CodecError("Pro ObjData object bytes changed during reassembly")
    if [c.encode() for c in new_leaf.channels] != [c.encode() for c in target.channels]:
        raise CodecError("Pro host channel bytes differ from the plan")
    records = {item.id: item for item in after_objects}
    siblings = sibling_slots(original.channels, new_leaf.channels, original_payload, readback, requested_cpu,
                             old_parts, _tree_paths(readback.tree)[0])
    previous = {item.id: item for item in pristine}
    for slot in siblings:
        channel = original.channels[slot["ch_index"]]
        copied = new_leaf.channels[slot["ch_index"]]
        if (before.original_plain[channel.start:channel.end] != after.original_plain[copied.start:copied.end]
                or sha256(before.original_plain[channel.start:channel.end]).hexdigest() != slot["before_sha256"]):
            raise CodecError("Pro raw slot on another CPU changed: " + slot["path"])
        if channel.hmi_name.value and previous[channel.obj_id].encode() != records[channel.obj_id].encode():
            raise CodecError("Pro object on another CPU changed: " + slot["path"])
    for r in rows:
        c = new_leaf.channels[r["ch_index"]]
        o = records[r["objdata_id"]]
        if (c.plc_tag.value != r["path"] or c.obj_id != o.id or o.id != r["objdata_id"]
                or c.obj_kind != o.kind or o.kind != r["kind"] or c.hmi_name.value != o.name.value
                or o.name.value != r["hmi_name"] or (not r["reused"] and o.suffix[4] != 1) or c.lookup_field != 0xffffffff
                or r["path"] not in changes and (c.enable_field != 1 or c.processing is not None)):
            raise CodecError(f"Unexpected Pro channel or binding for {r['path']!r}")

    if changes:
        inverse = list(new_leaf.channels[:len(original.channels)])
        for path in replaced:
            index = old_slots[path]
            old = original.channels[index]
            inverse[index] = replace(inverse[index], plc_tag=old.plc_tag, hmi_name=old.hmi_name)
        new_leaf.channels = tuple(inverse)
    else:
        new_leaf.channels = original.channels
    readback.project_list = original_payload.project_list
    readback.cache = original_payload.cache
    readback.tree = original_payload.tree
    readback.indices = original_payload.indices
    new_leaf.payload = readback.encode()
    inverse_plain = after.encode_plain()
    restored = after_objects[:len(objects)]
    for i, (old, actual) in enumerate(zip(pristine, restored, strict=True)):
        if actual.name.value != renamed.get(old.id, old.name.value):
            raise CodecError("Unreviewed Pro variable rename")
        if actual.name.value != old.name.value:
            restored[i] = replace(actual, name=old.name,
                                  data=old.name.encode() + actual.encode()[len(actual.name.encode()):])
    inverse_od = serialize_objdata_blob(od_raw, after_version, restored)
    if (inverse_plain != before.original_plain or envelope.pack_like(before.original_blob, inverse_plain)
            != before.original_blob or inverse_od != od_raw):
        raise CodecError("Pro S7Plus inverse reconstruction differs from input")

    return {
        "project_family": "Pro", "changed": new_wd != before.original_blob or new_od != od_raw,
        "new_wd_raw": new_wd, "new_od_raw": new_od,
        "driver_name": original.driver_name.value, "device_name": original.name.value,
        "bind_mode": "prebound", "before_stats": before_stats, "after_stats": after_stats,
        "before_obj_count": len(objects), "after_obj_count": len(after_objects),
        "retired_channels": sorted(retired),
        "projected_channels": {k: v for k, v in moves.items() if k != v},
        "retired_bound_count": sum(bool(ch.hmi_name.value) for ch in original.channels if ch.plc_tag.value in retired),
        "reused_object_count": len(new_channels) - len(new_objects),
        "added_channel_count": len(new_channels), "rebound_channel_count": len(changes),
        "allocated_object_count": len(new_objects),
        "skipped_existing_count": len(selected) - len(rows),
        "allocated_objects": rows, "allocated_objects_sample": rows[:20],
        "retained_directions": retained_directions, "retained_siblings": siblings,
        "selected_project_key": target_root.type_name,
        "root_aliases": {m.type_name: m.name for m in plc_roots(tree)},
        "eligible_catalog_by_group": dict(groups),
        "added_channels_by_group": dict(Counter(row["group"] for row in rows if row["path"] not in changes)),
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
