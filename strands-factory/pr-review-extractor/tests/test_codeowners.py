"""Tests for GitHub CODEOWNERS parsing and path matching."""

from pr_review_extractor.codeowners import (
    all_individual_codeowners,
    owners_for_path,
    parse_codeowners,
)

SAMPLE_CODEOWNERS = """
# Default owners
* @org-team/core @Alice

# SDK core
/src/harness/ @Bob @Carol # inline comment
/src/harness/async/**/*.py @Dave
*.md @DocsMaintainer
"""


def test_parse_codeowners_extracts_rules_and_strips_comments() -> None:
    rules = parse_codeowners(SAMPLE_CODEOWNERS)
    assert len(rules) == 4
    assert rules[0].pattern == "*"
    assert rules[0].owners == ["org-team/core", "alice"]
    assert rules[1].pattern == "/src/harness/"
    assert rules[1].owners == ["bob", "carol"]


def test_owners_for_path_last_matching_rule_wins() -> None:
    rules = parse_codeowners(SAMPLE_CODEOWNERS)
    assert owners_for_path(rules, "README.md") == ["docsmaintainer"]
    assert owners_for_path(rules, "src/harness/client.py") == ["bob", "carol"]
    assert owners_for_path(rules, "src/harness/async/runner/loop.py") == ["dave"]
    assert owners_for_path(rules, "scripts/release.sh") == ["org-team/core", "alice"]
    assert owners_for_path(rules, None) == []


def test_all_individual_codeowners_excludes_teams() -> None:
    rules = parse_codeowners(SAMPLE_CODEOWNERS)
    individuals = all_individual_codeowners(rules)
    assert "org-team/core" not in individuals
    assert individuals["alice"] == ["*"]
    assert individuals["bob"] == ["/src/harness/"]
    assert individuals["dave"] == ["/src/harness/async/**/*.py"]
