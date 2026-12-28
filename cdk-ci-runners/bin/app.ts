#!/usr/bin/env node
import "source-map-support/register";
import * as cdk from "aws-cdk-lib";
import { CodeBuildRunnerStack } from "../lib/codebuild-runner-stack";

// Inputs come from CDK context (-c key=value) so the GitHub deploy workflow and local invocations share one path.
// account is populated by the workflow from the STRANDS_ORG_RUNNER_ACCOUNT_ID secret (as CDK_DEFAULT_ACCOUNT).
const app = new cdk.App();

const account = process.env.CDK_DEFAULT_ACCOUNT;
const connectionArn = app.node.tryGetContext("connectionArn") as string | undefined;
const organization = "strands-agents";
const projectName = "strands-agents";

// Hard-coded allow-list. Each repo listed here can start a CodeBuild runner in the deploy account, so additions
// are a security-relevant change: edit this file, review the PR, and redeploy. Public repos on this list also need
// Actions settings that require approval for fork-PR workflow runs (see cdk-ci-runners/README.md).
const REPOSITORIES = ["harness-sdk", "evals"];

if (!connectionArn) {
  throw new Error("Missing required context: -c connectionArn=arn:aws:codeconnections:...");
}

// Linux + Windows share a region close to GitHub; the macOS fleet lives in ap-southeast-2 due to US capacity.
new CodeBuildRunnerStack(app, "StrandsCodeBuildStack", {
  env: { account, region: "us-east-1" },
  connectionArn,
  organization,
  repositories: REPOSITORIES,
  projectName,
  description: "CodeBuild GitHub Actions runners: Linux + Windows projects for the strands-agents organization",
});

new CodeBuildRunnerStack(app, "StrandsCodeBuildMacosStack", {
  env: { account, region: "ap-southeast-2" },
  connectionArn,
  organization,
  repositories: REPOSITORIES,
  projectName: `${projectName}-macos`,
  macos: true,
  description: "CodeBuild GitHub Actions runners: reserved macOS fleet for the strands-agents organization",
});
