# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""CloudFormation custom resource provider for AWS Continuum.

Resource types (set by the template's Type, e.g. Custom::ContinuumEnvironment):
  Custom::ContinuumIntegration  -> Provider S3 (default): Name, Bucket, RoleArn, ExternalId
                                   Provider GITLAB: Name, InstanceUrl, TargetType (PROJECT|GROUP), TargetPath,
                                   AccessTokenSecretArn (Secrets Manager secret holding only the token)
  Custom::ContinuumEnvironment  -> code environment. Properties: Name, S3Sources [{IntegrationId,
                                   CodePrefix, ContextPrefix}] and/or RepositorySources [{IntegrationId,
                                   Repository (GitHub owner/repo, or a GitLab project path, which can be
                                   nested), DefaultBranch}], ScanFrequency, PatchCreationPolicy. No tags: the
                                   service doesn't store tags on environments (TagResource rejects their ARNs)
  Custom::ContinuumCollector    -> the account's AWS collector. No properties. If the account already has
                                   one (one per account and Region), uses it and never deletes it
                                   (PhysicalResourceId existing:<id>).
  Custom::ContinuumCollectorAssociation -> EnvironmentId, CollectorArn, DataAccessRoleArn (a role Continuum
                                   assumes to read the collector's data for that environment)
  Custom::ContinuumGitLabOidcProvider -> the account's IAM OIDC provider for GitLab CI: Url, Audience,
                                   Thumbprints (optional). If the account already has one for Url (one per URL),
                                   uses it, never changes or deletes it, and fails unless it lists Audience
                                   (PhysicalResourceId existing:<arn>). Tags a provider it creates with
                                   continuum-stack-id, so a retried create, or a rollback to the old URL,
                                   keeps owning it, and deletes only a provider with its own tag.
Returns Data: Id, Arn (none for associations; Arn only for OIDC providers). PhysicalResourceId is the
resource's ID (environmentId|collectorArn for associations, the ARN for OIDC providers; existing:<id> when
adopted).
"""
import hashlib
import json
import time
import urllib.request

import boto3
from botocore.exceptions import ClientError

continuum = boto3.client("continuum")
secrets = boto3.client("secretsmanager")
iam = boto3.client("iam")
cloudformation = boto3.client("cloudformation")


def send(event, status, physical_id, data=None, reason=""):
    body = json.dumps({
        "Status": status,
        "Reason": (reason or "See CloudWatch Logs")[:3000],
        "PhysicalResourceId": physical_id or event.get("PhysicalResourceId") or event["RequestId"],
        "StackId": event["StackId"],
        "RequestId": event["RequestId"],
        "LogicalResourceId": event["LogicalResourceId"],
        "Data": data or {},
    }).encode()
    req = urllib.request.Request(event["ResponseURL"], data=body, method="PUT",
                                 headers={"Content-Type": "", "Content-Length": str(len(body))})
    # A lost response leaves the stack waiting for the custom resource timeout, so retry briefly.
    for attempt in range(3):
        try:
            urllib.request.urlopen(req, timeout=30)
            return
        except Exception as e:
            print(f"response PUT attempt {attempt + 1} failed: {e!r}")
            if attempt == 2:
                raise
            time.sleep(2 * (attempt + 1))


def token(event, suffix=""):
    """Deterministic idempotency token per stack/logical resource/request."""
    raw = f'{event["StackId"]}|{event["LogicalResourceId"]}|{event["RequestId"]}|{suffix}'
    return hashlib.sha256(raw.encode()).hexdigest()[:64]


def code(err):
    return err.response.get("Error", {}).get("Code", "")


def not_found(err):
    return code(err) in ("ResourceNotFoundException", "NotFoundException")


ADOPTED = "existing:"  # physical ID prefix for a resource this stack found, not created: never changed or deleted


# ---------- Integration ----------

def provider_configuration(p):
    if p.get("Provider", "S3").upper() == "GITLAB":
        token = secrets.get_secret_value(SecretId=p["AccessTokenSecretArn"])["SecretString"].strip()
        return {"gitlab": {"instanceUrl": p.get("InstanceUrl", "https://gitlab.com"), "targetType": p["TargetType"],
                           "targetPath": p["TargetPath"], "accessToken": token}}
    return {"s3": {"bucket": p["Bucket"], "roleArn": p["RoleArn"], "externalId": p["ExternalId"]}}


def integration_create(event, p, name=None):
    provider = provider_configuration(p)
    # A just-created IAM role may not be assumable yet; Continuum reports that as AccessDenied/Validation.
    for attempt in range(12):
        try:
            r = continuum.create_integration(name=name or p["Name"], providerConfiguration=provider,
                                             clientToken=token(event, str(attempt)))
            return r["integrationId"], {"Id": r["integrationId"], "Arn": r["integrationArn"]}
        except ClientError as e:
            # The service asks to retry an internal error with a new clientToken. For GitLab, a ValidationException
            # (such as a bad token) is final. Each attempt uses a fresh token.
            retry = ["InternalServerException"]
            if "s3" in provider:
                retry += ["AccessDeniedException", "ValidationException"]
            if code(e) in retry and attempt < 11:
                print(f"create_integration attempt {attempt} failed ({code(e)}); retrying with a new client token")
                time.sleep(15)
                continue
            raise


def rolling_back(event):
    """Whether CloudFormation sent this event while rolling back an update to the stack."""
    stack = cloudformation.describe_stacks(StackName=event["StackId"])["Stacks"][0]
    return stack["StackStatus"] == "UPDATE_ROLLBACK_IN_PROGRESS"


def integration_update(event, p, old):
    pid = event["PhysicalResourceId"]
    gitlab = p.get("Provider", "S3").upper() == "GITLAB"
    keys = ("Name", "Provider", "InstanceUrl", "TargetType", "TargetPath", "AccessTokenSecretArn") if gitlab else ("Name", "Bucket")
    if any(p.get(k) != old.get(k) for k in keys):
        # These can't be updated, so a new integration replaces this one. A rollback sends this only when the
        # replacement failed (after one that succeeded, CloudFormation goes back to the old ID by itself), so
        # this integration still has p's settings: keep it.
        if rolling_back(event):
            r = continuum.get_integration(integrationId=pid)
            return pid, {"Id": pid, "Arn": r["integrationArn"]}
        # Names are unique in an account, and this one exists until CloudFormation deletes it after the update.
        return integration_create(event, p, name=f'{p["Name"]}-{token(event)[:8]}')
    if gitlab:
        r = continuum.get_integration(integrationId=pid)  # GitLab integrations can't be updated; nothing changed
        return pid, {"Id": pid, "Arn": r["integrationArn"]}
    if p["RoleArn"] != old.get("RoleArn") or p["ExternalId"] != old.get("ExternalId"):
        for attempt in range(12):  # a replaced role may not be assumable yet, as in integration_create
            try:
                continuum.update_integration(integrationId=pid, providerConfiguration={
                    "s3": {"roleArn": p["RoleArn"], "externalId": p["ExternalId"]}})
                break
            except ClientError as e:
                if code(e) in ("AccessDeniedException", "ValidationException") and attempt < 11:
                    print(f"update_integration attempt {attempt} failed ({code(e)}); retrying")
                    time.sleep(15)
                    continue
                raise
    r = continuum.get_integration(integrationId=pid)
    return pid, {"Id": pid, "Arn": r["integrationArn"]}


def integration_delete(event, p):
    try:
        continuum.delete_integration(integrationId=event["PhysicalResourceId"])
    except ClientError as e:
        if not (not_found(e) or code(e) == "ValidationException"):
            raise


# ---------- Environment ----------

def env_configuration(p, include_sources=True):
    env_cfg = {}
    if p.get("ScanFrequency"):
        env_cfg["scanFrequency"] = p["ScanFrequency"]
    if p.get("PatchCreationPolicy"):
        env_cfg["patchCreationPolicy"] = p["PatchCreationPolicy"]
    code_cfg = {"environmentConfiguration": env_cfg} if env_cfg else {}
    if include_sources:
        src = {}
        if p.get("S3Sources"):
            src["s3Sources"] = [
                {"integrationId": s["IntegrationId"], "codePrefix": s.get("CodePrefix", "code/"),
                 "contextPrefix": s.get("ContextPrefix", "context/")} for s in p["S3Sources"]]
        if p.get("RepositorySources"):
            src["repositorySources"] = [
                {"integrationId": r["IntegrationId"], "repository": r["Repository"],
                 **({"defaultBranch": r["DefaultBranch"]} if r.get("DefaultBranch") else {})}
                for r in p["RepositorySources"]]
        if src:
            code_cfg["sourceConfiguration"] = src
    return {"codeConfiguration": code_cfg}


def env_create(event, p):
    # No clientToken: the public CreateEnvironment (boto3 1.45.2) doesn't take one. CloudFormation sends one Create
    # per resource, and the handler reports every failure instead of raising, so Lambda doesn't retry it. One
    # exception: a SUCCESS response that can't be sent. Lambda then retries, which can create a second environment.
    r = continuum.create_environment(name=p["Name"], configuration=env_configuration(p))
    return r["environmentId"], {"Id": r["environmentId"], "Arn": r["environmentArn"]}


def env_update(event, p, old):
    pid = event["PhysicalResourceId"]
    args = {"environmentId": pid}
    if p["Name"] != old.get("Name"):
        args["name"] = p["Name"]
    sources_changed = (p.get("S3Sources") != old.get("S3Sources")
                       or p.get("RepositorySources") != old.get("RepositorySources"))
    cfg = env_configuration(p, include_sources=sources_changed)
    if cfg["codeConfiguration"]:
        args["configuration"] = cfg
    if len(args) > 1:
        continuum.update_environment(**args)
    r = continuum.get_environment(environmentId=pid)
    return pid, {"Id": pid, "Arn": r["environmentArn"]}


def env_delete(event, p):
    pid = event["PhysicalResourceId"]
    try:
        collectors = continuum.list_associated_collectors(environmentId=pid).get("associatedCollectors", [])
    except ClientError as e:
        # Gone, or never created: a failed Create rolls back with a placeholder ID, which is a ValidationException.
        if not_found(e) or code(e) == "ValidationException":
            return
        raise
    # Collector errors fail the delete, so CloudFormation never reports success for an environment left behind.
    for c in collectors:
        continuum.disassociate_collector(environmentId=pid, collectorArn=c["collectorArn"])
    try:
        continuum.delete_environment(environmentId=pid)
    except ClientError as e:
        if not (not_found(e) or code(e) == "ValidationException"):
            raise


# ---------- Collector (one per account and Region) ----------

def collector_create(event, p):
    # Creates the collector's service-linked role and a service-linked AWS Config recorder, which runs
    # alongside any recorder the account already has.
    try:
        r = continuum.create_collector(type="AWS_COLLECTOR", clientToken=token(event))
        return r["collectorId"], {"Id": r["collectorId"], "Arn": r["collectorArn"]}
    except ClientError as e:
        if code(e) != "ServiceQuotaExceededException":
            raise
    # An account can have one collector per Region. Use the existing one, and record that this stack doesn't own it.
    existing = [c for c in continuum.list_collectors().get("items", []) if c.get("status") == "ACTIVE"]
    if len(existing) != 1:
        raise RuntimeError(f"CreateCollector hit the one-per-account quota, but found {len(existing)} active collectors")
    c = existing[0]
    print(f"Using the account's existing collector {c['collectorArn']} (it won't be deleted with this stack)")
    return ADOPTED + c["collectorId"], {"Id": c["collectorId"], "Arn": c["collectorArn"]}


def collector_update(event, p, old):
    pid = event["PhysicalResourceId"]  # nothing to update: AWS collectors have no settings
    cid = pid[len(ADOPTED):] if pid.startswith(ADOPTED) else pid
    return pid, {"Id": cid, "Arn": continuum.get_collector(collectorId=cid)["collectorArn"]}


def collector_delete(event, p):
    if event["PhysicalResourceId"].startswith(ADOPTED):
        print("Leaving the existing collector in place: this stack didn't create it")
        return
    try:
        continuum.delete_collector(collectorId=event["PhysicalResourceId"])
    except ClientError as e:
        if not (not_found(e) or code(e) == "ValidationException"):
            raise


# ---------- Collector association (environment <- collector) ----------

def association_create(event, p):
    # A just-created data-access role may not be assumable yet; Continuum reports that as AccessDenied/Validation.
    for attempt in range(12):
        try:
            continuum.associate_collector(environmentId=p["EnvironmentId"], collectorArn=p["CollectorArn"],
                                          collectorDataAccessRoleArn=p["DataAccessRoleArn"],
                                          clientToken=token(event, str(attempt)))
            return f'{p["EnvironmentId"]}|{p["CollectorArn"]}', {}
        except ClientError as e:
            if code(e) in ("AccessDeniedException", "ValidationException") and attempt < 11:
                print(f"associate_collector attempt {attempt} failed ({code(e)}); retrying")
                time.sleep(15)
                continue
            raise


def association_update(event, p, old):
    if all(p.get(k) == old.get(k) for k in ("EnvironmentId", "CollectorArn", "DataAccessRoleArn")):
        return event["PhysicalResourceId"], {}
    association_delete(event, old)  # one association per environment and collector: remove, then re-add
    return association_create(event, p)


def association_delete(event, p):
    try:
        continuum.disassociate_collector(environmentId=p["EnvironmentId"], collectorArn=p["CollectorArn"])
    except ClientError as e:
        if not (not_found(e) or code(e) == "ValidationException"):
            raise


# ---------- GitLab OIDC provider (one per URL, account-wide) ----------

# Marks a provider this stack created, so a retried create, or a rollback to the old URL, keeps owning it,
# and so a delete never removes a provider someone else made at the same URL.
OWNER_TAG = "continuum-stack-id"


def oidc_arn(event, url):
    """The ARN IAM gives the provider for url: the account and partition come from the stack. The templates
    require a lowercase host, so the ARN matches the URL the stack passed."""
    _, partition, _, _, account, _ = event["StackId"].split(":", 5)
    return f"arn:{partition}:iam::{account}:oidc-provider/{url.removeprefix('https://')}"


def oidc_get(arn, retry_codes=("AccessDenied",)):
    # Just after the stack adds the role's IAM policy, IAM may not apply it yet and reports AccessDenied.
    for attempt in range(6):
        try:
            return iam.get_open_id_connect_provider(OpenIDConnectProviderArn=arn)
        except ClientError as e:
            if code(e) in retry_codes and attempt < 5:
                time.sleep(10)
                continue
            raise


def oidc_check_audience(arn, provider, audience):
    if audience not in provider.get("ClientIDList", []):
        raise RuntimeError(
            f"The account's existing OIDC provider {arn} doesn't list the audience {audience}, and this stack "
            f"doesn't change a provider it didn't create. Add it (aws iam add-client-id-to-open-id-connect-provider "
            f"--open-id-connect-provider-arn {arn} --client-id {audience}), or set GitLabOidcAudience to one it lists.")


def oidc_create(event, p):
    args = {"Url": p["Url"], "ClientIDList": [p["Audience"]],
            "Tags": [{"Key": OWNER_TAG, "Value": event["StackId"]}]}
    if p.get("Thumbprints"):
        args["ThumbprintList"] = p["Thumbprints"]
    for attempt in range(6):  # AccessDenied: as in oidc_get. ConcurrentModification: another Region's stack.
        try:
            arn = iam.create_open_id_connect_provider(**args)["OpenIDConnectProviderArn"]
            return arn, {"Arn": arn}
        except ClientError as e:
            if code(e) in ("AccessDenied", "ConcurrentModification") and attempt < 5:
                time.sleep(10)
                continue
            if code(e) != "EntityAlreadyExists":
                raise
            break
    # IAM allows one provider per URL in an account. It may be the account's own, another Region's stack's, or
    # this stack's (a retried create, or a rollback to the URL it had).
    arn = oidc_arn(event, p["Url"])
    provider = oidc_get(arn, retry_codes=("AccessDenied", "NoSuchEntity"))  # another Region's just-made one may lag
    if {"Key": OWNER_TAG, "Value": event["StackId"]} in provider.get("Tags", []):
        return arn, {"Arn": arn}
    oidc_check_audience(arn, provider, p["Audience"])
    print(f"Using the account's existing OIDC provider {arn} (this stack won't change or delete it)")
    return ADOPTED + arn, {"Arn": arn}


def oidc_update(event, p, old):
    pid = event["PhysicalResourceId"]
    if p["Url"] != old.get("Url"):
        return oidc_create(event, p)  # new physical ID -> CloudFormation deletes the old one, if this stack made it
    if pid.startswith(ADOPTED):
        arn = pid[len(ADOPTED):]
        try:
            provider = oidc_get(arn)
        except ClientError as e:
            if code(e) != "NoSuchEntity":
                raise
            return oidc_create(event, p)  # its owner deleted it: create one, which this stack then owns
        oidc_check_audience(arn, provider, p["Audience"])
        return pid, {"Arn": arn}
    # This stack's own provider, unless it was deleted by hand (create it again, so a rollback can succeed too)
    # or someone else has since made one at the URL (use it, as on create).
    try:
        provider = oidc_get(pid)
    except ClientError as e:
        if code(e) != "NoSuchEntity":
            raise
        return oidc_create(event, p)
    if {"Key": OWNER_TAG, "Value": event["StackId"]} not in provider.get("Tags", []):
        oidc_check_audience(pid, provider, p["Audience"])
        return ADOPTED + pid, {"Arn": pid}
    # Old audiences stay: removing one could break a role that still trusts it.
    if p["Audience"] != old.get("Audience"):
        iam.add_client_id_to_open_id_connect_provider(OpenIDConnectProviderArn=pid, ClientID=p["Audience"])
    if p.get("Thumbprints") and p.get("Thumbprints") != old.get("Thumbprints"):  # empty keeps the current list
        iam.update_open_id_connect_provider_thumbprint(OpenIDConnectProviderArn=pid, ThumbprintList=p["Thumbprints"])
    return pid, {"Arn": pid}


def oidc_delete(event, p):
    pid = event["PhysicalResourceId"]
    if pid.startswith(ADOPTED):
        print("Leaving the existing OIDC provider in place: this stack didn't create it")
        return
    # A failed Create leaves a placeholder ID (its RequestId), but it may still have made the provider.
    placeholder = not pid.startswith("arn:")
    arn = oidc_arn(event, p["Url"]) if placeholder else pid
    try:
        if {"Key": OWNER_TAG, "Value": event["StackId"]} not in oidc_get(arn).get("Tags", []):
            print(f"Leaving {arn} in place: it isn't tagged as this stack's")
            return
        iam.delete_open_id_connect_provider(OpenIDConnectProviderArn=arn)
    except ClientError as e:
        # A Create that couldn't read the provider couldn't have made it either, so don't fail its rollback.
        if not (code(e) == "NoSuchEntity" or (placeholder and code(e) == "AccessDenied")):
            raise


HANDLERS = {
    "Custom::ContinuumIntegration": (integration_create, integration_update, integration_delete),
    "Custom::ContinuumEnvironment": (env_create, env_update, env_delete),
    "Custom::ContinuumCollector": (collector_create, collector_update, collector_delete),
    "Custom::ContinuumCollectorAssociation": (association_create, association_update, association_delete),
    "Custom::ContinuumGitLabOidcProvider": (oidc_create, oidc_update, oidc_delete),
}


def handler(event, context):
    print(json.dumps({k: v for k, v in event.items() if k != "ResponseURL"}))
    rtype, req = event["ResourceType"], event["RequestType"]
    props = event.get("ResourceProperties", {})
    old = event.get("OldResourceProperties", {})
    try:
        create, update, delete = HANDLERS[rtype]
        if req == "Create":
            pid, data = create(event, props)
        elif req == "Update":
            pid, data = update(event, props, old)
        else:
            # A failed Create leaves the RequestId as the physical ID; nothing exists to delete.
            if event.get("PhysicalResourceId") != event["RequestId"]:
                delete(event, props)
            pid, data = event.get("PhysicalResourceId"), {}
    except Exception as e:  # report every operation failure to CloudFormation instead of timing out
        print(f"FAILED: {e!r}")
        try:
            send(event, "FAILED", event.get("PhysicalResourceId"), reason=f"{type(e).__name__}: {e}")
        except Exception as send_err:  # otherwise the stack waits for the custom resource timeout
            print(f"Failed to send FAILED response to CloudFormation: {send_err!r}")
    else:
        # Logged before the response: if it can't be sent, Lambda retries the Create, and this ID is how to find
        # (and delete) a resource that no stack tracks.
        print(f"{req} {rtype} {event['LogicalResourceId']}: physical ID {pid}")
        # Outside the try: a failed SUCCESS notification must not be reported as a resource failure.
        send(event, "SUCCESS", pid, data)
