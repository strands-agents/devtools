# cdk-ci-runners

CDK stacks for CodeBuild-hosted GitHub Actions runners backing `strands-agents` org CI. Jobs with
`runs-on: codebuild-strands-agents-<os>-${{ github.run_id }}-${{ github.run_attempt }}` are dispatched to these
projects via an org webhook. Linux and Windows run each job in a fresh container. macOS hosts are reused across jobs:
CodeBuild only cleans the working directory, and jobs run with passwordless sudo, so one job can leave state behind for
the next. Linux jobs that also need the non-root `runner` user add `buildspec-override:true` to the label.

## Stacks

- `StrandsCodeBuildStack` (`us-east-1`) — `strands-agents-linux` + `strands-agents-windows`.
- `StrandsCodeBuildMacosStack` (`ap-southeast-2`) — `strands-agents-macos` on a reserved 5-instance `MAC_ARM` fleet.
  Bills while the fleet exists; US regions were capacity-constrained.

The repository allow-list is hard-coded in `bin/app.ts`. Adding a repo is a security-relevant PR, not a deploy input.

## Deploy

Run the `aws-github-runner-deploy` workflow (`workflow_dispatch`, no inputs). It assumes
`StrandsCIRunnersDeploy` via OIDC in the account from `STRANDS_ORG_RUNNER_ACCOUNT_ID` and reads the connection ARN from
`STRANDS_ORG_RUNNER_CONNECTION_ARN`.

Local equivalent:

```sh
npm ci --ignore-scripts
CDK_DEFAULT_ACCOUNT=<account-id> npx cdk deploy --all \
  -c connectionArn=arn:aws:codeconnections:<region>:<account>:connection/<id>
```

## One-time account setup

1. CodeConnections GitHub app connection authorized by a `strands-agents` org owner.
2. `cdk bootstrap` in `us-east-1` and `ap-southeast-2`.
3. `StrandsCIRunnersDeploy` IAM role: GitHub OIDC trust for `strands-agents/devtools`, permissions to `cdk deploy`
   (CloudFormation, S3 assets, IAM, CodeBuild, Logs, CodeConnections read).
4. Repo secrets on `strands-agents/devtools`: `STRANDS_ORG_RUNNER_ACCOUNT_ID`, `STRANDS_ORG_RUNNER_CONNECTION_ARN`.
5. Every listed **public** repo: Settings → Actions → "Approval for running fork pull request workflows from
   contributors" → **Require approval for all external contributors**. This is the gate for the reused macOS hosts:
   PRs from org members run directly, everyone else's wait for a maintainer to approve. Before approving, read changes to
   workflows, scripts, and lockfiles: approved code runs as root on a shared Mac. `pull_request_target` workflows skip
   this approval, so never route them to these runners.
