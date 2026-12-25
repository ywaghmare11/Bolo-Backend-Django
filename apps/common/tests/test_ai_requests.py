"""What search and task extraction send to OpenAI, and what they do with each kind of reply.

Runs the real OpenAI SDK against a fake network (openai_transport in conftest.py). This
proves BOLO's side only: the replies are written by hand, so nothing here shows that
gpt-6-luna accepts these requests or how well it understands a query. All data is made up.
"""
import json
import os
import subprocess
import sys

import httpx
import jsonschema
import pytest
from django.conf import settings as django_settings
from rest_framework.test import APIClient

from apps.auth.tokens import issue_access_token
from apps.search import ai_classify
from apps.tasks import ai_extract
from apps.tasks.factories import TaskFactory
from apps.tenants.factories import TenantFactory, TenantMembershipFactory
from apps.users.factories import UserFactory

EMPTY_EXTRACTION = {"title": None, "assigneeHint": None, "dueDate": None, "priority": None}
SCHEMAS = {"search_classify": ai_classify.RESPONSE_SCHEMA, "task_extract": ai_extract.RESPONSE_SCHEMA}


def _completion(content, finish_reason="stop", **message):
    return httpx.Response(200, json={
        "id": "x", "object": "chat.completion", "created": 0, "model": "gpt-6-luna",
        "choices": [{
            "index": 0, "finish_reason": finish_reason,
            "message": {"role": "assistant", "content": content, **message},
        }],
        "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
    })


def _search_reply(**overrides):
    filters = {"status": None, "priority": None, "due": None} | overrides.pop("filters", {})
    return {
        "resolvedKeywords": ["report"], "resolvedAssigneeName": None, "entityScope": "both",
        "filters": filters, "detectedLanguage": "en", "interpretedQuery": None,
    } | overrides


def _extract_reply(**overrides):
    return {"title": None, "personName": None, "dueDate": None, "priority": None} | overrides


def _error(status, code):
    return httpx.Response(status, json={"error": {"message": "simulated", "code": code}})


def _timeout(request):
    raise httpx.ReadTimeout("simulated", request=request)


# Every way a call can fail or return something unusable, for both features.
UNUSABLE_REPLIES = {
    "http_400": lambda request: _error(400, "unsupported_parameter"),
    "http_401": lambda request: _error(401, "invalid_api_key"),
    "http_404_model_not_found": lambda request: _error(404, "model_not_found"),
    "http_429": lambda request: _error(429, "rate_limit_exceeded"),
    "http_500": lambda request: _error(500, None),
    "timeout": _timeout,
    "empty_content": lambda request: _completion(""),
    "refusal": lambda request: _completion(None, refusal="I can't help with that."),
    "cut_off_json": lambda request: _completion('{"title": "Sub', finish_reason="length"),
    "not_json": lambda request: _completion("Sure! Here is the answer."),
    "json_null": lambda request: _completion("null"),
    "json_list": lambda request: _completion('["report"]'),
    "json_text": lambda request: _completion('"report"'),
}
unusable_replies = pytest.mark.parametrize("handler", UNUSABLE_REPLIES.values(), ids=UNUSABLE_REPLIES.keys())


@pytest.fixture
def tenant():
    return TenantFactory()


@pytest.fixture
def alice(tenant):
    return UserFactory(tenant=tenant, name="Alice Rao")


@pytest.fixture
def bob(tenant):
    return UserFactory(tenant=tenant, name="Bob Iyer")


@pytest.fixture
def client(tenant, alice, settings):
    settings.OPENAI_API_KEY = "sk-fake-for-test"
    api = APIClient()
    api.cookies["token"] = issue_access_token(alice.id, tenant.id, "MID")
    return api


def _search(client, query="report"):
    return client.get("/api/v1/search/tasks/", {"q": query})


def _extract(client, text="ask Bob to submit the report"):
    return client.post("/api/v1/tasks/extract/", {"text": text}, format="json")


def _titles(resp):
    return {row["title"] for row in resp.data["data"]}


@pytest.mark.django_db
class TestRequestSentToOpenAi:
    @pytest.mark.parametrize(("call", "feature", "reply"), [
        (_search, "search_classify", _search_reply()),
        (_extract, "task_extract", _extract_reply()),
    ], ids=["search", "extract"])
    def test_request_parameters(self, client, settings, openai_transport, call, feature, reply):
        settings.AI_MAX_OUTPUT_TOKENS = 321
        requests, _ = openai_transport(lambda request: _completion(json.dumps(reply)))
        assert call(client).status_code == 200

        assert len(requests) == 1
        body = json.loads(requests[0].content)
        # The full key set, so a parameter the model may reject (max_tokens, stop, n,
        # temperature...) cannot be added unnoticed.
        assert set(body) == {
            "model", "messages", "response_format", "reasoning_effort", "max_completion_tokens",
        }
        assert body["model"] == "gpt-6-luna"
        assert body["reasoning_effort"] == "none"
        assert body["max_completion_tokens"] == 321
        assert body["response_format"] == {
            "type": "json_schema",
            "json_schema": {"name": feature, "strict": True, "schema": SCHEMAS[feature]},
        }

    def test_each_feature_uses_its_own_model_setting(self, client, settings, openai_transport):
        settings.OPENAI_SEARCH_MODEL = "search-model"
        settings.OPENAI_EXTRACT_MODEL = "extract-model"
        requests, _ = openai_transport(lambda request: _completion("{}"))
        _search(client)
        _extract(client)
        assert [json.loads(r.content)["model"] for r in requests] == ["search-model", "extract-model"]


