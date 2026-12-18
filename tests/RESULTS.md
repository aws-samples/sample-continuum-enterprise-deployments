# Validation coverage

Both deployment paths were exercised in AWS accounts. The December 17, 2026 run covered US East (N. Virginia) and US West (Oregon). These observations describe the configurations tested. Timings depend on the workload and Region.

| Scenario | Observed result |
| --- | --- |
| Standalone deployment | An application with the same name in two Regions built and scanned in both. The first scans took 17 to 25 minutes. A second request during an active scan returned a quota error. |
| Access by application owners | Owners could read and scan their own environment. Requests against another application's environment were denied. The central read role was limited to its Region and could not start scans or change environments. |
| Sources and updates | Scans picked up new S3 archives and GitLab commits. A private GitHub repository scanned through an existing connection. Changing an S3 bucket replaced the integration. Failed replacements rolled back to the prior integration. |
| Collectors | A stack created a collector or reused an existing collector. Stack deletion preserved a collector it had reused. A workload-account collector was also associated with a same-Region environment in another account through a resource policy and data-access role. |
| GitLab identity provider | Stacks created or reused the IAM OIDC provider. A mismatched audience on an existing provider failed validation. The rendered CI role used exact audience, project and branch conditions. |
| AWS Organizations | Moving a member account into the target OU deployed the baseline in both Regions with the SCP already attached. StackSet updates reached both Regions. Leaving the OU removed the baseline and retained the source buckets. |
| Organization permissions | In each Region the SCP denied all 31 tested manual changes. A CloudFormation deployment without a service role worked. A deployment using a service role succeeded after the role was added to the list of permitted invokers. |
| Reporting | The exporter attached ownership fields and preserved Security Hub workflow edits. In US East (N. Virginia), all 29 exported issues reached the existing delegated administrator and were archived after the application stack was removed and the exporter ran again. |

## Coverage limits

- A successful connection to a real GitLab **group** and a CI job assuming the per-application role still need end-to-end testing. A GitLab **project** integration was tested. Token replacement and rollback after rejection of a replacement token have unit-test coverage.
- The GitHub connector role's protections were tested with the current SCP. The interactive GitHub sign-in with that role and policy combination still needs validation.
- The organization walkthrough was run from the management account. A delegated StackSets administrator and deployment through a Service Catalog launch role were outside the test scope.
- Organization setup of the Security Hub delegated administrator was tested in US East (N. Virginia). Delegation setup in a second Region and cross-Region finding aggregation were outside the test scope.

## Local checks

Run `PYTHON=python3.12 tests/run-tests.sh` from the repository root. It exercises the provider, exporter, CI trust policy and SCP, runs the exporter tests against the minimum supported boto3 version, and lints the CloudFormation templates. These checks use local stubs and do not deploy AWS resources.
