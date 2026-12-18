# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""The Continuum to Security Hub CSPM exporter, with every client stubbed (one worker, so call order is fixed)."""
import datetime as dt

import boto3
import pytest
from botocore.stub import ANY, Stubber

import continuum_to_securityhub as exporter

ACCOUNT, REGION = "111122223333", "us-east-1"
PRODUCT = f"arn:aws:securityhub:{REGION}:{ACCOUNT}:product/{ACCOUNT}/default"
# Well in the past: the watermark is min(now - OVERLAP, first pending issue), so the expected values hold only
# for issue times before the real clock.
T0, T1, T2 = (dt.datetime(2020, 12, d, tzinfo=dt.timezone.utc) for d in (1, 5, 10))
WATERMARK_T1 = "2020-12-05T00:00:00Z"


def env(env_id):
    return {"environmentId": env_id, "environmentArn": f"arn:aws:continuum:{REGION}:{ACCOUNT}:environments/{env_id}",
            "name": f"{env_id}-env", "status": "ACTIVE", "createdAt": T0}


def issue_arn(env_id, issue_id):
    return f"arn:aws:continuum:{REGION}:{ACCOUNT}:environments/{env_id}/code-issues/{issue_id}"


def summary(env_id, issue_id, updated):
    return {"issueId": issue_id, "issueArn": issue_arn(env_id, issue_id), "name": f"SQL injection {issue_id}",
            "severity": "HIGH", "status": "COMPLETED", "statusUpdatedAt": updated, "createdAt": T0,
            "updatedAt": updated}


def detail(env_id, issue_id, updated):
    return dict(summary(env_id, issue_id, updated), synopsis="Unsanitized input reaches a query.", findingIds=["f1"])


def finding(env_id, issue_id):
    """An ACTIVE finding as GetFindings returns it, with the attributes Security Hub adds."""
    return {"SchemaVersion": "2018-10-08", "Id": issue_arn(env_id, issue_id), "ProductArn": PRODUCT,
            "ProductName": "Continuum", "CompanyName": "AWS Continuum (custom export)",
            "GeneratorId": f"continuum/{env_id}", "AwsAccountId": ACCOUNT, "Region": REGION,
            "Types": ["Software and Configuration Checks/Vulnerabilities"],
            "CreatedAt": "2020-12-01T00:00:00Z", "UpdatedAt": "2020-12-01T00:00:00Z",
            "ProcessedAt": "2020-12-01T00:05:00Z",
            "Severity": {"Label": "HIGH", "Normalized": 70, "Original": "HIGH"},
            "Title": "t", "Description": "d", "RecordState": "ACTIVE", "Workflow": {"Status": "NOTIFIED"},
            "ProductFields": {"continuum/environmentId": env_id, "continuum/team": "payments",
                              "aws/securityhub/FindingId": "x"},
            "Resources": [{"Type": "Other", "Id": env(env_id)["environmentArn"], "Region": REGION}]}


class Session:
    """Stands in for boto3.session.Session, handing out the stubbed clients."""
    def __init__(self, clients):
        self.clients = clients

    def client(self, name, config=None):
        return self.clients[name]

    def get_available_services(self):
        return list(self.clients)


@pytest.fixture
def stubs(monkeypatch):
    clients = {n: boto3.client(n, region_name=REGION) for n in ("sts", "continuum", "securityhub", "ssm")}
    stubbers = {n: Stubber(c) for n, c in clients.items()}
    for s in stubbers.values():
        s.activate()
    monkeypatch.setattr(exporter.boto3.session, "Session", lambda region_name=None: Session(clients))
    monkeypatch.setattr(exporter, "WORKERS", 1)
    stubbers["sts"].add_response("get_caller_identity", {"Account": ACCOUNT})
    stubbers["ssm"].add_response("get_parameters_by_path", {"Parameters": [
        {"Name": "/continuum/registry/a1", "Value": '{"environmentId": "a1", "app": "pay", "team": "payments"}'}]})
    yield stubbers
    for s in stubbers.values():
        s.assert_no_pending_responses()


