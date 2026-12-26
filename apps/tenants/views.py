from rest_framework.response import Response
from rest_framework.views import APIView

from apps.common.pagination import BoloPageNumberPagination
from apps.common.permissions import HasOrgRole, IsTenantMember
from apps.common.responses import success_response
from apps.tenants.serializers import (
    MemberListQuerySerializer,
    serialize_department,
    serialize_role,
    serialize_tenant_member,
    serialize_tenant_overview,
)
from apps.tenants.services import TenantService


class TenantOverviewView(APIView):
    """GET /tenant -- docs/api/api-spec.md: `requireOrgRole(['TOP'])`."""

    permission_classes = [IsTenantMember, HasOrgRole(["TOP"])]

    def get(self, request):
        tenant = TenantService.get_overview(request.tenant_id)
        return success_response(serialize_tenant_overview(tenant), "OK")


class TenantMemberListView(APIView):
    """GET /tenant/members -- any tenant member (assignee picker, avatars)."""

    def get(self, request):
        serializer = MemberListQuerySerializer(data=request.query_params)
        serializer.is_valid(raise_exception=True)
        qs = TenantService.list_members(request.tenant_id, **serializer.validated_data)

        paginator = BoloPageNumberPagination()
        paginator.page_size = 50  # this endpoint's documented default
        page = paginator.paginate_queryset(qs, request, view=self)
        data = [serialize_tenant_member(m) for m in page]
        return Response(paginator.get_paginated_response(data))


class TenantRoleListView(APIView):
    """GET /tenant/roles -- any tenant member (broadcast audience picker)."""

    def get(self, request):
        roles = TenantService.list_roles(request.tenant_id)
        return success_response([serialize_role(r) for r in roles], "OK")


class DepartmentListView(APIView):
    """GET /departments -- any tenant member (broadcast audience picker)."""

    def get(self, request):
        departments = TenantService.list_departments(request.tenant_id)
        return success_response([serialize_department(d) for d in departments], "OK")
