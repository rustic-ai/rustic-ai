from unittest.mock import MagicMock, patch

from rustic_ai.fact_checker.agent import (
    Claim,
    ClaimReview,
    ClaimsResponse,
    FactCheckerAgent,
    Publisher,
)


@patch("rustic_ai.fact_checker.agent.build")
@patch("rustic_ai.fact_checker.agent.spacy.load", side_effect=OSError)
def test_initializes_without_optional_spacy_model(_load, build):
    agent = FactCheckerAgent()

    build.assert_not_called()
    assert agent.service is None
    assert agent.nlp.lang == "en"
    assert "spacytextblob" in agent.nlp.pipe_names


@patch.dict("os.environ", {"GOOGLE_CLOUD_API_KEY": "test-key"})
@patch("rustic_ai.fact_checker.agent.build")
def test_uses_configured_google_api_key(build):
    agent = FactCheckerAgent.__new__(FactCheckerAgent)
    with patch("rustic_ai.fact_checker.agent.spacy.load"):
        FactCheckerAgent.__init__(agent)

    build.assert_called_once_with("factchecktools", "v1alpha1", developerKey="test-key")


def test_calculate_verdict_and_supporting_urls():
    agent = FactCheckerAgent.__new__(FactCheckerAgent)
    agent.nlp = MagicMock()
    response = ClaimsResponse(
        claims=[
            Claim(
                text="A claim",
                claimReview=[
                    ClaimReview(
                        publisher=Publisher(name="Reviewer"),
                        textualRating="False",
                        url="https://example.com/review",
                    )
                ],
            )
        ]
    )

    verdict, urls = agent.calculate_verdict_and_supporting_urls(response)

    assert verdict == "False"
    assert urls == ["https://example.com/review"]


def agent_with_service(service):
    agent = FactCheckerAgent.__new__(FactCheckerAgent)
    agent.service = service
    agent.nlp = MagicMock()
    return agent


def test_without_a_key_nothing_is_reported():
    agent = agent_with_service(None)

    assert agent.fact_check("Social media boosts free speech") == []


def test_with_a_key_and_no_matching_claims_says_so():
    agent = agent_with_service(MagicMock())
    with patch.object(FactCheckerAgent, "get_claims", return_value=ClaimsResponse(claims=[])):
        messages = agent.fact_check("Social media boosts free speech")

    assert [message.text for message in messages] == [
        "🔍 No claims found for this claim: Social media boosts free speech<br>"
    ]


def test_with_a_key_a_found_claim_is_reported_with_its_verdict():
    agent = agent_with_service(MagicMock())
    response = ClaimsResponse(
        claims=[
            Claim(
                text="Social media boosts free speech",
                claimReview=[
                    ClaimReview(
                        publisher=Publisher(name="Reviewer"),
                        textualRating="False",
                        url="https://example.com/review",
                    )
                ],
            )
        ]
    )
    with patch.object(FactCheckerAgent, "get_claims", return_value=response):
        messages = agent.fact_check("Social media boosts free speech")

    assert "Likely FALSE" in messages[0].text
    assert messages[1].query == "Social media boosts free speech"
