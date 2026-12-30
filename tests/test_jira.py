#!/usr/bin/env python3
# Licensed to the Apache Software Foundation (ASF) under one
# or more contributor license agreements.  See the NOTICE file
# distributed with this work for additional information
# regarding copyright ownership.  The ASF licenses this file
# to you under the Apache License, Version 2.0 (the
# "License"); you may not use this file except in compliance
# with the License.  You may obtain a copy of the License at
#
#   http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing,
# software distributed under the License is distributed on an
# "AS IS" BASIS, WITHOUT WARRANTIES OR CONDITIONS OF ANY
# KIND, either express or implied.  See the License for the
# specific language governing permissions and limitations
# under the License.
"""Tests for the Jira REST client and the endpoints using it, run against a fake Jira HTTP server"""

if not __debug__:
    raise RuntimeError("This code requires assert statements to be enabled")

import asyncio
import os
import pathlib
import sys
import tempfile
import urllib.parse

import aiohttp.web
import pytest
import yaml

SERVER = pathlib.Path(__file__).resolve().parent.parent / "server"


def load_app():
    """Builds the app in a scratch directory, as it reads its config and creates databases on import"""
    tmp = pathlib.Path(tempfile.mkdtemp(prefix="selfserve-jira-"))
    (tmp / "server").mkdir()
    cfg = yaml.safe_load((SERVER / "config.yaml").read_text())
    cfg["storage"] = {"queue_dir": str(tmp / "queue"), "db_dir": str(tmp / "db")}
    cfg["messaging"]["template_dir"] = str(SERVER / "email_templates")
    (tmp / "selfserve-portal.yaml").write_text(yaml.safe_dump(cfg))
    sys.path.insert(0, str(SERVER))
    cwd = os.getcwd()
    os.chdir(tmp / "server")
    try:
        import app

        application = app.main()
        application.add_background_task = lambda _task: None  # These would contact real services
        import app.endpoints
    finally:
        os.chdir(cwd)
    return application


APP = load_app()

import asfpy.messaging
from app.endpoints import jira_activate_account, jiraaccount
from app.lib import config, jira

TOKEN = "test-token"
SESSION = {"uid": "bob", "fullname": "Bob", "projects": ["httpd"], "pmcs": ["httpd"]}
PROJECT_FORM = {
    "project_key": "ABC",
    "project_name": "Apache Abc",
    "project_lead": "bob",
    "ldap_project": "httpd",
    "issue_scheme": "Apache Default Issue Type Scheme",
    "workflow_scheme": "Some workflow",
    "homepage_url": "https://abc.apache.org/",
    "description": "Testing",
}


class FakeJira:
    """Records calls as (method, path, query, payload). Set `replies` to override (status, payload)."""

    def __init__(self):
        self.calls = []
        self.replies = {
            ("GET", "user"): (200, {"name": "bob", "active": True}),
            ("POST", "user"): (201, {"name": "newuser"}),
            ("PUT", "user"): (200, {"name": "bob", "active": True}),
            ("GET", "permissionscheme"): (200, {"permissionSchemes": [{"id": 0, "name": "_Default Permission Scheme_"}]}),
            ("GET", "issuetypescheme"): (200, {"schemes": [{"id": "12", "name": "Apache Default Issue Type Scheme"}]}),
            ("POST", "project"): (201, {"id": 1, "key": "ABC"}),
            ("POST", "issuetypescheme/12/associations"): (200, None),
            ("GET", "project/ABC/role"): (
                200,
                {"Administrators": "http://j/rest/api/2/project/ABC/role/10002", "Committers": "http://j/role/10011"},
            ),
            ("POST", "project/ABC/role/10002"): (200, {}),
            ("POST", "project/ABC/role/10011"): (200, {}),
        }

    async def handle(self, request):
        path = request.path.removeprefix("/jira/rest/api/2/")
        payload = await request.json() if request.can_read_body else None
        self.calls.append((request.method, path, dict(request.query), payload))
        if request.headers.get("Authorization") != f"Bearer {TOKEN}":
            return aiohttp.web.json_response({"message": "Client must be authenticated"}, status=401)
        if path == "notificationscheme" and (request.method, path) not in self.replies:
            # Two pages, with the one we need on the last page
            start = int(request.query["startAt"])
            names = ["Other Scheme", "Empty Scheme"]
            return aiohttp.web.json_response({"values": [{"id": 30 + start, "name": names[start]}], "isLast": start == 1})
        status, data = self.replies[(request.method, path)]
        if status == 302:
            return aiohttp.web.Response(status=302, headers={"Location": "/jira/login.jsp"})
        return aiohttp.web.json_response(data, status=status)

    def writes(self):
        return [(method, path, payload) for method, path, _query, payload in self.calls if method != "GET"]


