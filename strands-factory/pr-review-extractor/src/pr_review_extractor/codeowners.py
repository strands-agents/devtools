"""GitHub CODEOWNERS parser and path matcher."""

from __future__ import annotations

import fnmatch
import re
from pathlib import PurePosixPath

from pr_review_extractor.models import CodeownersRule


def parse_codeowners(content: str) -> list[CodeownersRule]:
    """Parse a GitHub CODEOWNERS file into ordered rules."""
    rules: list[CodeownersRule] = []
    for raw_line in content.splitlines():
        # Drop full-line comments and inline comments preceded by whitespace
        parts = re.split(r"\s+#", raw_line.strip(), maxsplit=1)[0].split()
        if len(parts) < 2 or parts[0].startswith("#"):
            continue
        owners = [p.lstrip("@").lower() for p in parts[1:] if "@" in p]
        if owners:
            rules.append(CodeownersRule(pattern=parts[0], owners=owners))
    return rules


def _pattern_matches_path(pattern: str, file_path: str) -> bool:
    """Approximate GitHub CODEOWNERS gitignore-style path matching."""
    norm_path = file_path.lstrip("/")
    if not norm_path:
        return False
    if pattern == "*":
        return True
    cleaned = pattern.lstrip("/")
    if pattern.endswith("/"):
        prefix = cleaned.rstrip("/")
        if pattern.startswith("/"):
            return norm_path == prefix or norm_path.startswith(prefix + "/")
        # Unanchored directory pattern matches any path segment
        if "/" not in prefix:
            return prefix in PurePosixPath(norm_path).parts[:-1] or norm_path.startswith(prefix + "/")
        return norm_path.startswith(prefix + "/") or f"/{prefix}/" in f"/{norm_path}"
    if pattern.startswith("/") or "/" in cleaned:
        return _glob_match(norm_path, cleaned)
    # Pattern without slash matches basename or full path
    return fnmatch.fnmatch(PurePosixPath(norm_path).name, cleaned) or _glob_match(norm_path, cleaned)


_GLOB_TOKENS = {"**/": "(?:.*/)?", "**": ".*", "*": "[^/]*", "?": "[^/]"}


def _glob_match(path: str, pattern: str) -> bool:
    """Match a POSIX path against a glob pattern supporting '**' (single '*' stops at '/')."""
    if "**" not in pattern:
        return fnmatch.fnmatch(path, pattern)
    regex = re.sub(
        r"\*\*/|\*\*|\*|\?|[^*?]+",
        lambda m: _GLOB_TOKENS.get(m.group(0)) or re.escape(m.group(0)),
        pattern,
    )
    return re.match(f"^{regex}$", path) is not None


def owners_for_path(rules: list[CodeownersRule], file_path: str | None) -> list[str]:
    """Return the effective CODEOWNERS list for file_path (last matching rule wins)."""
    if not file_path or not rules:
        return []
    return next((r.owners for r in reversed(rules) if _pattern_matches_path(r.pattern, file_path)), [])


def all_individual_codeowners(rules: list[CodeownersRule]) -> dict[str, list[str]]:
    """Map individual GitHub logins (excluding @org/team entries) to their owned patterns."""
    mapping: dict[str, list[str]] = {}
    for rule in rules:
        for owner in rule.owners:
            # Skip org/team entries and emails when mapping individual usernames
            if "/" in owner or "@" in owner:
                continue
            mapping.setdefault(owner, []).append(rule.pattern)
    return mapping
