# AWS Continuum for Code Vulnerabilities across applications and accounts

Use these AWS CloudFormation templates to give each application its own Continuum scanning environment. The application team can start scans and review findings. The platform team controls which code sources Continuum can read. Security teams can export issues to AWS Security Hub CSPM and filter them by application and owner.

## Choose a deployment

| Who administers scanning? | Where the environments live | Walkthrough |
| --- | --- | --- |
| One platform team manages the Git connections and application stacks. | In a shared AWS account, with one stack per application and Region. Workloads can run in other accounts. | [Standalone account](path-a-standalone/WALKTHROUGH.md) |
| Teams need separate administrators or credentials, and their accounts belong to an AWS organization. | In the participating member accounts. A service-managed StackSet installs shared resources in selected organizational units (OUs). Security Hub CSPM aggregates findings in the delegated administrator account. | [AWS Organizations](path-b-organizations/WALKTHROUGH.md) |

For a pilot, start with one account, one Region and two applications. For example, checkout and billing can share one GitLab group integration. Give each project its own environment, application owner role and console link. For workload context, connect a collector in the account where the application runs. The stack can attach a local collector. The standalone walkthrough also covers connecting a collector in another account in the same Region.

**Who can deploy stacks matters.** The provider Lambda serves every application stack in its account and Region. A stack administrator can use another team's integration, reference a GitLab token under the account's `continuum/` Secrets Manager prefix, or attach the account's collector. Give application teams the environment-scoped owner role for day-to-day work. Use separate accounts when teams need independent stack administration and credential isolation.

## Before you deploy

