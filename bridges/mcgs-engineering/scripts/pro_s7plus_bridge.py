"""One bound Pro connection. Every request, including inspection, gets a durable ID."""
from __future__ import annotations

import hashlib
import json
import math
import os
from pathlib import Path
import re
import sys
import uuid

from pro_s7plus_catalog import require

CLIENT = Path(__file__).resolve().parents[1] / "assets/pro-native-bridge/client"
INSPECT = "engineering-edit-inspect"
EDIT = "engineering-edit-batch"
REOPEN = "engineering-project-close-reopen-original"


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def scope_for(args):
    selected, pin = args.scope_config, args.scope_sha256
    expected = {}
    if args.connection:
        require(not selected, "Choose --connection or --scope-config")
        conn = json.loads(Path(args.connection).read_text(encoding="utf-8-sig"))
        require(conn.get("family", "pro") == "pro" and conn.get("status", "connected") == "connected",
                "Expected a connected Pro receipt")
        selected = conn.get("scope_config")
        require(selected and conn.get("scope_sha256") and (not pin or conn["scope_sha256"] == pin),
                "A Pro connection receipt needs matching scope_config and scope_sha256")
        pin = conn["scope_sha256"]
        if "target" in conn:
            target = conn["target"]
            expected.update(process_id=target["pid"], creation_filetime=target["creation_filetime"],
                            native_thread_id=target["ui_thread"])
        if "active_engine" in conn:
            engine = conn["active_engine"]
            require(engine["engine_scope_sha256"] == pin, "Connection and active Pro scope disagree")
            expected.update(engine_sha256=engine["sha256"],
                            bridge_bootstrap_scope_sha256=engine["bootstrap_scope_sha256"])
    selected = selected or os.environ.get("MCGS_NATIVE_SCOPE_CONFIG")
    require(selected, "Pro needs --scope-config or a Pro --connection receipt")
    scope = Path(selected).expanduser().resolve(strict=True)
    actual = digest(scope)
    require(pin is None or pin == actual, "Pro scope SHA-256 mismatch")
    return scope, actual, expected


def configure(scope, pin):
    if str(CLIENT) not in sys.path:
        sys.path.insert(0, str(CLIENT))
    import native_delivery_config
    layout = native_delivery_config.configure(str(scope), pin)
    layout.check()
    import edit_batch_client as batch
    require(batch._LAYOUT == layout, "Loaded Pro queue belongs to another scope")
    return batch


