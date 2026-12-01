"""Direct save instructions whose output names can be recorded without a model."""

import re

from .artifact_preview import markdown_preview


ARTIFACT_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,95}\.(csv|md)")
SAVE = re.compile(r"(?:please\s+)?(?:also\s+)?save\s+(.+?)[.!]?\Z", re.IGNORECASE)
SEPARATOR = re.compile(r",\s*(?:and\s+)?|\s+and\s+", re.IGNORECASE)
QUOTED = re.compile(
    r'"[^"]*(?:"|$)|“[^”]*(?:”|$)|‘[^’]*(?:’|$)|'
    r"(?<!\w)'(?:[^']|'(?=\w))*(?:'|$)"
)


def explicit_outputs(request, uploads):
    """Recognize complete imperative sentences; leave free-form intent to the model."""
    tokens = markdown_preview.parse(QUOTED.sub(" … ", request))
    names = []
    for opening, body in zip(tokens, tokens[1:]):
        # Quoted/example blocks, lists, and fenced code cannot supply directives.
        if opening.type != "paragraph_open" or opening.level != 0:
            continue
        parts = []
        for child in body.children:
            if child.type == "text" or (child.type == "code_inline" and ARTIFACT_NAME.fullmatch(child.content)):
                parts.append(child.content)
            elif child.type in {"softbreak", "hardbreak"}:
                parts.append(" ")
            else:
                parts.append(" … ")
        paragraph = "".join(parts).strip()
        for sentence in re.split(r"(?<=[.!?])\s+", paragraph):
            match = SAVE.fullmatch(sentence)
            if match:
                candidates = SEPARATOR.split(match.group(1))
                if all(ARTIFACT_NAME.fullmatch(name) for name in candidates):
                    names.extend(name for name in candidates if name not in uploads)
        if paragraph.endswith((":", ",")):
            # Later blocks may be examples, quotations or subject to a condition.
            break
    return list(dict.fromkeys(names))
