"""Inspect and correct the guidance available to Agent."""

from fastapi import Request
from fastapi.responses import RedirectResponse
from starlette.exceptions import HTTPException

from .guidance import GuidanceConflict, HORIZONS, MAX_LINKS
from .note_pages import RecordId
from .scheduling import format_pacific
from .storage import RevisionConflict


_FIELDS = {"text", "horizon", "commitment_ids"}
_REVIEW_FIELDS = {"save": set(), "dismiss": set(), "edit": _FIELDS, "select": {"target"}}


def _check_fields(form, allowed):
    if form.keys() - allowed or any(len(form.getlist(k)) != 1 for k in form if k != "commitment_ids"):
        raise ValueError("Unexpected or repeated field. Reopen the form and try again.")


def _number(value):
    if not value.isascii() or not value.isdigit() or len(value) > 19 or not 0 < int(value) < 2**63:
        raise ValueError("Invalid record or revision. Reopen the form and try again.")
    return int(value)


def _draft(form):
    draft = {"text": form.get("text", "")}
    if "horizon" in form or "commitment_ids" in form:
        if "horizon" not in form:
            raise ValueError("Select one goal horizon when linking commitments.")
        draft.update(horizon=form["horizon"], commitment_ids=[_number(v) for v in form.getlist("commitment_ids")])
    return draft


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
                if item_id is None:
                    _check_fields(form, _FIELDS | {"scope"})
                    if form.get("scope") != "personal":
                        raise ValueError("Choose personal guidance to add a new memory here.")
                else:
                    _check_fields(form, {"expected_revision"} if retire else _FIELDS | {"expected_revision"})
                    expected = _number(form.get("expected_revision", ""))
                if not retire:
                    draft = _draft(form)
                if item_id is None:
                    draft["scope"] = "personal"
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

    def proposal_page(request, task_id, proposal_id, *, draft=None, error=None, status=200):
        proposal = None
        if status != 409:
            proposal = store.guidance_proposal(task_id, proposal_id)
        if proposal and (proposal["retire"] or proposal["target_unknown"] or proposal["stale"]):
            proposal = None
        if not proposal and not error:
            error, status = "Reopen the assignment to review the current proposal.", 409
        return templates.TemplateResponse(
            request=request, name="memory_proposal_edit.html", headers={"Cache-Control": "no-store"},
            context={"task_id": task_id, "proposal": proposal,
                     "draft": draft or (proposal and proposal["after"]), "error": error,
                     **(options() if proposal and proposal["scope"] == "personal" else {})},
            status_code=status,
        )

    path = "/tasks/{task_id}/proposals/{proposal_id}"

    @app.get(path)
    def edit_proposal(request: Request, task_id: str, proposal_id: RecordId):
        return proposal_page(request, task_id, proposal_id)

    @app.post(path + "/{action}")
    async def review_proposal(request: Request, task_id: str, proposal_id: RecordId, action: str):
        check_origin(request)
        check_size(request, 8 * 1024)
        fields = {}
        try:
            async with request.form(max_files=0, max_fields=MAX_LINKS + 3) as form:
                # Save takes only the review token. Edits and target choices require a fresh review.
                if action not in _REVIEW_FIELDS:
                    raise HTTPException(404, "Unknown proposal action.")
                _check_fields(form, _REVIEW_FIELDS[action] | {"token"})
                if action == "edit":
                    fields = _draft(form)
                elif action == "select":
                    item, _, revision = form.get("target", "").partition(":")
                    fields = {"item_id": _number(item), "expected_revision": _number(revision)}
                store.resolve_guidance_proposal(task_id, proposal_id, form.get("token", ""), action, **fields)
        except ValueError as exc:
            return proposal_page(request, task_id, proposal_id, draft=fields if action == "edit" else None,
                                 error=str(exc), status=409 if isinstance(exc, GuidanceConflict) else 422)
        url = request.url_for("assignment", task_id=task_id)
        if action in ("edit", "select"):
            url = url.replace(fragment=f"proposal-{proposal_id}")
        return RedirectResponse(url, status_code=303)
