"""Operations extensions package (Ext 03: dependencies/loops, Ext 04: evidence, Ext 05: offline)."""

from .e03 import E03_MIGRATION, TaskService, TaskValidationError, register_e03

__all__ = [
    "E03_MIGRATION",
    "TaskService",
    "TaskValidationError",
    "register_e03",
]
