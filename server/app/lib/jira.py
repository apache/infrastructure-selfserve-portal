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
"""Selfserve Portal for the Apache Software Foundation"""
"""Minimal Jira client: REST with a personal access token, plus read-only scheme lookups in PostgreSQL"""

if not __debug__:
    raise RuntimeError("This code requires assert statements to be enabled")

import asyncio
import typing

import aiohttp
import psycopg

from . import config

# Creating a project can be slow. This matches the proxy timeout in front of Jira.
REQUEST_TIMEOUT = 120
GENERIC_ERROR = "Jira could not complete the request due to an internal server error. Please contact infrastructure."

NOTIFICATION_SCHEME = "Empty Scheme"
PERMISSION_SCHEME = "_Default Permission Scheme_"


class JiraError(Exception):
    """A Jira operation failed. str(e) is safe to show to users, details go to the journal."""


async def _call(method: str, path: str, ok: tuple = (200,), params=None, payload=None) -> tuple[int, typing.Any]:
    """Calls the Jira REST API, returning (status, decoded JSON).
    Any status not listed in `ok` raises a JiraError."""
    if not config.jira.token:
        print("Jira REST API call attempted, but jira.token is not set in the configuration")
        raise JiraError(GENERIC_ERROR)
    what = f"{method} {path}"  # No params or payload, they can hold personal information
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=REQUEST_TIMEOUT)) as client:
            async with client.request(
                method,
                f"{config.jira.url}/rest/api/2/{path}",
                params=params,
                json=payload,
                headers={"Authorization": f"Bearer {config.jira.token}", "Accept": "application/json"},
                allow_redirects=False,  # Jira redirects to its login page when it dislikes us, that is not a success
            ) as resp:
                status = resp.status
                try:
                    data = await resp.json(content_type=None)
                except ValueError:  # Not JSON
                    data = None
    except asyncio.TimeoutError as e:
        print(f"Jira: {what} timed out")
        raise JiraError(
            "Jira took too long to respond. The request may still have gone through, please check in Jira before trying again."
        ) from e
    except aiohttp.ClientError as e:
        print(f"Jira: {what} failed: {type(e).__name__}")
        raise JiraError(GENERIC_ERROR) from e
    if status in ok:
        return status, data

    errors = _error_messages(data)
    print(f"Jira: {what} returned {status}: {errors}")
    if status in (400, 409) and errors:  # Our input was refused, so let the user know why
        raise JiraError(f"Jira refused the request: {' '.join(errors)}")
    raise JiraError(GENERIC_ERROR)


def _error_messages(data) -> list[str]:
    """Extracts the error messages from a Jira error response"""
    if not isinstance(data, dict):
        return []
    errors = list(data.get("errorMessages") or []) + list((data.get("errors") or {}).values())
    if data.get("message"):
        errors.append(data["message"])
    return [str(x) for x in errors]


async def user_exists(username: str) -> bool:
    """Checks if a user exists. Raises JiraError if Jira cannot tell us."""
    status, _data = await _call("GET", "user", ok=(200, 404), params={"username": username})
    return status == 200


async def add_user(username: str, realname: str, email: str):
    """Creates a user account. Jira generates a random password for it."""
    await _call(
        "POST", "user", ok=(201,), payload={"name": username, "displayName": realname, "emailAddress": email}
    )


async def activate_user(username: str):
    """Reactivates a deactivated user account"""
    _status, data = await _call("PUT", "user", params={"username": username}, payload={"active": True})
    if not isinstance(data, dict) or data.get("active") is not True:
        print("Jira: account is still inactive after a reactivation request that Jira accepted")
        raise JiraError(GENERIC_ERROR)


def _find_scheme(kind: str, name: str, schemes: list[dict]) -> int:
    """Finds the ID of a scheme by its exact name"""
    for scheme in schemes:
        if scheme["name"] == name:
            return int(scheme["id"])
    print(f"Jira: could not find the {kind} scheme '{name}'")
    raise JiraError(f"Could not find the {kind} scheme '{name}' in Jira")


async def _notification_schemes() -> list[dict]:
    """Fetches all notification schemes (this API is paginated)"""
    schemes: list[dict] = []
    while True:
        _status, page = await _call("GET", "notificationscheme", params={"startAt": len(schemes), "maxResults": 50})
        schemes.extend(page["values"])
        if page.get("isLast", True) or not page["values"]:
            return schemes


async def workflow_schemes() -> list[dict]:
    """Fetches all workflow schemes. The REST API has no way of listing these, so ask the database."""
    try:
        async with await psycopg.AsyncConnection.connect(
            psycopg.conninfo.make_conninfo(**config.jirapsql.yaml), connect_timeout=10
        ) as conn:
            async with conn.cursor() as cur:
                await cur.execute("SELECT id, name FROM workflowscheme ORDER BY name")
                return [{"id": row[0], "name": row[1]} async for row in cur]
    except psycopg.Error as e:
        print(f"Jira: could not fetch workflow schemes from PSQL: {e}")
        raise JiraError(GENERIC_ERROR) from e


async def create_project(
    key: str,
    name: str,
    description: str,
    lead: str,
    url: str,
    issue_type_scheme: str,
    workflow_scheme: str,
    role_groups: dict[str, str],
):
    """Creates a new project and gives each group in `role_groups` (role name -> group) its project role"""
    # Look up every scheme first, so that a bad name cannot leave a half-configured project behind
    _status, permission = await _call("GET", "permissionscheme")
    _status, issue_types = await _call("GET", "issuetypescheme")
    issue_type_scheme_id = _find_scheme("issue type", issue_type_scheme, issue_types["schemes"])
    project = {
        "key": key,
        "name": name,
        "description": description,
        "lead": lead,
        "url": url,
        "projectTypeKey": "software",
        "assigneeType": "UNASSIGNED",
        "permissionScheme": _find_scheme("permission", PERMISSION_SCHEME, permission["permissionSchemes"]),
        "notificationScheme": _find_scheme("notification", NOTIFICATION_SCHEME, await _notification_schemes()),
        "workflowSchemeId": _find_scheme("workflow", workflow_scheme, await workflow_schemes()),
    }
    await _call("POST", "project", ok=(201,), payload=project)
    try:
        await _call("POST", f"issuetypescheme/{issue_type_scheme_id}/associations", payload={"idsOrKeys": [key]})
        for role, group in role_groups.items():
            await _add_group_to_role(key, role, group)
    except JiraError as e:
        raise JiraError(
            f"The Jira project {key} was created, but its setup could not be completed. "
            "Please do not submit this request again, contact infrastructure to have the project fixed."
        ) from e


async def _add_group_to_role(project_key: str, role: str, group: str):
    """Adds a group to a project role. Role names are not case-sensitive."""
    _status, roles = await _call("GET", f"project/{project_key}/role")
    for role_name, role_url in roles.items():
        if role_name.lower() == role.lower():
            role_id = int(role_url.rstrip("/").rsplit("/", 1)[-1])
            await _call("POST", f"project/{project_key}/role/{role_id}", payload={"group": [group]})
            return
    print(f"Jira: project {project_key} has no '{role}' role")
    raise JiraError(GENERIC_ERROR)
