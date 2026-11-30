"""Replay the NF-17 release through Agent's HTTP endpoints and worker.

From a checkout with requirements.txt installed, set PYTHONPATH to the checkout.
Run this script with 'baseline STATE --bulletin FILE' using the Git baseline.
After publication, run 'trigger STATE --bulletin FILE' with the amended bulletin.
Use a dedicated test directory for STATE. The real source release can be timed
independently. A scripted provider and an injected clock exercise the scheduler.
"""
import argparse
import hashlib
import json
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import urlsplit

from fastapi.testclient import TestClient
from tests.quote_fixture import answer, call, tool_outputs
from work_agent.storage import Store
from work_agent.web import create_app

START = datetime(2026, 11, 30, 21, 20, tzinfo=UTC)  # 1:20 p.m. Pacific
BULLETIN = "reservation-bulletin.md"
PLAN = "room-a-plan.md"
OTHER = "room-b-plan.md"
HELD = "- Room A · GPU reservation NF-17A is on hold. Batch demonstrations must use the captured run until the reservation is cleared for live use."
RELEASED = "- Room A · GPU reservation NF-17A is confirmed and cleared for live batch demonstrations. The presenter may switch from the captured run to a live batch demonstration."
STILL = "- Room B · The training storage mount NF-17B is awaiting validation. Data analysis must use captured output until a separate clearance is issued."
PREFIX = "# North Fork Research Compute — exercise bulletin\n\nSynthetic test data for case NF-17. North Fork is fictional.\n\n"
SAVE_SOURCE = "Save the attached North Fork exercise bulletin verbatim."
KEY = "room-a-reservation-released"
STANDING = "Alert only if the reservation bulletin changes a room's presentation decision. Cite the affected saved plan and changed bulletin line."


def response(items):
    return {"status": "completed", "output": items}


class FixtureModel:
    def respond(self, history, tools, instructions, **kwargs):
        message = next(item for item in reversed(history) if item.get("role") == "user")
        task = json.loads(message["content"])
        out = tool_outputs(history)
        for receipt in out.values():
            if "error" in receipt:
                raise RuntimeError(str(receipt["error"]))
        if "watch" in task:
            return self.watch(task["watch"], out)
        if "watch_finding" in task:
            finding = task["watch_finding"]
            amendment = next(u for u in finding["evidence"] if BULLETIN + "?revision=2#L5" in u)
            if "current" not in out:
                return response([
                    call("current", "read_saved_artifact", name=PLAN, start_line=1, line_count=20),
                    call("governing", "read_cited_evidence", source_url=amendment, start_line=0, line_count=1)])
            if "revise" not in out:
                assert out["governing"]["lines"][0]["text"] == RELEASED
                lines = [line["text"] for line in out["current"]["lines"]]
                assert "recording" in lines[0]
                lines[0] = f"Room A: use a live GPU demo. [Release]({amendment})"
                return response([call("revise", "write_artifact", name=PLAN, content="\n".join(lines))])
            return response([answer("Room A revised.")])
        if "seed" in out:
            return response([answer("Saved.")])
        if task["request"] == SAVE_SOURCE:
            if "source" not in out:
                return response([call("source", "read_file", file_id="official-bulletin.md", start_line=1, line_count=20)])
            contents = "\n".join(l["text"] for l in out["source"]["lines"]).rstrip("\n") + "\n"
            name = BULLETIN
        else:
            name, contents = task["request"].split("\n", 1)
        return response([call("seed", "write_artifact", name=name, content=contents)])

    def watch(self, watch, out):
        if "assess" in out:
            return response([answer("Check complete.")])
        if "observed" not in out:
            return response([call("observed", "observe_watch_subject", start_line=1, line_count=20)])
        observed = out["observed"]
        by_line = {line["number"]: line["text"] for line in observed["lines"]}
        room_a, room_b = by_line[5], by_line[6]
        assert room_b == STILL
        evidence = [observed["source_url"] + "#L5", observed["source_url"] + "#L6"]
        findings = []
        if not watch.get("previous"):
            assert room_a == HELD
            outcome = "baseline"
        elif any(f["key"] == KEY for f in watch.get("known_events", [])):
            outcome = "unchanged"
        else:
            assert room_a == RELEASED
            if "search" not in out:
                return response([call("search", "search_saved_work", query=PLAN, paraphrases=[], kind="artifact")])
            if "opened" not in out:
                hit = next(h for h in out["search"]["candidates"] if h["name"] == PLAN)
                return response([call("opened", "open_saved_work", candidate_id=hit["candidate_id"])])
            if "decision" not in out:
                return response([call("decision", "read_prior_artifact", reference_id=out["opened"]["reference_id"], start_line=1, line_count=1)])
            plan = out["decision"]
            assert "recording" in plan["lines"][0]["text"]
            old = watch["previous"]["evidence"][0]
            affected = plan["revision_url"] + "#L1"
            evidence += [old, affected]
            outcome = "material"
            findings = [dict(key=KEY, title="Room A GPU slot released", why="Room A can switch its recording to a live workshop demo.", evidence=[evidence[0], old, affected])]
        return response([call("assess", "stage_watch_assessment", outcome=outcome, summary=room_a + " " + room_b, evidence=evidence, findings=findings)])


def post(client, path, data=None, files=None):
    result = client.post(path, data=data or {}, files=files, follow_redirects=False)
    assert result.status_code == 303, (result.status_code, result.text)
    return urlsplit(result.headers["location"]).path


def wait_history(client, assignment):
    deadline = time.monotonic() + 25
    while time.monotonic() < deadline:
        history = client.get(assignment + "/history").json()
        if history["status"] == "completed":
            return history
        assert history["status"] in ("queued", "running"), history
        time.sleep(.05)
    raise RuntimeError("Worker timeout: " + assignment)


