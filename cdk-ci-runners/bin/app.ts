#!/usr/bin/env node
import "source-map-support/register";
import * as cdk from "aws-cdk-lib";
import { CodeBuildRunnerStack } from "../lib/codebuild-runner-stack";

// Inputs come from CDK context (-c key=value) so the GitHub deploy workflow and local invocations share one path.
// account is populated by the workflow from the STRANDS_ORG_RUNNER_ACCOUNT_ID secret (as CDK_DEFAULT_ACCOUNT).
const app = new cdk.App();

const account = process.env.CDK_DEFAULT_ACCOUNT;
const connectionArn = app.node.tryGetContext("connectionArn") as string | undefined;
const organization = (app.node.tryGetContext("organization") as string | undefined) ?? "strands-agents";
const repositoriesContext = app.node.tryGetContext("repositories") as string | undefined;
const projectName = (app.node.tryGetContext("projectName") as string | undefined) ?? "strands-agents";

if (!connectionArn) {
  throw new Error("Missing required context: -c connectionArn=arn:aws:codeconnections:...");
}
if (!repositoriesContext) {
  throw new Error("Missing required context: -c repositories=repo1,repo2");
}
const repositories = repositoriesContext.split(",").map((r) => r.trim()).filter(Boolean);

// Linux + Windows share a region close to GitHub; the macOS fleet lives in ap-southeast-2 due to US capacity.
new CodeBuildRunnerStack(app, "StrandsCodeBuildStack", {
  env: { account, region: "us-east-1" },
  connectionArn,
  organization,
  repositories,
  projectName,
  description: "CodeBuild GitHub Actions runners: Linux + Windows projects for the strands-agents organization",
});

new CodeBuildRunnerStack(app, "StrandsCodeBuildMacosStack", {
  env: { account, region: "ap-southeast-2" },
  connectionArn,
  organization,
  repositories,
  projectName: `${projectName}-macos`,
  macos: true,
  description: "CodeBuild GitHub Actions runners: reserved macOS fleet for the strands-agents organization",
});
