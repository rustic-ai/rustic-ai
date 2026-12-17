"""A Google Cloud project's Vertex AI services, as a dependency.

The project, its region and the credentials that reach it are set up once, as
a dependency profile, instead of being typed into every guild that uses them.
"""

import json
import os
from typing import Any, Optional

from google import genai
from google.cloud import language
from google.genai import types
from google.oauth2 import service_account

from rustic_ai.core.guild.agent_ext.depends import DependencyResolver

VERTEX_PROJECT = "vertex_project"
"""The dependency key the Vertex AI agents declare."""

CREDENTIALS_ENV = "GOOGLE_CLOUD_SERVICE_ACCOUNT_KEY"
"""The environment variable holding a service account key's content (its JSON)."""

DEFAULT_LOCATION = "us-central1"

_SCOPES = ["https://www.googleapis.com/auth/cloud-platform"]


class VertexAIProject:
    """A Google Cloud project's Vertex AI services, with the clients that reach them.

    Without credentials, the clients use Google's application default credentials.
    """

    def __init__(self, project_id: str, location: str = DEFAULT_LOCATION, credentials: Optional[Any] = None):
        self.project_id = project_id
        self.location = location
        self.credentials = credentials
        self._genai_client: Optional[genai.Client] = None
        self._language_client: Optional[language.LanguageServiceClient] = None

    @property
    def genai_client(self) -> genai.Client:
        """A Google GenAI client for Vertex AI in this project and region."""
        if self._genai_client is None:
            self._genai_client = genai.Client(
                vertexai=True,
                project=self.project_id,
                location=self.location,
                credentials=self.credentials,
                http_options=types.HttpOptions(api_version="v1"),
            )
        return self._genai_client

    @property
    def language_client(self) -> language.LanguageServiceClient:
        """A Natural Language client, billed to this project."""
        if self._language_client is None:
            self._language_client = language.LanguageServiceClient(
                credentials=self.credentials,
                client_options={"quota_project_id": self.project_id},
            )
        return self._language_client


def credentials_from_env(env: str = CREDENTIALS_ENV) -> Optional[Any]:
    """The service account credentials whose key's content `env` holds, or None when it is unset."""
    content = os.environ.get(env, "").strip()
    if not content:
        return None
    try:
        info = json.loads(content)
    except json.JSONDecodeError as error:
        raise ValueError(f"{env} must hold a service account key's content (JSON), not a path") from error
    if not isinstance(info, dict) or info.get("type") != "service_account":
        raise ValueError(f"{env} must hold a service account key's content (JSON)")
    return service_account.Credentials.from_service_account_info(info, scopes=_SCOPES)


class VertexAIProjectResolver(DependencyResolver[VertexAIProject]):
    """Provides a Google Cloud project's Vertex AI services.

    The credentials are a service account key's content, read from the environment variable the profile's
    credential slot sets (`GOOGLE_CLOUD_SERVICE_ACCOUNT_KEY`). Unset, Google's application default credentials are
    used.
    """

    def __init__(
        self,
        project_id: str,
        location: str = DEFAULT_LOCATION,
        credentials_env: str = CREDENTIALS_ENV,
    ):
        super().__init__()
        if not project_id:
            raise ValueError("project_id is required")
        self.project_id = project_id
        self.location = location or DEFAULT_LOCATION
        self.credentials_env = credentials_env

    def resolve(self, org_id: str, guild_id: str, agent_id: str) -> VertexAIProject:
        return VertexAIProject(
            project_id=self.project_id,
            location=self.location,
            credentials=credentials_from_env(self.credentials_env),
        )


def use_properties_when_unbound(agent: Any) -> None:
    """Serves `vertex_project` from the agent's `project_id` and `location` when the guild binds none.

    This keeps guilds that set those properties working outside Forge. Under Forge, the need is always bound before
    a launch, so the properties are never used there.
    """
    resolvers = agent._dependency_resolvers
    if VERTEX_PROJECT in resolvers:
        return
    project_id = getattr(agent.config, "project_id", None) or os.environ.get("VERTEXAI_PROJECT")
    if not project_id:
        return
    location = getattr(agent.config, "location", None) or os.environ.get("VERTEXAI_LOCATION") or DEFAULT_LOCATION
    # A copy: the mapping may be shared with the guild's other agents.
    agent._dependency_resolvers = {
        **resolvers,
        VERTEX_PROJECT: VertexAIProjectResolver(project_id=project_id, location=location),
    }
