"""Capture executable methods from the application's published workbench history."""

import csv
from hashlib import sha256
import io
import json


# The whole input contract is sent to the model when it reads a saved method.
MAX_CONTRACT_BYTES = 8 * 1024


def _header_lines(stream):
    remaining = MAX_CONTRACT_BYTES
    while line := stream.readline(remaining + 1):
        remaining -= len(line.encode("utf-8"))
        if remaining < 0:
            raise ValueError("The CSV header exceeds the 8 KiB saved-method contract limit.")
        yield line


def csv_columns(raw: bytes) -> list[str]:
    """Read the complete header, including quoted fields, from a UTF-8 CSV."""
    try:
        with io.TextIOWrapper(io.BytesIO(raw), encoding="utf-8-sig", newline="") as stream:
            fields = csv.DictReader(_header_lines(stream), strict=True).fieldnames
    except (UnicodeDecodeError, csv.Error) as exc:
        raise ValueError("Expected a CSV with a readable UTF-8 header.") from exc
    if not fields or any(not name.strip() for name in fields) or len(set(fields)) != len(fields):
        raise ValueError("Expected a CSV with a distinct, nonempty name for every column.")
    return fields


def _published_calls(db, task_id, step_id):
    # Many calls may stage the same name in a turn. Only the last writer can
    # describe the published artifact. Match call IDs inside their response batch.
    writes = db.execute("""
        SELECT s.id, s.turn_id, json_extract(s.payload, '$.call_id') AS call_id,
               json_extract(s.payload, '$.output') AS result
        FROM run_steps s JOIN tasks t ON t.id=s.task_id
        WHERE s.task_id=? AND t.status='completed' AND json_extract(s.payload, '$.type')='function_call_output'
          AND CASE WHEN json_valid(json_extract(s.payload, '$.output')) THEN
              json_type(json_extract(s.payload, '$.output'), '$.staged') END='text'
        ORDER BY s.id DESC
    """, (task_id,))
    seen = set()
    for step in writes:
        result = json.loads(step["result"])
        key = (step["turn_id"], result["staged"])
        if key in seen:
            continue
        seen.add(key)
        if result.get("ok") is not True or (step_id is not None and step_id != step["id"]):
            continue
        revision = db.execute("""
            SELECT revision, COALESCE(original,content) AS raw FROM artifact_revisions
            WHERE task_id=? AND turn_id=? AND name=? AND author='agent'
        """, (task_id, *key)).fetchone()
        if revision is None or sha256(revision["raw"]).hexdigest() != result.get("sha256"):
            continue
        batch = db.execute("""
            SELECT json_extract(payload, '$.response.output') FROM run_steps
            WHERE task_id=? AND turn_id=? AND id<? AND json_extract(payload, '$.type')='response'
            ORDER BY id DESC LIMIT 1
        """, (task_id, step["turn_id"], step["id"])).fetchone()
        if not batch or not batch[0]:
            continue
        calls = [c for c in json.loads(batch[0])
                 if c.get("type") == "function_call" and c.get("call_id") == step["call_id"]]
        if len(calls) != 1:
            continue
        call = calls[0]
        if call.get("name") == "run_python" and (call.get("caller") or {}).get("type", "direct") == "direct":
            yield step, call, result, revision["revision"]


def _input_contract(store, task_id, turn_id, identities):
    slots = []
    for identity in identities:
        name, source = identity["name"], identity["source"]
        key = identity["reference_id"] if source == "prior" else name
        raw = store.read_workbench_input(task_id, turn_id, source, key)
        if raw is None or sha256(raw).hexdigest() != identity["sha256"]:
            return None
        slot = {"name": name}
        if name.lower().endswith(".csv"):
            try:
                slot["columns"] = csv_columns(raw)
            except ValueError:
                return None
        slots.append(slot)
    # Bound the escaped JSON actually delivered, across all filenames and headers.
    return slots if len(json.dumps(slots)) <= MAX_CONTRACT_BYTES else None


def candidates(db, store, task_id, *, step_id=None):
    scripts = []
    for step, call, result, revision in _published_calls(db, task_id, step_id):
        args = json.loads(call["arguments"])
        selections = [{"source": value["source"], "name": value["name"]} for value in result["inputs"]]
        if args["output_name"] != result["staged"] or args["inputs"] != selections:
            continue
        inputs = _input_contract(store, task_id, step["turn_id"], result["inputs"])
        if inputs is None:
            continue
        code = args["code"]
        scripts.append({
            "step_id": step["id"], "turn_id": step["turn_id"], "call_id": step["call_id"],
            "code": code, "sha256": sha256(code.encode()).hexdigest(), "inputs": inputs,
            "output_name": result["staged"], "output_revision": revision,
            "output_sha256": result["sha256"],
        })
    return scripts