def _objects(schema):
    if schema.get("type") == "object":
        yield schema
    for child in [*schema.get("properties", {}).values(), schema.get("items", {})]:
        if child:
            yield from _objects(child)


class TestResponseSchemas:
    @pytest.mark.parametrize("schema", SCHEMAS.values(), ids=SCHEMAS.keys())
    def test_follows_openai_strict_mode_rules(self, schema):
        jsonschema.Draft202012Validator.check_schema(schema)
        objects = list(_objects(schema))
        assert objects
        for obj in objects:
            assert obj["additionalProperties"] is False
            assert set(obj["required"]) == set(obj["properties"])

    @pytest.mark.parametrize(("feature", "reply"), [
        ("search_classify", _search_reply()),
        ("search_classify", _search_reply(resolvedAssigneeName="Bob Iyer", filters={"due": "today"})),
        ("task_extract", _extract_reply()),
        ("task_extract", _extract_reply(title="Submit report", dueDate="2026-12-31")),
    ])
    def test_accepts_the_replies_the_code_expects(self, feature, reply):
        jsonschema.validate(reply, SCHEMAS[feature])

    @pytest.mark.parametrize(("feature", "reply"), [
        ("search_classify", {"resolvedKeywords": ["report"]}),
        ("search_classify", _search_reply(entityScope="label")),
        ("search_classify", _search_reply(filters={"due": "next_year"})),
        ("search_classify", _search_reply(resolvedKeywords=[5])),
        ("task_extract", {"title": "Submit report"}),
        ("task_extract", _extract_reply(title=5)),
        ("task_extract", _extract_reply(extra="x")),
    ])
    def test_rejects_missing_and_invalid_fields(self, feature, reply):
        with pytest.raises(jsonschema.ValidationError):
            jsonschema.validate(reply, SCHEMAS[feature])


@pytest.mark.django_db
class TestUnusableRepliesFallBack:
    @unusable_replies
    def test_search_returns_keyword_results(self, client, alice, bob, openai_transport, handler):
        TaskFactory(title="Annual report", assigner=alice, assignee=bob)
        TaskFactory(title="Book a room", assigner=alice, assignee=bob)
        requests, _ = openai_transport(handler)
        resp = _search(client)
        assert resp.status_code == 200
        assert _titles(resp) == {"Annual report"}
        assert len(requests) == 1

    @unusable_replies
    def test_extract_returns_empty_fields(self, client, openai_transport, handler):
        requests, _ = openai_transport(handler)
        resp = _extract(client)
        assert resp.status_code == 200
        assert resp.data["data"] == EMPTY_EXTRACTION
        assert len(requests) == 1

    @pytest.mark.parametrize("reply", [
        {},
        {"resolvedKeywords": None, "filters": None},
        _search_reply(filters={"status": 5, "priority": ["high"], "due": 7}),
        _search_reply() | {"filters": "open"},
        _search_reply(interpretedQuery=5),
        _search_reply(resolvedAssigneeName=7),
        _search_reply(resolvedKeywords=[5]),
        _search_reply(resolvedKeywords=[" ", ""]),
        _search_reply(resolvedKeywords="report"),
    ], ids=[
        "no_fields", "null_fields", "wrong_filter_types", "text_filters", "number_interpretation",
        "number_assignee", "number_keyword", "blank_keywords", "text_keywords",
    ])
    def test_search_with_missing_or_invalid_fields_still_searches_the_typed_text(
        self, client, alice, bob, openai_transport, reply,
    ):
        """Wrong types used to crash with a 500, and a blank keyword listed every task
        the caller can see."""
        TaskFactory(title="Annual report", assigner=alice, assignee=bob)
        TaskFactory(title="Book a room", assigner=alice, assignee=bob)
        openai_transport(lambda request: _completion(json.dumps(reply)))
        resp = _search(client)
        assert resp.status_code == 200
        assert _titles(resp) == {"Annual report"}

    def test_extract_drops_only_the_invalid_fields(self, client, openai_transport):
        reply = {"title": "Submit report", "personName": 7, "dueDate": "31/12/2026", "priority": ["high"]}
        openai_transport(lambda request: _completion(json.dumps(reply)))
        assert _extract(client).data["data"] == EMPTY_EXTRACTION | {"title": "Submit report"}


