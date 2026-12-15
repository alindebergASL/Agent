import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from work_agent.web import create_app


class CommitmentPageTests(unittest.TestCase):
    def test_manual_list_and_stale_edit_survive_restart_without_model(self):
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {"OPENAI_API_KEY": ""}):
            root = Path(directory)
            fields = {"title": "Confirm room", "owner": "Morgan", "status": "waiting", "due_date": ""}
            with TestClient(create_app(root)) as client:
                self.assertIn("My commitments", client.get("/").text)
                denied = client.post("/commitments", data=fields, headers={"Origin": "https://example.org"})
                self.assertEqual(denied.status_code, 403)
                self.assertEqual(client.post("/commitments", data={**fields, "title": ""}).status_code, 422)
                created = client.post("/commitments", data=fields)
                self.assertEqual(created.status_code, 200)
                self.assertIn('data-commitment-id="1"', created.text)
                item_url = "/commitments/1"
                update = {**fields, "owner": "Chris", "expected_revision": 1}
                saved = client.post(item_url, data=update)
                self.assertIn('value="Chris"', saved.text)
                stale = client.post(item_url, data={**update, "title": "Confirm venue"})
                self.assertEqual(stale.status_code, 409)
                self.assertIn('value="Chris"', stale.text)
                self.assertIn("Your unsaved changes", stale.text)
                self.assertEqual(client.post(item_url + "/complete", data={"expected_revision": 1}).status_code, 409)
                self.assertEqual(client.post(item_url + "/complete", data={"expected_revision": 2}).status_code, 200)
                self.assertEqual(client.post("/commitments/review").status_code, 503)
                self.assertEqual(client.post("/commitments/morning-brief").status_code, 503)
                self.assertEqual(client.post("/commitments/morning-brief",
                                            headers={"Origin": "https://example.org"}).status_code, 403)
            with TestClient(create_app(root)) as restarted:
                saved = restarted.get(item_url)
                self.assertIn("Revision 3", saved.text)
                self.assertIn('<option value="done" selected>', saved.text)
                self.assertIn('value="Confirm room"', saved.text)
                self.assertEqual(restarted.get("/commitments/1000").status_code, 404)
