# AWS Organizations deployment with CloudFormation StackSets

Use this walkthrough when teams administer Continuum in separate member accounts. A service-managed CloudFormation StackSet installs the shared resources in the organizational units (OUs) you select, including accounts that join later. Each application still needs its own stack. The security team sees exported issues from participating accounts in Security Hub CSPM.

## Accounts

| Account | Owner | Runs |
|---|---|---|
| **Management** | Platform team | StackSets, SCPs, the artifact bucket |
| **Security / central** | Security team | Security Hub **delegated administrator** (optionally, it can also assume `ContinuumCentralRead-<region>` in each account) |
| **App accounts** (in the target OUs) | App teams | Their environments, app owner roles and registry entries; optional collector |

## Architecture

```text
┌─ Management account (platform team): continuum-org-setup.yaml ───────────────────────────┐
│ • artifact bucket (org-readable): provider and exporter zips, continuum-baseline.yaml    │
│ • continuum-baseline StackSet: service-managed, auto-deploys to the target OUs           │
│ • guardrail SCP, attached to the app OUs                                                 │
│ • makes the security account the Security Hub delegated administrator                    │
└──────────────────────────────────────────────────────────────────────────────────────────┘
      │  StackSet deploys the baseline to every account in the target OUs (new ones too);
      │  the SCP applies to them
      ▼
┌─ App account (typically one per team) ───────────────────────────────────────────────────┐
│ Baseline, from the StackSet:                                                             │
│   • ContinuumProviderRole-<region> + provider Lambda: the only role the SCP lets change  │
│     Continuum                                                                            │
│   • code bucket continuum-code-<account>-<region>                                        │
│   • exporter Lambda (every 1 h): issues + registry -> this account's Security Hub        │
│                                                                                          │
│ One stack per app, common/continuum-app.yaml (app team or pipeline):                     │
│   custom resources -> provider Lambda -> Continuum integration + environment             │
│   • <app>-continuum-owner-<region> role: this environment only                           │
│   • registry entry /continuum/registry/<envId>: app, team, owner, source                 │
│                                                                                          │
│ Code source per app: S3 zip | GitHub repo | GitLab project (token in Secrets Manager)    │
│ Optional: a collector (AWS Config) adds runtime context to this account's environments   │
└──────────────────────────────────────────────────────────────────────────────────────────┘
      │  Security Hub findings aggregate to the delegated administrator
      ▼
┌─ Security account <CENTRAL> (security team): continuum-security-account.yaml ────────────┐
│ • Security Hub: every app account's Continuum findings in one place                      │
│ • filter, insights and EventBridge routing by ProductFields continuum/team               │
│ • optional: assume ContinuumCentralRead-<region> in each account for direct API reads    │
└──────────────────────────────────────────────────────────────────────────────────────────┘
```

