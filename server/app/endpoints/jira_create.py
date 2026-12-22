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
"""Handler for creating a jira project"""

if not __debug__:
    raise RuntimeError("This code requires assert statements to be enabled")

from ..lib import email, log, config, jira
import asfquart
import asfquart.auth
import asfquart.session
import quart
import re

RE_VALID_PROJECT_KEY = re.compile(r"^[A-Z0-9]+$")


@asfquart.APP.route(
    "/api/jira-project-create",
    methods=[
        "POST",  # Create a new jira project
    ],
)
@asfquart.auth.require
async def process_jira_space_create():
    form_data = await asfquart.utils.formdata()
    session = await asfquart.session.read()
    # Create a new jira project

    project_key = form_data.get("project_key")
    project_name = form_data.get("project_name")
    project_lead = form_data.get("project_lead")
    ldap_project = form_data.get("ldap_project")
    issue_scheme = form_data.get("issue_scheme")
    workflow_scheme = form_data.get("workflow_scheme")
    homepage_url = form_data.get("homepage_url")
    description = form_data.get("description")

    try:
        assert (session.committees or session.isRoot), "Only members of a (P)PMC may create jira projects"
        assert isinstance(project_key, str) and RE_VALID_PROJECT_KEY.match(project_key), "Invalid project key specified"
        assert isinstance(project_name, str) and project_name, "Please specify a title for the new Jira project"
        assert isinstance(description, str) and description, "Please write a short description of this new project"
        assert isinstance(project_lead, str) and project_lead, "Please specify a project lead for this project"
        assert (
            ldap_project in config.projects
        ), "Please specify a valid, current apache project to assign this Jira project to"
        if not session.isRoot:
            assert ldap_project in session.committees, "You can only create a Jira project for an Apache project you are on the PMC of"
        assert isinstance(issue_scheme, str) and issue_scheme, "Please specify a valid issue scheme this project"
        assert (
            isinstance(workflow_scheme, str) and workflow_scheme
        ), "Please specify a valid workflow scheme for this project"
        assert isinstance(homepage_url, str) and homepage_url, "Please specify a homepage URL for this project"

        # Make sure project lead exists in Jira
        assert await jira.user_exists(project_lead), "Could not find the specified project lead ID in Jira"

        # Set up the new project
        await jira.create_project(
            key=project_key,
            name=project_name,
            description=description,
            lead=project_lead,
            url=homepage_url,
            issue_type_scheme=issue_scheme,
            workflow_scheme=workflow_scheme,
            # Standard access: admin for PMC, read/write for committers
            role_groups={"administrators": f"{ldap_project}-pmc", "committers": ldap_project},
        )

    except (AssertionError, jira.JiraError) as e:
        return {"success": False, "message": str(e)}

    # Notify
    await log.slack(f"A new Jira project, `{project_key}`, has been created as requested by {session.uid}@apache.org.")

    project_email = email.project_to_private(ldap_project)
    email.from_template(
        "jira_project_created.txt",
        recipient=("private@infra.apache.org", project_email, f"{session.uid}@apache.org"),
        variables={
            "project_key": project_key,
            "ldap_project": ldap_project,
            "requester": session.uid,
        },
    )

    # All done for now
    return {
        "success": True,
        "message": "Jira project created",
    }

@asfquart.APP.route(
    "/api/jira-project-schemes",
    methods=[
        "GET",  # List valid schemes
    ],
)
@asfquart.auth.require
async def list_schemes():
    """Lists current valid schemes for Jira"""
    try:
        scheme_dict = {"workflow": [scheme["name"] for scheme in await jira.workflow_schemes()]}
    except jira.JiraError:  # The form has working defaults, so it is still usable without the list
        scheme_dict = {}
    return quart.jsonify(scheme_dict)
