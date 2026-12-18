# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""The custom resource provider, with Continuum, Secrets Manager and IAM stubbed and the response PUT captured."""
import datetime as dt
import json

import pytest
from botocore.stub import ANY, Stubber

import handler

ENV_ID = "e1"
ENV_ARN = f"arn:aws:continuum:us-east-1:111122223333:environments/{ENV_ID}"
STACK_ID = "arn:aws:cloudformation:us-east-1:111122223333:stack/app/guid"
NOW = dt.datetime(2026, 12, 1, tzinfo=dt.timezone.utc)
ENVIRONMENT = {"environmentId": ENV_ID, "environmentArn": ENV_ARN, "name": "app-env", "status": "ACTIVE",
               "statusUpdatedAt": NOW, "createdAt": NOW, "updatedAt": NOW, "configuration": {"codeConfiguration": {}}}
UPDATED = {k: v for k, v in ENVIRONMENT.items() if k != "updatedAt"}  # UpdateEnvironment's output has no updatedAt


@pytest.fixture
def responses(monkeypatch):
    """Bodies the handler PUTs to the CloudFormation response URL."""
    sent = []
    monkeypatch.setattr(handler.urllib.request, "urlopen", lambda req, timeout: sent.append(json.loads(req.data)))
    monkeypatch.setattr(handler.time, "sleep", lambda s: None)
    return sent


@pytest.fixture
def continuum():
    with Stubber(handler.continuum) as stub:
        yield stub
        stub.assert_no_pending_responses()


@pytest.fixture
def cloudformation():
    with Stubber(handler.cloudformation) as stub:
        yield stub
        stub.assert_no_pending_responses()


def stack_status(cloudformation, status):
    cloudformation.add_response("describe_stacks", {"Stacks": [
        {"StackName": "app", "StackId": STACK_ID, "CreationTime": NOW, "StackStatus": status}]}, {"StackName": STACK_ID})


def event(request, rtype="Custom::ContinuumEnvironment", props=None, old=None, physical_id=None):
    e = {"RequestType": request, "ResourceType": rtype, "RequestId": "req-1",
         "StackId": STACK_ID,
         "LogicalResourceId": "Environment", "ResponseURL": "https://example.com/response",
         "ResourceProperties": props or {}}
    if old is not None:
        e["OldResourceProperties"] = old
    if physical_id:
        e["PhysicalResourceId"] = physical_id
    return e


ENV_PROPS = {"Name": "app-env", "ScanFrequency": "P1D", "PatchCreationPolicy": "ENABLED",
             "S3Sources": [{"IntegrationId": "i-1", "CodePrefix": "app/code/", "ContextPrefix": "app/context/"}]}


def test_create_environment_sends_sources_and_policy(continuum, responses):
    continuum.add_response("create_environment", {
        "environmentId": ENV_ID, "environmentArn": ENV_ARN, "status": "ACTIVE", "createdAt": NOW,
    }, {"name": "app-env", "configuration": {"codeConfiguration": {
        "environmentConfiguration": {"scanFrequency": "P1D", "patchCreationPolicy": "ENABLED"},
        "sourceConfiguration": {"s3Sources": [
            {"integrationId": "i-1", "codePrefix": "app/code/", "contextPrefix": "app/context/"}]}}}})
    handler.handler(event("Create", props=ENV_PROPS), None)
    assert responses[0]["Status"] == "SUCCESS"
    assert responses[0]["PhysicalResourceId"] == ENV_ID
    assert responses[0]["Data"] == {"Id": ENV_ID, "Arn": ENV_ARN}


def test_nested_gitlab_repository_is_passed_through(continuum, responses):
    props = {"Name": "app-env", "RepositorySources": [
        {"IntegrationId": "gl-1", "Repository": "acme/platform/payments", "DefaultBranch": "main"}]}
    continuum.add_response("create_environment", {
        "environmentId": ENV_ID, "environmentArn": ENV_ARN, "status": "ACTIVE", "createdAt": NOW,
    }, {"name": "app-env", "configuration": {"codeConfiguration": {"sourceConfiguration": {"repositorySources": [
        {"integrationId": "gl-1", "repository": "acme/platform/payments", "defaultBranch": "main"}]}}}})
    handler.handler(event("Create", props=props), None)
    assert responses[0]["Status"] == "SUCCESS"


