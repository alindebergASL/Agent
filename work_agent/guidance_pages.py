"""Inspect and correct the guidance available to Agent."""

from fastapi import Request
from fastapi.responses import RedirectResponse
from starlette.exceptions import HTTPException

from .note_pages import RecordId
from .scheduling import format_pacific
from .storage import RevisionConflict


def install_guidance_pages(app, store, templates, check_origin, check_size):
    def index(request, *, draft="", error=None, status=200):
        return templates.TemplateResponse(
            request=request, name="memory.html",
            context={"items": store.list_guidance(), "draft": draft, "error": error},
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
                     "draft": item["text"] if draft is None else draft, "unsaved": unsaved,
                     "format_pacific": format_pacific},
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
        text = ""
        expected = None
        try:
            async with request.form(max_files=0, max_fields=2) as form:
                if not retire:
                    text = form.get("text", "")
                if item_id is not None:
                    revision = form.get("expected_revision", "")
                    if not revision.isascii() or not revision.isdigit() or len(revision) > 19:
                        raise ValueError("Reopen this memory before changing it.")
                    expected = int(revision)
            saved_id = store.edit_guidance(item_id=item_id, expected_revision=expected, text=text, retire=retire)
        except RevisionConflict:
            return detail(request, item_id, unsaved=text, status=409,
                          error="This memory changed while you were editing. Review the latest revision below.")
        except ValueError as exc:
            if item_id is None:
                return index(request, draft=text, error=str(exc), status=422)
            return detail(request, item_id, draft=None if retire else text, error=str(exc), status=422)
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
