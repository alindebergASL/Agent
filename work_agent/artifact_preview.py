"""Render Markdown with escaped HTML and scoped citation links."""

import re
from html import escape
from urllib.parse import unquote, urlsplit

from markdown_it import MarkdownIt
from markdown_it.renderer import RendererHTML


ARTIFACT_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,95}\.(csv|md|xlsx)")
ITEM_CITATION = re.compile(r"/(?:commitments|memory)/([1-9][0-9]{0,18})(?:#revision-([1-9][0-9]{0,18}))?")

FILE_CITATION = re.compile(
    r"(?:\.\.|/tasks/(?P<task>[a-f0-9]{32}))/(?P<kind>uploads|artifacts)/"
    r"(?P<name>(?:[A-Za-z0-9._~-]|%[0-9A-Fa-f]{2})+)"
    r"(?:\?revision=(?P<revision>[1-9][0-9]{0,17})|\?page=(?P<page>[1-9][0-9]{0,5}))?"
    r"(?:#L(?P<line>[1-9][0-9]{0,6}))?"
)


PRIOR_CITATION = re.compile(
    r"\.\./prior-artifacts/(?P<reference>[1-9][0-9]{0,18})"
    r"(?:(?:\?page=(?P<page>[1-9][0-9]{0,5}))?#L(?P<line>[1-9][0-9]{0,6}))?"
)

CLAIM_CITATION = re.compile(
    r"/notes/([1-9][0-9]{0,18})\?revision=([1-9][0-9]{0,18})#claim-([1-9][0-9]{0,18})"
)


def claim_citation(url: str) -> tuple[int, int, int] | None:
    match = CLAIM_CITATION.fullmatch(url)
    if match:
        note_id, revision, number = map(int, match.groups())
        if max(note_id, revision, number) < 2**63:
            return note_id, revision, number
    return None


def file_citation(url: str) -> tuple[str | None, str, int | None, int | None] | None:
    match = FILE_CITATION.fullmatch(url)
    if not match:
        return None
    try:
        name = unquote(match["name"], errors="strict")
    except UnicodeDecodeError:
        return None
    if not is_upload_name(name):
        return None
    if match["kind"] == "uploads":
        if match["revision"] or not match["line"]:
            return None
    elif match["page"] or not match["revision"] or not ARTIFACT_NAME.fullmatch(name):
        return None
    return match["task"], name, int(match["revision"] or 0) or None, int(match["line"] or 0) or None


def is_upload_name(name: str) -> bool:
    return (
        0 < len(name) <= 120
        and name not in {".", ".."}
        and name.isprintable()
        and "/" not in name
        and "\\" not in name
    )


class ArtifactMarkdown(MarkdownIt):
    def normalizeLink(self, url: str) -> str:
        # A saved model response can have a zero-width space just inside the
        # link destination. Repair only an otherwise exact revision link
        # before Markdown percent-encodes it. validateLink still checks both IDs.
        if url.startswith("\u200b") and (item := ITEM_CITATION.fullmatch(url[1:])) and item[2]:
            url = url[1:]
        return super().normalizeLink(url)

    def validateLink(self, url: str) -> bool:
        # Connected receipts can belong to this assignment or to the check that resumed it.
        if re.fullmatch(r"(?:\.\.|/tasks/[a-f0-9]{32})/evidence/[a-f0-9]{32}", url):
            return True
        item = ITEM_CITATION.fullmatch(url)
        if item and all(int(number) < 2**63 for number in item.groups() if number):
            return True
        if PRIOR_CITATION.fullmatch(url):
            return True
        if file_citation(url) or claim_citation(url):
            return True

        try:
            target = urlsplit(url)
        except ValueError:
            return False
        return (
            target.scheme in {"http", "https"}
            and bool(target.hostname)
            and target.username is None
            and super().validateLink(url)
        )

    def __init__(self):
        super().__init__("commonmark", {"html": False}, renderer_cls=ArtifactRenderer)
        self.enable("table")


class ArtifactRenderer(RendererHTML):
    def link_open(self, tokens, idx, options, env):
        # Tools supply artifact-relative links. An assignment result is displayed
        # one directory higher than an artifact preview.
        token = tokens[idx]
        href = token.attrGet("href") or ""
        if env.get("assignment_url") and href.startswith("../"):
            token.attrSet("href", env["assignment_url"] + "/" + href[3:])
        return self.renderToken(tokens, idx, options, env)

    def image(self, tokens, idx, options, env):
        # Keep alt text without contacting an external host when a preview opens.
        return escape(self.renderInlineAsText(tokens[idx].children, options, env))


class _ResultMarkdown(ArtifactMarkdown):
    """Resolve only bare links to files actually published in this result."""

    def __init__(self, task_url, revisions):
        super().__init__()
        self.published = {
            f"{base}/artifacts/{name}": f"{task_url}/artifacts/{name}?revision={revision}"
            for name, revision in revisions.items() for base in ("..", task_url)
        }

    def normalizeLink(self, url):
        return super().normalizeLink(self.published.get(url, url))


markdown_preview = ArtifactMarkdown()


def assignment_markdown(content, task_id, revisions=None):
    task_url = f"/tasks/{task_id}"
    parser = markdown_preview
    if revisions and "/artifacts/" in content:
        # Keep turn-specific targets off the shared parser. MarkdownIt still validates
        # the resolved URL and never rewrites link-shaped text inside code.
        parser = _ResultMarkdown(task_url, revisions)
    return parser.render(content, {"assignment_url": task_url})


def briefing_markdown(content, task_id):
    """Show the saved opening verbatim, with the same link handling as the full answer."""
    env = {"assignment_url": f"/tasks/{task_id}"}
    tokens = markdown_preview.parse(content, env)
    render = markdown_preview.renderer.render
    # The review leads with its recommendation. Keep the complete opening
    # paragraph, including any qualification and reference-style citations.
    # A heading can itself name the recommendation, or just introduce it.
    lead = []
    for token in tokens:
        if token.type == "inline":
            # Reuse the already parsed inline tokens. A list can contribute its
            # first point without copying an incomplete list into the preview.
            lead.append(f"<p>{render([token], markdown_preview.options, env)}</p>")
        elif token.type == "paragraph_close":
            break
        elif token.type == "heading_open" and lead:
            break
        elif token.type not in {"heading_open", "heading_close", "paragraph_open",
                                "bullet_list_open", "ordered_list_open", "list_item_open"}:
            break
    return "".join(lead), render(tokens, markdown_preview.options, env)
