#!/usr/bin/env python3
"""Write Executor Script for GitHub Operations.

This script reads JSONL artifact files containing deferred GitHub operations
and executes them using functions from github_tools.py. It's designed to run
after the strands-agent-runner to publish any write commands or commits.
"""

import argparse
import inspect
import json
import logging
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict

from github_tools import GitHubOperation, _github_request

# Import write only github_tools functions for dynamic execution
from github_tools import (
    create_issue,
    update_issue, 
    add_issue_comment,
    add_issue_labels,
    create_pull_request,
    update_pull_request,
    reply_to_review_comment,
    add_pr_comment,
)

# Configure structured logging
logging.basicConfig(
    format="%(levelname)s | %(name)s | %(message)s",
    handlers=[logging.StreamHandler()],
    level=logging.INFO
)
logger = logging.getLogger("write_executor")


_PLACEHOLDER_VALUES = {"placeholder", "todo", "tbd", "test", "tmp", "temp", "xxx", "fixme"}

# The writes each mode's skill makes. The file is written by the job that runs the checked-out
# code, so anything else in it is rejected.
_MODE_FUNCTIONS = {
    "reviewer": {"add_pr_comment", "reply_to_review_comment"},
    "refiner": {"add_issue_comment", "update_issue"},
    "bug-verifier": {"add_issue_comment", "add_issue_labels"},
    "release-notes": {"add_issue_comment"},
    "implementer": {
        "add_issue_comment",
        "add_pr_comment",
        "reply_to_review_comment",
        "create_pull_request",
        "update_pull_request",
    },
}


@dataclass(frozen=True)
class Run:
    """The trusted facts of the run whose operations are replayed."""

    issue_id: int
    mode: str
    branch: str
    default_branch: str
    repo: str
    targets: frozenset[int]


def _run_targets(issue_id: int, mode: str, branch: str, head_repo: str, repo: str) -> frozenset[int]:
    """The issues and PRs a run may write to: its own, and for a same-repo implementer its branch's PR and task issue."""
    targets = {issue_id}
    if mode == "implementer" and not head_repo:
        task = re.fullmatch(r"agent-tasks/(\d+)", branch)
        if task:
            targets.add(int(task.group(1)))
        owner = repo.split("/")[0]
        pulls = _github_request("GET", "pulls", repo, params={"head": f"{owner}:{branch}", "state": "open"})
        if isinstance(pulls, list):
            targets.update(pull["number"] for pull in pulls)
    return frozenset(targets)


def _is_placeholder(value: str) -> bool:
    """Check if a string value is an obvious placeholder."""
    return value.strip().lower() in _PLACEHOLDER_VALUES


def _validate_operation(func_name: str, arguments: Dict[str, Any], run: Run) -> str | None:
    """Reject an operation the run's mode does not make, or one aimed anywhere but the run's issue or PR."""
    if func_name not in _MODE_FUNCTIONS.get(run.mode, set()):
        return f"Rejected {func_name}: not allowed in mode '{run.mode}'"
    for param in ("issue_number", "pr_number", "comment_id"):
        if param in arguments and type(arguments[param]) is not int:
            return f"Rejected {func_name}: {param} {arguments[param]!r} is not a number"
    for param in ("issue_number", "pr_number"):
        if param in arguments and arguments[param] not in run.targets:
            return f"Rejected {func_name}: {param} {arguments[param]} is not one of the run's issues or PRs {sorted(run.targets)}"
    if arguments.get("repo") not in (None, run.repo):
        return f"Rejected {func_name}: repo {arguments['repo']!r} is not {run.repo}"
    if func_name == "create_pull_request":
        if (arguments.get("head"), arguments.get("base")) != (run.branch, run.default_branch):
            return f"Rejected {func_name}: must be {run.branch} into {run.default_branch}"
        title = arguments.get("title", "")
        if not title.strip() or _is_placeholder(title):
            return f"Rejected {func_name}: title is placeholder or empty ({title!r})"
    return None


def get_function_mapping() -> Dict[str, Any]:
    """Get mapping of function names to actual functions."""
    return {
        create_issue.tool_name: create_issue,
        update_issue.tool_name: update_issue,
        add_issue_comment.tool_name: add_issue_comment,
        add_issue_labels.tool_name: add_issue_labels,
        create_pull_request.tool_name: create_pull_request,
        update_pull_request.tool_name: update_pull_request,
        reply_to_review_comment.tool_name: reply_to_review_comment,
        add_pr_comment.tool_name: add_pr_comment,
    }