class ProBridge:
    def __init__(self, args, project, work, report):
        self.scope, self.pin, self.expected_identity = scope_for(args)
        self.batch = configure(self.scope, self.pin)
        self.project, self.work, self.timeout = project, work, args.timeout
        require(math.isfinite(self.timeout) and self.timeout > 0, "A positive finite timeout is required")
        self.report = report
        self.identity = self.root = None
        self.catalog_only = getattr(args, "catalog_only", False) is True
        self.expected_sha = None if self.catalog_only else digest(project)
        report.update(scope_config=str(self.scope), scope_sha256=self.pin,
                      project_sha256_before=self.expected_sha, requests=[])

    def _identity(self, receipt, op):
        check = receipt["direct_inspection"] if op == EDIT else receipt
        identity = {k: check[k] for k in ("process_id", "creation_filetime", "native_thread_id", "editor_image_sha256")}
        for key in ("engine_sha256", "bridge_bootstrap_scope_sha256"):
            value = receipt.get(key)
            require(isinstance(value, str) and re.fullmatch("[0-9a-f]{64}", value),
                    "Missing Pro engine or bootstrap identity")
            identity[key] = value
        require(all(identity[key] == value for key, value in self.expected_identity.items()),
                "Receipt does not match the selected Pro connection")
        actual = Path(receipt["actual_project"])
        require(actual.is_absolute() and ".." not in actual.parts, "Invalid Pro actual project path")
        require(all(type(identity[k]) is int and identity[k] > 0 for k in
                    ("process_id", "creation_filetime", "native_thread_id"))
                and re.fullmatch("[0-9a-f]{64}", identity["editor_image_sha256"])
                and (check is receipt or Path(check["actual_project"]).resolve() == actual.resolve()),
                "Incorrect Pro editor/project identity")
        # A locked MCP may be open via a different hard link. Only a correlated
        # native metadata comparison can establish equivalence for the picker.
        same = actual == self.project if self.catalog_only else actual.resolve() == self.project
        if "catalog_same_file" in receipt or "catalog_requested_project" in receipt:
            require(self.catalog_only and op == INSPECT and receipt.get("catalog_same_file") is True
                    and receipt.get("other_project", False) is False
                    and Path(receipt.get("catalog_requested_project") or "") == self.project,
                    "Invalid Pro catalog file identity")
            same = True
        if not same:
            require(op == INSPECT and receipt.get("other_project") is True
                    and receipt.get("write_attempted") is False and self.identity is None,
                    "Unexpected change of Pro project")
            self.report.update(editor=identity, other_project=True, actual_project=receipt["actual_project"],
                               write_attempted=False)
            raise ValueError("PRO_OTHER_PROJECT")
        require(receipt.get("other_project", False) is False, "Conflicting Pro document evidence")
        if self.identity is None:
            self.identity = self.report["editor"] = identity
        require(identity == self.identity, "Pro editor generation or UI thread changed")
        if op == REOPEN:
            require(receipt["state_before"]["root"] == self.root, "Unexpected document before Close")
            self.root = receipt["state_after"]["root"]
            return
        if self.catalog_only:
            require(op == INSPECT and receipt.get("catalog_only") is True
                    and receipt.get("write_attempted") is False and "device-catalog" in receipt["features"]
                    and receipt["project_sha256"] is None, "Missing read-only Pro directory evidence")
        root = check["root"]
        require(isinstance(root, str) and re.fullmatch("0x[0-9A-Fa-f]{8}", root) and int(root, 16)
                and root == (self.root or root) and check["project_sha256"] == self.expected_sha,
                "Pro root or disk preimage changed")
        self.root = root

    def submit(self, phase, op, *, specification=None, **fields):
        self.batch._LAYOUT.check()
        if self.catalog_only:
            actions = specification.get("actions") if isinstance(specification, dict) else None
            require(op == INSPECT and not fields and isinstance(actions, list) and len(actions) == 1
                    and actions[0]["kind"] == "device-catalog" and actions[0]["target"]["module_id"] == 1,
                    "A fingerprintless query is restricted to one device catalog")
            specification = {"actions": [dict(actions[0], catalog_only=True)]}
        else:
            require(digest(self.project) == self.expected_sha, "MCP changed before " + phase)
        request_id = "s7_" + uuid.uuid4().hex
        request = {"op": op, "expected_project": str(self.project), **fields}
        if specification is not None:
            prefix = "inspection" if op == INSPECT else "specification"
            path = self.batch.RUNTIME / "persistent-input" / (request_id + ".json")
            request[prefix + "_file"] = str(path)
            request[prefix + "_sha256"] = self.batch.write_new(path, specification)
        sha = hashlib.sha256(self.batch.request_bytes(request, request_id)).hexdigest()
        record = {"phase": phase, "request_id": request_id, "queue_request_sha256": sha, "op": op}
        self.report["requests"].append(record)
        # Preserve even a timeout or interrupted reply for request-result. Never retry here.
        with (self.work / (phase + ".request.json")).open("x", encoding="utf-8") as stream:
            json.dump({**record, **request, "engineering_delivery_scope_sha256": self.pin}, stream, ensure_ascii=False)
            stream.flush()
            os.fsync(stream.fileno())
        response = self.batch.submit(request, request_id, self.timeout)
        path = self.work / (phase + ".receipt.json")
        with path.open("x", encoding="utf-8") as stream:
            json.dump(response, stream, ensure_ascii=False, allow_nan=False)
        record.update(receipt=str(path), receipt_sha256=digest(path))
        require(response.get("ok") is True and response.get("op") == op
                and response.get("request_id") == request_id and response.get("queue_request_sha256") == sha
                and response.get("engineering_delivery_scope_sha256") == self.pin,
                f"Pro request failed or is not correlated at {phase}: {response.get('error', path)}")
        self._identity(response, op)
        return response

    def capabilities(self, dry_run):
        caps = self.submit("capabilities", INSPECT, capability_only=True)
        require(caps.get("capability_only") is True and caps.get("inspection_completed") is True
                and caps.get("write_attempted") is False, "No read-only Pro capabilities")
        required = {"device-s7plus-plan"}
        if not dry_run:
            required.update(("device-s7plus-import", "device-tree-flush", "data-flush",
                             "root-flush", "project-check-original-root85"))
        missing = required - set(caps["compiled_kinds"])
        require(not missing, f"Pro engine lacks required actions: {sorted(missing)}")
        self.report["stages"]["capabilities"] = {"compiled_kinds": caps["compiled_kinds"],
                                                 "features": caps.get("features", []),
                                                 "write_attempted": False}
        return caps

    def inspect(self, phase, actions, *, clean=True):
        result = self.submit(phase, INSPECT, specification={"actions": actions})
        require(result.get("inspection_completed") is True and result.get("write_attempted") is False
                and result.get("all_requested_features_available") is True
                and result.get("unsupported_actions") == [] and result.get("partial_inspection") is False,
                f"Pro inspection incomplete at {phase}: {result.get('unsupported_actions')}")
        if clean:
            dirty = result["native_summary"]["root_modified"]
            require(type(dirty) is int and dirty == 0, "Pro root has unsaved changes")
        rows = result["action_preimages"]
        require(isinstance(rows, list) and len(rows) == len(actions), "Missing inspection rows")
        for row, action in zip(rows, actions):
            require(all(row.get(key) == action[key] for key in ("action_id", "kind", "target"))
                    and isinstance(row["before"], dict) and row["before"].get("ok") is not False,
                    "Incorrect Pro selector or preimage at " + phase)
        return [row["before"] for row in rows]

    def execute(self, phase, actions):
        design = {"project_path": str(self.project), "project_sha256": self.expected_sha, "pages": [],
                  "root": self.root, "process_id": self.identity["process_id"],
                  "creation_filetime": self.identity["creation_filetime"]}
        spec = {"actions": actions, "commit": False, "save_scope": {"root_save": False}, "design_preflight": design}
        return self.submit(phase, EDIT, specification=spec)

    def reopen(self, phase, closed_copy):
        return self.submit(phase, REOPEN, closed_copy_file=str(closed_copy))

    def snapshot_path(self):
        directory = self.batch._LAYOUT.working_root / "lifecycle"
        directory.mkdir(parents=True, exist_ok=True)
        require(directory.resolve().is_relative_to(self.batch._LAYOUT.working_root), "Invalid Pro snapshot directory")
        return directory / ("s7_" + uuid.uuid4().hex + ".mcp")
