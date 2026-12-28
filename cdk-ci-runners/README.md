# cdk-ci-runners

CDK stacks for CodeBuild-hosted GitHub Actions runners that back `strands-agents` organization CI. Workflow jobs in
listed repositories whose `runs-on` label matches `codebuild-strands-agents-<os>-...` are dispatched to these projects
via a GitHub organization webhook; CodeBuild spins up a container (or macOS fleet slot), bootstraps the environment
per-OS via the embedded buildspec, registers it as a GitHub Actions runner, runs one job, and tears down.

## Stacks

| Stack | Region | Contents |
| --- | --- | --- |
| `StrandsCodeBuildStack` | `us-east-1` | `strands-agents-linux` (on-demand Linux container) and `strands-agents-windows` (Windows EC2) projects. |
| `StrandsCodeBuildMacosStack` | `ap-southeast-2` | `strands-agents-macos` project on a reserved five-instance `MAC_ARM` fleet. **Bills while the fleet exists**, since on-demand CodeBuild has no macOS. US regions were capacity-constrained. |

Each project is scoped to a GitHub organization webhook filtered to the configured repositories, so unrelated repos
cannot start runners.

## Deploy via GitHub Actions (preferred)

Trigger the `aws-github-runner-deploy` workflow with `workflow_dispatch`. It authenticates to AWS via OIDC by assuming
the `StrandsCIRunnersDeploy` role in the account held by the `STRANDS_ORG_RUNNER_ACCOUNT_ID` repo secret, and reads the
CodeConnections connection ARN from the `STRANDS_ORG_RUNNER_CONNECTION_ARN` repo secret.

Workflow inputs:

- `stacks` — which stacks to deploy (`all`, `linux-windows`, or `macos`).

The repository allow-list is hard-coded in `bin/app.ts`. Adding a repo is a security-relevant change (any listed repo
can start CodeBuild runs against the deploy account's role), so it's done via PR, not a workflow input. Public repos on
the list additionally require their Actions settings to gate fork-PR workflow runs behind approval.

## Deploy locally

```sh
cd cdk-ci-runners
npm install
export CDK_DEFAULT_ACCOUNT=<account-id>
npx cdk deploy --all \
  -c connectionArn=arn:aws:codeconnections:<region>:<account>:connection/<id>
```

Both stacks resolve the account from `CDK_DEFAULT_ACCOUNT`; each pins its own region.

## Prerequisites in the target account

1. A CodeConnections GitHub app connection, authorized by an owner of the `strands-agents` org.
2. CDK bootstrapped in `us-east-1` and `ap-southeast-2`.
3. A `StrandsCIRunnersDeploy` IAM role with:
   - Trust policy allowing GitHub OIDC from `strands-agents/devtools` (`token.actions.githubusercontent.com`).
   - Permissions for `cdk deploy`: CloudFormation, S3 (CDK assets), IAM, CodeBuild, Logs, and read access to the
     CodeConnections connection.
4. Repo secrets on `strands-agents/devtools`:
   - `STRANDS_ORG_RUNNER_ACCOUNT_ID` — the target AWS account ID.
   - `STRANDS_ORG_RUNNER_CONNECTION_ARN` — the CodeConnections ARN from step 1.

## Workflow `runs-on` label

Jobs in listed repos opt in to a runner with:

```yaml
runs-on: codebuild-strands-agents-linux-${{ github.run_id }}-${{ github.run_attempt }}
# or -windows, or -macos
```

Linux jobs that also need the non-root `runner` user from the buildspec add `buildspec-override:true` to the label.
