"""迁移模块（3.0 阶段一）：2.19.7 → 3.0.0 的预览与事务应用。

契约源：docs/3.0/design.md §2（键归属裁决）/§7 文件布局/§8 验收第 5 条。
对外 re-export：build_migration_plan（纯预览，无副作用）与 apply_migration（事务应用）。
"""

from src.migration.from_2x import (
    ACTION_BIND,
    ACTION_CREATE_ACCOUNT,
    ACTION_CREATE_CONNECTION,
    ACTION_CREDENTIAL_REF,
    ACTION_KEEP_UNKNOWN,
    ACTION_SET_CONFIG,
    MIGRATION_VERSION,
    SOURCE_APP_CONFIG,
    SOURCE_DEFAULT,
    SOURCE_MANUAL_ENV,
    SOURCE_PENDING_DB,
    ApplyResult,
    BindingDescriptor,
    MigrationItem,
    MigrationPlan,
    SecretRefPlan,
    apply_migration,
    build_migration_plan,
)

__all__ = [
    "MIGRATION_VERSION",
    "MigrationItem",
    "MigrationPlan",
    "BindingDescriptor",
    "SecretRefPlan",
    "ApplyResult",
    "build_migration_plan",
    "apply_migration",
    "ACTION_SET_CONFIG",
    "ACTION_CREATE_ACCOUNT",
    "ACTION_CREATE_CONNECTION",
    "ACTION_BIND",
    "ACTION_CREDENTIAL_REF",
    "ACTION_KEEP_UNKNOWN",
    "SOURCE_APP_CONFIG",
    "SOURCE_PENDING_DB",
    "SOURCE_MANUAL_ENV",
    "SOURCE_DEFAULT",
]