def process_jsonl_file(file_path: Path, run: Run):
    """Process JSONL file and execute operations.
    
    Args:
        file_path: Path to the JSONL artifact file
        run: The run the operations belong to; each one is checked against it
        
    Returns:
        Tuple of (total_operations, successful_operations, failed_operations)
    """
    function_map = get_function_mapping()
    
    logger.info(f"Starting JSONL processing: {file_path}")
    total_ops = 0
    with open(file_path, 'r') as f:
        for line_num, line in enumerate(f, 1):
            line = line.strip()
            if not line:
                continue
                
            total_ops += 1
            logger.info(f"Processing operation {total_ops} (line {line_num})")
            
            try:
                # Parse JSONL entry
                operation: GitHubOperation = json.loads(line)
                func_name = operation.get("function")
                args = operation.get('args', [])
                kwargs = operation.get('kwargs', {})
                
                if not func_name:
                    logger.error(f"Line {line_num}: Missing function name")
                    continue
                
                # Get function from mapping
                if func_name not in function_map:
                    logger.error(f"Line {line_num}: Unknown function '{func_name}'")
                    continue
                
                func = function_map[func_name]

                # Name every argument so positional ones are validated too
                try:
                    arguments = inspect.signature(func).bind(*args, **kwargs).arguments
                except TypeError as e:
                    print(f"::warning::Line {line_num}: Rejected {func_name}: {e}")
                    continue

                # Validate operation before executing
                rejection = _validate_operation(func_name, arguments, run)
                if rejection:
                    print(f"::warning::Line {line_num}: {rejection}")
                    continue

                # A failed create_pull_request falls back to commenting on the run's issue
                if func_name == "create_pull_request":
                    arguments["fallback_issue_id"] = run.issue_id

                # Execute function
                logger.info(f"Executing {func_name} with arguments={arguments}")
                result = func(**arguments)
                
                logger.info(f"Line {line_num}: Operation {func_name} completed successfully")
                logger.info(f"Function output: {str(result)}")
                    
            except Exception as e:
                logger.error(f"Line {line_num}: Execution error - {e}")
                    
    
    logger.info(f"JSONL processing completed.")


def main():
    """Main entry point for the write executor script."""
    parser = argparse.ArgumentParser(
        description="Execute deferred GitHub operations from JSONL artifact files"
    )
    parser.add_argument(
        "artifact_file",
        help="Path to JSONL artifact file containing deferred operations"
    )
    parser.add_argument(
        "--issue-id",
        type=int,
        required=True,
        help="Issue or PR the run was started on"
    )
    parser.add_argument(
        "--mode",
        required=True,
        help="Agent mode of the run (reviewer, implementer, etc.)"
    )
    parser.add_argument(
        "--branch",
        required=True,
        help="Branch the run worked on"
    )
    parser.add_argument(
        "--head-repo",
        default="",
        help="PR head repository for a fork PR; empty otherwise"
    )
    parser.add_argument(
        "--default-branch",
        required=True,
        help="Default branch of the repository"
    )
    
    args = parser.parse_args()
    artifact_path = Path(args.artifact_file)
    repo = os.environ["GITHUB_REPOSITORY"]
    run = Run(
        issue_id=args.issue_id,
        mode=args.mode,
        branch=args.branch,
        default_branch=args.default_branch,
        repo=repo,
        targets=_run_targets(args.issue_id, args.mode, args.branch, args.head_repo, repo),
    )
    
    logger.info(f"Write executor started with artifact file: {artifact_path}")
    logger.info(f"Replaying operations for {run}")
    
    # Check if file exists
    if not artifact_path.exists():
        logger.warning(f"Artifact file not found: {artifact_path}")
        logger.warning("No deferred operations to execute")
        return
    
    # Check if file is empty
    if artifact_path.stat().st_size == 0:
        logger.info("Artifact file is empty")
        logger.info("No deferred operations to execute")
        return
    
    # Set environment to enable write operations
    os.environ['GITHUB_WRITE'] = 'true'
    logger.info("GitHub write mode enabled")
    
    logger.info(f"Processing deferred operations from: {artifact_path}")
    
    # Process the JSONL file
    process_jsonl_file(artifact_path, run)

if __name__ == "__main__":
    main()
