# Standalone deployment

Use this walkthrough when one team administers application environments in a shared account, or when you want to set up a few accounts individually. The sample works in an AWS Organizations member account as well as in a standalone account.

```text
┌─ Account <ACCOUNT> ────────────────────────────────────────────────────────────────────┐
│ continuum-provider.yaml (once per account and Region): the provider Lambda             │
│                                                                                        │
│ One stack per app, common/continuum-app.yaml:                                          │
│   custom resources -> provider Lambda -> Continuum integration + environment           │
│   • <app>-continuum-owner-<region> role: this environment only                         │
│   • registry entry /continuum/registry/<envId>: app, team, owner, source               │
│   • code source: S3 zip | GitHub repo | GitLab project (token in Secrets Manager)      │
│                                                                                        │
│ Optional: collector (runtime context)                                                  │
│ Optional: continuum-exporter.yaml: issues + registry -> Security Hub, every 1 h        │
│ Optional: central-read-role.yaml: ContinuumCentralRead-<region> for <CENTRAL>          │
└────────────────────────────────────────────────────────────────────────────────────────┘
```

**Placeholders:** `<ACCOUNT>` is the app account, `<CENTRAL>` the security account (optional), and `<REGION>` the Region (tested in `us-east-1` and `us-west-2`).
`<app>`, `<team>`, `<owner-email>`, `<app-code.zip>`, `<owner>/<repo>` and `<group>/<project>` (GitLab paths can be nested, such as `<group>/<subgroup>/<project>`) are **yours**: your app's short name, team, owner, code zip and repository. The package doesn't include an app; see [Preparing your code](#preparing-your-code). Run commands with credentials for `<ACCOUNT>`, using AWS CLI 2.38.5 or later, from the repository's root folder. Set the Region first, because the commands below don't pass `--region`:

```bash
export AWS_REGION=<REGION>
```

**Several Regions:** this sample was tested in us-east-1 and us-west-2. Everything here is per Region: repeat step 1 and each app stack in every Region you use, with an artifact bucket in that Region. IAM role names are account-wide, so the templates put the Region in every role name they set, and stacks in different Regions don't collide.

---

## Step 1. Build and deploy the provider (once per account and Region)

```bash
common/build-lambdas.sh build                       # -> build/continuum-provider.zip, build/continuum-exporter.zip
aws s3 mb s3://<artifact-bucket>                     # any bucket in this account and Region
aws s3api put-bucket-versioning --bucket <artifact-bucket> --versioning-configuration Status=Enabled
V=$(aws s3api put-object --bucket <artifact-bucket> --key continuum-provider.zip \
  --body build/continuum-provider.zip --query VersionId --output text)
aws cloudformation deploy --stack-name continuum-provider --template-file path-a-standalone/continuum-provider.yaml \
  --capabilities CAPABILITY_IAM \
  --parameter-overrides CodeBucket=<artifact-bucket> CodeKey=continuum-provider.zip CodeObjectVersion=$V
```

**Updating the Lambda later:** rebuild, upload again the same way, and redeploy with the new `CodeObjectVersion`. Without a new version ID, CloudFormation sees no change and keeps the old code. The exporter stack (step 4) works the same way.

This creates the Lambda behind `Custom::ContinuumIntegration` and `Custom::ContinuumEnvironment`, and exports `ContinuumProvider-ServiceToken`. Every app stack in the account uses it.

## Step 2. Onboard an app: choose the source

Every app stack creates the **environment**, an **app owner role** (`<app>-continuum-owner-<region>`, scoped to that environment's ARN) and a **registry entry** (`/continuum/registry/<envId>` with `app`, `team`, `owner` and `source`). Its outputs include `EnvironmentId`, `AppOwnerRoleArn` and `ConsoleUrl`.

### 2a. S3

1. **Create a code bucket** (`aws s3 mb s3://<code-bucket>`). One bucket for several apps works, because each app's integration role reads only its own `<app>/code/` and `<app>/context/` prefixes.
2. **Upload the code, then deploy the app stack:**
   ```bash
   aws s3 cp <app-code.zip> s3://<code-bucket>/<app>/code/
   aws cloudformation deploy --stack-name continuum-<app> --template-file common/continuum-app.yaml \
     --capabilities CAPABILITY_NAMED_IAM --no-fail-on-empty-changeset --parameter-overrides \
     AppName=<app> Team=<team> OwnerEmail=<owner-email> AppOwnerPrincipalArn=arn:aws:iam::<ACCOUNT>:role/<OwnerRole> \
     SourceType=S3 CodeBucket=<code-bucket>
   ```
   The stack creates a prefix-scoped integration role (with bucket-wide `s3:ListBucket`, which Continuum requires), the S3 integration and the environment. Patches are written to `s3://<code-bucket>/continuum-patches/<envId>/`, and the role can write **only** there. This was tested: patches were delivered with only that permission, so apps sharing a bucket can't write each other's patches.
   **The first scan starts automatically** when the environment is created. Scans in the sample validation took 17 to 25 minutes. Only one scan can run per environment, so `create-code-scan` fails with a quota error until it finishes.
3. **Keep the code current:** your CI uploads a new zip under `<app>/code/` after each build, then runs `aws continuum create-code-scan --environment-id <envId>`. A scan rebuilds from the latest zip (tested), or set `ScanFrequency` (`P1D`, `P2D` or `P7D`) for recurring scans.

### 2b. GitHub (private repos only)

1. **Connect GitHub once per GitHub organization in this account and Region.** This needs a person:
   - In the console, go to Continuum → Integrations → Add integration → GitHub, sign in with GitHub, and install the **AWS Continuum** GitHub App.
   - In the app's settings, choose "All repositories" or select the repos to include.
   - Record the integration ID with `aws continuum list-integrations`.
2. **Deploy the app stack:**
   ```bash
   aws cloudformation deploy --stack-name continuum-<app> --template-file common/continuum-app.yaml \
     --capabilities CAPABILITY_NAMED_IAM --no-fail-on-empty-changeset --parameter-overrides \
     AppName=<app> Team=<team> OwnerEmail=<owner-email> AppOwnerPrincipalArn=arn:aws:iam::<ACCOUNT>:role/<OwnerRole> \
     SourceType=REPOSITORY RepositoryIntegrationId=<github-integration-id> Repository=<owner>/<repo> DefaultBranch=main
   ```
   Creating the environment checks that the repo exists, that the integration can see it, and that it's **private**. Public repos are rejected. Fix PRs are opened in the repo.

### 2c. GitLab (gitlab.com or self-managed)

**Use one group integration for many projects.** An account has a [quota on integrations](https://docs.aws.amazon.com/continuum/latest/userguide/quotas.html), so use one group-scoped integration per participating GitLab group in each scanning account and Region. Each app stack selects its project and branch.

1. **Create a token for Continuum:**
   - **Type:** prefer a group access token (Maintainer role) for the group, or a project access token for a single project. On gitlab.com's free tier, use a personal access token.
   - **Scopes:** `api`, plus `self_rotate` if you want Continuum to rotate it.
   - **Use it only for Continuum.** Continuum invalidates the previous token when it rotates the credential.
   - **Store it in Secrets Manager** under a name starting with `continuum/`. In Secrets Manager, choose **Other type of secret** and paste the token as a plaintext value. For the CLI, read the token without echoing it or including it in command history:
     ```bash
     read -r -s -p 'GitLab access token: ' gitlab_token
     printf '\n'
     printf '%s' "$gitlab_token" | aws secretsmanager create-secret \
       --name 'continuum/gitlab/<group>' --secret-string file:///dev/stdin
     unset gitlab_token
     ```
2. **Create the group integration** (once per group):
   ```bash
   aws cloudformation deploy --stack-name continuum-gitlab-<group> --template-file common/continuum-gitlab-group.yaml \
     --no-fail-on-empty-changeset --parameter-overrides Name=gitlab-<group> GroupPath=<group> \
     AccessTokenSecretArn=$(aws secretsmanager describe-secret --secret-id continuum/gitlab/<group> --query ARN --output text)
   GITLAB_ID=$(aws cloudformation describe-stacks --stack-name continuum-gitlab-<group> \
     --query "Stacks[0].Outputs[?OutputKey=='IntegrationId'].OutputValue" --output text)
   ```
   Add `InstanceUrl=https://<your-gitlab>` for self-managed GitLab. `GroupPath` can be a subgroup (`<group>/<subgroup>`). Changing the stack's parameters replaces the integration, which breaks the app stacks that use it. To change it, deploy a second group stack under a new name, move the app stacks to its ID, then delete the old stack.
3. **Deploy each app** with `SourceType=REPOSITORY` and the project's full path under the group:
   ```bash
   aws cloudformation deploy --stack-name continuum-<app> --template-file common/continuum-app.yaml \
     --capabilities CAPABILITY_NAMED_IAM --no-fail-on-empty-changeset --parameter-overrides \
     AppName=<app> Team=<team> OwnerEmail=<owner-email> AppOwnerPrincipalArn=arn:aws:iam::<ACCOUNT>:role/<OwnerRole> \
     SourceType=REPOSITORY RepositoryIntegrationId=$GITLAB_ID Repository=<group>/<subgroup>/<project> DefaultBranch=main
   ```
   Deleting an app stack leaves the group integration in place. *Tested only up to GitLab's token check: with an invalid token, the stack fails in under a minute with Continuum's "Could not connect to GitLab" error. Not yet tested with a real GitLab group.*

**A single project:** with `SourceType=GITLAB`, the app stack creates its own PROJECT integration from a token stored as `continuum/gitlab/<app>`, and deletes it with the stack:
```bash
aws cloudformation deploy --stack-name continuum-<app> --template-file common/continuum-app.yaml \
  --capabilities CAPABILITY_NAMED_IAM --no-fail-on-empty-changeset --parameter-overrides \
  AppName=<app> Team=<team> OwnerEmail=<owner-email> AppOwnerPrincipalArn=arn:aws:iam::<ACCOUNT>:role/<OwnerRole> \
  SourceType=GITLAB Repository=<group>/<project> DefaultBranch=main \
  GitLabTokenSecretArn=$(aws secretsmanager describe-secret --secret-id continuum/gitlab/<app> --query ARN --output text)
```
Add `GitLabInstanceUrl=https://<your-gitlab>` for self-managed GitLab.

**Path rules:**
- The repo must be **private**. `Repository` is the project's full path, which can be nested in subgroups (`group/subgroup/project`). GitHub repositories are always `owner/repo`.
- For self-managed GitLab, Continuum must be able to reach the instance over HTTPS. A private group integration requires a private group and private projects.

**What to expect:**
- `tokenRotation` shows `AUTOMATIC` when the token has `self_rotate`.
- In our tests, merge requests used branches named `continuum/<issueId>/<artifactId>`, and were authored by the token's owner. A project or group token gives you a bot user instead.
- `create-integration` occasionally fails with an internal error saying "retry with a new clientToken". The provider retries automatically.

**Repository sources (GitHub and GitLab):** after pushing to the default branch, run `aws continuum create-code-scan --environment-id <envId>`. The scan rebuilds from the branch's latest commit; this was tested with GitLab, where a new commit's vulnerability was found.

## Preparing your code

**S3 sources:** zip the repository **inside one top-level folder named after the repository**:
```bash
cd <parent-of-repo> && zip -qr <app-code.zip> <repo-name> -x '<repo-name>/.git/*'
```
Continuum uses that folder as the repository name. For example, in our tests patches were named `<repo-name>-<artifactId>.patch`. Upload the zip under `<app>/code/` (step 2a).

**GitHub and GitLab sources:** no packaging needed. Continuum reads the branch configured in the app stack.

## Step 3 (optional). Add a collector for runtime context

A collector inventories **the account it's created in**. Both steps are stack parameters:

1. **Create the account's collector:** redeploy the provider stack (step 1) with `CreateCollector=true`. It creates the collector, its service-linked role and a **service-linked** AWS Config recorder, which runs alongside any recorder the account already has. The stack exports `ContinuumCollector-Arn`.
   **An account can have one collector in each Region.** If it already has one, the stack uses and exports that collector instead, and never deletes it.
2. **Attach it to an app:** redeploy the app stack with `AttachAccountCollector=true`. The stack creates a data-access role that Continuum can assume only for that environment, and associates the collector. Deleting the app stack disassociates it.

**Cross-account** (the collector is in another account), by hand:
1. **In the collector account**, grant **exact environment ARNs**:
   ```bash
   aws continuum put-resource-policy --arn <collector-arn> --policy file://policy.json [--expected-revision-id <rev>]
   # policy.json: Principal arn:aws:iam::<ENV_ACCOUNT>:root, Action continuum:GetCollectorDataAccessAuthorization,
   #              Condition ArnEquals continuum:EnvironmentArn = <environment ARN>
   ```
   A request that names no environment is denied.
2. **In the environment's account**, create a data-access role under the path `/continuum/collectors/`, as the app stack does for the account's own collector. Its trust policy allows `continuum.amazonaws.com` to `sts:AssumeRole` with the conditions `aws:SourceAccount` = `<ENV_ACCOUNT>` and `aws:SourceArn` = `<environment ARN>`. Its policy allows `continuum:GetCollectorDataAccessAuthorization` on `<collector-arn>`. Then attach the collector:
   ```bash
   aws continuum associate-collector --environment-id <envId> --collector-arn <collector-arn> \
     --collector-data-access-role-arn arn:aws:iam::<ENV_ACCOUNT>:role/continuum/collectors/<role-name>
   ```
   Deleting the app stack disassociates it. Delete the role afterwards.

To restrict which collectors an app owner may attach, use the `continuum:CollectorArn` condition on `AssociateCollector`.

## Step 4 (optional). Central view

Enable Security Hub CSPM in the account and Region first. Deploy the exporter in each account where you want to publish issues. It uses the artifact bucket from step 1:

```bash
EV=$(aws s3api put-object --bucket <artifact-bucket> --key continuum-exporter.zip \
  --body build/continuum-exporter.zip --query VersionId --output text)
aws cloudformation deploy --stack-name continuum-exporter --template-file path-a-standalone/continuum-exporter.yaml \
  --capabilities CAPABILITY_NAMED_IAM \
  --parameter-overrides CodeBucket=<artifact-bucket> CodeKey=continuum-exporter.zip CodeObjectVersion=$EV
```

The export runs hourly by default. Set the stack's `ExportSchedule` parameter to change that interval.

**To export right away** instead of waiting for the next run (issues appear a few minutes after a scan finishes):
```bash
aws lambda invoke --function-name continuum-securityhub-exporter --cli-binary-format raw-in-base64-out --payload '{}' out.json && cat out.json
```

Every hour, Continuum issues become Security Hub findings tagged with `ProductFields.continuum/team`, `app` and `owner`. To see several accounts in one place, use Security Hub's invitation-based administrator, or Path B.

*Optional:* if a security account needs **direct API reads**, deploy `central-read-role.yaml` with `CentralSecurityAccountId=<CENTRAL>`, and assume `ContinuumCentralRead-<region>` from that account.

**Filter by team in Security Hub:** go to Findings, add the filter **Product fields** `continuum/team` **is** `<team>` and **Product name** is `Continuum`, then save it as an insight. To route findings, use an EventBridge rule on `Security Hub Findings - Imported` that matches `detail.findings.ProductFields.continuum/team`.

## Step 5 (optional). CI access from GitLab

GitLab CI jobs can start scans with a role instead of stored keys ([how it works](../README.md#ci-access-from-gitlab), with a `.gitlab-ci.yml` example).
1. **Redeploy the provider** (step 1) with `GitLabOidcIssuerUrl=https://gitlab.com`, or your instance's URL. This creates the account's IAM OIDC provider for it. Add `GitLabOidcAudience=<aud>` to use something other than `sts.amazonaws.com`.
   **Other Regions:** the OIDC provider is account-wide, so set the same URL and audience in every Region's provider stack. The first stack creates it, and the others use it. If the account already has an OIDC provider for this URL, every stack uses it, and it must list the audience. Deleting the stack that created it, or changing or clearing that stack's `GitLabOidcIssuerUrl`, deletes the provider that every Region's CI roles use (see [changing or removing the provider](../README.md#ci-access-from-gitlab)). Change the audience in that stack first.
2. **Redeploy the app stack** with `CiProjectPath=<group>/<subgroup>/<project> CiRefs=main` (up to five branches, comma-separated). The stack outputs `CiRoleArn`, which the job sets as `AWS_ROLE_ARN`.

## Removing an app
Delete the `continuum-<app>` stack (with `SourceType=GITLAB`, this also deletes its project integration; a group integration stays). This disassociates collectors and **permanently deletes** the environment's issues and findings. Code zips and `continuum-patches/` files in S3 stay.

Delete shared integrations after all dependent application stacks have been removed. Delete the exporter, optional central read role stack and provider stack when no other applications use them. Before deleting the provider, check whether other Regions depend on an OIDC provider it owns. Review retained log groups and versioned source and artifact buckets separately, and retain any audit records or patches you need.
