<div align="center">
  <a href="https://strandsagents.com">
    <picture>
      <source media="(prefers-color-scheme: dark)" srcset="https://strandsagents.com/latest/assets/wordmark-github-dark.svg">
      <img src="https://strandsagents.com/latest/assets/wordmark-github-light.svg" alt="Strands" width="320">
    </picture>
  </a>
</div>

# Strands Agents - Shared Workflows & Tools

[![License](https://img.shields.io/badge/License-Apache%202.0-blue.svg)](LICENSE)

This repository contains common GitHub workflows, actions, and shared tooling used across the [Strands Agents](https://strandsagents.com) organization.

## Overview

This repo serves as a central location for:

- **GitHub Actions & Workflows**: Reusable CI/CD workflows for building, testing, and releasing Strands Agents projects
- **Shared Tooling**: Common scripts and utilities used across multiple repositories

## Actions

| Action | Description |
|--------|-------------|
| [`issue-labeler`](issue-labeler/) | Classify issues using an LLM and apply labels from a configurable allowlist |
| [`authorization-check`](authorization-check/) | Check user authorization for workflow triggers |
| [`strands-command`](strands-command/) | Run a Strands agent in GitHub Actions |
| [`strands-factory/action`](strands-factory/action/) | Run a Strands Factory agent from a workflow, authenticated with the job's GitHub OIDC token |

## Tools

| Tool | Description |
|------|-------------|
| [`strands-factory`](strands-factory/) | Reference architecture for a software factory on Strands Agents: an autonomous maintainer agent you deploy to your own AWS account |

## Working on this fork

This repo is a fork of [strands-agents/devtools](https://github.com/strands-agents/devtools). It has two remotes:

| Remote | Points to | Used for |
|---|---|---|
| `origin` | `yaakovtayeb/devtools` (this fork) | Pushing your own work |
| `upstream` | `strands-agents/devtools` (original) | Getting updates only. Its push URL is set to `DISABLE`. |

To check them, run `git remote -v`.

### Get updates from the original project

```bash
git switch main
git fetch upstream
git merge upstream/main
git push
```

Or click **Sync fork** on the fork's GitHub page, then run `git pull`. If a merge conflicts, it's where your changes and upstream's touch the same lines. Fix those files, then `git add` and `git commit`.

### Push your own work

Make each improvement on its own branch:

```bash
git switch -c my-change
# ...edit...
git add -A
git commit -m "Describe the change"
git push -u origin my-change     # -u only the first time; later just: git push
```

When it's ready, merge it into `main` and push:

```bash
git switch main
git merge my-change
git push
```

To offer a change to the original project, open a PR from your branch with `gh pr create --repo strands-agents/devtools`.

> [!WARNING]
> This fork is public. Never commit tokens, `.env` files or account-specific deploy config. Run `git status` before every commit.

## Documentation

For more information about Strands Agents, visit our [documentation](https://strandsagents.com/latest/documentation/docs/).

## Security

See [CONTRIBUTING](CONTRIBUTING.md#security-issue-notifications) for more information.

## License

This project is licensed under the Apache-2.0 License - see the [LICENSE](LICENSE) file for details.
