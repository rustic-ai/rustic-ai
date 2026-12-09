import pytest


@pytest.fixture(autouse=True)
def reader_profile_root(tmp_path_factory, monkeypatch):
    """Keep the Web Reader's default browser profile out of the user's home folder."""
    root = tmp_path_factory.mktemp("reader-profile")
    monkeypatch.setattr("rustic_ai.playwright.agent.default_profile_root", lambda: str(root))
    return root