def expect_issue_fetch(continuum, env_id, issue_id, updated):
    continuum.add_response("get_code_issue", detail(env_id, issue_id, updated),
                           {"environmentId": env_id, "issueId": issue_id})
    continuum.add_response("get_code_finding", {
        "type": "CONTINUUM_CODE_VULN", "title": "t", "severity": "HIGH", "findingId": "f1",
        "findingArn": issue_arn(env_id, issue_id) + "/f1", "environmentId": env_id, "source": "continuum",
        "sourceFindingId": "s1", "reportedAt": T0, "status": "CONFIRMED", "statusUpdatedAt": T0, "createdAt": T0,
        "summary": "User input reaches a SQL query."}, {"environmentId": env_id, "findingId": "f1"})


def test_incremental_export_archives_gone_issues(stubs):
    stubs["ssm"].add_response("get_parameter", {"Parameter": {"Name": exporter.WATERMARK, "Value": WATERMARK_T1}},
                              {"Name": exporter.WATERMARK})
    stubs["continuum"].add_response("list_environments", {"items": [env("a1"), env("b1")]})
    stubs["continuum"].add_response("list_code_issues", {"items": [summary("a1", "new", T2), summary("a1", "old", T0)]},
                                    {"environmentId": "a1"})
    stubs["continuum"].add_client_error("list_code_issues", "AccessDeniedException", expected_params={"environmentId": "b1"})
    expect_issue_fetch(stubs["continuum"], "a1", "new", T2)  # "old" is before the watermark: not fetched

    imported = []
    stubs["securityhub"].add_response("batch_import_findings", {"FailedCount": 0, "SuccessCount": 1}, {"Findings": ANY})
    stubs["securityhub"].add_response("get_findings", {"Findings": [
        finding("a1", "old"),      # still listed: stays active
        finding("a1", "gone"),     # its issue is gone: archive
        finding("b1", "unknown"),  # its environment couldn't be listed: leave alone
        finding("c1", "x"),        # its environment was deleted: archive
    ]}, {"Filters": {
        "ProductArn": [{"Value": PRODUCT, "Comparison": "EQUALS"}],
        "AwsAccountId": [{"Value": ACCOUNT, "Comparison": "EQUALS"}],
        "Region": [{"Value": REGION, "Comparison": "EQUALS"}],
        "GeneratorId": [{"Value": "continuum/", "Comparison": "PREFIX"}],
        "RecordState": [{"Value": "ACTIVE", "Comparison": "EQUALS"}]}})
    stubs["securityhub"].add_response("batch_import_findings", {"FailedCount": 0, "SuccessCount": 2}, {"Findings": ANY})
    stubs["securityhub"].client.meta.events.register(
        "provide-client-params.securityhub.BatchImportFindings", lambda params, **kw: imported.append(params["Findings"]))

    out = exporter.export(REGION)  # no put_parameter stubbed: b1 wasn't listed, so the watermark stays

    assert (out["prepared"], out["imported"], out["archived"]) == (1, 1, 2)
    assert out["environmentsNotListed"] == ["b1-env"]
    new = imported[0][0]
    assert new["Id"] == issue_arn("a1", "new") and new["RecordState"] == "ACTIVE"
    assert "Workflow" not in new  # Workflow belongs to the customer (BatchUpdateFindings)
    assert new["ProductFields"]["continuum/team"] == "payments"
    assert new["Description"] == "User input reaches a SQL query."
    assert [f["Id"] for f in imported[1]] == [issue_arn("a1", "gone"), issue_arn("c1", "x")]
    assert out["since"] == WATERMARK_T1 and out["watermark"] is None


def test_watermark_moves_past_exported_issues(stubs):
    stubs["ssm"].add_response("get_parameter", {"Parameter": {"Name": exporter.WATERMARK, "Value": WATERMARK_T1}},
                              {"Name": exporter.WATERMARK})
    stubs["continuum"].add_response("list_environments", {"items": [env("a1")]})
    stubs["continuum"].add_response("list_code_issues", {"items": [summary("a1", "new", T2)]}, {"environmentId": "a1"})
    expect_issue_fetch(stubs["continuum"], "a1", "new", T2)
    stubs["securityhub"].add_response("batch_import_findings", {"FailedCount": 0, "SuccessCount": 1}, {"Findings": ANY})
    stubs["securityhub"].add_response("get_findings", {"Findings": []})
    stubs["ssm"].add_response("put_parameter", {"Version": 2}, {
        "Name": exporter.WATERMARK, "Value": ANY, "Type": "String", "Overwrite": True})
    before = dt.datetime.now(dt.timezone.utc)
    out = exporter.export(REGION)
    after = dt.datetime.now(dt.timezone.utc)
    # Everything was exported, so the next run starts from this run's start, less the clock-skew overlap.
    mark = exporter.parse_time(out["watermark"])
    assert out["imported"] == 1 and before - exporter.OVERLAP <= mark <= after - exporter.OVERLAP


