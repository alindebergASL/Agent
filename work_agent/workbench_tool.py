"""Bind a local Python call to this turn's file selections and publication rules."""

from hashlib import sha256
import json
from pathlib import PurePosixPath

from . import method_bindings
from .method_scripts import csv_columns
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


def _selected_method(arguments, methods, receipt):
    key = arguments["method_id"], arguments["revision"]
    if any(type(part) is not int for part in key) or key not in methods:
        raise ValueError("Read this Python method and its revision before running it.")
    method = methods[key]
    script = method["python"]
    receipt["method"] = {**{field: method[field] for field in ("id", "revision", "source_task_id")},
                         **{field: script[field] for field in ("sha256", "step_id", "turn_id", "call_id")}}
    expected = [slot["name"] for slot in script["inputs"]]
    chosen = [item["slot"] for item in arguments["inputs"]]
    if not all(isinstance(name, str) for name in chosen) or sorted(chosen) != sorted(expected):
        raise ValueError("Bind every method input slot exactly once.")
    output = arguments["output_name"]
    old_output = script["output_name"]
    if not output or PurePosixPath(output).suffix != PurePosixPath(old_output).suffix:
        raise ValueError(f"Choose an output filename ending in {PurePosixPath(old_output).suffix}.")
    selections = {item["slot"]: item for item in arguments["inputs"]}
    # A saved script can enumerate its inputs. Preserve the original mount order
    # even when the caller supplies the slot bindings in a different order.
    return script, [selections[slot] for slot in expected]


def _method_program(bindings, output, script, files, identities):
    expected = {slot["name"]: slot for slot in script["inputs"]}
    old_output = script["output_name"]
    names = {}
    for item, identity in zip(bindings, identities, strict=True):
        slot = item["slot"]
        name = identity["name"]
        identity["slot"] = slot
        if PurePosixPath(name).suffix.lower() != PurePosixPath(slot).suffix.lower():
            raise ValueError(f"Input {name!r} needs the same file type as {slot!r}.")
        if "columns" in expected[slot]:
            columns = csv_columns(files[name])
            missing = [col for col in expected[slot]["columns"] if col not in columns]
            if missing:
                raise ValueError(f"Input {name!r} for {slot!r} is missing required columns {missing!r}.")
            if columns != expected[slot]["columns"]:
                raise ValueError(f"Input {name!r} for {slot!r} needs exactly the saved CSV columns "
                                 "in their original order.")
        names[slot] = name
        names["/inputs/" + slot] = "/inputs/" + name
    if old_output in names and names[old_output] != output:
        raise ValueError("This method uses the same name for its input and output; bind them to the same name.")
    names[old_output] = output
    names["/outputs/" + old_output] = "/outputs/" + output
    return method_bindings.bind(script["code"], names)


def run_call(call, *, uploads, saved, prior, read, execute, check_output, stage,
             tool_scope, check_deadline, progress, methods=None):
    receipt = {"ok": False, "inputs": []}
    dispatched = False
    try:
        if (call.get("caller") or {}).get("type") == "program":
            raise ValueError(f"Call {call['name']} directly outside the hosted program.")
        arguments = json.loads(call.get("arguments", ""))
        use_method = call.get("name") == "run_saved_python"
        fields = {"inputs", "output_name"} | ({"method_id", "revision"} if use_method else {"code"})
        if not isinstance(arguments, dict) or arguments.keys() != fields:
            raise ValueError("Supply the workbench arguments required by this tool.")
        selections, output_name = arguments["inputs"], arguments["output_name"]
        if not isinstance(output_name, str) or (use_method and not output_name):
            raise ValueError("Supply an output filename for the saved method, or text for run_python output_name.")
        if use_method:
            if not isinstance(selections, list) or len(selections) > MAX_FILES or any(
                not isinstance(item, dict) or item.keys() != {"slot", "source", "name"} for item in selections
            ):
                raise ValueError("Select each method slot by slot, source and filename.")
            script, bindings = _selected_method(arguments, methods or {}, receipt)
            selections = [{"source": item["source"], "name": item["name"]} for item in bindings]
        elif not isinstance(arguments["code"], str):
            raise ValueError("Supply Python code as text.")
        with tool_scope():
            if output_name:
                check_output(output_name)
        files = _input_files(selections, uploads, saved, prior, read, receipt["inputs"])
        if use_method:
            code = _method_program(bindings, output_name, script, files, receipt["inputs"])
            receipt["bound_sha256"] = sha256(code.encode()).hexdigest()
        else:
            code = arguments["code"]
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
