"""Compare two paths from one primary source to a downstream saved decision."""

from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock

from fastapi.testclient import TestClient

from work_agent.storage import Store
from work_agent.web import create_app


RULE = "Every outbound crate needs a second reviewer."
FILENAME = "dispatch.txt"


def seed(store):
    source = store.submit("Record the dispatch rule", {FILENAME: RULE.encode()})
    store.claim()
    turn = store.get_task(source)["turns"][-1]["id"]
    original_line = f"../uploads/{FILENAME}#L1"
    store.stage_project_note(source, turn, "Dispatch", 0, [{"text": RULE, "sources": [original_line]}], "")
    store.stage(source, "checklist.md", f"[{RULE}]({original_line})")
    store.complete(source, "Saved both representations.")
    claim, = store.evidence_uses(source, FILENAME, None)["note_claims"]
    claim_url = claim["note_url"]

    reports = {}
    for name in ("claim-only.md", "checklist-only.md"):
        prior = (source, "checklist.md", 1) if name == "checklist-only.md" else None
        task = store.submit("Does this sealed outbound crate need a second reviewer?", {}, prior_revision=prior)
        store.claim()
        target = claim_url
        if prior:
            pin, = store.get_task(task)["prior_artifacts"]
            target = f"../prior-artifacts/{pin['reference_id']}#L1"
        store.stage(task, name, f"Obtain a second review. [Basis]({target})")
        store.complete(task, "Saved.")
        reports[name] = f"/tasks/{task}/artifacts/{name}?revision=1"
    return source, claim_url, reports


def inspect(root, store, source, claim_url, reports):
    ledger = store.evidence_uses(source, FILENAME, None)
    claim, = ledger["note_claims"]
    assert claim["note_url"] == claim_url
    with TestClient(create_app(root, Mock())) as client:
        for name, url in reports.items():
            page = client.get(url)
            assert page.status_code == 200, url
            if name == "claim-only.md":
                assert claim_url in page.text
                clickable = f'href="{claim_url}"' in page.text
        target = client.get(claim_url)
        assert target.status_code == 200 and 'id="claim-1"' in target.text and RULE in target.text
    return {item["revision_url"] for item in ledger["indirect_review_candidates"]}, clickable


def main():
    with TemporaryDirectory() as directory:
        root = Path(directory)
        store = Store(root)
        store.initialize()
        source, claim_url, reports = seed(store)
        passed = True
        for phase in ("before reopening", "after reopening"):
            if phase == "after reopening":
                store = Store(root)
                store.initialize()
            found, clickable = inspect(root, store, source, claim_url, reports)
            print(f"{phase}: decision preview renders claim link: {clickable}")
            passed = passed and clickable
            for name, url in reports.items():
                present = url in found
                print(f"{phase}: {name}: {'found' if present else 'missing'}")
                passed = passed and present
        return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
