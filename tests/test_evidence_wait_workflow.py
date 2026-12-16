"""A requested rate arrives on a connected feed while its original assignment is waiting."""
import json
import os
import re
import tempfile
import time
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlsplit

from fastapi.testclient import TestClient

from tests.quote_fixture import answer, call, tool_outputs
from tests.test_connected_workflow import Links, serve_source
from work_agent.storage import Store
from work_agent.web import create_app


DATA = Path(__file__).parent / "fixtures" / "evidence-wait"
TOOL = "mcp_bulletin__list_notices"
REQUEST = ("Compare Supplier A's A-01 quote with Supplier B's B-01 delivered quote for one shipment. "
           "If A's freight is missing, monitor the purchasing bulletin. When its rate arrives, "
           "finish this assignment and save the recommendation.")
CONDITION = "Supplier A publishes a freight rate for quote A-01 for one shipment."


class PurchasingModel:
    """Script the provider choices. Read published records via MCP and calculate from the captured receipt."""

    def respond(self, history, tools, instructions, **kwargs):
        user = next(item["content"] for item in reversed(history) if item.get("role") == "user")
        task = json.loads(user)
        results = tool_outputs(history)
        for result in results.values():
            if "error" in result:
                raise RuntimeError(result["error"])
        if "evidence_answer" in task:
            if REQUEST not in [item.get("content") for item in history if item.get("role") == "user"]:
                raise ValueError("Resumed turn lost the original comparison request.")
            actions = self.finish(task["evidence_answer"], results)
        elif "feed" not in results:
            actions = [call("feed", TOOL, cursor=0)]
            if "watch" not in task:
                actions.append(call("outputs", "declare_deliverables", names=["recommendation.md"]))
        elif "watch" in task:
            wait = task["watch"]["evidence_wait"]
            if (wait["source_tool"], wait["condition"]) != (TOOL, CONDITION):
                raise ValueError("The original assignment's condition and source were lost.")
            actions = self.assess(task["watch"], results)
        else:
            actions = [call("wait", "wait_for_evidence", source_tool=TOOL, condition=CONDITION,
                            question="What is the freight rate for A-01?")]
        return {"status": "completed", "output": actions}

    @staticmethod
    def assess(watch, results):
        if "assessment" in results:
            return [answer("Checked purchasing bulletin.")]
        receipt = results["feed"]
        evidence = [receipt["evidence_url"]]
        rows = receipt["data"]["records"]
        rates = [row for row in rows if (row["issuer_id"], row["item_id"], row["kind"], row["status"])
                 == ("Supplier A", "A-01", "freight", "published")]
        if rates:
            outcome = "material"
            summary = rates[0]["detail"]
            findings = [{"title": "A-01 freight published", "key": "a-01-freight", "why": summary,
                         "evidence": evidence}]
        else:
            outcome = "unchanged" if watch["previous"] else "baseline"
            summary = "No published freight for A-01."
            findings = []
        return [call("assessment", "stage_watch_assessment", outcome=outcome, findings=findings,
                     evidence=evidence, summary=summary)]

    @staticmethod
    def finish(finding, results):
        citation, = finding["evidence"]
        if "receipt" not in results:
            return [call("receipt", "read_cited_evidence", source_url=citation, start_line=0, line_count=1)]
        rows = results["receipt"]["data"]["records"]
        amounts = {(row["item_id"], row["kind"]): re.search(r"USD (\d+)", row["detail"])[1] for row in rows}
        a = amounts["A-01", "quote"]
        freight = amounts["A-01", "freight"]
        b = amounts["B-01", "quote"]
        if "total" not in results:
            return [call("total", "calculate", expression=f"{a} + {freight}")]
        total = results["total"]["result"]
        if "difference" not in results:
            return [call("difference", "calculate", expression=f"{total} - {b}")]
        if "recommendation" not in results:
            diff = int(results["difference"]["result"])
            winner = "Supplier B" if diff > 0 else "Supplier A"
            return [call("recommendation", "write_artifact", name="recommendation.md",
                         content=f"A: ${total}. B: ${b}. {winner} wins by ${abs(diff)}. [Purchasing]({citation})")]
        return [answer("Saved the delivered-cost recommendation.")]


