"""V2.0 lightweight FastAPI + SQLite web platform and dashboard."""

from diffguard.server.app import create_app, verify_github_signature
from diffguard.server.db import RunStore

__all__ = [
    "RunStore",
    "create_app",
    "verify_github_signature",
]
