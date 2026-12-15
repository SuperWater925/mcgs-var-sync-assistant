"""Read actual Jet device rows and ObjData for drivers without a native writer."""
from __future__ import annotations

from collections import defaultdict
from dataclasses import replace
from pathlib import PureWindowsPath

from engine.adapters.plc.tabular_plc import parse_address
from engine.core.reconciler import HmiVariableRecord
from engine.ir.models import HmiChannelSnapshot
from .driver_registry import _read_copy, classify_ui_driver, evaluate_driver_compatibility


_VENDOR = {"siemens_s7_tcp": "siemens", "siemens_smart200": "siemens",
           "mitsubishi_mc": "mitsubishi", "xinje_plc": "xinje", "modbus_tcp": "modbus"}


def _selection(binding, rows, decision):
    row = str(binding.hmi_options.get("device_row", 1))
    matches = [r for n, r in enumerate(rows, 1) if str(n) == row]
    if not matches:
        raise ValueError(f"未找到设备行 {row}，请重新探测工程设备")
    selected = matches[0]
    if selected["name"] != binding.hmi_device or sum(
            r["name"].casefold() == binding.hmi_device.casefold() for r in rows) != 1:
        raise ValueError(f"设备行 {row} 的名称已变化或名称不唯一，请重新探测工程设备")
    driver = classify_ui_driver(selected["ui_path"]).driver_id
    if driver != decision["resolved_driver"]:
        raise ValueError(f"目标设备驱动不匹配，期望 {decision['resolved_driver']}，实际为 {driver}")
    return selected, driver


def _lookup(driver, plc_tags):
    """Only join a path to one unambiguous PLC symbol or vendor-specific address."""
    vendor = _VENDOR.get(driver)
    index = defaultdict(list)
    for tag in plc_tags:
        if vendor:
            if not tag.canonical_key.startswith(f"tabular_plc::{vendor}::") or not tag.logical_address:
                continue
            index[tag.logical_address.casefold()].append(tag)
        elif tag.symbolic_path:
            index[tag.symbolic_path.casefold()].append(tag)

    def resolve(path):
        symbol = path
        if vendor:
            try:
                symbol = parse_address(path, vendor)["logical_address"]
            except ValueError:
                # An unknown private address encoding is still a real channel.
                # Never manufacture an address or infer it from an HMI alias.
                return "", path
        elif driver == "inovance_freetag":
            from .mcgs_stu_freetag import _symbol
            symbol = _symbol(path)
        matches = index.get(symbol.casefold(), ())
        if len(matches) == 1:
            tag = matches[0]
            return tag.canonical_key, tag.symbolic_path
        if not vendor:
            prefix = "ifa" if driver == "inovance_freetag" else "codesys_plcopen"
            return f"{prefix}::{symbol}", symbol
        return "", path
    return resolve


def read_inventory(binding, *, plc_tags=(), device_evidence=None):
    """Return a single verified offline snapshot. Missing archives are errors."""
    decision = evaluate_driver_compatibility(binding.plc_platform, binding.hmi_platform,
                                             binding.hmi_driver, binding.hmi_mode)
    if not decision["compatible"]:
        raise ValueError(decision["reason"])
    if decision["real_write_supported"]:
        raise ValueError("该驱动需使用专用原生适配器读取通道")
    _, _, _, raw = _read_copy(binding.hmi_project_path, binding.hmi_platform,
                              binding.plc_platform, None, inventory=True)
    selected, driver = _selection(binding, raw["rows"], decision)
    if device_evidence is not None:
        device_evidence["module"] = PureWindowsPath(selected["ui_path"]).name.casefold()
    resolve = _lookup(driver, plc_tags)
    objects = {o["name"].casefold(): o for o in raw["objects"]}
    if (len(objects) != len(raw["objects"]) or len({o["obj_id"] for o in objects.values()}) != len(objects)
            or objects.keys() != raw["references"].keys()):
        raise ValueError("ObjData 变量重复或与引用清单不符")
    bound, protected = defaultdict(list), set()
    for row in raw["rows"]:
        if row["count"] != len(row["channels"]):
            raise ValueError("设备通道清单不完整")
        protected.add(row["status"]["name"].casefold())
        for ch in (row["status"], *row["channels"]):
            if ch["name"] and ch["path"]:
                prefix = "" if row is selected else row["name"] + ":"
                bound[ch["name"].casefold()].append(prefix + ch["path"])
    variables, refs = [], {}
    for key, obj in objects.items():
        proof = raw["references"][key]
        if (proof.var_id, proof.var_name) != (obj["obj_id"], obj["name"]):
            raise ValueError("ObjData 变量身份与引用证据不符")
        system = (proof.is_system or key in protected or obj["kind"] not in (1, 2, 3)
                  or key.startswith(("$", "!", "@")))
        paths = tuple(bound[key])
        variables.append(HmiVariableRecord(obj["name"], obj["obj_id"], obj["kind"], obj["comment"],
                                           system, paths))
        evidence = tuple(p.removeprefix(binding.hmi_device + ":") for p in proof.device_channels)
        # Preserve positive hits from either decoder. A disagreement is a gap.
        if sorted(paths) != sorted(evidence):
            proof = replace(proof, scan_complete=False, uncovered_areas=(*proof.uncovered_areas,
                                                                         "WndDevice:绑定清单不一致"))
        refs[key] = replace(proof, is_system=system, device_channels=tuple(dict.fromkeys((*paths, *evidence))))
    channels = []
    for ch in selected["channels"]:
        path, name, direction = ch["path"], ch["name"], ch["rw_dir"]
        obj = objects.get(name.casefold())
        ident = ch["obj_id"] if name and ch["obj_id"] != 0xffffffff else None
        if ch["bound"] == 0 and ident == 0:
            # Stu pending bindings use a zero placeholder until the first F4.
            ident = obj["obj_id"] if obj and obj["name"] == name and obj["kind"] == ch["kind"] else None
        key, symbol = resolve(path)
        proof = refs.get(name.casefold())
        channels.append(HmiChannelSnapshot(
            canonical_key=key, symbolic_path=symbol, hmi_channel_path=path,
            hmi_var_name=name, hmi_var_id=ident, mcgs_kind=ch["kind"],
            comment=obj["comment"] if obj else None, rw_dir=direction,
            access={0: "RO", 1: "WO", 2: "RW"}.get(direction, ""),
            references=list(proof.external_references) if proof and
            (proof.scan_complete or proof.external_references) else None))
    return channels, variables, refs
