# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""The guardrail SCP, rendered from the org setup template: it names the baseline's roles and function exactly."""
import json
import os
import re

import pytest
from cfnlint.decode import decode_str

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def load(path):
    with open(os.path.join(ROOT, path)) as f:
        return decode_str(f.read())[0]


ORG_SETUP = load("path-b-organizations/continuum-org-setup.yaml")
BASELINE = load("path-b-organizations/continuum-baseline.yaml")
PROVIDER = load("path-a-standalone/continuum-provider.yaml")
# Organizations' maximum SCP size: 10,240 characters, and whitespace sent through the API counts. (Resource
# control policies are limited to 5,120.) https://docs.aws.amazon.com/organizations/latest/userguide/orgs_reference_limits.html
SCP_MAX = 10240
STACKSETS_ROLE = "stacksets-exec-*"   # StackSets names its execution role; the only wildcard name the SCP may use


def render(node, params, conditions):
    """Evaluate the intrinsics the SCP uses (Ref, If, Join, Split, Sub) for these parameters."""
    if isinstance(node, list):
        return [render(n, params, conditions) for n in node]
    if not isinstance(node, dict):
        return node
    if "Ref" in node:
        return params[node["Ref"]]
    if "Fn::If" in node:
        condition, yes, no = node["Fn::If"]
        return render(yes if conditions[condition] else no, params, conditions)
    if "Fn::Join" in node:
        sep, items = render(node["Fn::Join"], params, conditions)
        return sep.join(items)
    if "Fn::Split" in node:
        sep, value = render(node["Fn::Split"], params, conditions)
        return value.split(sep)
    if "Fn::Sub" in node:
        text, variables = node["Fn::Sub"] if isinstance(node["Fn::Sub"], list) else (node["Fn::Sub"], {})
        values = {**params, **{k: render(v, params, conditions) for k, v in variables.items()}}
        return re.sub(r"\$\{([^}!]+)\}", lambda m: values[m.group(1)], text)
    return {k: render(v, params, conditions) for k, v in node.items()}


def scp(regions="", invokers=""):
    """The SCP's content for these Regions and ProviderInvokerRoleArns, deployed from us-east-1."""
    params = {"Regions": regions.split(","), "ProviderInvokerRoleArns": invokers.split(","), "AWS::Region": "us-east-1"}
    conditions = {"HasRegions": bool(regions), "HasInvokerRoles": bool(invokers)}
    return render(ORG_SETUP["Resources"]["GuardrailScp"]["Properties"]["Content"], params, conditions)


def arns(policy):
    """Every role and function ARN in the policy's resources and principal conditions."""
    found = []
    for statement in policy["Statement"]:
        resources = statement["Resource"]
        found += [resources] if isinstance(resources, str) else resources
        for operator in statement.get("Condition", {}).values():
            value = operator.get("aws:PrincipalArn", [])
            found += [value] if isinstance(value, str) else value
    return [a for a in found if a != "*"]


def name(arn):
    """The role or function name in an ARN, without a function's ':*' qualifier."""
    if arn.startswith("arn:aws:iam::*:role/"):
        return arn[len("arn:aws:iam::*:role/"):]
    assert arn.startswith("arn:aws:lambda:*:*:function:"), arn
    function = arn[len("arn:aws:lambda:*:*:function:"):]
    return function[:-2] if function.endswith(":*") else function


@pytest.mark.parametrize("regions", ["", "us-east-1,us-west-2"])
def test_no_wildcard_names_apart_from_the_stacksets_role(regions):
    names = {name(a) for a in arns(scp(regions))}
    assert all("*" not in n for n in names - {STACKSETS_ROLE})


def statements(policy):
    by_sid = {statement["Sid"]: statement for statement in policy["Statement"]}
    assert len(by_sid) == len(policy["Statement"])
    return by_sid


def test_each_statement_names_the_baselines_own_roles_and_function():
    # The SCP must name exactly what the baseline creates, in every Region the StackSet deploys to.
    regions = ["us-east-1", "us-west-2"]
    props = BASELINE["Resources"]

    def roles(*names):
        return sorted(f"arn:aws:iam::*:role/{props[n]['Properties']['RoleName']['Fn::Sub']}".replace("${AWS::Region}", r)
                      for n in names for r in regions)
    function = props["ProviderFunction"]["Properties"]["FunctionName"]
    assert PROVIDER["Resources"]["ProviderFunction"]["Properties"]["FunctionName"] == function
    functions = [f"arn:aws:lambda:*:*:function:{function}", f"arn:aws:lambda:*:*:function:{function}:*"]
    s = statements(scp(",".join(regions)))
    assert sorted(s["ContinuumChangesOnlyThroughTheProvider"]["Condition"]["ArnNotLike"]["aws:PrincipalArn"]) == \
        roles("ProviderRole")
    assert sorted(s["IntegrationsOnlyThroughTheProviderOrGitHubConnector"]["Condition"]["ArnNotLike"][
        "aws:PrincipalArn"]) == roles("ProviderRole", "GitHubConnectorRole")
    assert sorted(s["ProtectTheProviderRole"]["Resource"]) == roles("ProviderRole", "GitHubConnectorRole")
    assert s["ProtectTheProviderFunction"]["Resource"] == functions
    # Only StackSets may create the roles or the function under these names, or change them.
    assert "iam:CreateRole" in s["ProtectTheProviderRole"]["Action"]
    assert "lambda:CreateFunction" in s["ProtectTheProviderFunction"]["Action"]
    for sid in ("ProtectTheProviderRole", "ProtectTheProviderFunction"):
        assert s[sid]["Condition"] == {"ArnNotLike": {"aws:PrincipalArn": f"arn:aws:iam::*:role/{STACKSETS_ROLE}"}}
    assert s["InvokeTheProviderOnlyThroughCloudFormation"]["Resource"] == functions


def test_without_regions_the_roles_are_this_regions():
    statement = statements(scp())["ContinuumChangesOnlyThroughTheProvider"]
    assert statement["Condition"]["ArnNotLike"]["aws:PrincipalArn"] == [
        "arn:aws:iam::*:role/ContinuumProviderRole-us-east-1"]


def test_documented_number_of_regions_fits():
    # The Regions parameter's description promises this many Regions, with this many invoker roles.
    description = ORG_SETUP["Parameters"]["Regions"]["Description"]
    regions, invokers = map(int, re.search(r"up to (\d+) Regions with (\d+) ", description).groups())
    regions = ",".join(f"ap-southeast-{n:02}" for n in range(regions))   # longer than any Region's name
    invokers = ",".join(f"arn:aws:iam::111122223333:role/app-pipeline-cloudformation-{n}" for n in range(invokers))
    assert len(json.dumps(scp(regions, invokers), indent=4)) <= SCP_MAX   # fits even if CloudFormation indents it
