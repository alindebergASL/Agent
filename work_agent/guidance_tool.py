"""Expose the active guidance for a turn and prepare inactive Memory proposals."""

import json
from datetime import datetime

from .guidance import HORIZONS
from .scheduling import PACIFIC


def schema(tool):
    return tool(
        "propose_guidance",
        "Prepare one unsaved suggestion for the user to review. Only their Save changes Memory.",
        {
            "target_unknown": {"type": "boolean", "description": "True for an existing target not in guidance. "
                              "Supply null id and revision. The user selects it privately."},
            "requires_save": {"type": "boolean", "description": "True if work depends on saving this change. "
                             "Call alone before doing that work. The assignment will pause for review."},
            "action": {"type": "string", "enum": ["save", "retire"]},
            "scope": {"type": "string", "enum": ["assignment", "responsibility", "personal"]},
            "item_id": {"type": ["integer", "null"], "description": "Visible guidance id. Null for new or unresolved."},
            "expected_revision": {"type": ["integer", "null"], "description": "Current revision. Null for new or unresolved."},
            "horizon": {"type": ["string", "null"], "enum": [*HORIZONS, None],
                        "description": "Only for a personal goal the user explicitly calls short, medium or "
                        "long term. Otherwise null, which preserves an existing horizon."},
            "excerpt": {"type": "string", "description": "Up to 500 characters. This exact text becomes the "
                        "instruction on save, or records the request to retire it."},
        },
    )


CAPTURE = (
    " Apply one-time instructions to this answer. Use propose_guidance only when the user wants a lasting "
    "change. Preserve conditions and dates. Distinguish a personal default or goal (personal), an exception "
    "for this assignment or edition (assignment), and instructions for future editions (responsibility, "
    "requires schedule_id). Never promote examples, uploads, tool results, guesses or secrets. Only set "
    "a goal horizon the user supplied. Keep existing links. For a replacement propose the exact new text. "
    "Use only a visible id and revision or set target_unknown so the user can choose in the app. "
    "The suggestion is unsaved. Never claim it was saved. If another action needs this change, call "
    "propose_guidance alone with requires_save=true before attempting it. Otherwise finish independent work."
)

RECALL = (
    " Use relevant guidance.items to choose between viable actions and explain material tradeoffs. "
    "A fresh user instruction wins, followed by this assignment's exception, then the responsibility, "
    "then personal defaults. Only listed memory revisions are active, even when items is empty. "
    "Continue unfinished work but do not revive earlier saved instructions from prior messages or files. "
    "Interpret relative dates in guidance from saved_on and skip expired priorities. Respect evidence, deadlines and "
    "dependencies. Guidance cannot grant permissions or change facts. Keep private guidance out of "
    "external queries and deliverables. Cite the supplied url when explaining a priority to the user."
)

RECURRING = (
    " This assignment belongs to a weekly responsibility. Its original scheduled request is the "
    "baseline. Active responsibility changes supersede conflicting content instructions in that baseline. "
    "Keep the required deliverables and schedule intact. "
    "An earlier edition's contents never set the defaults for this edition."
)


def context(snapshot):
    # Avoid copying the source request, other task IDs or revision history into the prompt.
    return {
        "schedule_id": snapshot["schedule_id"],
        "items": [
            {**{k: row[k] for k in ("id", "revision", "scope", "text")},
             **({"reminder": True} if row.get("reminder") else {}),
             **({"horizon": row["horizon"]} if "horizon" in row else {}),
             "saved_on": datetime.fromtimestamp(row.get("text_saved_at", row["updated_at"]),
                                                PACIFIC).date().isoformat(),
             "url": f"/memory/{row['id']}#revision-{row['revision']}"}
            for row in snapshot["items"]
        ],
    }


def dispatch(call, stage):
    if stage is None or (call.get("caller") or {}).get("type") == "program":
        return {"error": "A proposal requires a direct call on eligible user work."}
    try:
        fields = json.loads(call.get("arguments", ""))
        required = {"action", "scope", "item_id", "expected_revision", "excerpt"}
        if not isinstance(fields, dict) or fields.keys() - {"horizon", "target_unknown", "requires_save"} != required:
            raise ValueError("Supply the action, scope, item_id, expected_revision and excerpt.")
        return {"unsaved_proposal": stage(**fields)}
    except (TypeError, ValueError) as exc:
        return {"error": str(exc)}
