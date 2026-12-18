#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""Export AWS Continuum issues to AWS Security Hub CSPM (ASFF) in the same account and Region.

Deploy one copy per account and Region (for example as a scheduled Lambda via StackSets). Security
Hub CSPM's delegated administrator and cross-Region aggregation then give the central security team one view.

The ASFF finding Id is the Continuum issue ARN, so re-running updates findings instead of
duplicating them. Severity is taken from the issue at export time. Workflow isn't sent: Security Hub
CSPM sets NEW on a new finding, ignores Workflow on updates from a provider, and leaves it to
customers (BatchUpdateFindings).

Findings stay RecordState ACTIVE while their issue exists. Continuum has no issue status that means
"fixed": COMPLETED means Continuum finished its workflow (a patch, if any, is ready), and FAILED means it
stopped. A finding is set to ARCHIVED when its issue, or its whole environment, is no longer listed
(deleting an environment deletes its issues).

Each run lists every issue, but fetches details only for issues updated since the watermark stored in
SSM (/continuum/exporter/watermark), WORKERS at a time. The watermark moves forward only past issues that
were exported, so a failed or unfinished issue is retried on the next run, and it doesn't move when an
environment couldn't be listed.

Every issue is exported by default; --max-per-env N (or "maxPerEnv" in the Lambda event) keeps only
the N with the highest issueId per environment (ListCodeIssues returns them in descending issueId
order). --since ISO8601 ("since") exports issues updated after that time instead of using the
watermark, and --full ("fullExport") ignores the watermark once. Runs with --since or --max-per-env
leave the watermark alone, because they don't export everything after it.

  python3 continuum_to_securityhub.py [--region us-east-1] [--max-per-env N] [--since ISO8601] [--full] [--dry-run]