def test_update_from_a_stack_that_sent_tags_makes_no_tag_calls(continuum, responses):
    # Stacks from an earlier version of the sample sent Tags. The service doesn't store environment tags, and
    # TagResource rejects environment ARNs, so an update must not try to change them.
    old = dict(ENV_PROPS, Tags={"app": "app", "team": "orders"})
    continuum.add_response("update_environment", UPDATED, {"environmentId": ENV_ID, "configuration": {
        "codeConfiguration": {"environmentConfiguration": {"scanFrequency": "P1D", "patchCreationPolicy": "ENABLED"}}}})
    continuum.add_response("get_environment", ENVIRONMENT, {"environmentId": ENV_ID})
    handler.handler(event("Update", props=ENV_PROPS, old=old, physical_id=ENV_ID), None)
    assert responses[0]["Status"] == "SUCCESS"


def test_delete_disassociates_collectors_then_deletes(continuum, responses):
    collector = "arn:aws:continuum:us-east-1:111122223333:collectors/c1"
    continuum.add_response("list_associated_collectors", {"associatedCollectors": [{"collectorId": "c1", "collectorArn": collector}]},
                           {"environmentId": ENV_ID})
    continuum.add_response("disassociate_collector", {}, {"environmentId": ENV_ID, "collectorArn": collector})
    continuum.add_response("delete_environment", {}, {"environmentId": ENV_ID})
    handler.handler(event("Delete", props=ENV_PROPS, physical_id=ENV_ID), None)
    assert responses[0]["Status"] == "SUCCESS"


def test_delete_after_failed_create_calls_nothing(continuum, responses):
    handler.handler(event("Delete", props=ENV_PROPS, physical_id="req-1"), None)  # RequestId as physical ID
    assert responses[0]["Status"] == "SUCCESS"


def test_delete_of_an_environment_already_gone_succeeds(continuum, responses):
    continuum.add_client_error("list_associated_collectors", "ResourceNotFoundException")
    handler.handler(event("Delete", props=ENV_PROPS, physical_id=ENV_ID), None)
    assert responses[0]["Status"] == "SUCCESS"


def test_service_error_is_reported_as_failed(continuum, responses):
    continuum.add_client_error("create_environment", "ValidationException", "repository is public")
    handler.handler(event("Create", props=ENV_PROPS), None)
    assert responses[0]["Status"] == "FAILED"
    assert "repository is public" in responses[0]["Reason"]
    assert responses[0]["PhysicalResourceId"] == "req-1"


def test_gitlab_integration_reads_token_and_retries_internal_errors(continuum, responses):
    props = {"Provider": "GITLAB", "Name": "gitlab-acme", "InstanceUrl": "https://gitlab.example.com",
             "TargetType": "GROUP", "TargetPath": "acme/platform",
             "AccessTokenSecretArn": "arn:aws:secretsmanager:us-east-1:111122223333:secret:continuum/gitlab/acme"}
    gitlab = {"gitlab": {"instanceUrl": "https://gitlab.example.com", "targetType": "GROUP",
                         "targetPath": "acme/platform", "accessToken": "test-token"}}
    with Stubber(handler.secrets) as secrets:
        secrets.add_response("get_secret_value", {"SecretString": "test-token\n"},
                             {"SecretId": props["AccessTokenSecretArn"]})
        continuum.add_client_error("create_integration", "InternalServerException")
        continuum.add_response("create_integration", {
            "integrationId": "gl-1", "integrationArn": "arn:aws:continuum:us-east-1:111122223333:integrations/gl-1",
            "createdAt": NOW}, {"name": "gitlab-acme", "providerConfiguration": gitlab, "clientToken": ANY})
        handler.handler(event("Create", rtype="Custom::ContinuumIntegration", props=props), None)
    assert responses[0]["Status"] == "SUCCESS"
    assert responses[0]["PhysicalResourceId"] == "gl-1"


def test_gitlab_validation_error_fails_without_retrying(continuum, responses):
    props = {"Provider": "GITLAB", "Name": "gitlab-acme", "TargetType": "GROUP", "TargetPath": "acme",
             "AccessTokenSecretArn": "arn:aws:secretsmanager:us-east-1:111122223333:secret:continuum/gitlab/acme"}
    with Stubber(handler.secrets) as secrets:
        secrets.add_response("get_secret_value", {"SecretString": "bad-token"}, {"SecretId": props["AccessTokenSecretArn"]})
        continuum.add_client_error("create_integration", "ValidationException", "Could not connect to GitLab")
        handler.handler(event("Create", rtype="Custom::ContinuumIntegration", props=props), None)
    assert responses[0]["Status"] == "FAILED"
    assert "Could not connect to GitLab" in responses[0]["Reason"]


