"""Follow an immutable source link returned by workspace knowledge tools."""

from urllib.parse import quote, unquote

from .artifact_preview import claim_citation
from .project_notes import LOCAL_SOURCE


def line_source_urls(tool, result):
    if tool == "read_file":
        return ["../uploads/" + quote(result["file_id"], safe="")]
    if tool == "read_prior_artifact":
        urls = [result["revision_url"]]
        if owner := result.get("source_task_id"):
            revision = result.get("revision")
            kind = "uploads" if revision is None else "artifacts"
            canonical = f"/tasks/{owner}/{kind}/{quote(result['file_id'], safe='')}"
            urls.append(canonical if revision is None else f"{canonical}?revision={revision}")
        return urls
    if tool == "read_cited_evidence":
        return [url for url in (result["source_url"], result.get("revision_url")) if url]
    if tool == "read_saved_artifact":
        return [f"../artifacts/{quote(result['file_id'], safe='')}?revision={result['revision']}"]
    if tool == "observe_watch_subject" and result.get("source_task_id"):
        return [result["source_url"]]
    return []


def line_suffix(line):
    page = f"?page={line['page']}" if "page" in line else ""
    return f"{page}#L{line['number']}"


def remember_lines(receipts, tool, result):
    if tool == "read_line_range" and result.get("text"):
        url = result["evidence_url"]
        segment = {key: result[key] for key in ("text", "start_char", "end_char", "numeric_values")}
        if "csv_columns" in result:
            segment["csv_columns"] = result["csv_columns"]
        merge_lines(receipts, {url: (result["file_id"], [segment])})
    if result.get("lines"):
        for url in line_source_urls(tool, result):
            for line in result["lines"]:
                if line.get("has_text") is False:
                    continue
                content = line["text"]
                if line.get("incomplete_csv_record"):
                    # Still usable for text evidence. No column can be assigned on a partial record.
                    content = [{"text": content, "start_char": 0, "end_char": len(content), "numeric_values": []}]
                receipts[url + line_suffix(line)] = (result["file_id"], content)


def merge_lines(receipts, delivered):
    """Preserve earlier range receipts at the same line URL, preferring a complete read."""
    for url, (name, content) in delivered.items():
        prior = receipts.get(url)
        if isinstance(content, list) and prior:
            if isinstance(prior[1], list):
                receipts[url] = (name, [*prior[1], *(s for s in content if s not in prior[1])])
        else:
            receipts[url] = (name, content)


def disclosed_sources(tool, result):
    """Accept only named fields of application-owned results, never URLs found in source text."""
    links = set()
    if tool == "read_cited_evidence" and "claim" in result:
        links.update(result["claim"]["sources"])
    if tool == "observe_watch_subject":
        links.update(url + line_suffix(line) for url in line_source_urls(tool, result)
                     for line in result.get("lines", []))
    if tool in {"read_project_note", "read_project_note_revision"}:
        for claim in result.get("claims", []):
            links.update(claim["sources"])
    if tool == "find_evidence_uses":
        for entry in result.get("note_claims", []):
            links.update(entry["claim"]["sources"])
        for entry in result.get("citing_revisions", []):
            if entry.get("revision_url"):
                links.add(entry["revision_url"])
        for entry in result.get("indirect_review_candidates", []):
            links.add(entry["revision_url"])
            if "source_task_id" in entry["via"]:
                links.add(entry["via"]["revision_url"])
    if tool in {"read_project_note", "find_evidence_uses", "read_file", "read_saved_artifact",
                "read_prior_artifact", "read_cited_evidence", "read_line_range", "observe_watch_subject"}:
        changes = result.get("evidence_changes", [])
        for row in changes.get("changes", []) if isinstance(changes, dict) else changes:
            links.update((row["new_source"], row["earlier_source"]))
    return links


def read_link(arguments, disclosed, store, current_task_id, pin_source, read_page):
    if arguments.keys() != {"source_url", "start_line", "line_count"}:
        raise ValueError("Provide a cited source URL, a starting line and a line count.")
    url = arguments["source_url"]
    if not isinstance(url, str) or url not in disclosed:
        raise ValueError("Choose an exact workspace URL already returned as evidence in this turn.")
    claim = claim_citation(url)
    if claim:
        note_id, revision, number = claim
        note = store.project_note_by_id(note_id, revision)
        if note is None or number > len(note["claims"]):
            raise ValueError("The cited note claim is unavailable.")
        return {"source_url": url, "scope": note["scope"], "claim": note["claims"][number - 1]}
    match = LOCAL_SOURCE.fullmatch(url)
    if not match:
        raise ValueError("This link does not identify an immutable workspace source.")
    task_id, kind, encoded, revision, pdf_page, anchor = match.groups()
    base = url.partition("#")[0].partition("?page=")[0]
    name = unquote(encoded)
    if kind == "evidence":
        snapshot = store.source_evidence(task_id, name)
        if snapshot is None:
            raise ValueError("That connected evidence snapshot is unavailable.")
        return {"source_url": base, "source_task_id": task_id, "data": snapshot["data"],
                "source": snapshot.get("source"), "tool": snapshot.get("tool")}
    if kind == "artifacts" and revision is None:
        raise ValueError("A generated file link must specify its exact revision.")
    rev = int(revision) if revision else None
    layout = []
    if kind == "uploads":
        projection = store.read_upload_projection(task_id, name)
        if projection is not None:
            text, layout = projection
            content = text.encode("utf-8")
        else:
            content = store.read_upload_text(task_id, name)
        if pdf_page and not any(p["number"] == int(pdf_page) and anchor and
                                p["start_line"] <= int(anchor) <= p["end_line"] for p in layout):
            raise ValueError("The cited PDF page does not contain this source line.")
    else:
        artifact = store.artifact_revision(task_id, name, rev)
        content = artifact["content"] if artifact else None
    start = arguments["start_line"]
    if type(start) is int and start == 0:
        start = int(anchor or 1)
    metadata = {"source_task_id": task_id, "source_url": base, "revision": rev}
    if layout:
        metadata["pdf_pages"] = layout
    page = read_page(name, metadata, content, start, arguments["line_count"])
    if current_task_id and task_id != current_task_id and pin_source is not None:
        ref = pin_source(task_id, name, rev)
        page.update(reference_id=ref["reference_id"], revision_url=f"../prior-artifacts/{ref['reference_id']}")
    elif task_id == current_task_id:
        page["revision_url"] = f"../{kind}/{encoded}" + (f"?revision={revision}" if revision else "")
    return page
