from apps.common.enums import OrgRoleLevel
from apps.tenants.repositories import (
    DepartmentRepository,
    MembershipRepository,
    TenantRepository,
)

ROLE_LEVEL_ORDER = [OrgRoleLevel.TOP, OrgRoleLevel.MID, OrgRoleLevel.EXECUTOR]


class TenantService:
    @staticmethod
    def get_overview(tenant_id):
        return TenantRepository.get_with_counts(tenant_id)

    @staticmethod
    def list_members(tenant_id, department_id=None, role_level=None):
        return MembershipRepository.list_for_tenant(tenant_id, department_id, role_level)

    @staticmethod
    def list_departments(tenant_id):
        return DepartmentRepository.list_for_tenant(tenant_id)

    @staticmethod
    def list_roles(tenant_id) -> list[dict]:
        """Distinct roles in use, TOP -> MID -> EXECUTOR. Labels are free text, so
        "HoD" and "hod" at one level are one role, shown in its commonest spelling."""
        best = {}
        rows = MembershipRepository.role_label_counts(tenant_id)
        for row in sorted(rows, key=lambda r: (-r["member_count"], r["role_label"])):
            best.setdefault((row["role_level"], row["role_label"].lower()), row)
        return sorted(
            best.values(),
            key=lambda r: (ROLE_LEVEL_ORDER.index(r["role_level"]), r["role_label"].lower()),
        )