def seed(client, name, body):
    assignment = post(client, "/tasks", {"request": name + "\n" + body})
    wait_history(client, assignment)
    return assignment


def bulletin_bytes(source_file, room_a):
    raw = source_file.read_bytes()
    expected = (PREFIX + room_a + "\n" + STILL + "\n").encode()
    if raw != expected:
        raise ValueError("The supplied source does not match the expected edition. No action was taken.")
    return raw


def baseline(state, source_file):
    contents = bulletin_bytes(source_file, HELD)
    state.mkdir(parents=True, exist_ok=True)
    if any(state.iterdir()):
        raise ValueError("Baseline requires an empty dedicated state directory.")
    with TestClient(create_app(state, model=FixtureModel(), clock=lambda: START)) as client:
        policy = post(client, "/tasks", {"request": SAVE_SOURCE},
                      files={"files": ("official-bulletin.md", contents, "text/markdown")})
        wait_history(client, policy)
        assert client.get(policy + "/artifacts/" + BULLETIN + "?download=1").content == contents
        ref = policy + "/artifacts/" + BULLETIN + "?revision=1"
        target = seed(client, PLAN, "Room A: use the recording. [Bulletin](" + ref + "#L5)")
        other = seed(client, OTHER, "Room B: use the recording. [Bulletin](" + ref + "#L6)")
        watch = post(client, "/watches", dict(request=STANDING, frequency="daily", local_time="14:20",
                     source_task=policy.rsplit("/",1)[1], source_name=BULLETIN, source_revision="1"))
        wait_history(client, post(client, watch + "/check-now"))
        store = Store(state)
        assert store.get_watch(1)["checks"][0]["outcome"] == "baseline"
        assert store.watch_attention() == []
        meta = dict(policy=policy, target=target, other=other, watch=watch)
        (state / "fixture.json").write_text(json.dumps(meta))
        return dict(phase="baseline", checks=["baseline"], notices=0, sha256=hashlib.sha256(contents).hexdigest(), state=str(state))


def trigger(state, source_file):
    contents = bulletin_bytes(source_file, RELEASED)
    meta = json.loads((state / "fixture.json").read_text())
    policy = meta["policy"] + "/artifacts/" + BULLETIN
    target = meta["target"] + "/artifacts/" + PLAN
    other = meta["other"] + "/artifacts/" + OTHER
    watch = meta["watch"]
    store = Store(state)
    if [c["outcome"] for c in store.get_watch(1)["checks"]] != ["baseline"]:
        raise ValueError("Trigger requires the verified initial baseline.")
    now = [START]
    with TestClient(create_app(state, model=FixtureModel(), clock=lambda: now[0])) as client:
        download = lambda path: client.get(path + "?download=1").content
        a_before, b_before = download(target), download(other)
        post(client, policy, {"content": contents.decode(), "expected_revision":"1"})
        assert client.get(policy + "?revision=2&download=1").content == contents
        # Advance the scheduler only after the bulletin amendment commits.
        now[0] = START + timedelta(hours=1)
        deadline = time.monotonic() + 25
        while time.monotonic() < deadline:
            if len(store.get_watch(1)["checks"]) > 1:
                break
            time.sleep(.05)
        check = store.get_watch(1)["checks"][0]
        assert not check["manual"], check
        wait_history(client, "/tasks/" + check["task_id"])
        assert store.get_watch(1)["checks"][0]["outcome"] == "material"
        notice, = store.watch_attention()
        evidence = notice["evidence"]
        assert set(evidence) == {policy + "?revision=1#L5", policy + "?revision=2#L5", target + "?revision=1#L1"}, evidence
        for link in evidence:
            page = client.get(link)
            assert page.status_code == 200 and f'id="{urlsplit(link).fragment}"' in page.text
        assert [t["url"] for t in notice["reassessment_targets"]] == [target + "?revision=1"]
        action = f'{watch}/notices/{notice["id"]}/reassess'
        assert action in client.get("/").text
        assert download(target) == a_before and download(other) == b_before
        assert len(wait_history(client,meta["target"])["turns"]) == 1
        assert len(wait_history(client,meta["other"])["turns"]) == 1
        wait_history(client, post(client, watch + "/check-now"))
        assert store.get_watch(1)["checks"][0]["outcome"] == "unchanged"
        assert len(store.watch_attention()) == 1
        note = "Keep the local recording queued as a fallback."
        post(client, target, {"content":a_before.decode() + "\n" + note,"expected_revision":"1"})
        selected = {"target_url":target + "?revision=1"}
        assert post(client, action, selected) == meta["target"]
        assert len(wait_history(client,meta["target"])["turns"]) == 2
        assert post(client, action, selected) == meta["target"]
        assert len(wait_history(client,meta["target"])["turns"]) == 2
        assert b"use a live GPU demo" in download(target) and note.encode() in download(target)
        assert client.get(target + "?revision=1&download=1").content == a_before
        assert client.get(target + "?revision=4").status_code == 404
        assert download(other) == b_before and client.get(other + "?revision=2").status_code == 404
        post(client, watch + "/stop")
        return dict(phase="trigger", checks=["baseline","scheduled material","unchanged"], notices=1,
                    changed_room="A", room_b_byte_identical=True, turns_before_reassessment=1,
                    turns_after_duplicate=2, target_revisions=3, sha256=hashlib.sha256(contents).hexdigest(), citations=evidence, state=str(state))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("phase", choices=["baseline","trigger"])
    parser.add_argument("state", type=Path)
    parser.add_argument("--bulletin", type=Path, required=True)
    args = parser.parse_args()
    print(json.dumps((baseline if args.phase == "baseline" else trigger)(args.state, args.bulletin), indent=2))
