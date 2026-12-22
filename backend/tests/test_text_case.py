"""Sentence case for visual-content labels (flowcharts, infographics,
diagrams) - uses the exact corrections and examples given in the client's
own specification as regression cases."""

from __future__ import annotations

import pytest

from app.course.text_case import to_sentence_case


@pytest.mark.parametrize(
    "text, expected",
    [
        ("IAM: Bad practices vs Good practices", "IAM: Bad practices vs. good practices"),
        ("AdminPolicy", "Admin policy"),
        ("Wildcard policy", "Wildcard policy"),
        ("OldTeamPolicy", "Old team policy"),
        ("DevOpsPolicy", "DevOps policy"),
        ("AnalyticsPolicy", "Analytics policy"),
    ],
)
def test_the_clients_own_required_corrections(text, expected):
    assert to_sentence_case(text) == expected


@pytest.mark.parametrize(
    "text, expected",
    [
        ("Manage User Credentials", "Manage user credentials"),
        ("Apply Security Policies", "Apply security policies"),
        ("Configure User Groups", "Configure user groups"),
        ("Review Access Permissions", "Review access permissions"),
    ],
)
def test_title_case_labels_become_sentence_case(text, expected):
    assert to_sentence_case(text) == expected


@pytest.mark.parametrize(
    "text, expected",
    [
        ("python", "Python"),
        ("javascript", "JavaScript"),
        ("devops", "DevOps"),
        ("api", "API"),
        ("rest api", "REST API"),
        ("iam", "IAM"),
        ("sql", "SQL"),
        ("github", "GitHub"),
        ("aws", "AWS"),
    ],
)
def test_technical_terms_get_their_official_casing(text, expected):
    assert to_sentence_case(text) == expected


def test_an_unrecognised_short_all_caps_word_is_kept_as_a_likely_acronym():
    assert to_sentence_case("Configure VPC peering") == "Configure VPC peering"


def test_a_common_short_word_in_all_caps_is_not_mistaken_for_an_acronym():
    assert to_sentence_case("THE wrong approach") == "The wrong approach"


def test_a_word_with_internal_capitals_not_in_the_dictionary_is_preserved():
    assert to_sentence_case("Use iPhone settings") == "Use iPhone settings"


def test_already_correct_sentence_case_is_left_unmodified():
    assert to_sentence_case("Already correct label") == "Already correct label"


def test_blank_and_whitespace_only_text_pass_through():
    assert to_sentence_case("") == ""
    assert to_sentence_case("   ") == "   "


@pytest.mark.parametrize(
    "text",
    [
        "IAM: Bad practices vs Good practices",
        "AdminPolicy",
        "DevOpsPolicy",
        "Manage User Credentials",
        "rest api",
        "Already correct label",
        "",
    ],
)
def test_the_function_is_idempotent(text):
    once = to_sentence_case(text)
    assert to_sentence_case(once) == once
