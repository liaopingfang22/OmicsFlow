"""Service layer.

Re-exports are lazy (PEP 562) so that importing ``services`` does not drag in
Nextflow subprocess configuration, filesystem creation or a database engine.
The previous eager ``from .nextflow import nextflow_service`` line made every
import of ``services`` execute a ``mkdir`` on a hard-coded absolute path.
"""
from __future__ import annotations

from importlib import import_module
from typing import Any

_EXPORTS = {
    "get_db": ("services.database", "get_db"),
    "init_db": ("services.database", "init_db"),
    "close_db": ("services.database", "close_db"),
    "verify_password": ("services.auth", "verify_password"),
    "get_password_hash": ("services.auth", "get_password_hash"),
    "create_access_token": ("services.auth", "create_access_token"),
    "decode_access_token": ("services.auth", "decode_access_token"),
    "nextflow_service": ("services.nextflow", "nextflow_service"),
    "NextflowService": ("services.nextflow", "NextflowService"),
    "storage_service": ("services.storage", "storage_service"),
    "StorageService": ("services.storage", "StorageService"),
    "skills_index": ("services.skills_index", "skills_index"),
    "SkillsIndex": ("services.skills_index", "SkillsIndex"),
    "ai_chat_service": ("services.ai_chat", "ai_chat_service"),
    "download_service": ("services.download_service", "download_service"),
}

__all__ = list(_EXPORTS)


def __getattr__(name: str) -> Any:
    if name not in _EXPORTS:
        raise AttributeError(f"module 'services' has no attribute {name!r}")
    module_name, attribute = _EXPORTS[name]
    value = getattr(import_module(module_name), attribute)
    globals()[name] = value  # cache after first resolution
    return value


def __dir__() -> list[str]:
    return sorted(__all__)
