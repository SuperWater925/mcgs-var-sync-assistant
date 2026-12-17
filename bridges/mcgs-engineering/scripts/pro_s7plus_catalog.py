"""Pro device-catalog + data-catalog, with independent typed S7Plus readback."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import PureWindowsPath
import struct
import re


def require(ok, message):
    if not ok:
        raise ValueError(message)


def integer(value, low=0, high=0xffffffff):
    return type(value) is int and low <= value <= high


def tag_driver(uid):
    return (isinstance(uid, str) and "\0" not in uid and not any(ord(c) < 32 for c in uid)
            and PureWindowsPath(uid).suffix.casefold() == ".ui"
            and re.search(r"s7[ _.-]*(?:plus|\+)", PureWindowsPath(uid).name, re.I) is not None)


def mark_status(devices, variables, target, probe):
    """Resolve the embedded SChlInfo of every leaf, independently of the selected driver."""
    by_id = {v["native_id"]: v for v in variables.values()}
    complete = True
    for row in devices["devices"]:
        if row.get("owned_child_completes"):
            continue
        fields = row["native_fields"]
        bindings = []
        if "embedded_record" in fields:
            slot = fields["embedded_record"]
            words = bytes.fromhex(slot["scalar_uint32_bytes"])
            require(len(slot["strings"]) == 4 and len(words) == 16, "Incomplete Pro status binding")
            bindings.append((slot["strings"][1], struct.unpack_from("<I", words)[0]))
        for source in (fields, row, probe if row is target and probe is not row else {}):
            if "status_variable_name" in source or "status_variable_id" in source:
                bindings.append((source.get("status_variable_name", ""), source.get("status_variable_id")))
        if not bindings:
            require(row is target and len(devices["devices"]) == 1, "Incomplete Pro peer status binding")
            complete = False
        for name, ident in bindings:
            require(isinstance(name, str) and integer(ident) and ident == bindings[0][1],
                    "Inconsistent Pro status binding")
            if ident == 0xffffffff and not name:
                continue
            variable = by_id.get(ident)
            require(variable and (not name or variables.get(name.casefold()) is variable),
                    "Pro status binding differs from the variable catalog")
            variable["is_system"] = True
    return complete


def data_records(data):
    rows = data.get("records")
    require(data.get("module_id") == 2 and isinstance(rows, list)
            and data.get("data_count", len(rows)) == len(rows)
            and data.get("native_write_attempted") is False, "Missing complete Pro data-catalog")
    by_name, ids = {}, set()
    for row in rows:
        name, ident = row.get("name"), row.get("native_id")
        require(isinstance(name, str) and name.strip() and name.casefold() not in by_name
                and integer(ident, high=0xfffffffe) and ident not in ids
                and type(row.get("native_type")) is int, f"Invalid or ambiguous Pro data record {name!r}")
        ids.add(ident)
        # Object and extension are addresses in the current document, not persistent IDs.
        by_name[name.casefold()] = {k: v for k, v in row.items() if k not in ("object", "extension")}
    return by_name


def target_device(catalog, device, identity=None):
    devices = catalog.get("devices")
    require(catalog.get("ok") is True and catalog.get("module_id") == 1
            and catalog.get("write_attempted") is False and isinstance(devices, list)
            and catalog.get("node_count", len(devices)) == len(devices), "Incomplete Pro device-catalog")
    if identity is not None:
        require(isinstance(identity, dict) and {"path", "uid"} <= identity.keys()
                and isinstance(identity["path"], list)
                and all(isinstance(p, str) for p in identity["path"])
                and isinstance(identity["uid"], str), "Device identity requires path and uid")
    matches, others = [], []
    for row in devices:
        fields = row["native_fields"]
        name = fields["name"]
        path = row.get("path", [name])
        require(isinstance(path, list) and path and all(isinstance(p, str) and p for p in path)
                and name == path[-1] == row.get("native_name", row.get("name")), "Inconsistent Pro device path")
        uid = fields.get("uid") or ""
        key = tuple(p.casefold() for p in path), uid.casefold()
        actual = {"path": path, "uid": uid}
        if ((not device or device.casefold() in (name.casefold(), "/".join(path).casefold()))
                and (identity is None or key == (tuple(p.casefold() for p in identity["path"]),
                                                identity["uid"].casefold()))
                and tag_driver(uid)):
            matches.append((row, actual))
        else:
            others.append((path, fields, row.get("channels")))
    require(len(matches) == 1, "Select exactly one matching Pro device and UID with --device-path-file")
    row, actual = matches[0]
    return row, actual, others


def channels(row, typed, variables):
    """Cross-check SChlInfo memory words with typed driver rows and actual ObjData IDs."""
    records = row["native_fields"]["records"]
    items = typed.get("channels")
    require(isinstance(items, list) and isinstance(records, list)
            and integer(typed.get("channel_count")) and len(items) == len(records) == typed["channel_count"],
            "Incomplete S7Plus driver or SChlInfo catalog")
    result, scalars, channel_ids = {}, set(), set()
    for index, (item, record) in enumerate(zip(items, records)):
        tag, name, ident = item["tag_name"], item["var_name"], item["var_id"]
        require(isinstance(tag, str) and tag and tag not in result and isinstance(name, str)
                and integer(item["vector_index"]) and item["vector_index"] == index
                and integer(item["ch_index"]) and item["ch_index"] not in channel_ids
                and integer(item["scalar_index"]) and item["scalar_index"] not in scalars
                and integer(item["data_type"]) and integer(item["rw_dir"], high=2)
                and integer(item["var_type"], 1, 3) and integer(ident), f"Invalid Pro S7Plus row {index}")
        scalars.add(item["scalar_index"])
        channel_ids.add(item["ch_index"])
        # In memory +10h is the object ID and +14h the type. The following two
        # words have a different serialization order and are preserved verbatim.
        words = bytes.fromhex(record["scalar_uint32_bytes"])
        require(len(words) == 16 and len(record["strings"]) == 4
                and record["strings"][:2] == [tag, name]
                and struct.unpack_from("<II", words) == (ident, item["var_type"]),
                f"Pro SChlInfo identity or type differs at {index}")
        variable = variables.get(name.casefold())
        require((not name and ident == 0xffffffff) or
                (variable is not None and (variable["native_id"], variable["native_type"])
                 == (ident, item["var_type"])), f"Invalid Pro ObjData binding for {tag}")
        result[tag] = {k: item[k] for k in (
            "vector_index", "ch_index", "scalar_index", "var_name", "var_id", "var_type", "data_type", "rw_dir")}
        if "project_key" in item:
            require(isinstance(item["project_key"], str) and item["project_key"].strip(),
                    "Missing native Pro scalar project key")
            result[tag]["project_key"] = item["project_key"]
    return result


@dataclass
class Catalog:
    target: dict
    peers: list
    fields: dict
    channels: dict
    variables: dict
    store: dict | None = None
    status_complete: bool = True

    def check(self, after, plan):
        require(self.status_complete == after.status_complete, "Pro status coverage changed")
        if self.store is not None:
            require(after.store and all(self.store[key] == after.store[key] for key in
                    ("uid", "file_version", "image_sha256")), "Pro STORE driver identity changed")
        require({k: v for k, v in self.variables.items() if v.get("is_system")} ==
                {k: v for k, v in after.variables.items() if v.get("is_system")},
                "Protected Pro status objects changed")
        require(self.target == after.target and self.peers == after.peers, "Pro device identity or peer changed")
        for key in self.fields.keys() | after.fields.keys():
            if key not in ("records", "driver_configuration_blob_hex"):
                require(self.fields.get(key) == after.fields.get(key), f"Unplanned device change: {key}")
        if not plan:
            require(self.fields == after.fields, "Pro device configuration changed after import")
        expected_order = list(self.channels) + [tag for tag in plan if tag not in self.channels]
        require(list(after.channels) == expected_order, "S7Plus channel count, order or path differs")
        require(after.fields["records"][:len(self.channels)] == self.fields["records"],
                "An existing SChlInfo record changed")
        # A new symbol tree can renumber its leaves. Once published, its scalar
        # indices must stay identical across save, Root85 and cold readback.
        reindexed = plan and self.fields["driver_configuration_blob_hex"] != after.fields["driver_configuration_blob_hex"]
        require(all(after.channels[tag][key] == v for tag, value in self.channels.items()
                    for key, v in value.items() if not (reindexed and key == "scalar_index")),
                "Existing channel metadata or binding changed")
        require(all(after.variables.get(k) == v for k, v in self.variables.items()),
                "Existing Pro variable changed or disappeared")
        expected_vars = {v["var_name"].casefold() for v in plan.values() if v["create_variable"]}
        require(after.variables.keys() - self.variables.keys() == expected_vars, "Pro variable delta differs")
        for tag, planned in plan.items():
            actual = after.channels[tag]
            require(actual["var_type"] == planned["native_type"]
                    and all(actual[key] == planned[key] for key in ("data_type", "rw_dir", "var_name"))
                    and all(actual.get(key) == planned[key] for key in ("var_id", "ch_index", "project_key") if key in planned),
                    f"Pro channel readback differs from plan: {tag}")
        return {"readback_ok": True, "channel_count": len(after.channels), "variable_count": len(after.variables),
                "bound_channels": sum(bool(row["var_name"]) for row in after.channels.values())}