@pytest.fixture(name="fake")
def fixture_fake(monkeypatch):
    async def schemes():
        return [{"id": 77, "name": "Some workflow"}]

    async def session(token):
        return SESSION if token == "bob" else None

    async def no_slack(_message):
        pass

    fake = FakeJira()
    fake.mails = []
    monkeypatch.setattr(asfpy.messaging, "mail", lambda **kwargs: fake.mails.append(kwargs))
    monkeypatch.setattr(jira.config.jira, "token", TOKEN)
    monkeypatch.setattr(jira, "workflow_schemes", schemes)
    monkeypatch.setattr(config, "projects", ["httpd", "infra"])
    monkeypatch.setattr("app.lib.log.slack", no_slack)
    monkeypatch.setattr(APP, "token_handler", session)
    return fake


def run(fake, coroutine_function):
    """Runs a coroutine function while the fake Jira is listening"""

    async def runner():
        webapp = aiohttp.web.Application()
        webapp.router.add_route("*", "/{path:.*}", fake.handle)
        web = aiohttp.web.AppRunner(webapp)
        await web.setup()
        site = aiohttp.web.TCPSite(web, "127.0.0.1", 0)
        await site.start()
        config.jira.url = f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}/jira"
        try:
            return await coroutine_function()
        finally:
            await web.cleanup()

    return asyncio.run(runner())


def post(fake, path, form):
    """Posts a form to the portal as a PMC member, returns (status, JSON)"""

    async def request():
        body = urllib.parse.urlencode(form).encode()
        headers = {
            "Authorization": "Bearer bob",
            "Content-Type": "application/x-www-form-urlencoded",
            "Content-Length": str(len(body)),
        }
        resp = await APP.test_client().post(path, data=body, headers=headers)
        return resp.status_code, await resp.get_json()

    return run(fake, request)


# The client


def test_user_exists(fake):
    assert run(fake, lambda: jira.user_exists("bob")) is True
    assert fake.calls == [("GET", "user", {"username": "bob"}, None)]
    fake.replies[("GET", "user")] = (404, {"errorMessages": ["The user named 'bob' does not exist"]})
    assert run(fake, lambda: jira.user_exists("bob")) is False


@pytest.mark.parametrize("status", [302, 401, 403, 500])
def test_jira_trouble_is_not_reported_as_a_missing_user(fake, status):
    fake.replies[("GET", "user")] = (status, {"message": "secret detail"})
    with pytest.raises(jira.JiraError) as e:
        run(fake, lambda: jira.user_exists("bob"))
    assert str(e.value) == jira.GENERIC_ERROR


def test_rejected_token(fake, monkeypatch):
    monkeypatch.setattr(config.jira, "token", "revoked")
    with pytest.raises(jira.JiraError):
        run(fake, lambda: jira.user_exists("bob"))


def test_no_token_makes_no_calls(fake, monkeypatch):
    monkeypatch.setattr(config.jira, "token", None)
    with pytest.raises(jira.JiraError):
        run(fake, lambda: jira.user_exists("bob"))
    assert not fake.calls


def test_unreachable_jira(fake, monkeypatch):
    monkeypatch.setattr(config.jira, "url", "http://127.0.0.1:1/jira")
    with pytest.raises(jira.JiraError):
        asyncio.run(jira.user_exists("bob"))
    assert not fake.calls


def test_timeout_warns_that_the_request_may_have_worked(fake, monkeypatch):
    async def slow(_request):
        await asyncio.sleep(0.5)

    fake.handle = slow
    monkeypatch.setattr(jira, "REQUEST_TIMEOUT", 0.05)
    with pytest.raises(jira.JiraError, match="may still have gone through"):
        run(fake, lambda: jira.user_exists("bob"))


def test_personal_details_are_not_logged(fake, capsys):
    fake.replies[("POST", "user")] = (500, {})
    with pytest.raises(jira.JiraError):
        run(fake, lambda: jira.add_user("newuser", "New User", "new@example.org"))
    out = capsys.readouterr().out
    assert "POST user returned 500" in out
    assert "example.org" not in out and "New User" not in out and TOKEN not in out


def test_workflow_schemes_database_down(monkeypatch):
    monkeypatch.setattr(config.jirapsql, "yaml", {"host": "127.0.0.1", "port": 1, "user": "x", "password": "x", "dbname": "x"})
    with pytest.raises(jira.JiraError):
        asyncio.run(jira.workflow_schemes())


# Project creation


def test_create_project(fake):
    status, result = post(fake, "/api/jira-project-create", PROJECT_FORM)
    assert (status, result["success"]) == (200, True), result
    assert fake.writes() == [
        (
            "POST",
            "project",
            {
                "key": "ABC",
                "name": "Apache Abc",
                "description": "Testing",
                "lead": "bob",
                "url": "https://abc.apache.org/",
                "projectTypeKey": "software",
                "assigneeType": "UNASSIGNED",
                "permissionScheme": 0,
                "notificationScheme": 31,
                "workflowSchemeId": 77,
            },
        ),
        ("POST", "issuetypescheme/12/associations", {"idsOrKeys": ["ABC"]}),
        ("POST", "project/ABC/role/10002", {"group": ["httpd-pmc"]}),
        ("POST", "project/ABC/role/10011", {"group": ["httpd"]}),
    ]
    assert len(fake.mails) == 1


