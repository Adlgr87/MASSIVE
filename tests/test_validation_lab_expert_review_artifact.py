"""Integrity checks for the AI-assisted expert-review literature package."""

from __future__ import annotations

from collections import Counter
from pathlib import Path

import pytest
import yaml

from massive.core.validation_lab import __main__ as cli

REPO_ROOT = Path(__file__).resolve().parents[1]
REVIEW_PATH = REPO_ROOT / "configs/validation_lab/expert_review.yaml"
REQUIRED_PHENOMENA = {
    "spiral_of_silence",
    "institutional_distrust",
    "influencer_vs_peer",
    "economic_interest",
    "identity_anchor",
    "strategic_voting",
}
ALLOWED_CLASSIFICATIONS = {
    "captured",
    "capturable_with_existing_parameter",
    "requires_new_module",
}


@pytest.fixture
def review_payload() -> dict:
    payload = yaml.safe_load(REVIEW_PATH.read_text(encoding="utf-8"))
    assert isinstance(payload, dict)
    return payload


def test_ai_assisted_package_is_explicitly_not_human_signoff(review_payload: dict) -> None:
    assert review_payload["status"] == "draft"
    assert review_payload["review_type"] == "ai_assisted_literature_review"
    assert review_payload["human_signoff"] is False
    assert review_payload["signoff"]["status"] == "pending_human_expert"

    result = cli._expert_review_status(
        {
            "expert_review": {
                "required": True,
                "path": str(REVIEW_PATH),
                "required_phenomena": sorted(REQUIRED_PHENOMENA),
            }
        }
    )
    assert result["status"] == "BLOCKED"
    assert result["human_signoff"] is False
    assert "human_signoff must be true" in result["reason"]


def test_required_phenomena_have_two_distinct_independent_reviews(review_payload: dict) -> None:
    phenomena = review_payload["phenomena"]
    identifiers = [phenomenon["id"] for phenomenon in phenomena]
    assert len(identifiers) == len(set(identifiers))
    assert set(identifiers) == REQUIRED_PHENOMENA
    assert set(review_payload["required_phenomena"]) == REQUIRED_PHENOMENA

    roster = [reviewer["id"] for reviewer in review_payload["reviewers"]]
    assert len(roster) == len(set(roster))
    assert set(roster) == {"ai-reviewer-a", "ai-reviewer-b"}

    for phenomenon in phenomena:
        reviews = phenomenon["reviews"]
        reviewer_ids = [review["reviewer"] for review in reviews]
        assert len(reviews) == 2
        assert len(set(reviewer_ids)) == 2
        assert set(reviewer_ids) <= set(roster)
        assert all(review["reviewer_type"] == "ai" for review in reviews)
        assert all(review["classification"] in ALLOWED_CLASSIFICATIONS for review in reviews)
        assert all(review["limitations"] for review in reviews)


def test_every_review_has_real_academic_locators_and_claim_limitations(
    review_payload: dict,
) -> None:
    for phenomenon in review_payload["phenomena"]:
        for review in phenomenon["reviews"]:
            assert review["evidence"]
            for source in review["evidence"]:
                assert {
                    "title",
                    "authors",
                    "year",
                    "doi_or_url",
                    "supported_claim",
                } <= source.keys()
                assert source["title"].strip()
                assert source["authors"].strip()
                assert isinstance(source["year"], int)
                assert source["doi_or_url"].startswith(("https://doi.org/", "http://", "https://"))
                assert source["supported_claim"].strip()
                assert source["source_limitations"].strip()


def test_expected_classification_is_only_set_for_clear_two_review_consensus(
    review_payload: dict,
) -> None:
    for phenomenon in review_payload["phenomena"]:
        expected = phenomenon["expected_classification"]
        classifications = [review["classification"] for review in phenomenon["reviews"]]
        if expected is not None:
            assert expected in ALLOWED_CLASSIFICATIONS
            assert classifications.count(expected) == 2
            assert all(review["confidence"] == "high" for review in phenomenon["reviews"])


def test_declared_agreement_matches_independent_reviews(review_payload: dict) -> None:
    agreements: list[float] = []
    for phenomenon in review_payload["phenomena"]:
        expected = phenomenon["expected_classification"]
        if expected is None:
            continue
        classifications = [review["classification"] for review in phenomenon["reviews"]]
        agreements.append(classifications.count(expected) / len(classifications))

    computed = sum(agreements) / len(agreements) if agreements else None
    declared = review_payload["inter_rater_agreement"]
    if computed is None:
        assert declared is None
    else:
        assert declared == pytest.approx(computed)
    assert Counter(
        review["reviewer"] for p in review_payload["phenomena"] for review in p["reviews"]
    ) == {
        "ai-reviewer-a": 6,
        "ai-reviewer-b": 6,
    }
