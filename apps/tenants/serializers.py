from rest_framework import serializers

from apps.common.datetimes import api_datetime
from apps.common.enums import OrgRoleLevel
from apps.users.serializers import profile_picture_path


class MemberListQuerySerializer(serializers.Serializer):
    deptId = serializers.UUIDField(source="department_id", required=False)
    roleLevel = serializers.ChoiceField(
        source="role_level", choices=OrgRoleLevel.choices, required=False,
    )


def serialize_tenant_overview(tenant) -> dict:
    return {
        "id": str(tenant.id),
        "name": tenant.name,
        "vertical": tenant.vertical,
        "memberCount": tenant.member_count_annotated,
        "deptCount": tenant.dept_count_annotated,
        "createdAt": api_datetime(tenant.created_at),
    }


def serialize_tenant_member(membership) -> dict:
    """GET /tenant/members row. Visible to every member of the tenant, so only
    the documented fields -- never phone, login times or language."""
    user = membership.user
    return {
        "userId": str(user.id),
        "name": user.name,
        "email": user.email,
        "profilePicUrl": profile_picture_path(user),
        "roleLevel": membership.role_level,
        "roleLabel": membership.role_label,
        "departmentId": str(membership.department_id) if membership.department_id else None,
        "departmentName": membership.department.name if membership.department_id else None,
        "canBroadcast": membership.can_broadcast,
        "joinedAt": api_datetime(membership.joined_at),
    }


def serialize_role(role) -> dict:
    return {"roleLevel": role["role_level"], "roleLabel": role["role_label"]}


def serialize_department(department) -> dict:
    return {
        "id": str(department.id),
        "name": department.name,
        "headUserId": str(department.head_id) if department.head_id else None,
        "headName": department.head.name if department.head_id else None,
        "memberCount": department.member_count_annotated,
    }
