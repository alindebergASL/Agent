"""Inspect and correct the guidance available to Agent."""

from fastapi import Request
from fastapi.responses import RedirectResponse
from starlette.exceptions import HTTPException

from .guidance import HORIZONS, MAX_LINKS
from .note_pages import RecordId
from .scheduling import format_pacific
from .storage import RevisionConflict


def install_guidance_pages(app, store, templates, check_origin, check_size):
    def options():
        return {"choices": store.goal_choices(), "horizons": HORIZONS, "max_links": MAX_LINKS}

    def index(request, *, draft=None, error=None, status=200):
        return templates.TemplateResponse(
            request=request, name="memory.html",
            context={"items": store.list_guidance(), "draft": draft or {}, "error": error, **options()},
            status_code=status,
        )

    def detail(request, item_id, *, draft=None, unsaved=None, error=None, status=200):
        history = store.guidance_history(item_id)
        if not history:
            raise HTTPException(404, "Memory not found.")
        item = history[-1]
        return templates.TemplateResponse(
            request=request, name="memory_detail.html",
            context={"item": item, "history": list(reversed(history)), "error": error,
                     "draft": item if draft is None else draft, "unsaved": unsaved,
                     "format_pacific": format_pacific,
                     **(options() if item["scope"] == "personal" and not item["retired"] else {})},
            status_code=status,
        )

    @app.get("/memory")
    def memory(request: Request):
        return index(request)

    @app.get("/memory/{item_id}")
    def memory_detail(request: Request, item_id: RecordId):
        return detail(request, item_id)

    async def save(request, item_id=None, *, retire=False):
        check_origin(request)
        check_size(request, 8 * 1024)
        draft = {"text": ""}
        expected = None
        try:
            async with request.form(max_files=0, max_fields=MAX_LINKS + 4) as form:
                if not retire:
                    draft["text"] = form.get("text", "")
                if "horizon" in form or "commitment_ids" in form:
                    if retire or len(form.getlist("horizon")) != 1:
                        raise ValueError("Select one goal horizon when linking commitments.")
                    draft.update(horizon=form["horizon"], commitment_ids=[])
                    for value in form.getlist("commitment_ids"):
                        if not value.isascii() or not value.isdigit() or len(value) > 19:
                            raise ValueError("Choose existing commitments.")
                        draft["commitment_ids"].append(int(value))
                if item_id is not None:
                    revision = form.get("expected_revision", "")
                    if not revision.isascii() or not revision.isdigit() or len(revision) > 19:
                        raise ValueError("Reopen this memory before changing it.")
                    expected = int(revision)
            saved_id = store.edit_guidance(item_id=item_id, expected_revision=expected, retire=retire, **draft)
        except RevisionConflict:
            return detail(request, item_id, unsaved=None if retire else draft, status=409,
                          error="This memory changed while you were editing. Review the latest revision below.")
        except ValueError as exc:
            if item_id is None:
                return index(request, draft=draft, error=str(exc), status=422)
            return detail(request, item_id, draft=None if retire else draft, error=str(exc), status=422)
        return RedirectResponse(request.url_for("memory_detail", item_id=saved_id), status_code=303)

    @app.post("/memory")
    async def add_memory(request: Request):
        return await save(request)

    @app.post("/memory/{item_id}")
    async def edit_memory(request: Request, item_id: RecordId):
        return await save(request, item_id)

    @app.post("/memory/{item_id}/retire")
    async def retire_memory(request: Request, item_id: RecordId):
        return await save(request, item_id, retire=True)
