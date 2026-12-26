"""GET /tenant/members, /tenant/roles and /departments -- the read-only lookups
bolo-web uses for the assignee picker, avatars and the broadcast audience picker."""
import pytest
from rest_framework.test import APIClient

from apps.auth.tokens import issue_access_token
from apps.tenants.factories import DepartmentFactory, TenantFactory, TenantMembershipFactory
from apps.users.factories import UserFactory

MEMBERS = "/api/v1/tenant/members"
ROLES = "/api/v1/tenant/roles"
DEPARTMENTS = "/api/v1/departments"


def _client(user, role_level="EXECUTOR"):
    client = APIClient()
    client.cookies["token"] = issue_access_token(user.id, user.tenant_id, role_level)
    return client


def _member(tenant, name="Member", **membership):
    user = UserFactory(tenant=tenant, name=name)
    TenantMembershipFactory(tenant=tenant, user=user, **membership)
    return user


@pytest.fixture
def tenant():
    return TenantFactory()


@pytest.fixture
def caller(tenant):
    """Has a login but no membership row, so it never shows up in the results."""
    return UserFactory(tenant=tenant)


@pytest.mark.django_db
@pytest.mark.parametrize("url", [MEMBERS, ROLES, DEPARTMENTS])
class TestAccess:
    def test_unauthenticated_rejected(self, url):
        assert APIClient().get(url).status_code == 401

    @pytest.mark.parametrize("role_level", ["TOP", "MID", "EXECUTOR"])
    def test_every_role_may_read(self, url, role_level, caller):
        assert _client(caller, role_level).get(url).status_code == 200

    def test_empty_tenant_returns_empty_list(self, url, caller):
        resp = _client(caller).get(url)
        assert resp.status_code == 200
        assert resp.json()["data"] == []

    def test_other_tenant_never_returned(self, url, caller):
        other = TenantFactory()
        dept = DepartmentFactory(tenant=other)
        _member(other, department=dept, role_label="Dean")

        # A tenant id supplied by the client is ignored; only the token counts.
        resp = _client(caller).get(url, {"tenantId": str(other.id)})
        assert resp.json()["data"] == []


@pytest.mark.django_db
class TestMembers:
    def test_exact_response_shape(self, tenant, caller):
        dept = DepartmentFactory(tenant=tenant, name="CSE")
        user = _member(
            tenant, "Asha", department=dept, role_level="MID", role_label="HoD", can_broadcast=True,
        )
        user.phone = "9999999999"
        user.profile_pic_url = "private/storage/key.png"
        user.save()

        body = _client(caller).get(MEMBERS, {"limit": 50}).json()

        joined_at = body["data"][0].pop("joinedAt")
        assert joined_at.endswith("+05:30")
        # Equality, not a subset: a new field reaching every member must be deliberate.
        assert body["data"] == [{
            "userId": str(user.id),
            "name": "Asha",
            "email": user.email,
            "profilePicUrl": f"/users/{user.id}/profile-picture/file",
            "roleLevel": "MID",
            "roleLabel": "HoD",
            "departmentId": str(dept.id),
            "departmentName": "CSE",
            "canBroadcast": True,
        }]
        assert body["pagination"] == {"page": 1, "limit": 50, "total": 1}

    def test_optional_fields_are_null(self, tenant, caller):
        _member(tenant)
        row = _client(caller).get(MEMBERS).json()["data"][0]
        for field in ("profilePicUrl", "roleLabel", "departmentId", "departmentName"):
            assert row[field] is None

    def test_more_than_fifty_members_all_reachable(self, tenant, caller):
        # One shared name, so paging must rely on the email tie-break.
        expected = {str(_member(tenant, "Same Name").id) for _ in range(120)}
        client = _client(caller)

        first = client.get(MEMBERS).json()
        assert len(first["data"]) == 50
        assert first["pagination"] == {"page": 1, "limit": 50, "total": 120}

        pages = [client.get(MEMBERS, {"limit": 50, "page": p}).json()["data"] for p in (1, 2, 3)]
        assert [len(p) for p in pages] == [50, 50, 20]
        seen = [row["userId"] for page in pages for row in page]
        assert len(seen) == len(set(seen)) == 120
        assert set(seen) == expected

    def test_limit_capped_at_one_hundred(self, tenant, caller):
        for _ in range(101):
            _member(tenant)
        assert len(_client(caller).get(MEMBERS, {"limit": 500}).json()["data"]) == 100

    def test_filters(self, tenant, caller):
        dept = DepartmentFactory(tenant=tenant)
        _member(tenant, "In dept", department=dept, role_level="MID")
        _member(tenant, "Boss", role_level="TOP")
        client = _client(caller)

        def names(**params):
            return [m["name"] for m in client.get(MEMBERS, params).json()["data"]]

        assert names(deptId=str(dept.id)) == ["In dept"]
        assert names(roleLevel="TOP") == ["Boss"]
        assert names(deptId=str(dept.id), roleLevel="TOP") == []

    def test_other_tenants_department_filter_is_empty(self, tenant, caller):
        _member(tenant)
        other = TenantFactory()
        dept = DepartmentFactory(tenant=other)
        _member(other, department=dept)
        assert _client(caller).get(MEMBERS, {"deptId": str(dept.id)}).json()["data"] == []

    @pytest.mark.parametrize("params", [{"deptId": "not-a-uuid"}, {"roleLevel": "BOSS"}])
    def test_invalid_filter_rejected(self, caller, params):
        assert _client(caller).get(MEMBERS, params).status_code == 400

    def test_query_count_does_not_grow(self, tenant, caller, django_assert_num_queries):
        dept = DepartmentFactory(tenant=tenant)
        client = _client(caller)
        for _ in range(20):
            _member(tenant, department=dept)
        # authenticated user, total, one page of rows
        with django_assert_num_queries(3):
            client.get(MEMBERS)


