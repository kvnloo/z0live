"""Local meeting notes and owner-only Hermes recall plugin."""
from .store import NotesStore

__all__ = ["NotesStore"]


def register(ctx):
    from .tools import register_tools

    register_tools(ctx)