class EvidenceWaitWorkflowTests(unittest.TestCase):
    def wait_for_check(self, store, number, outcome):
        deadline = time.monotonic() + 12
        while time.monotonic() < deadline:
            watches = store.list_watches()
            if watches:
                watch, = watches
                checks = store.get_watch(watch["id"])["checks"]
                if len(checks) >= number:
                    check = checks[0]
                    self.assertNotEqual(check["status"], "failed", check.get("error"))
                    if check["outcome"] is not None:
                        self.assertEqual((len(checks), check["outcome"], check["manual"]), (number, outcome, 0))
                        return check
            time.sleep(.025)
        self.fail(f"Scheduled check {number} did not deliver {outcome}: {store.list_watches()}")

    def test_scheduled_evidence_resumes_original_comparison_once(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        state = folder / "state"
        feed = folder / "purchasing.csv"
        feed.write_bytes((DATA / "quotes.csv").read_bytes())
        endpoint = self.enterContext(serve_source("bulletin", feed))
        config = folder / "sources.json"
        config.write_text(json.dumps({"sources": [{"name": "bulletin", "url": endpoint, "tools": ["list_notices"]}]}))
        self.enterContext(patch.dict(os.environ, {"WORK_AGENT_MCP_CONFIG": str(config)}))
        now = datetime(2026, 11, 30, 21, 0, tzinfo=UTC)
        def app():
            return create_app(state, PurchasingModel(), clock=lambda: now)

        store = Store(state)
        with TestClient(app()) as client:
            post = client.post("/tasks", data={"request": REQUEST}, follow_redirects=False)
            self.assertEqual(post.status_code, 303, post.text)
            task = urlsplit(post.headers["location"]).path
            artifact = task + "/artifacts/recommendation.md"
            self.wait_for_check(store, 1, "baseline")
            with feed.open("ab") as file:
                file.write((DATA / "other-rate.csv").read_bytes())
            now += timedelta(minutes=15)
            wrong = self.wait_for_check(store, 2, "unchanged")
            self.assertIn("A-10", client.get(wrong["evidence"][0]).text)
            history = client.get(task + "/history").json()
            self.assertEqual((history["status"], len(history["turns"])), ("waiting", 1))
            self.assertIn("<li>Waiting for evidence.</li>", client.get(task).text)
            self.assertEqual(history["deliveries"], [{"name": "recommendation.md", "saved": False}])
            self.assertEqual(client.get(artifact).status_code, 404)

        with feed.open("ab") as file:
            file.write((DATA / "matching-rate.csv").read_bytes())
        now += timedelta(minutes=15)
        with TestClient(app()) as client:
            match = self.wait_for_check(store, 3, "material")
            deadline = time.monotonic() + 12
            while time.monotonic() < deadline:
                history = client.get(task + "/history").json()
                if history["status"] in ("completed", "failed"):
                    break
                time.sleep(.025)
            self.assertEqual(history["status"], "completed", history)
            self.assertEqual(history["deliveries"], [{"name": "recommendation.md", "saved": True}])
            self.assertEqual(len(history["turns"]), 2)
            receipt = tool_outputs(history["turns"][-1]["steps"])["receipt"]
            citation, = match["evidence"]
            self.assertEqual(receipt["source_url"], citation)
            self.assertIn("USD 85 per shipment.", [row["detail"] for row in receipt["data"]["records"]])
            self.assertIn(citation, Links(client.get(artifact).text).hrefs)
            saved = client.get(artifact + "?download=1").text
            self.assertIn("A: $1065. B: $1050. Supplier B wins by $15.", saved)

        with feed.open("ab") as file:
            file.write((DATA / "matching-rate.csv").read_bytes())
        now += timedelta(hours=1)
        with TestClient(app()) as client:
            self.assertEqual(store.enqueue_due_watches(now=now), [])
            self.assertEqual(client.post(f"/watches/{match['watch_id']}/check-now").status_code, 409)
            self.assertEqual(len(store.get_watch(match["watch_id"])["checks"]), 3)
            self.assertEqual(len(client.get(task + "/history").json()["turns"]), 2)
            self.assertEqual(client.get(artifact + "?revision=1&download=1").text, saved)
            self.assertEqual(client.get(artifact + "?revision=2").status_code, 404)
            self.assertIn("USD 85 per shipment.", client.get(citation).text)