def test_s3_integration_update_waits_for_a_replaced_role(continuum, responses):
    old = {"Name": "app-integration", "Bucket": "code", "RoleArn": "arn:aws:iam::111122223333:role/old",
           "ExternalId": "stack-guid"}
    new = dict(old, RoleArn="arn:aws:iam::111122223333:role/new")
    s3 = {"s3": {"roleArn": new["RoleArn"], "externalId": "stack-guid"}}
    continuum.add_client_error("update_integration", "AccessDeniedException", expected_params={
        "integrationId": "i-1", "providerConfiguration": s3})
    integration = {"integrationId": "i-1", "integrationArn": "arn:aws:continuum:us-east-1:111122223333:integrations/i-1",
                   "name": "app-integration", "integrationType": "S3", "createdAt": NOW, "updatedAt": NOW,
                   "providerDetails": {"s3": {"bucket": "code", "roleArn": new["RoleArn"]}}}
    continuum.add_response("update_integration", integration, {"integrationId": "i-1", "providerConfiguration": s3})
    continuum.add_response("get_integration", integration, {"integrationId": "i-1"})
    handler.handler(event("Update", rtype="Custom::ContinuumIntegration", props=new, old=old, physical_id="i-1"), None)
    assert responses[0]["Status"] == "SUCCESS"
    assert responses[0]["PhysicalResourceId"] == "i-1"


S3_OLD = {"Name": "app-integration", "Bucket": "code", "RoleArn": "arn:aws:iam::111122223333:role/r", "ExternalId": "stack-guid"}


def s3_integration(iid, name, bucket):
    return {"integrationId": iid, "integrationArn": f"arn:aws:continuum:us-east-1:111122223333:integrations/{iid}",
            "name": name, "integrationType": "S3", "createdAt": NOW, "updatedAt": NOW,
            "providerDetails": {"s3": {"bucket": bucket, "roleArn": S3_OLD["RoleArn"]}}}


def test_new_bucket_replaces_the_integration_under_a_unique_name(continuum, cloudformation, responses):
    # The old integration keeps its name until CloudFormation deletes it, and names are unique in an account.
    new = dict(S3_OLD, Bucket="code2")
    e = event("Update", rtype="Custom::ContinuumIntegration", props=new, old=S3_OLD, physical_id="i-1")
    stack_status(cloudformation, "UPDATE_IN_PROGRESS")
    continuum.add_response("create_integration", {
        "integrationId": "i-2", "integrationArn": "arn:aws:continuum:us-east-1:111122223333:integrations/i-2",
        "createdAt": NOW}, {"name": f"app-integration-{handler.token(e)[:8]}", "clientToken": ANY,
                            "providerConfiguration": {"s3": {"bucket": "code2", "roleArn": S3_OLD["RoleArn"],
                                                             "externalId": "stack-guid"}}})
    handler.handler(e, None)
    assert responses[0]["Status"] == "SUCCESS"
    assert responses[0]["PhysicalResourceId"] == "i-2"


def test_rollback_of_a_failed_replacement_keeps_the_integration(continuum, cloudformation, responses):
    # The update to code2 failed, so i-1 still reads from code: the rollback must not create another one.
    failed = dict(S3_OLD, Bucket="code2")
    continuum.add_response("get_integration", s3_integration("i-1", "app-integration", "code"), {"integrationId": "i-1"})
    stack_status(cloudformation, "UPDATE_ROLLBACK_IN_PROGRESS")
    handler.handler(event("Update", rtype="Custom::ContinuumIntegration", props=S3_OLD, old=failed,
                          physical_id="i-1"), None)
    assert responses[0]["Status"] == "SUCCESS"
    assert responses[0]["PhysicalResourceId"] == "i-1"


GITLAB_OLD = {"Provider": "GITLAB", "Name": "gitlab-acme", "InstanceUrl": "https://gitlab.com", "TargetType": "GROUP",
              "TargetPath": "acme", "AccessTokenSecretArn": "arn:aws:secretsmanager:us-east-1:111122223333:secret:continuum/a"}
