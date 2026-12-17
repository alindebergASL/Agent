"""Disposable Today workspace. Both questions and the file-only answer run offline."""

import os
from pathlib import Path
import tempfile

from tests.briefing_fixture import FIXED_NOW
from work_agent.storage import Store


def busy_app(root):
    os.environ["OPENAI_API_KEY"] = ""
    os.environ["WORK_AGENT_MCP_CONFIG"] = ""
    from tests.test_input_web import FreightModel, QUOTE, REQUEST
    from work_agent.web import create_app

    store = Store(root)
    store.initialize()
    for day, owner, title in ((12, "Morgan", "Partner feedback"), (13, "Sam", "Venue quote"),
                              (14, "Lee", "Attendee list")):
        store.save_commitment({"title": title, "owner": owner, "status": "waiting", "due_date": f"2026-12-{day}"})
    store.save_commitment({"title": "Prepare the forum agenda", "owner": "Alex", "due_date": "2026-12-22"})
    store.save_commitment({"due_date": "2026-12-15"}, item_id=4, expected_revision=1)

    # Same missing evidence, distinct destinations. North is the older question.
    ids = {name: store.submit(f"{name} depot. {REQUEST}", {"quote.csv": QUOTE}) for name in ("North", "South")}
    app = create_app(root, FreightModel(), clock=lambda: FIXED_NOW)

    @app.get("/_fixture/today-busy")
    def assignments():
        # Guard the browser's one write and identify its target independently of the rendered forms.
        return ids

    return app


if __name__ == "__main__":
    import uvicorn

    with tempfile.TemporaryDirectory() as directory:
        uvicorn.run(busy_app(Path(directory)), host="0.0.0.0", port=8000)