def test_status_change_counts_as_an_update(stubs):
    stubs["ssm"].add_response("get_parameter", {"Parameter": {"Name": exporter.WATERMARK, "Value": WATERMARK_T1}},
                              {"Name": exporter.WATERMARK})
    stubs["continuum"].add_response("list_environments", {"items": [env("a1")]})
    moved = dict(summary("a1", "i1", T0), statusUpdatedAt=T2)  # updatedAt is before the watermark
    stubs["continuum"].add_response("list_code_issues", {"items": [moved]}, {"environmentId": "a1"})
    expect_issue_fetch(stubs["continuum"], "a1", "i1", T0)
    stubs["securityhub"].add_response("batch_import_findings", {"FailedCount": 0, "SuccessCount": 1}, {"Findings": ANY})
    stubs["securityhub"].add_response("get_findings", {"Findings": []})
    stubs["ssm"].add_response("put_parameter", {"Version": 2}, None)
    out = exporter.export(REGION)
    assert out["imported"] == 1 and out["sample"]["UpdatedAt"] == "2020-12-10T00:00:00Z"


def test_a_boto3_without_continuum_fails_clearly(monkeypatch):
    monkeypatch.setattr(exporter.boto3.session, "Session", lambda region_name=None: Session({}))
    with pytest.raises(RuntimeError, match="has no Continuum client"):
        exporter.export(REGION)


def test_archived_finding_keeps_only_provider_attributes():
    now = dt.datetime(2020, 12, 16, tzinfo=dt.timezone.utc)
    a = exporter.archived(finding("a1", "gone"), now)
    assert a["RecordState"] == "ARCHIVED" and a["UpdatedAt"] == "2020-12-16T00:00:00Z"
    assert a["Severity"] == {"Label": "HIGH"}
    assert a["ProductFields"] == {"continuum/environmentId": "a1", "continuum/team": "payments"}
    for key in ("Workflow", "ProcessedAt", "Region"):
        assert key not in a


def stub_one_env(stubs, issues):
    stubs["ssm"].add_client_error("get_parameter", "ParameterNotFound")  # first run: export everything
    stubs["continuum"].add_response("list_environments", {"items": [env("a1")]})
    stubs["continuum"].add_response("list_code_issues", {"items": issues}, {"environmentId": "a1"})


def test_out_of_time_defers_issues_and_holds_the_watermark(stubs):
    stub_one_env(stubs, [summary("a1", "i2", T2), summary("a1", "i1", T1)])
    stubs["securityhub"].add_response("get_findings", {"Findings": []})
    stubs["ssm"].add_response("put_parameter", {"Version": 1}, {
        "Name": exporter.WATERMARK, "Value": "2020-12-04T23:59:59.999999Z", "Type": "String", "Overwrite": True})
    out = exporter.export(REGION, remaining_ms=lambda: 1000)
    assert (out["prepared"], out["deferred"], out["imported"]) == (0, 2, 0)


def test_partly_deferred_run_moves_the_watermark_up_to_the_first_deferred_issue(stubs):
    stub_one_env(stubs, [summary("a1", "i2", T2), summary("a1", "i1", T1)])
    expect_issue_fetch(stubs["continuum"], "a1", "i1", T1)  # oldest first: i1 fits, then time runs out
    stubs["securityhub"].add_response("batch_import_findings", {"FailedCount": 0, "SuccessCount": 1}, {"Findings": ANY})
    stubs["securityhub"].add_response("get_findings", {"Findings": []})
    stubs["ssm"].add_response("put_parameter", {"Version": 1}, {
        "Name": exporter.WATERMARK, "Value": "2020-12-09T23:59:59.999999Z", "Type": "String", "Overwrite": True})
    remaining = iter([600_000, 1000])
    out = exporter.export(REGION, remaining_ms=lambda: next(remaining))
    assert (out["imported"], out["deferred"]) == (1, 1)


