"""Bind a local Python call to this turn's file selections and publication rules."""

from hashlib import sha256
import json

from .storage import MAX_FILES
from .workbench import MAX_INPUT_BYTES


def _input_files(selections, uploads, saved, prior, read, identities):
    if not isinstance(selections, list) or len(selections) > MAX_FILES:
        raise ValueError(f"Select up to {MAX_FILES} workbench input files.")
    files = {}
    total_size = 0
    for selection in selections:
        if not isinstance(selection, dict) or selection.keys() != {"source", "name"}:
            raise ValueError("Select each input by source and filename.")
        source, name = selection["source"], selection["name"]
        if not isinstance(name, str) or not isinstance(source, str):
            raise ValueError("Supply a source and filename as text.")
        if name in files:
            raise ValueError(f"Two selections map to /inputs/{name}. Select one at a time.")
        identity = {"source": source, "name": name}
        key = name
        if source == "saved" and name in saved:
            identity["revision"] = saved[name]["revision"]
        elif source == "prior":
            matches = [ref for ref in prior if ref["name"] == name]
            if len(matches) != 1:
                raise ValueError(f"Select a unique filename from the delivered prior_artifacts. "
                                 f"{name!r} matches {len(matches)} references.")
            ref = matches[0]
            identity.update({field: ref[field] for field in ("reference_id", "source_task_id", "revision")})
            key = ref["reference_id"]
        elif source != "upload" or name not in uploads:
            raise ValueError("Select a listed upload, saved revision, or pinned prior file.")
        raw = read(source, key)
        if raw is None:
            raise ValueError(f"The selected source {name!r} could not be reopened.")
        total_size += len(raw)
        if total_size > MAX_INPUT_BYTES:
            raise ValueError("Selected workbench inputs exceed 32 MiB.")
        files[name] = raw
        identities.append({**identity, "size": len(raw), "sha256": sha256(raw).hexdigest()})
    return files


def run_call(call, *, uploads, saved, prior, read, execute, check_output, stage,
             tool_scope, check_deadline, progress):
    receipt = {"ok": False, "inputs": []}
    dispatched = False
    try:
        if (call.get("caller") or {}).get("type") == "program":
            raise ValueError("Call run_python directly outside the hosted program.")
        arguments = json.loads(call.get("arguments", ""))
        if not isinstance(arguments, dict) or arguments.keys() != {"code", "inputs", "output_name"}:
            raise ValueError("Supply code, inputs and output_name.")
        code, selections, output_name = arguments["code"], arguments["inputs"], arguments["output_name"]
        if not isinstance(code, str) or not isinstance(output_name, str):
            raise ValueError("Supply Python code and an output filename, or an empty output_name to inspect.")
        with tool_scope():
            if output_name:
                check_output(output_name)
        files = _input_files(selections, uploads, saved, prior, read, receipt["inputs"])
        with tool_scope():
            check_deadline()
            progress("Running Python in the workbench.")
        dispatched = True
        result = execute(code, files, output_name or None)
        with tool_scope():
            check_deadline()
        receipt.update(stdout=result.stdout, stderr=result.stderr)
        if output_name:
            if result.output is None:
                raise ValueError(f"The workbench did not return {output_name!r}.")
            # Workbook validation can take seconds. The store checks the active turn
            # inside the staging transaction after validation, so Stop stays responsive.
            stage(output_name, result.output)
            receipt.update(staged=output_name, size=len(result.output), sha256=sha256(result.output).hexdigest())
        receipt["ok"] = True
    except (TypeError, ValueError) as exc:
        receipt["error"] = str(exc)
        if not dispatched:
            receipt["error_kind"] = "invalid_arguments"
    return receipt
