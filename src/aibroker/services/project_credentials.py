"""Issue project credentials through the existing generator and at-rest hash."""
from __future__ import annotations

from typing import Any

from aibroker.auth import generate_project_key, hash_project_key
from aibroker.db.models import ProjectRow


def rotate_project_key(row: ProjectRow) -> str:
    """Set the stored hash and return the plaintext for the one-time receipt."""
    plain = generate_project_key()
    row.project_key_hash = hash_project_key(plain)
    row.project_key_prefix = plain[:12]
    return plain


def new_project(**fields: Any) -> tuple[ProjectRow, str]:
    """Build a project and issue its first credential in the same transaction."""
    row = ProjectRow(**fields)
    return row, rotate_project_key(row)