- Use a test account or a test OU for your first deployment. The templates are sample code. Review their IAM permissions and, for an organization, the service control policy (SCP) against your deployment process.
- Install AWS CLI v2.38.5 or later with the `continuum` commands, Python 3.12 or later with pip, Bash, `zip` and `shasum`. Run walkthrough commands from the root of this repository after replacing the placeholders.
- Choose a supported Region. The walkthroughs were tested in US East (N. Virginia) and US West (Oregon). Check the [Continuum quotas](https://docs.aws.amazon.com/continuum/latest/userguide/quotas.html) for the number of applications and integrations you plan to onboard.
- Choose an S3 source archive, a private GitHub repository or a private GitLab project. The supplied app template accepts **one repository and branch** per app stack. A GitHub connection requires a person to authorize it. Multiple GitLab app stacks can share a private group integration.
- Creating an environment starts its first scan. Review [Continuum pricing](https://aws.amazon.com/continuum/pricing/) and the charges for the services you enable, including Security Hub CSPM, AWS Config, Lambda, S3 and CloudWatch Logs.

## What gets deployed

| Resource | Scope and purpose |
| --- | --- |
| [Provider Lambda](common/provider/handler.py) | One per participating account and Region. It provisions Continuum integrations and environments through CloudFormation custom resources. It can also manage the optional collector and GitLab identity provider. |
| [Application stack](common/continuum-app.yaml) | One environment, an owner role limited to that environment, and a Systems Manager Parameter Store entry that records the application and team. Share the stack's `ConsoleUrl` with the owner. Listing environments requires account-wide access. |
| [GitLab group stack](common/continuum-gitlab-group.yaml) | A reusable source integration for a GitLab group. Each application stack selects its project and branch. |
| [Exporter Lambda](common/exporter/continuum_to_securityhub.py) | Runs hourly and writes one Security Hub CSPM finding per Continuum issue. It adds the application, team and owner from the registry entry. The standalone exporter is optional. |

## Reading findings in Security Hub CSPM

Enable Security Hub CSPM in each account and Region that exports findings. Filter findings by the `continuum/team` product field. In a multi-account deployment, use the Security Hub delegated administrator to view member findings. To see findings from different Regions in one place, configure [cross-Region aggregation](https://docs.aws.amazon.com/securityhub/latest/userguide/finding-aggregation.html).

The exporter preserves changes your team makes to a finding's workflow status. A completed Continuum issue means analysis has finished and a proposed patch may be available. The exporter archives the finding after the issue or environment is deleted. Security Hub CSPM expires findings 90 days after their last update, including findings for issues that have remained open and unchanged.

The exporter fetches details for updated issues and retries throttled requests. An environment it cannot list or an issue it cannot export holds the last successful export time. Check the function logs if new issues stop appearing. Changing a team's registry entry takes effect on existing findings the next time the corresponding issue changes.

## CI access from GitLab

A GitLab job can exchange an OpenID Connect (OIDC) ID token for temporary AWS credentials to start a scan and read the results. Configure `GitLabOidcIssuerUrl` on the provider or baseline stack. The issuer's discovery document and signing keys must be reachable by AWS. A pre-existing IAM OIDC provider for the same URL must already include the configured audience (default `sts.amazonaws.com`).

Set `CiProjectPath` and `CiRefs` on the app stack. The CI role checks the exact audience and the project and branch in the token subject. Protect those branches in GitLab. If the project moves, update the role's project path. The role grants scan and read access to one environment for sessions of up to one hour. It does not grant permission to upload S3 source archives.

Set the GitLab CI/CD variables `AWS_ROLE_ARN` and `CONTINUUM_ENVIRONMENT_ID` from the stack's `CiRoleArn` and `EnvironmentId` outputs. Set `AWS_REGION` to the environment's Region. This example assumes the environment scans the protected default branch.

```yaml
continuum-scan:
  image:
    name: public.ecr.aws/aws-cli/aws-cli:2.44.2
    entrypoint: [""]
  rules:
    - if: '$CI_COMMIT_BRANCH == $CI_DEFAULT_BRANCH && ($CI_PIPELINE_SOURCE == "push" || $CI_PIPELINE_SOURCE == "schedule")'
  id_tokens:
    GITLAB_OIDC_TOKEN:
      aud: sts.amazonaws.com
  script:
    - |
      set -eu
      AWS_WEB_IDENTITY_TOKEN_FILE=$(mktemp)
      export AWS_WEB_IDENTITY_TOKEN_FILE
      trap 'rm -f "$AWS_WEB_IDENTITY_TOKEN_FILE"' EXIT
      printf '%s' "$GITLAB_OIDC_TOKEN" > "$AWS_WEB_IDENTITY_TOKEN_FILE"
      export AWS_ROLE_SESSION_NAME="gitlab-${CI_PROJECT_ID}-${CI_JOB_ID}"
      aws continuum create-code-scan \
        --environment-id "$CONTINUUM_ENVIRONMENT_ID" \
        --query 'scan.scanRunId' --output text
```

A successful job prints the accepted scan's ID. The scan reads the latest code on the branch configured in the environment. If the request returns a conflict or quota error, check the scan status. Only one scan can run per environment. Request another scan after the current one finishes if newer changes still need coverage. A release gate must also wait for completion and evaluate the results.

**Changing the issuer.** IAM OIDC providers are account-wide. The first regional stack to create a provider owns it. Other stacks using that URL reuse it. Removing or changing the URL on the owning stack deletes its provider and affects all roles that trust it. Remove the dependent app stacks' CI settings first. For an audience change, update the owning stack before the stacks that reuse it. A stack that reuses an existing provider leaves its settings and lifecycle with its owner.

## Operational limits

- A shared S3 bucket requires bucket-wide `s3:ListBucket` for each integration role. Object reads can be limited to an application's prefix. Object names are visible across the bucket.
- Replacing a source bucket or changing GitLab integration settings can create a second integration temporarily. Allow quota headroom. For a shared GitLab connection, create the replacement in a new group stack, move the application stacks to its ID, verify scans, and then remove the old connection.
- Give each GitLab integration its own token. When Continuum rotates a token with the `self_rotate` scope, the previous token stops working.
- When using AWS Organizations, keep an existing Security Hub delegated administrator and use the same administrator account in all Regions. If you already use Security Hub central configuration, keep that configuration and skip the sample's security-account template.
- Removing an app stack permanently deletes its Continuum environment and issue history. S3 code and patch files have a separate lifecycle. See [standalone cleanup](path-a-standalone/WALKTHROUGH.md#removing-an-app) or [offboarding a member account](path-b-organizations/WALKTHROUGH.md#offboarding-an-account).

## Validation

Run the unit tests and lint all CloudFormation templates from the repository root:

```bash
PYTHON=python3.12 tests/run-tests.sh
```

The [validation results](tests/RESULTS.md) cover both deployment paths, account isolation and finding export. Live end-to-end validation is still outstanding for a real GitLab group connection and for a GitLab pipeline assuming the sample CI role.

## License

This sample uses the [MIT No Attribution license](LICENSE). See [third-party licenses](THIRD-PARTY-LICENSES) for the packages bundled in the provider Lambda.
