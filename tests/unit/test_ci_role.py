# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""The app template's GitLab CI role: its trust policy, rendered from the template, and its parameter patterns."""
import json
import os
import re

import pytest
from cfnlint.decode import decode_str

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
with open(os.path.join(ROOT, "common", "continuum-app.yaml")) as f:
    TEMPLATE, _ = decode_str(f.read())
IMPORTS = {"ContinuumGitLabOidc-ProviderArn": "arn:aws:iam::111122223333:oidc-provider/gitlab.example.com/gl",
           "ContinuumGitLabOidc-Issuer": "gitlab.example.com/gl",
           "ContinuumGitLabOidc-Audience": "sts.amazonaws.com"}


def render(node, params):
    """Evaluate the intrinsics the trust policy uses (Ref, Sub, Select, Split, ImportValue) for these parameters."""
    if isinstance(node, list):
        return [render(n, params) for n in node]
    if not isinstance(node, dict):
        return node
    if "Ref" in node:
        return params[node["Ref"]]
    if "Fn::ImportValue" in node:
        return IMPORTS[node["Fn::ImportValue"]]
    if "Fn::Split" in node:
        sep, value = render(node["Fn::Split"], params)
        return value.split(sep)
    if "Fn::Select" in node:
        index, items = render(node["Fn::Select"], params)
        return items[int(index)]
    if "Fn::Sub" in node:
        text, variables = node["Fn::Sub"] if isinstance(node["Fn::Sub"], list) else (node["Fn::Sub"], {})
        values = {**params, **{k: render(v, params) for k, v in variables.items()}}
        return re.sub(r"\$\{([^}!]+)\}", lambda m: values[m.group(1)], text)
    return {k: render(v, params) for k, v in node.items()}


def trust_policy(path, refs):
    doc = TEMPLATE["Resources"]["CiRole"]["Properties"]["AssumeRolePolicyDocument"]
    return json.loads(render(doc, {"CiProjectPath": path, "CiRefs": refs}))


def allowed(param, value):
    # CloudFormation matches AllowedPattern against the whole value.
    return re.fullmatch(TEMPLATE["Parameters"][param]["AllowedPattern"], value) is not None


@pytest.mark.parametrize("refs,expected", [("main", {"main"}), ("main,release/1.x", {"main", "release/1.x"}),
                                           ("a,b,c,d,e", {"a", "b", "c", "d", "e"})])
def test_trust_policy_pins_project_branches_and_audience(refs, expected):
    (statement,) = trust_policy("grp/sub/app", refs)["Statement"]
    assert statement["Principal"] == {"Federated": IMPORTS["ContinuumGitLabOidc-ProviderArn"]}
    assert statement["Action"] == "sts:AssumeRoleWithWebIdentity"
    assert list(statement["Condition"]) == ["StringEquals"]   # never StringLike
    conditions = statement["Condition"]["StringEquals"]
    assert conditions["gitlab.example.com/gl:aud"] == "sts.amazonaws.com"
    subs = conditions["gitlab.example.com/gl:sub"]
    assert len(subs) == 5   # CiRefs repeated, first five entries
    assert set(subs) == {f"project_path:grp/sub/app:ref_type:branch:ref:{r}" for r in expected}


@pytest.mark.parametrize("value", ["grp/app", "grp/sub/app", "my.group/my_app-2"])
def test_project_path_accepts_full_paths(value):
    assert allowed("CiProjectPath", value)


@pytest.mark.parametrize("value", ["app", "grp/*", "*/app", "grp//app", "grp/app/", "/grp/app", "grp/a*", "grp/app b",
                                   "grp/-app"])
def test_project_path_rejects_wildcards_and_partial_paths(value):
    assert not allowed("CiProjectPath", value)


@pytest.mark.parametrize("value", ["main", "main,develop", "release/1.x", "a,b,c,d,e"])
def test_refs_accept_up_to_five_branches(value):
    assert allowed("CiRefs", value)


@pytest.mark.parametrize("value", ["*", "main*", "release/*", "main,", ",main", "main, develop", "a,b,c,d,e,f",
                                   "-main", "ma?n"])
def test_refs_reject_wildcards_empty_entries_and_more_than_five(value):
    assert not allowed("CiRefs", value)


def test_empty_values_are_allowed():
    assert allowed("CiProjectPath", "") and allowed("CiRefs", "")