GITLAB_CURRENT = {"integrationId": "gl-1", "integrationArn": "arn:aws:continuum:us-east-1:111122223333:integrations/gl-1",
                  "name": "gitlab-acme", "integrationType": "GITLAB", "createdAt": NOW, "updatedAt": NOW,
                  "providerDetails": {"gitlab": {"instanceUrl": "https://gitlab.com", "targetType": "GROUP",
                                                 "targetPath": "acme", "tokenRotation": "MANUAL"}}}


def test_new_gitlab_token_secret_always_replaces_the_integration(continuum, cloudformation, responses):
    old = GITLAB_OLD
    new = dict(old, AccessTokenSecretArn="arn:aws:secretsmanager:us-east-1:111122223333:secret:continuum/b")
    with Stubber(handler.secrets) as secrets:
        secrets.add_response("get_secret_value", {"SecretString": "new-token"}, {"SecretId": new["AccessTokenSecretArn"]})
        stack_status(cloudformation, "UPDATE_IN_PROGRESS")
        continuum.add_response("create_integration", {
            "integrationId": "gl-2", "integrationArn": "arn:aws:continuum:us-east-1:111122223333:integrations/gl-2",
            "createdAt": NOW}, {"name": ANY, "clientToken": ANY, "providerConfiguration": ANY})
        handler.handler(event("Update", rtype="Custom::ContinuumIntegration", props=new, old=old,
                              physical_id="gl-1"), None)
    assert responses[0]["PhysicalResourceId"] == "gl-2"


def test_rollback_of_a_failed_gitlab_token_change_keeps_the_integration(continuum, cloudformation, responses):
    # The new token was rejected, so gl-1 still has the old one. Its token can't be read back, so only the
    # stack status says this is a rollback; a new integration here would replace the one the environment uses.
    failed = dict(GITLAB_OLD, AccessTokenSecretArn="arn:aws:secretsmanager:us-east-1:111122223333:secret:continuum/b")
    continuum.add_response("get_integration", GITLAB_CURRENT, {"integrationId": "gl-1"})
    stack_status(cloudformation, "UPDATE_ROLLBACK_IN_PROGRESS")
    handler.handler(event("Update", rtype="Custom::ContinuumIntegration", props=GITLAB_OLD, old=failed,
                          physical_id="gl-1"), None)
    assert responses[0]["Status"] == "SUCCESS"
    assert responses[0]["PhysicalResourceId"] == "gl-1"


def test_client_tokens_differ_per_attempt_and_repeat_per_request():
    e = event("Create")
    assert handler.token(e, "0") == handler.token(dict(e), "0")
    assert handler.token(e, "0") != handler.token(e, "1")
    assert len(handler.token(e, "0")) <= 64


def test_existing_collector_is_adopted_and_never_deleted(continuum, responses):
    collector = {"collectorId": "c1", "collectorArn": "arn:aws:continuum:us-east-1:111122223333:collectors/c1",
                 "status": "ACTIVE", "type": "AWS_COLLECTOR", "createdAt": NOW}
    continuum.add_client_error("create_collector", "ServiceQuotaExceededException")
    continuum.add_response("list_collectors", {"items": [collector]})
    handler.handler(event("Create", rtype="Custom::ContinuumCollector"), None)
    assert responses[0]["PhysicalResourceId"] == "existing:c1"
    handler.handler(event("Delete", rtype="Custom::ContinuumCollector", physical_id="existing:c1"), None)
    assert [r["Status"] for r in responses] == ["SUCCESS", "SUCCESS"]  # no delete_collector call was stubbed


OIDC_URL = "https://gitlab.example.com"
OIDC_ARN = "arn:aws:iam::111122223333:oidc-provider/gitlab.example.com"
OIDC_PROPS = {"Url": OIDC_URL, "Audience": "sts.amazonaws.com"}
OIDC = "Custom::ContinuumGitLabOidcProvider"
OWNER = [{"Key": "continuum-stack-id", "Value": STACK_ID}]


@pytest.fixture
def iam():
    with Stubber(handler.iam) as stub:
        yield stub
        stub.assert_no_pending_responses()