Lambda: handler(event, context) with the same options in the event. It uses the Lambda runtime's boto3,
which needs to be 1.43.118 or later (the first with the Continuum client).
"""
import argparse
import datetime as dt
import json
from collections import Counter
from concurrent.futures import ThreadPoolExecutor

import boto3
from botocore.config import Config

ASFF_SEVERITY = {"CRITICAL": "CRITICAL", "HIGH": "HIGH", "MEDIUM": "MEDIUM", "LOW": "LOW"}
WATERMARK = "/continuum/exporter/watermark"
WORKERS = 8  # concurrent Continuum calls: a trade-off between run time and throttling
# Continuum throttles GetCodeIssue (TooManyRequestsException) at this concurrency. Adaptive retries (which boto3
# calls experimental) back off and also slow the shared client down, so throttling slows a run instead of
# skipping issues, as standard retries with 3 attempts did.
# Short timeouts keep one issue's two calls, with every retry, inside STOP_BEFORE_MS.
RETRIES = Config(connect_timeout=5, read_timeout=10, retries={"mode": "adaptive", "max_attempts": 5})
STOP_BEFORE_MS = 240_000  # stop fetching with this much Lambda time left, to import and save the watermark
OVERLAP = dt.timedelta(minutes=5)  # clock skew between this function and Continuum; re-exports are harmless
# Attributes this exporter sets, copied from an existing finding to archive it. Security Hub adds others
# (Region, Workflow, ProcessedAt, aws/securityhub/* product fields) that a provider mustn't send back.
ARCHIVE_KEYS = ("SchemaVersion", "Id", "ProductArn", "ProductName", "CompanyName", "GeneratorId", "AwsAccountId",
                "Types", "CreatedAt", "Title", "Description", "SourceUrl", "Remediation", "Resources")


def iso(value):
    if isinstance(value, dt.datetime):
        return value.astimezone(dt.timezone.utc).isoformat().replace("+00:00", "Z")
    return value


def console_url(region, env_id, issue_id):
    return (f"https://{region}.console.aws.amazon.com/continuum/environments/{env_id}"
            f"/code-vulnerabilities/issues/{issue_id}?region={region}")


def to_asff(issue, detail, finding_summary, env, account, region, meta=None):
    issue_id, env_id = issue["issueId"], env["environmentId"]
    url = console_url(region, env_id, issue_id)
    # The issue "summary" is the remediation summary; the vulnerability description lives on the finding.
    text = (finding_summary or detail.get("synopsis") or issue["name"]).strip()
    patch = detail.get("patchDelivery") or {}
    finding = {
        "SchemaVersion": "2018-10-08",
        "Id": issue["issueArn"],
        "ProductArn": f"arn:aws:securityhub:{region}:{account}:product/{account}/default",
        "ProductName": "Continuum",
        "CompanyName": "AWS Continuum (custom export)",
        "GeneratorId": f"continuum/{env_id}",
        "AwsAccountId": account,
        "Types": ["Software and Configuration Checks/Vulnerabilities"],
        "CreatedAt": iso(issue["createdAt"]),
        "UpdatedAt": iso(updated_at(issue)),
        "Severity": {"Label": ASFF_SEVERITY.get(issue.get("severity"), "INFORMATIONAL")},
        "Title": issue["name"][:256],
        "Description": text[:1024],
        "SourceUrl": url,
        "Remediation": {"Recommendation": {"Text": (detail.get("synopsis") or "See the Continuum issue.")[:512],
                                           "Url": url}},
        "ProductFields": {
            "continuum/environmentId": env_id,
            "continuum/environmentName": env["name"],
            "continuum/issueId": issue_id,
            "continuum/status": issue["status"],
            "continuum/phase": issue.get("phase") or "",
            "continuum/patchStatus": patch.get("status", "NONE"),
            "continuum/primaryFindingId": (detail.get("findingIds") or [""])[0],
            # App registry enrichment (written by the continuum-app stack), for team routing.
            "continuum/app": (meta or {}).get("app", "UNREGISTERED"),
            "continuum/team": (meta or {}).get("team", "UNREGISTERED"),
            "continuum/owner": (meta or {}).get("owner", ""),
            "continuum/source": (meta or {}).get("source", ""),
        },
        "Resources": [{"Type": "Other", "Id": env["environmentArn"], "Region": region,
                       "Details": {"Other": {"continuumEnvironmentName": env["name"][:1024]}}}],
        "RecordState": "ACTIVE",
    }
    return finding


def updated_at(issue):
    # The later of the two, so a status change counts as an update even if only statusUpdatedAt moved.
    # statusUpdatedAt is required in an issue summary; updatedAt is optional.
    return max(issue["statusUpdatedAt"], issue.get("updatedAt") or issue["statusUpdatedAt"])


def parse_time(value):
    t = dt.datetime.fromisoformat(value)
    return t if t.tzinfo else t.replace(tzinfo=dt.timezone.utc)


def archived(finding, now):
    """The finding to send to set an existing one to ARCHIVED: our own attributes, a newer UpdatedAt."""
    a = {k: finding[k] for k in ARCHIVE_KEYS if k in finding}
    a["Severity"] = {"Label": finding["Severity"]["Label"]}
    a["ProductFields"] = {k: v for k, v in finding.get("ProductFields", {}).items() if k.startswith("continuum/")}
    a["UpdatedAt"] = iso(now)  # Security Hub ignores an update whose UpdatedAt isn't later than the finding's
    a["RecordState"] = "ARCHIVED"
    return a


def load_registry(ssm):
    """environmentId -> {app, team, owner, source} from /continuum/registry/*; empty if absent or not allowed."""
    entries = {}
    try:
        for page in ssm.get_paginator("get_parameters_by_path").paginate(Path="/continuum/registry", Recursive=True):
            for p in page["Parameters"]:
                try:
                    e = json.loads(p["Value"])
                    entries[e["environmentId"]] = e
                except (ValueError, KeyError, TypeError) as err:  # skip only the bad entry
                    print(f"skipping malformed registry entry {p.get('Name')}: {err}")
    except Exception as e:  # registry is optional; export without enrichment
        print(f"registry unavailable: {e}")
    return entries


def read_watermark(ssm):
    try:
        return parse_time(ssm.get_parameter(Name=WATERMARK)["Parameter"]["Value"])
    except ssm.exceptions.ParameterNotFound:
        return None


def list_issues(continuum, env):
    """Every issue summary in one environment, by descending issueId; None if the environment couldn't be listed."""
    try:
        return [i for page in continuum.get_paginator("list_code_issues").paginate(environmentId=env["environmentId"])
                for i in page["items"]]
    except continuum.exceptions.ResourceNotFoundException:
        return []  # deleted since it was listed: its findings are archived
    except Exception as err:  # skip this environment, and don't archive its findings
        print(f"skipping environment {env['environmentId']}: {err!r}")
        return None


def issue_finding(continuum, env, issue, account, region, meta):
    detail = continuum.get_code_issue(environmentId=env["environmentId"], issueId=issue["issueId"])
    fsum = None
    if detail.get("findingIds"):
        try:  # the summary is optional (to_asff falls back to the synopsis), so don't fail the issue for it
            fsum = continuum.get_code_finding(environmentId=env["environmentId"],
                                              findingId=detail["findingIds"][0]).get("summary")
        except Exception as err:
            print(f"no finding summary for issue {issue['issueId']}: {err!r}")
    return to_asff(issue, detail, fsum, env, account, region, meta)


def import_findings(hub, findings):
    """BatchImportFindings in batches of 100; returns (imported, IDs that failed)."""
    imported, failed = 0, set()
    for i in range(0, len(findings), 100):
        r = hub.batch_import_findings(Findings=findings[i:i + 100])
        imported += r["SuccessCount"]
        for f in r.get("FailedFindings", []):
            print("FAILED", f)
            failed.add(f["Id"])
    return imported, failed


def stale_findings(hub, account, region, product_arn, environments, listed):
    """This account's and Region's ACTIVE Continuum findings whose issue or environment is gone."""
    env_ids = {e["environmentId"] for e in environments}
    present = {i["issueArn"] for issues in listed.values() if issues is not None for i in issues}
    filters = {
        "ProductArn": [{"Value": product_arn, "Comparison": "EQUALS"}],
        "AwsAccountId": [{"Value": account, "Comparison": "EQUALS"}],
        "Region": [{"Value": region, "Comparison": "EQUALS"}],  # an aggregation Region also sees other Regions
        "GeneratorId": [{"Value": "continuum/", "Comparison": "PREFIX"}],
        "RecordState": [{"Value": "ACTIVE", "Comparison": "EQUALS"}],
    }
    stale = []
    for page in hub.get_paginator("get_findings").paginate(Filters=filters):
        for f in page["Findings"]:
            env_id = f.get("ProductFields", {}).get("continuum/environmentId")
            if env_id not in env_ids:
                stale.append(f)  # the environment was deleted, and its issues with it
            elif listed[env_id] is not None and f["Id"] not in present:
                stale.append(f)
    return stale


def export(region, max_per_env=0, since=None, dry_run=False, full=False, remaining_ms=None):
    started = dt.datetime.now(dt.timezone.utc)
    session = boto3.session.Session(region_name=region)
    if "continuum" not in session.get_available_services():  # the runtime's boto3 varies by Region
        raise RuntimeError(f"boto3 {boto3.__version__} has no Continuum client: the exporter needs 1.43.118 or later")
    account = session.client("sts").get_caller_identity()["Account"]
    continuum = session.client("continuum", config=RETRIES)
    hub = session.client("securityhub", config=RETRIES)
    ssm = session.client("ssm")
    registry = load_registry(ssm)
    product_arn = f"arn:aws:securityhub:{region}:{account}:product/{account}/default"  # as in to_asff
    # --since and --max-per-env are one-offs: they skip issues after the watermark, so they mustn't move it.
    save_watermark = not since and not max_per_env and not dry_run
    since = parse_time(since) if since else (None if full else read_watermark(ssm))

    environments = [e for page in continuum.get_paginator("list_environments").paginate() for e in page["items"]]
    with ThreadPoolExecutor(WORKERS) as pool:
        listed = dict(zip([e["environmentId"] for e in environments],
                          pool.map(lambda e: list_issues(continuum, e), environments)))
        todo = []  # (env, issue) updated since the watermark
        for env in environments:
            issues = listed[env["environmentId"]] or []
            for issue in issues[:max_per_env] if max_per_env else issues:
                if since is None or updated_at(issue) > since:
                    todo.append((env, issue))
        # Oldest first: if the run runs out of time, what's left is newer than everything exported, so the
        # watermark still moves forward and a large backlog finishes over several runs.
        todo.sort(key=lambda item: updated_at(item[1]))

        def fetch(item):
            env, issue = item
            if remaining_ms and remaining_ms() < STOP_BEFORE_MS:
                return "deferred"  # out of time: the next run picks it up
            try:  # one bad issue mustn't stop the export of the rest
                return issue_finding(continuum, env, issue, account, region, registry.get(env["environmentId"]))
            except Exception as err:
                print(f"skipping issue {issue.get('issueId')} in {env['environmentId']}: {err!r}")
                return "skipped"

        results = list(pool.map(fetch, todo))
    done = [(env, issue, r) for (env, issue), r in zip(todo, results)]  # r: a finding, "deferred" or "skipped"
    findings = [r for _, _, r in done if isinstance(r, dict)]
    exported = Counter(env["environmentId"] for env, _, r in done if isinstance(r, dict))
    per_env = {e["name"]: exported[e["environmentId"]] for e in environments}
    unlisted = [e["name"] for e in environments if listed[e["environmentId"]] is None]

    imported, failed = (0, set()) if dry_run else import_findings(hub, findings)

    # Saved before archiving, so a slow or failed archive pass doesn't make the next run repeat this export.
    # An environment that couldn't be listed may have updates from before this run, so keep the old mark.
    watermark = None
    if save_watermark and not unlisted:
        # Next run: everything updated after the earliest issue not exported this time, or after this run started.
        pending = [updated_at(i) for _, i, r in done if not isinstance(r, dict) or r["Id"] in failed]
        mark = min([started - OVERLAP] + [t - dt.timedelta(microseconds=1) for t in pending])
        ssm.put_parameter(Name=WATERMARK, Value=iso(mark), Type="String", Overwrite=True)
        watermark = iso(mark)

    archived_count, archive_error, stale = 0, None, []
    try:  # archiving is separate from the export: a failure here mustn't lose the imported findings
        stale = stale_findings(hub, account, region, product_arn, environments, listed)
        if stale and not dry_run:
            archived_count, _ = import_findings(hub, [archived(f, started) for f in stale])
    except Exception as err:
        print(f"archiving failed: {err!r}")
        archive_error = repr(err)
    return {"account": account, "region": region, "perEnvironment": per_env,
            "environmentsNotListed": unlisted,
            "since": iso(since) if since else None, "prepared": len(findings),
            "skipped": results.count("skipped"), "deferred": results.count("deferred"),
            "imported": imported, "failed": len(failed), "toArchive": len(stale), "archived": archived_count,
            "archiveError": archive_error, "watermark": watermark, "dryRun": dry_run,
            "sample": findings[0] if findings else None}


def handler(event, context):
    event = event or {}
    return export(event.get("region") or boto3.session.Session().region_name,
                  int(event.get("maxPerEnv", 0)), event.get("since"), bool(event.get("dryRun", False)),
                  bool(event.get("fullExport", False)), context.get_remaining_time_in_millis if context else None)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--region", default="us-east-1")
    ap.add_argument("--max-per-env", type=int, default=0, help="0 = no limit")
    ap.add_argument("--since", help="export issues updated after this ISO 8601 time; ignores the watermark")
    ap.add_argument("--full", action="store_true", help="ignore the watermark once")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()
    out = export(a.region, a.max_per_env, a.since, a.dry_run, a.full)
    sample = out.pop("sample")
    print(json.dumps(out, indent=2))
    if sample:
        print("sample finding:", json.dumps(sample, indent=2, default=str)[:2500])
