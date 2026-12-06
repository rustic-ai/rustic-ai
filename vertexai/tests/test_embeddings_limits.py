"""Vertex AI embeddings report their model's input limit to text splitters."""

from unittest.mock import patch

import pytest

from rustic_ai.vertexai.agent_ext.embeddings import VertexAIEmbeddingsResolver


def limit(**kwargs):
    with patch("rustic_ai.vertexai.client.genai.Client"):
        resolver = VertexAIEmbeddingsResolver(conf={"project_id": "project", "location": "us-central1"}, **kwargs)
    return resolver.resolve("org", "guild", "agent").max_input_tokens


def test_known_models_report_their_limit():
    assert limit() == 2048
    assert limit(model_name="gemini-embedding-001") == 2048


def test_a_set_limit_wins_and_unknown_models_report_none():
    assert limit(max_input_tokens=1000) == 1000
    assert limit(model_name="custom-embedder") is None


def test_a_limit_below_one_is_refused():
    with pytest.raises(ValueError):
        limit(max_input_tokens=0)