def owned(iam, arn=OIDC_ARN):
    iam.add_response("get_open_id_connect_provider", {"Url": arn.split("/", 1)[1], "ClientIDList": ["x"],
                                                      "Tags": OWNER}, {"OpenIDConnectProviderArn": arn})


def test_oidc_provider_is_created_and_deleted(iam, responses):
    iam.add_response("create_open_id_connect_provider", {"OpenIDConnectProviderArn": OIDC_ARN}, {
        "Url": OIDC_URL, "ClientIDList": ["sts.amazonaws.com"], "ThumbprintList": ["a" * 40], "Tags": OWNER})
    handler.handler(event("Create", rtype=OIDC, props=dict(OIDC_PROPS, Thumbprints=["a" * 40])), None)
    assert responses[0]["PhysicalResourceId"] == OIDC_ARN and responses[0]["Data"] == {"Arn": OIDC_ARN}
    owned(iam)
    iam.add_response("delete_open_id_connect_provider", {}, {"OpenIDConnectProviderArn": OIDC_ARN})
    handler.handler(event("Delete", rtype=OIDC, props=OIDC_PROPS, physical_id=OIDC_ARN), None)
    assert [r["Status"] for r in responses] == ["SUCCESS", "SUCCESS"]


def test_existing_oidc_provider_is_adopted_and_never_deleted(iam, responses):
    iam.add_client_error("create_open_id_connect_provider", "EntityAlreadyExists")
    iam.add_response("get_open_id_connect_provider", {"Url": "gitlab.example.com",
                                                      "ClientIDList": ["other", "sts.amazonaws.com"]},
                     {"OpenIDConnectProviderArn": OIDC_ARN})
    handler.handler(event("Create", rtype=OIDC, props=OIDC_PROPS), None)
    assert responses[0]["Status"] == "SUCCESS"
    assert responses[0]["PhysicalResourceId"] == "existing:" + OIDC_ARN and responses[0]["Data"] == {"Arn": OIDC_ARN}
    handler.handler(event("Delete", rtype=OIDC, props=OIDC_PROPS, physical_id="existing:" + OIDC_ARN), None)
    assert responses[1]["Status"] == "SUCCESS"  # no delete_open_id_connect_provider call was stubbed


def test_existing_oidc_provider_without_our_audience_fails_and_is_left_alone(iam, responses):
    iam.add_client_error("create_open_id_connect_provider", "EntityAlreadyExists")
    iam.add_response("get_open_id_connect_provider", {"Url": "gitlab.example.com", "ClientIDList": ["other"]},
                     {"OpenIDConnectProviderArn": OIDC_ARN})
    handler.handler(event("Create", rtype=OIDC, props=OIDC_PROPS), None)  # no add_client_id call was stubbed
    assert responses[0]["Status"] == "FAILED"
    assert "doesn't list the audience sts.amazonaws.com" in responses[0]["Reason"]
    assert "add-client-id-to-open-id-connect-provider" in responses[0]["Reason"]


def test_adopted_oidc_provider_is_rechecked_not_changed_on_update(iam, responses):
    iam.add_response("get_open_id_connect_provider", {"Url": "gitlab.example.com", "ClientIDList": ["other"]},
                     {"OpenIDConnectProviderArn": OIDC_ARN})
    new = dict(OIDC_PROPS, Audience="other")
    handler.handler(event("Update", rtype=OIDC, props=new, old=OIDC_PROPS, physical_id="existing:" + OIDC_ARN), None)
    assert responses[0]["Status"] == "SUCCESS" and responses[0]["PhysicalResourceId"] == "existing:" + OIDC_ARN


def test_own_oidc_provider_gains_a_new_audience_on_update(iam, responses):
    owned(iam)
    iam.add_response("add_client_id_to_open_id_connect_provider", {},
                     {"OpenIDConnectProviderArn": OIDC_ARN, "ClientID": "other"})
    new = dict(OIDC_PROPS, Audience="other")
    handler.handler(event("Update", rtype=OIDC, props=new, old=OIDC_PROPS, physical_id=OIDC_ARN), None)
    assert responses[0]["Status"] == "SUCCESS" and responses[0]["PhysicalResourceId"] == OIDC_ARN


def test_oidc_provider_already_deleted_is_not_an_error(iam, responses):
    iam.add_client_error("get_open_id_connect_provider", "NoSuchEntity")
    handler.handler(event("Delete", rtype=OIDC, props=OIDC_PROPS, physical_id=OIDC_ARN), None)
    assert responses[0]["Status"] == "SUCCESS"