def test_create_project_unknown_lead(fake):
    fake.replies[("GET", "user")] = (404, {})
    _status, result = post(fake, "/api/jira-project-create", PROJECT_FORM)
    assert result == {"success": False, "message": "Could not find the specified project lead ID in Jira"}
    assert not fake.writes()


@pytest.mark.parametrize("field", ["issue_scheme", "workflow_scheme"])
def test_create_project_unknown_scheme_creates_nothing(fake, field):
    status, result = post(fake, "/api/jira-project-create", {**PROJECT_FORM, field: "Nope"})
    assert status == 200 and "scheme 'Nope'" in result["message"]
    assert not fake.writes()


def test_create_project_refused(fake):
    fake.replies[("POST", "project")] = (400, {"errorMessages": [], "errors": {"projectKey": "Key already in use."}})
    status, result = post(fake, "/api/jira-project-create", PROJECT_FORM)
    assert (status, result) == (200, {"success": False, "message": "Jira refused the request: Key already in use."})
    assert len(fake.writes()) == 1 and not fake.mails


def test_create_project_incomplete_setup_says_the_project_exists(fake):
    fake.replies[("POST", "project/ABC/role/10002")] = (410, {"errorMessages": ["We can't find httpd-pmc"]})
    status, result = post(fake, "/api/jira-project-create", PROJECT_FORM)
    assert status == 200 and not result["success"]
    assert "ABC was created" in result["message"] and "do not submit this request again" in result["message"]


def test_scheme_list(fake, monkeypatch):
    async def get():
        resp = await APP.test_client().get("/api/jira-project-schemes", headers={"Authorization": "Bearer bob"})
        return resp.status_code, await resp.get_json()

    async def broken():
        raise jira.JiraError("database down")

    assert run(fake, get) == (200, {"workflow": ["Some workflow"]})
    monkeypatch.setattr(jira, "workflow_schemes", broken)
    assert run(fake, get) == (200, {})


# Reactivation


def reactivate(fake):
    jira_activate_account.JIRA_REACTIVATION_QUEUE["abc"] = "bob"
    return post(fake, "/api/jira-account-activate-confirm", {"token": "abc"})


def test_reactivate(fake):
    assert reactivate(fake) == (200, {"success": True, "activated": True})
    assert fake.calls == [("PUT", "user", {"username": "bob"}, {"active": True})]


@pytest.mark.parametrize("reply", [(200, {"name": "bob", "active": False}), (401, {"message": "requires WebSudo"})])
def test_reactivate_failure(fake, reply):
    fake.replies[("PUT", "user")] = reply
    status, result = reactivate(fake)
    assert (status, result["success"], result["error"]) == (200, False, jira.GENERIC_ERROR)


# Account creation


@pytest.fixture(name="pending")
def fixture_pending():
    token = "0" * 36
    jiraaccount.JIRA_DB.runc("DELETE FROM pending")
    jiraaccount.JIRA_DB.runc("DELETE FROM users")
    jiraaccount.JIRA_DB.insert(
        "pending",
        {
            "userid": "newuser",
            "token": token,
            "realname": "Néw User",
            "email": "new@example.org",
            "project": "httpd",
            "why": "bugs",
            "created": 1,
            "userip": "127.0.0.1",
            "validated": 1,
        },
    )
    return {"token": token, "action": "approve"}


def test_approve_account(fake, pending):
    status, result = post(fake, "/api/jira-account-review", pending)
    assert (status, result["success"]) == (200, True), result
    payload = {"name": "newuser", "displayName": "Néw User", "emailAddress": "new@example.org"}
    assert fake.writes() == [("POST", "user", payload)]
    assert jiraaccount.JIRA_DB.fetchone("users", userid="newuser")
    assert not jiraaccount.JIRA_DB.fetchone("pending", token=pending["token"])
    assert len(fake.mails) == 2


def test_approve_account_refused_keeps_the_request(fake, pending):
    fake.replies[("POST", "user")] = (400, {"errors": {"username": "A user with that username already exists."}})
    status, result = post(fake, "/api/jira-account-review", pending)
    assert status == 200 and not result["success"]
    assert "already exists" in result["message"]
    assert jiraaccount.JIRA_DB.fetchone("pending", token=pending["token"])
    assert not fake.mails


def test_pending_request_messages():
    jiraaccount.check_pending_request(None, "pending")
    with pytest.raises(AssertionError, match="pending"):
        jiraaccount.check_pending_request({"denied_ts": 0}, "pending")
    with pytest.raises(AssertionError, match="denied.*24 hours"):
        jiraaccount.check_pending_request({"denied_ts": 123}, "pending")
