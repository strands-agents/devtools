# Strands Factory: agent guidance

## Prefer generic interfaces to new tools

Before adding a tool to Strandly, check whether a skill can do the job with what it already has.
Usually it can: `shell` in the sandbox with the AWS CLI, boto3 or the Strands SDK, `read`/`write`,
`subagent`, `use_github`.

- **Grant permissions, not tools.** If a skill needs an AWS API, give the sandbox role that
  permission, scoped to the resource (`infra/stacks/sandbox_stack.py`), and have the skill call the
  API from the shell. Don't wrap the API in a tool. The sandbox has one role, so every session's
  shell gets its grants, including PR reviews that run untrusted code. Give it reads; put writes a
  workflow needs on a role the harness hands only to that workflow's runs
  (`core/workflow_credentials.py`).
- **Put the know-how in the skill.** How to call the API, in what order, and with what checks goes
  in the skill's text, not in tool code.
- **One generic operation over many narrow ones.** If a tool is still needed, give it the whole
  interface (e.g. create, read, update and delete), not the one action today's caller uses.
- **Remove a tool when a generic path can replace it.** Every tool is code to test, scope and
  explain in the prompt.