def test_new_oidc_url_creates_a_new_provider(iam, responses):
    new_arn = "arn:aws:iam::111122223333:oidc-provider/gitlab.example.org"
    iam.add_response("create_open_id_connect_provider", {"OpenIDConnectProviderArn": new_arn}, {
        "Url": "https://gitlab.example.org", "ClientIDList": ["sts.amazonaws.com"], "Tags": OWNER})
    new = dict(OIDC_PROPS, Url="https://gitlab.example.org")
    handler.handler(event("Update", rtype=OIDC, props=new, old=OIDC_PROPS, physical_id=OIDC_ARN), None)
    assert responses[0]["PhysicalResourceId"] == new_arn  # CloudFormation then deletes the old one


def test_existing_provider_this_stack_created_stays_owned(iam, responses):
    # A retried create, or a rollback to the old URL, finds the provider this stack made: it keeps owning it.
    iam.add_client_error("create_open_id_connect_provider", "EntityAlreadyExists")
    iam.add_response("get_open_id_connect_provider", {"Url": "gitlab.example.com", "ClientIDList": ["x"],
                                                      "Tags": OWNER}, {"OpenIDConnectProviderArn": OIDC_ARN})
    handler.handler(event("Create", rtype=OIDC, props=OIDC_PROPS), None)
    assert responses[0]["Status"] == "SUCCESS" and responses[0]["PhysicalResourceId"] == OIDC_ARN


def test_provider_url_with_a_path_gets_the_matching_arn(iam, responses):
    arn = "arn:aws:iam::111122223333:oidc-provider/git.example.com/gitlab"
    iam.add_client_error("create_open_id_connect_provider", "EntityAlreadyExists")
    iam.add_response("get_open_id_connect_provider", {"Url": "git.example.com/gitlab",
                                                      "ClientIDList": ["sts.amazonaws.com"]},
                     {"OpenIDConnectProviderArn": arn})
    handler.handler(event("Create", rtype=OIDC, props=dict(OIDC_PROPS, Url="https://git.example.com/gitlab")), None)
    assert responses[0]["PhysicalResourceId"] == "existing:" + arn


def test_adopted_provider_deleted_by_its_owner_is_recreated_on_update(iam, responses):
    iam.add_client_error("get_open_id_connect_provider", "NoSuchEntity")
    iam.add_response("create_open_id_connect_provider", {"OpenIDConnectProviderArn": OIDC_ARN}, {
        "Url": OIDC_URL, "ClientIDList": ["sts.amazonaws.com"], "Tags": OWNER})
    handler.handler(event("Update", rtype=OIDC, props=OIDC_PROPS, old=OIDC_PROPS, physical_id="existing:" + OIDC_ARN),
                    None)
    assert responses[0]["Status"] == "SUCCESS" and responses[0]["PhysicalResourceId"] == OIDC_ARN


def test_own_provider_gets_new_thumbprints_on_update(iam, responses):
    owned(iam)
    iam.add_response("update_open_id_connect_provider_thumbprint", {},
                     {"OpenIDConnectProviderArn": OIDC_ARN, "ThumbprintList": ["b" * 40]})
    new = dict(OIDC_PROPS, Thumbprints=["b" * 40])
    handler.handler(event("Update", rtype=OIDC, props=new, old=dict(OIDC_PROPS, Thumbprints=["a" * 40]),
                          physical_id=OIDC_ARN), None)
    assert responses[0]["Status"] == "SUCCESS"


def test_rollback_of_a_failed_oidc_create_leaves_a_provider_it_did_not_make(iam, responses):
    iam.add_response("get_open_id_connect_provider", {"Url": "gitlab.example.com", "ClientIDList": ["other"]},
                     {"OpenIDConnectProviderArn": OIDC_ARN})  # someone else's: no owner tag
    rollback = dict(event("Delete", rtype=OIDC, props=OIDC_PROPS, physical_id="req-1"), RequestId="req-2")
    handler.handler(rollback, None)  # no delete_open_id_connect_provider call was stubbed
    assert responses[0]["Status"] == "SUCCESS"