@pytest.mark.django_db
class TestRoles:
    def test_distinct_and_ordered_by_level(self, tenant, caller):
        for level, label in [
            ("EXECUTOR", "Faculty"), ("MID", "HoD"), ("TOP", "Dean"), ("EXECUTOR", "Faculty"),
            ("EXECUTOR", "Clerk"),
        ]:
            _member(tenant, role_level=level, role_label=label)

        assert _client(caller).get(ROLES).json()["data"] == [
            {"roleLevel": "TOP", "roleLabel": "Dean"},
            {"roleLevel": "MID", "roleLabel": "HoD"},
            {"roleLevel": "EXECUTOR", "roleLabel": "Clerk"},
            {"roleLevel": "EXECUTOR", "roleLabel": "Faculty"},
        ]

    def test_spelling_variants_merge_into_the_commonest(self, tenant, caller):
        for label in ("HOD", "HoD", "HoD", "hod"):
            _member(tenant, role_level="MID", role_label=label)
        assert _client(caller).get(ROLES).json()["data"] == [{"roleLevel": "MID", "roleLabel": "HoD"}]

    def test_members_without_a_label_are_left_out(self, tenant, caller):
        _member(tenant, role_label=None)
        _member(tenant, role_label="")
        assert _client(caller).get(ROLES).json()["data"] == []


@pytest.mark.django_db
class TestDepartments:
    def test_exact_response_shape_and_order(self, tenant, caller):
        head = _member(tenant, "Prof. Nair")
        mech = DepartmentFactory(tenant=tenant, name="Mechanical")
        cse = DepartmentFactory(tenant=tenant, name="CSE", head=head)
        _member(tenant, department=cse)
        _member(tenant, department=cse)

        assert _client(caller).get(DEPARTMENTS).json()["data"] == [
            {"id": str(cse.id), "name": "CSE", "headUserId": str(head.id),
             "headName": "Prof. Nair", "memberCount": 2},
            {"id": str(mech.id), "name": "Mechanical", "headUserId": None,
             "headName": None, "memberCount": 0},
        ]

    def test_query_count_does_not_grow(self, tenant, caller, django_assert_num_queries):
        for _ in range(5):
            DepartmentFactory(tenant=tenant, head=UserFactory(tenant=tenant))
        client = _client(caller)
        with django_assert_num_queries(2):
            client.get(DEPARTMENTS)