def test_skipped_issue_holds_the_watermark_at_that_issue(stubs):
    stub_one_env(stubs, [summary("a1", "i1", T1)])
    stubs["continuum"].add_client_error("get_code_issue", "InternalServerException")
    stubs["securityhub"].add_response("get_findings", {"Findings": []})
    stubs["ssm"].add_response("put_parameter", {"Version": 1}, {
        "Name": exporter.WATERMARK, "Value": "2020-12-04T23:59:59.999999Z", "Type": "String", "Overwrite": True})
    out = exporter.export(REGION)
    assert out["skipped"] == 1


def test_max_per_env_leaves_the_watermark_alone(stubs):
    stub_one_env(stubs, [summary("a1", "i2", T2), summary("a1", "i1", T1)])
    expect_issue_fetch(stubs["continuum"], "a1", "i2", T2)  # i1 isn't exported, so the watermark mustn't pass it
    stubs["securityhub"].add_response("batch_import_findings", {"FailedCount": 0, "SuccessCount": 1}, {"Findings": ANY})
    stubs["securityhub"].add_response("get_findings", {"Findings": []})
    out = exporter.export(REGION, max_per_env=1)  # no put_parameter stubbed
    assert out["imported"] == 1 and out["watermark"] is None


def test_environment_deleted_mid_run_archives_its_findings(stubs):
    stubs["ssm"].add_client_error("get_parameter", "ParameterNotFound")
    stubs["continuum"].add_response("list_environments", {"items": [env("b1")]})
    # b1 is listed, then gone by the time its issues are listed
    stubs["continuum"].add_client_error("list_code_issues", "ResourceNotFoundException",
                                        expected_params={"environmentId": "b1"})
    stubs["securityhub"].add_response("get_findings", {"Findings": [finding("b1", "x")]})
    stubs["securityhub"].add_response("batch_import_findings", {"FailedCount": 0, "SuccessCount": 1}, {"Findings": ANY})
    stubs["ssm"].add_response("put_parameter", {"Version": 1}, None)
    out = exporter.export(REGION)
    assert out["archived"] == 1 and out["environmentsNotListed"] == []


def test_failed_import_holds_the_watermark_at_that_issue(stubs):
    stub_one_env(stubs, [summary("a1", "i1", T1)])
    expect_issue_fetch(stubs["continuum"], "a1", "i1", T1)
    stubs["securityhub"].add_response("batch_import_findings", {"FailedCount": 1, "SuccessCount": 0, "FailedFindings": [
        {"Id": issue_arn("a1", "i1"), "ErrorCode": "x", "ErrorMessage": "y"}]})
    stubs["securityhub"].add_response("get_findings", {"Findings": []})
    stubs["ssm"].add_response("put_parameter", {"Version": 1}, {
        "Name": exporter.WATERMARK, "Value": "2020-12-04T23:59:59.999999Z", "Type": "String", "Overwrite": True})
    out = exporter.export(REGION)
    assert out["failed"] == 1


def test_dry_run_imports_nothing_and_keeps_the_watermark(stubs):
    stub_one_env(stubs, [summary("a1", "i1", T1)])
    expect_issue_fetch(stubs["continuum"], "a1", "i1", T1)
    stubs["securityhub"].add_response("get_findings", {"Findings": [finding("a1", "gone")]})
    out = exporter.export(REGION, dry_run=True)
    assert (out["prepared"], out["imported"], out["toArchive"], out["archived"]) == (1, 0, 1, 0)
    assert out["watermark"] is None


def test_since_ignores_and_keeps_the_watermark(stubs):
    stubs["continuum"].add_response("list_environments", {"items": [env("a1")]})
    stubs["continuum"].add_response("list_code_issues", {"items": [summary("a1", "i1", T1)]}, {"environmentId": "a1"})
    stubs["securityhub"].add_response("get_findings", {"Findings": []})
    out = exporter.export(REGION, since="2020-12-06T00:00:00Z")  # no get_parameter or put_parameter stubbed
    assert out["prepared"] == 0 and out["watermark"] is None


def test_archive_errors_are_reported_not_raised(stubs):
    stub_one_env(stubs, [])
    stubs["securityhub"].add_client_error("get_findings", "AccessDeniedException")
    stubs["ssm"].add_response("put_parameter", {"Version": 1}, None)
    out = exporter.export(REGION)
    assert "AccessDeniedException" in out["archiveError"]
