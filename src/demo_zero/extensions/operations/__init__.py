"""Operations extensions package (Ext 03: dependencies/loops, Ext 04: evidence, Ext 05: offline)."""

from .e03 import E03_MIGRATION, TaskService, TaskValidationError, register_e03
from .policy_checker import (
    CaseMismatch,
    CheckerReport,
    DEMO_REF_DATE,
    ExpectedPolicyOutcome,
    IndependentPolicyPack,
    compare_pack_against_resolver,
)

__all__ = [
    "CaseMismatch",
    "CheckerReport",
    "DEMO_REF_DATE",
    "E03_MIGRATION",
    "ExpectedPolicyOutcome",
    "IndependentPolicyPack",
    "TaskService",
    "TaskValidationError",
    "compare_pack_against_resolver",
    "register_e03",
]