**Placeholders:** `<ORG_ID>`, `<CENTRAL>` (security account), `<APP_OU>` (app OU IDs, comma-separated), `<SECURITY_OU>` (the security account's OU), `<MANAGEMENT_ACCOUNT>`, `<APP_ACCOUNT>`.
`<app>`, `<team>`, `<owner-email>`, `<app-code.zip>`, `<owner>/<repo>` and `<group>/<project>` are **yours**. For how to zip code for S3, see [Preparing your code](../path-a-standalone/WALKTHROUGH.md#preparing-your-code).

Set the Region in every shell you use (management, security and app accounts), because the commands below don't pass `--region` unless they're for another Region: `export AWS_REGION=<REGION>`. The examples deploy to us-east-1 and us-west-2, where this sample was tested.

---

## Part 1. One-time organization setup (platform team)

Run these in the management account. (Running from a delegated StackSets administrator would need `CallAs: DELEGATED_ADMIN` on the StackSet, which hasn't been tested.)

1. **Turn on StackSets trusted access.** CloudFormation has no resource for this, so it's one CLI command:
   ```bash
   aws cloudformation activate-organizations-access
   ```
2. **Deploy `continuum-org-setup.yaml`, phase 1, in your main Region.** This creates the artifact bucket (readable only when `aws:PrincipalOrgID = <ORG_ID>`), the guardrail SCP, and the Security Hub delegated administrator. `Regions` lists every Region that gets the baseline; leave it out for this Region only:
   ```bash
   aws cloudformation deploy --stack-name continuum-org-setup --template-file path-b-organizations/continuum-org-setup.yaml \
     --no-fail-on-empty-changeset --parameter-overrides OrganizationId=<ORG_ID> CentralSecurityAccountId=<CENTRAL> \
     BaselineTargetOuIds=<APP_OU>,<SECURITY_OU> Regions=us-east-1,us-west-2 DeployBaseline=false
   ```
   The management account [doesn't need Security Hub enabled](https://docs.aws.amazon.com/securityhub/latest/userguide/designate-orgs-admin-account.html) for the delegation, unless it's also the delegated administrator. Use `DelegateSecurityHub=false` if it's already delegated. With no security account yet, use `DelegateSecurityHub=false` and pass the management account's ID as `CentralSecurityAccountId`; it's used only for the delegation and for `CreateCentralReadRole=true`. Keep `CreateCentralReadRole=false` until the security account exists, or the read role trusts the management account. The guardrail SCP stays unattached until you set `GuardrailOuIds` (see **the guardrail SCP**, after step 5).

   **Each other Region in `Regions` needs its own artifact bucket**, because Lambda reads its code only from a bucket in its own Region. Deploy the same template there, with the same `NamePrefix`, and with the guardrail and baseline off. Security Hub delegation is made in each Region, to [the same account in every Region](https://docs.aws.amazon.com/securityhub/latest/userguide/designate-orgs-admin-account.html), so pass the same `CentralSecurityAccountId` and keep `DelegateSecurityHub=true` unless that Region is already delegated. If you used `DelegateSecurityHub=false` in the main Region because there's no security account yet, use it here too:
   ```bash
   aws cloudformation deploy --region us-west-2 --stack-name continuum-org-setup --template-file path-b-organizations/continuum-org-setup.yaml \
     --no-fail-on-empty-changeset --parameter-overrides OrganizationId=<ORG_ID> CentralSecurityAccountId=<CENTRAL> \
     BaselineTargetOuIds=<APP_OU>,<SECURITY_OU> DeployBaseline=false CreateGuardrailScp=false
   ```
3. **Build and upload** the Lambdas to every Region's bucket, and the baseline template to the main Region's bucket (stack output `ArtifactBucketName`). Put each build under a **new key**, here named after its hash. Version IDs differ between the Regions' buckets, so a new key is how CloudFormation sees new code:
   ```bash
   common/build-lambdas.sh build
   PK=continuum-provider-$(shasum -a 256 build/continuum-provider.zip | cut -c1-12).zip
   EK=continuum-exporter-$(shasum -a 256 build/continuum-exporter.zip | cut -c1-12).zip
   for R in us-east-1 us-west-2; do
     B=continuum-org-artifacts-<MANAGEMENT_ACCOUNT>-$R    # <NamePrefix>-org-artifacts-...
     aws s3 cp build/continuum-provider.zip s3://$B/$PK --region $R
     aws s3 cp build/continuum-exporter.zip s3://$B/$EK --region $R
   done
   TV=$(aws s3api put-object --bucket <ArtifactBucketName> --key continuum-baseline.yaml \
     --body path-b-organizations/continuum-baseline.yaml --query VersionId --output text)
   ```
4. **Phase 2:** in the main Region, redeploy with `DeployBaseline=true ProviderKey=$PK ExporterKey=$EK BaselineTemplateVersion=$TV`. This creates the **`continuum-baseline` StackSet** (service-managed, **automatic deployment on**) for every Region in `Regions`. To ship a new Lambda build or baseline template later, upload it the same way and redeploy with the new keys or version ID; the StackSet then updates every account. Without them, CloudFormation sees no change. Each account in the target OUs gets, in each Region:
   - **`ContinuumProviderRole-<region>` and its provider Lambda, `continuum-cfn-provider`.** It exports `ContinuumProvider-ServiceToken`. IAM role names are account-wide, so each name ends in its Region; the SCP exempts the role's exact name for each Region in `Regions`.
   - *Optional* (`CreateCentralReadRole=true`): **`ContinuumCentralRead-<region>`**, trusted only by `<CENTRAL>`, for direct API reads of Continuum and the registry in that Region.
   - **A code bucket**, `continuum-code-<account>-<region>`, with versioning, encryption and public access blocked.
   - **The exporter** (`continuum-securityhub-exporter`) with an hourly schedule: Continuum issues → this account's Security Hub, with team details. To export right away (issues appear a few minutes after a scan finishes), run `aws lambda invoke --function-name continuum-securityhub-exporter --cli-binary-format raw-in-base64-out --payload '{}' out.json` in the app account.
   - *Optional* (`CreateCollector=true`): **the account's collector**. See Part 3.
5. **Configure Security Hub CSPM in the delegated administrator account.** If your organization uses Security Hub central configuration, use your existing configuration policies here and skip the sample security-account template. For local configuration, deploy the template in each Region only if you want automatic enrollment of new accounts with default standards disabled. Enable existing member accounts in each Region. For example:
   ```bash
   aws cloudformation deploy --stack-name continuum-security-hub --template-file path-b-organizations/continuum-security-account.yaml
   aws securityhub create-members --account-details AccountId=<APP_ACCOUNT>
   ```
   Each Region's findings stay in that Region. To see them in one Region, set up [cross-Region aggregation](https://docs.aws.amazon.com/securityhub/latest/userguide/finding-aggregation.html) in `<CENTRAL>`.

**The guardrail SCP** (`continuum-guardrail`) is attached to `GuardrailOuIds`. Leave that empty to create it unattached and review it first.
The SCP makes stacks the **only** way to create, change or delete environments, integrations, collectors and collector resource policies in app accounts. It names the sample's roles and function exactly; its only wildcard name is `stacksets-exec-*`, the role StackSets creates. It doesn't deny every Continuum write, for example `UpdateCollector`, `CreateCodeFinding` and tagging. Reading and scanning stay allowed. It:
- **Denies Continuum writes** (create, update and delete for environments, update and delete for integrations, resource policies, and creating, deleting, associating or disassociating collectors) to everyone except **`ContinuumProviderRole-<region>`**, the provider Lambda's role in each Region.
- **Allows `CreateIntegration` only for `ContinuumProviderRole-<region>` and `ContinuumGitHubConnector-<region>`**, the role a person uses to connect GitHub in the console (Part 2b).
- **Protects both roles:** only the StackSets deployment role (`stacksets-exec-*`) can create, change, delete or pass them. The protection names the same roles as the exemption, so nobody can make an exempt role by hand. The SCP names each role once per Region in `Regions`, so it fits up to 12 Regions with 3 roles in `ProviderInvokerRoleArns`. To remove a Region from `Regions`, detach the SCP first (`GuardrailOuIds` empty) and attach it again afterwards. Otherwise the SCP can drop that Region's exemption before its baseline is deleted, and the deletion fails.
- **Protects the provider Lambda** (`continuum-cfn-provider`, and its versions and aliases): only the StackSets role can create a function with that name, change its code or configuration, delete it, or edit its resource policy.
- **Blocks impersonating StackSets:** nobody can create or change roles named `stacksets-exec-*`. The real one is created by StackSets' service-linked role, which SCPs don't apply to.
- **Lets only CloudFormation invoke the provider Lambda** (including through a function URL, which it also stops anyone adding). Otherwise anyone allowed to call it could send a hand-made custom-resource event and create or delete Continuum resources outside any stack. The deny allows:
  - **Stacks deployed without a service role.** CloudFormation then invokes the Lambda with a session made from the deployer's credentials, and the SCP allows the call only when `aws:CalledViaLast` is `cloudformation.amazonaws.com`, which a direct call never has.
  - **StackSets** (`stacksets-exec-*`), and the roles in **`ProviderInvokerRoleArns`**: CloudFormation service roles (`--role-arn`) and Service Catalog launch roles. With these, CloudFormation uses the role's own credentials and `aws:CalledViaLast` is absent, so they're named instead. Those roles can also invoke the Lambda directly, so list only deployment roles that people can't assume.

  With the SCP attached, an app stack deployed by a person creates, updates and deletes as usual, and a direct `aws lambda invoke` on the provider is denied. **If your organization deploys app stacks through a CloudFormation service role or a Service Catalog launch role** (for example the CDK bootstrap's CloudFormation execution role, which `cdk deploy` uses by default), list that role in `ProviderInvokerRoleArns` before you attach the SCP. Otherwise those stacks fail with `AccessDenied` on `lambda:InvokeFunction`. To attach the SCP, redeploy the org setup in the main Region with `GuardrailOuIds=<APP_OU>`.

## Part 2. Onboard an app

Deploy `common/continuum-app.yaml` into the app's account, from your pipeline or as a Service Catalog product. The deploying principal needs CloudFormation and IAM permissions, and if it deploys through a CloudFormation service role or a Service Catalog launch role, that role must be in the org setup's `ProviderInvokerRoleArns` (Part 1). **The Continuum calls are made by `ContinuumProviderRole-<region>`**, which is why the SCP doesn't block them.

Use the same `aws cloudformation deploy` commands as [Path A, step 2](../path-a-standalone/WALKTHROUGH.md#step-2-onboard-an-app-choose-the-source), with these values:

### 2a. S3
Set `CodeBucket=continuum-code-<APP_ACCOUNT>-<region>`, the baseline's code bucket, and upload the code to `<app>/code/` there. The stack creates the integration role, integration, environment, app owner role and registry entry.

### 2b. GitHub
- **A person connects GitHub once per GitHub organization, per account and Region**, because GitHub's sign-in only runs in the console. The baseline creates **`ContinuumGitHubConnector-<region>`** in every account and Region for this. Its own policy allows only GitHub sign-in and reading and creating integrations, and the guardrail SCP exempts it from the integration deny, so the SCP stays attached:
  1. In the app account's console, in the Region you're connecting, **switch role** to `ContinuumGitHubConnector-<region>`. Anyone in the account allowed `sts:AssumeRole` on it can switch; limit that to the people who connect GitHub.
  2. Go to **Continuum → Integrations → Add integration → GitHub**, sign in with GitHub, and install the **AWS Continuum** GitHub App on the repositories to include.
  3. Note the integration ID (`aws continuum list-integrations`).

  The role can't update or delete integrations, create environments, or pass IAM roles (so it can't create S3 integrations), and the SCP stops anyone but StackSets from changing it.
- **Then deploy the app** with `SourceType=REPOSITORY RepositoryIntegrationId=<github-integration-id> Repository=<owner>/<repo>`.

### 2c. GitLab
1. **Store a GitLab token for Continuum** in the app account as `continuum/gitlab/<group>`: a group access token, scopes `api`, plus `self_rotate`. Give each integration its own token.
2. **Create one group integration per GitLab group**, once per account (or per team), with `common/continuum-gitlab-group.yaml` ([Path A, step 2c](../path-a-standalone/WALKTHROUGH.md#2c-gitlab-gitlabcom-or-self-managed)). An account has a [quota on integrations](https://docs.aws.amazon.com/continuum/latest/userguide/quotas.html), so sharing one is what lets many apps use GitLab. The provider Lambda reads the token inside the account and creates the integration, which the SCP allows. A manual `create-integration` by the account admin is **denied by the SCP**; we tested this.
3. **Deploy each app** with `SourceType=REPOSITORY RepositoryIntegrationId=<group integration ID> Repository=<group>/<subgroup>/<project>`.

For a single project, `SourceType=GITLAB Repository=<group>/<project> GitLabTokenSecretArn=<secret ARN>` makes the app stack create its own PROJECT integration instead.

**Keep code current:** for S3, CI uploads the new zip to `continuum-code-<account>-<region>/<app>/code/`. For GitHub or GitLab, push to the default branch. Then run `aws continuum create-code-scan --environment-id <envId>`, which rebuilds from the latest source (tested for S3 and GitLab). App owner roles and the SCP both allow scans. **The first scan starts automatically** when the environment is created (about 20 minutes), and only one scan can run at a time.

Each app stack outputs a `ConsoleUrl`. **Send it to the app owner**: their Environments list is empty, because `ListEnvironments` can't be scoped.

### CI access from GitLab (optional)
GitLab CI jobs can start scans with a role instead of stored keys ([how it works](../README.md#ci-access-from-gitlab), with a `.gitlab-ci.yml` example).
1. **Redeploy the org setup** (Part 1, phase 2) with `GitLabOidcIssuerUrl=https://gitlab.com`, or your instance's URL, and optionally `GitLabOidcAudience=<aud>` (default `sts.amazonaws.com`). The baseline then creates an IAM OIDC provider in every account, normally in the first Region in `Regions` (StackSets deploys that Region first), and the other Regions use it. An account that already has a provider for this URL uses that one, and never changes or deletes it. That provider must list the audience, or the account's baseline fails with a message saying how to add it, and because the StackSet tolerates no failures, that **stops the rollout** to the remaining accounts. Don't remove the Region that created the provider from `Regions`: that deletes the provider the other Regions' CI roles use.
2. **Deploy each app stack** with `CiProjectPath=<group>/<subgroup>/<project> CiRefs=main` (up to five branches, comma-separated). The stack outputs `CiRoleArn`, which the job sets as `AWS_ROLE_ARN`.

The guardrail SCP protects the Continuum provider Lambda and its deployment roles. Use your account's IAM controls to manage who can change the GitLab OIDC provider and the per-application CI roles.

## Part 3 (optional). Collectors for runtime context

A collector inventories **the account it's in**.

| Pattern | Grant |
|---|---|
| **One team per account** (recommended) | **None.** Associate the account's collector with the account's own environment |
| **A central Continuum account** reading workload accounts | A resource policy in the collector account granting the exact **environment ARN** (`continuum:EnvironmentArn`) |
| **Shared infrastructure** every team may see | `Principal "*"` with `aws:PrincipalOrgID = <ORG_ID>`. **Every** account in the organization, including other app teams, can then use it |

**One team per account, with stacks:**
1. Deploy `continuum-org-setup.yaml` with `CreateCollector=true`. The baseline then creates a collector in every account (and every new account) and exports `ContinuumCollector-Arn`. It uses a **service-linked** AWS Config recorder, which runs alongside Control Tower's or your own recorder. An account can have one collector in each Region; an account that already has one keeps using it, and the baseline never deletes it.
2. Deploy each app stack with `AttachAccountCollector=true`. The stack creates a data-access role Continuum can assume only for that environment, and associates the collector.

The guardrail SCP denies creating, deleting, associating and disassociating collectors by hand, so those changes happen only through these stacks. It doesn't deny `UpdateCollector`.

For a collector in another account, follow the [cross-account collector instructions](../path-a-standalone/WALKTHROUGH.md#step-3-optional-add-a-collector-for-runtime-context). The sample SCP restricts manual association and resource-policy changes in the OUs where it is attached. Plan these associations before attaching the policy or implement them through the designated deployment roles.

## Part 4. Central view in the security account

- **Security Hub (`<CENTRAL>`, delegated administrator)** shows every app account's Continuum findings. They appeared about 5 minutes after export.
- **Filter by team:** in Findings, use **Product fields** `continuum/team` **is** `team-payments` plus **Product name** is `Continuum`. Save it as an insight for each team, or group by **AWS account ID** if each team has its own account.
- **Route findings:** an EventBridge rule on `Security Hub Findings - Imported` matching `detail.findings.ProductFields.continuum/team` can send them to that team's Jira, Slack or SNS.
- **Direct API reads (optional):** with `CreateCentralReadRole=true`, assume `arn:aws:iam::<APP_ACCOUNT>:role/ContinuumCentralRead-<region>` from `<CENTRAL>`.
- **Isolation:** member accounts see **only their own** findings in Security Hub. We tested this.

## Offboarding an account

When an account leaves the target OUs, the StackSet deletes its baseline stack. Delete the account's app stacks first; each one deletes its environment, along with its issues and findings.

The code bucket `continuum-code-<account>-<region>` is **kept**, with its code zips and patches. Empty and delete it by hand once you no longer need it. **Do this before the account rejoins a target OU:** the bucket name is fixed, so the baseline can't be redeployed while the old bucket still exists.

See the [validation results](../tests/RESULTS.md) for the tested configurations and coverage limits.
