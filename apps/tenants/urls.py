from django.urls import path

from apps.tenants.views import TenantMemberListView, TenantOverviewView, TenantRoleListView

urlpatterns = [
    path("", TenantOverviewView.as_view(), name="tenant-overview"),
    path("members/", TenantMemberListView.as_view(), name="tenant-members"),
    path("roles/", TenantRoleListView.as_view(), name="tenant-roles"),
]