def test_rollback_of_a_failed_oidc_create_removes_a_provider_it_made(iam, responses):
    owned(iam)  # the create made it, but its response was lost
    iam.add_response("delete_open_id_connect_provider", {}, {"OpenIDConnectProviderArn": OIDC_ARN})
    rollback = dict(event("Delete", rtype=OIDC, props=OIDC_PROPS, physical_id="req-1"), RequestId="req-2")
    handler.handler(rollback, None)
    assert responses[0]["Status"] == "SUCCESS"


def test_own_provider_deleted_by_hand_is_recreated_on_update(iam, responses):
    iam.add_client_error("get_open_id_connect_provider", "NoSuchEntity")
    iam.add_response("create_open_id_connect_provider", {"OpenIDConnectProviderArn": OIDC_ARN}, {
        "Url": OIDC_URL, "ClientIDList": ["other"], "Tags": OWNER})
    new = dict(OIDC_PROPS, Audience="other")
    handler.handler(event("Update", rtype=OIDC, props=new, old=OIDC_PROPS, physical_id=OIDC_ARN), None)
    assert responses[0]["Status"] == "SUCCESS" and responses[0]["PhysicalResourceId"] == OIDC_ARN


def test_adopt_waits_for_a_provider_another_region_just_made(iam, responses):
    iam.add_client_error("create_open_id_connect_provider", "EntityAlreadyExists")
    iam.add_client_error("get_open_id_connect_provider", "NoSuchEntity")  # IAM is eventually consistent
    iam.add_response("get_open_id_connect_provider", {"Url": "gitlab.example.com",
                                                      "ClientIDList": ["sts.amazonaws.com"]},
                     {"OpenIDConnectProviderArn": OIDC_ARN})
    handler.handler(event("Create", rtype=OIDC, props=OIDC_PROPS), None)
    assert responses[0]["PhysicalResourceId"] == "existing:" + OIDC_ARN


@pytest.mark.parametrize("error", ["AccessDenied", "ConcurrentModification"])
def test_oidc_create_retries_policy_propagation_and_concurrent_changes(iam, responses, error):
    iam.add_client_error("create_open_id_connect_provider", error)
    iam.add_response("create_open_id_connect_provider", {"OpenIDConnectProviderArn": OIDC_ARN})
    handler.handler(event("Create", rtype=OIDC, props=OIDC_PROPS), None)
    assert responses[0]["Status"] == "SUCCESS" and responses[0]["PhysicalResourceId"] == OIDC_ARN


def test_own_provider_replaced_by_someone_elses_is_adopted_not_changed(iam, responses):
    iam.add_response("get_open_id_connect_provider", {"Url": "gitlab.example.com", "ClientIDList": ["other"]},
                     {"OpenIDConnectProviderArn": OIDC_ARN})  # recreated by someone else: no owner tag
    new = dict(OIDC_PROPS, Audience="other")
    handler.handler(event("Update", rtype=OIDC, props=new, old=OIDC_PROPS, physical_id=OIDC_ARN), None)
    assert responses[0]["PhysicalResourceId"] == "existing:" + OIDC_ARN  # no add_client_id call was stubbed


def test_delete_leaves_a_provider_without_this_stacks_tag(iam, responses):
    iam.add_response("get_open_id_connect_provider", {"Url": "gitlab.example.com", "ClientIDList": ["x"]},
                     {"OpenIDConnectProviderArn": OIDC_ARN})
    handler.handler(event("Delete", rtype=OIDC, props=OIDC_PROPS, physical_id=OIDC_ARN), None)
    assert responses[0]["Status"] == "SUCCESS"  # no delete_open_id_connect_provider call was stubbed


def test_rollback_of_a_create_denied_by_iam_succeeds(iam, responses):
    for _ in range(6):
        iam.add_client_error("get_open_id_connect_provider", "AccessDenied")
    rollback = dict(event("Delete", rtype=OIDC, props=OIDC_PROPS, physical_id="req-1"), RequestId="req-2")
    handler.handler(rollback, None)
    assert responses[0]["Status"] == "SUCCESS"


def test_delete_of_a_provider_iam_wont_show_fails(iam, responses):
    for _ in range(6):
        iam.add_client_error("get_open_id_connect_provider", "AccessDenied")
    handler.handler(event("Delete", rtype=OIDC, props=OIDC_PROPS, physical_id=OIDC_ARN), None)
    assert responses[0]["Status"] == "FAILED"  # only a failed Create's placeholder may skip it
