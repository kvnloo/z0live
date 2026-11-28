"""Hermes handles links/IDs only; the transcript and derived text never cross this boundary."""
import json
from pathlib import Path
import sqlite3

from .store import NotesStore
from .web import OWNER_ROUTE


def _links(metadata):
    page = OWNER_ROUTE + metadata["id"]
    return {**metadata, "page": page, "record_json": page + "/record.json"}


def register_tools(ctx):
    # A profile exposed to the room or guests must never opt in. Hermes tool
    # kwargs are not an authenticated owner principal.
    def enabled():
        return ctx.get_config("owner_only", False) is True

    def store():
        root = ctx.get_config("state_dir", "")
        if not root:
            from hermes_constants import get_hermes_home

            root = Path(get_hermes_home()) / "meetings" / "notes"
        return NotesStore(root)

    def notes(args):
        return {"meeting": _links(store().metadata(args.get("meeting_id")))}

    def recall(args):
        return {"meetings": [_links(m) for m in store().recall(args.get("query"), limit=args.get("limit", 10))]}

    def guard(fn):
        def handler(args, **_kwargs):
            try:
                if not enabled():
                    return json.dumps({"ok": False, "error": "Owner-only meeting tools are disabled."})
                if not isinstance(args, dict):
                    raise ValueError
                return json.dumps({"ok": True, **fn(args)})
            except (KeyError, FileNotFoundError):
                error = "Meeting not found."
            except ValueError:
                error = "Invalid meeting tool arguments."
            except (OSError, sqlite3.Error):
                error = "Local meeting store unavailable."
            return json.dumps({"ok": False, "error": error})
        return handler

    def add(name, description, properties, fn, required=()):
        schema = {"name": name, "description": description, "parameters": {
            "type": "object", "properties": properties, "required": list(required), "additionalProperties": False}}
        ctx.register_tool(name=name, toolset="meetings-notes", schema=schema, handler=guard(fn), check_fn=enabled)

    add("meetings_notes", "Find the private local notes page for a meeting ID. Returns links, not transcript or notes text.",
        {"meeting_id": {"type": "string"}}, notes, required=("meeting_id",))
    add("meetings_recall", "Find recent private meetings or match a literal phrase locally. Returns links only. Omit the query if it would contain sensitive terms.",
        {"query": {"type": "string", "maxLength": 256}, "limit": {"type": "integer", "minimum": 1, "maximum": 25}}, recall)
