"""Dashboard pages for the shared commitments list."""

import asyncio
from datetime import date
import re

from fastapi import Request
from fastapi.responses import RedirectResponse
from starlette.exceptions import HTTPException

from .note_pages import RecordId
from .storage import RevisionConflict


def install_commitment_pages(app, store, templates, check_origin, check_size, wake, enabled):
    def list_page(request, *, draft=None, error=None, status=200):
        snapshot = store.commitments_snapshot()
        return templates.TemplateResponse(
            request=request, name="commitments.html",
            context={"items": snapshot["items"], "last_review": snapshot.get("latest_review_task_id"),
                     "last_morning_brief": snapshot.get("latest_morning_brief_task_id"),
                     "previous_review_kind": snapshot["previous_review_kind"],
                     "enabled": enabled, "draft": draft or {}, "error": error},
            status_code=status,
        )

    def reading_params(request):
        """Carry only local IDs and the link position, never a return URL."""
        query = request.query_params
        origin = query.get("from")
        citation = query.get("citation", "")
        position = re.fullmatch(r"[1-9][0-9]{0,5}", citation)
        if origin == "today":
            brief = query.get("brief", "")
            if position and re.fullmatch(r"[0-9a-f]{32}", brief):
                params = {"from": "today", "brief": brief, "citation": citation}
                if query.get("priority") == "1":
                    params["priority"] = "1"
                return params
            return {"from": "today"}
        if origin == "assignment" and position:
            task, turn = query.get("task", ""), query.get("turn", "")
            if (re.fullmatch(r"[0-9a-f]{32}", task) and re.fullmatch(r"[1-9][0-9]{0,18}", turn)
                    and int(turn) < 2**63):
                return {"from": "assignment", "task": task, "turn": turn, "citation": citation}
        return {}

    def detail_url(request, route, item_id):
        return request.url_for(route, item_id=item_id).include_query_params(**reading_params(request))

    def detail_page(request, item_id, *, draft=None, conflict_draft=None, error=None, status=200):
        history = store.commitment_history(item_id)
        if not history:
            raise HTTPException(404, "Commitment not found.")
        item = history[-1]
        for row in history:
            row["due_day"] = date.fromisoformat(row["due_date"]) if row["due_date"] else None
        previous_due = next((row["due_date"] for row in reversed(history)
                             if row["due_date"] != item["due_date"]), None)
        params = reading_params(request)
        if params.get("from") == "assignment":
            anchor = f"turn-{params['turn']}-citation-{params['citation']}"
            back = request.url_for("assignment", task_id=params["task"]).replace(fragment=anchor)
            label = "Back to assignment"
        elif params:
            anchor = "priority" if "priority" in params else "briefing"
            if "citation" in params:
                anchor += f"-{params['brief']}-{params['citation']}"
            back = request.url_for("index").replace(fragment=anchor)
            label = "Back to Today"
        else:
            back, label = request.url_for("commitments"), "My commitments"
        return templates.TemplateResponse(
            request=request, name="commitment.html",
            context={"item": item, "history": list(reversed(history)), "draft": item if draft is None else draft,
                     "reading": bool(params), "back_url": back, "back_label": label,
                     "edit_url": detail_url(request, "edit_commitment", item_id),
                     "previous_due": date.fromisoformat(previous_due) if previous_due else None,
                     "conflict_draft": conflict_draft, "error": error},
            status_code=status,
        )

    def redirect(request, route, **params):
        return RedirectResponse(request.url_for(route, **params), status_code=303)

    @app.get("/commitments")
    def commitments(request: Request):
        return list_page(request)

    async def start_review(request, kind):
        check_origin(request)
        check_size(request, 1024)
        if not enabled:
            return list_page(request, error="Configure a model to review commitments.", status=503)
        task_id = await asyncio.to_thread(store.start_commitment_review, kind=kind)
        wake.set()
        return redirect(request, "assignment", task_id=task_id)

    @app.post("/commitments/review")
    async def review_commitments(request: Request):
        return await start_review(request, "attention")

    @app.post("/commitments/morning-brief")
    async def morning_brief(request: Request):
        return await start_review(request, "morning")

    @app.get("/commitments/{item_id}")
    def commitment_detail(request: Request, item_id: RecordId):
        return detail_page(request, item_id)

    async def save(request, item_id=None, *, complete=False):
        check_origin(request)
        check_size(request, 16 * 1024)
        fields = {}
        try:
            async with request.form(max_files=0, max_fields=5) as form:
                if complete:
                    fields["status"] = "done"
                else:
                    fields = {key: form.get(key, "") for key in ("title", "owner", "status", "due_date")}
                expected = None
                if item_id is not None:
                    revision = form.get("expected_revision", "")
                    if not revision.isascii() or not revision.isdigit() or len(revision) > 19:
                        raise ValueError("Reload this commitment before editing.")
                    expected = int(revision)
            saved = store.save_commitment(fields, item_id=item_id, expected_revision=expected)
        except RevisionConflict:
            return detail_page(request, item_id, conflict_draft=fields, status=409,
                               error="This commitment changed while you were editing. Review the latest version below.")
        except KeyError:
            raise HTTPException(404, "Commitment not found.") from None
        except ValueError as exc:
            if item_id is None:
                return list_page(request, error=str(exc), draft=fields, status=422)
            return detail_page(request, item_id, error=str(exc), draft=None if complete else fields, status=422)
        if complete or item_id is None:
            return redirect(request, "commitments")
        return RedirectResponse(detail_url(request, "commitment_detail", saved["id"]), status_code=303)

    @app.post("/commitments")
    async def add_commitment(request: Request):
        return await save(request)

    @app.post("/commitments/{item_id}")
    async def edit_commitment(request: Request, item_id: RecordId):
        return await save(request, item_id)

    @app.post("/commitments/{item_id}/complete")
    async def complete_commitment(request: Request, item_id: RecordId):
        return await save(request, item_id, complete=True)