@pytest.mark.django_db
class TestSyntheticSearchQueries:
    """Hand-written replies: checks the query reaches OpenAI intact and the reply is applied."""

    @pytest.fixture(autouse=True)
    def _tasks(self, tenant, alice, bob):
        bobby = UserFactory(tenant=tenant, name="Bobby Shah")
        TaskFactory(title="Annual report", assigner=alice, assignee=bob, priority="P1")
        TaskFactory(title="Budget report", assigner=alice, assignee=bobby, priority="P3")
        TaskFactory(title="Book a room", assigner=alice, assignee=bob, priority="P3")

    @pytest.mark.parametrize(("query", "reply", "expected"), [
        ("annual report", _search_reply(resolvedKeywords=["annual report"]), {"Annual report"}),
        ("वार्षिक रिपोर्ट", _search_reply(
            resolvedKeywords=["annual report"], detectedLanguage="hi", interpretedQuery="annual report",
        ), {"Annual report"}),
        ("anual reprot", _search_reply(
            resolvedKeywords=["annual report"], interpretedQuery="annual report",
        ), {"Annual report"}),
        ("urgent reports", _search_reply(filters={"priority": "urgent"}), {"Annual report"}),
        # Ambiguous: nothing certain to extract, so the plain word matches widely.
        ("report", _search_reply(), {"Annual report", "Budget report"}),
    ], ids=["english", "hindi", "misspelled", "priority", "ambiguous"])
    def test_query(self, client, openai_transport, query, reply, expected):
        jsonschema.validate(reply, ai_classify.RESPONSE_SCHEMA)
        requests, _ = openai_transport(lambda request: _completion(json.dumps(reply)))
        resp = _search(client, query)
        assert _titles(resp) == expected
        assert resp.data["interpretedQuery"] == reply["interpretedQuery"]
        user_message = json.loads(requests[0].content)["messages"][1]["content"]
        assert json.loads(user_message)["query"] == query

    def test_misspelled_person_name_is_matched_to_the_roster(self, client, tenant, bob, openai_transport):
        TenantMembershipFactory(tenant=tenant, user=bob)
        reply = _search_reply(resolvedKeywords=["Bob Iyar"], resolvedAssigneeName="Bob Iyar")
        openai_transport(lambda request: _completion(json.dumps(reply)))
        assert _titles(_search(client, "tasks for Bob Iyar")) == {"Annual report", "Book a room"}


@pytest.mark.django_db
class TestSyntheticExtraction:
    @pytest.mark.parametrize(("text", "reply", "expected"), [
        ("Ask Bob Iyer to submit the report by 31 December, urgent",
         _extract_reply(title="Submit the report", personName="Bob Iyer", dueDate="2026-12-31", priority="urgent"),
         {"title": "Submit the report", "assigneeHint": "Bob Iyer", "dueDate": "2026-12-31", "priority": "P1"}),
        ("बॉब को कल रिपोर्ट जमा करने को कहो",
         _extract_reply(title="Submit the report", personName="Bob", dueDate="2026-12-26"),
         {"title": "Submit the report", "assigneeHint": "Bob", "dueDate": "2026-12-26", "priority": None}),
        ("sumbit teh reprot", _extract_reply(title="Submit the report"),
         {"title": "Submit the report", "assigneeHint": None, "dueDate": None, "priority": None}),
        ("do that thing soon", _extract_reply(), EMPTY_EXTRACTION),
    ], ids=["english", "hindi_relative_date", "misspelled", "ambiguous"])
    def test_text(self, client, openai_transport, text, reply, expected):
        jsonschema.validate(reply, ai_extract.RESPONSE_SCHEMA)
        requests, _ = openai_transport(lambda request: _completion(json.dumps(reply)))
        assert _extract(client, text).data["data"] == expected
        system, user = json.loads(requests[0].content)["messages"]
        assert user["content"] == text
        assert "Today's date is 20" in system["content"]  # needed to resolve relative dates


class TestModelSettings:
    @staticmethod
    def _load(value):
        """Settings read the environment at import, so load them in a fresh process."""
        output = subprocess.run(
            [sys.executable, "-c",
             "from config.settings import base as s; print(repr((s.OPENAI_SEARCH_MODEL, s.OPENAI_EXTRACT_MODEL)))"],
            env=os.environ | {"OPENAI_SEARCH_MODEL": value, "OPENAI_EXTRACT_MODEL": value},
            cwd=django_settings.BASE_DIR, capture_output=True, text=True, check=True,
        ).stdout
        return output.strip()

    @pytest.mark.parametrize("value", ["", "   "], ids=["blank", "spaces"])
    def test_blank_variable_uses_the_default_model(self, value):
        assert self._load(value) == "('gpt-6-luna', 'gpt-6-luna')"

    def test_variable_overrides_the_default_model(self):
        """Also why a value set in production keeps the old model after a deploy."""
        assert self._load("other-model") == "('other-model', 'other-model')"

    def test_default_model_has_a_price(self):
        assert django_settings.DEFAULT_OPENAI_MODEL in django_settings.AI_COST_PER_1M_TOKENS_USD
