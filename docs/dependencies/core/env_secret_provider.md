# EnvSecretProviderDependencyResolver

The `EnvSecretProviderDependencyResolver` provides a secure way for agents to access sensitive configuration values like API keys, credentials, and tokens from environment variables, without exposing the actual secrets in code or configuration files.

## Overview

- **Type**: `DependencyResolver[SecretProvider]`
- **Provided Dependency**: `EnvSecretProvider`
- **Package**: `rustic_ai.core.guild.agent_ext.depends.secrets.env_secret_provider`

## Features

- **Environment-Based**: Retrieves secrets from environment variables
- **Scoped Secrets**: A secret can be set for one agent, a guild, an organization, or for all

## Configuration

The resolver takes no properties.

## Usage

### Guild Configuration

```python
from rustic_ai.core.guild.builders import GuildBuilder
from rustic_ai.core.guild.dsl import DependencySpec

guild_builder = (
    GuildBuilder("my_guild", "Secret Guild", "Guild with access to environment secrets")
    .add_dependency_resolver(
        "secrets",
        DependencySpec(
            class_name="rustic_ai.core.guild.agent_ext.depends.secrets.env_secret_provider.EnvSecretProviderDependencyResolver"
        )
    )
)
```

### Agent Usage

```python
from rustic_ai.core.guild import Agent, agent
from rustic_ai.core.guild.agent_ext.depends.secrets.env_secret_provider import EnvSecretProvider

class ApiAgent(Agent):
    @agent.processor(clz=ApiRequest, depends_on=["secrets"])
    def call_api(self, ctx: agent.ProcessContext, secrets: EnvSecretProvider):
        # Get API key from the environment variable API_KEY
        api_key = secrets.get_secret("api_key")
        
        # Get API URL from the environment variable API_URL, or use a default
        api_url = secrets.get_secret("api_url") or "https://api.example.com"
        
        # Use the secrets to make an API call
        response = self._make_api_call(api_url, api_key, ctx.payload.request_data)
        
        ctx.send_dict({"response": response})
        
    def _make_api_call(self, url, key, data):
        # Implementation of API call
        return {"status": "success", "data": "API response"}
```

## Secret Retrieval

The `EnvSecretProvider` class provides this method:

| Method | Description |
|--------|-------------|
| `get_secret(key: str) -> Optional[str]` | Get a secret by name, or `None` if it isn't set |

## Environment Variable Naming

For a secret named `"api_key"`, the provider reads these environment variables, and returns the first that is set:

1. `{ORGANIZATION_ID}_{GUILD_ID}_{AGENT_ID}_API_KEY`: for one agent
2. `{ORGANIZATION_ID}_{GUILD_ID}_API_KEY`: for a guild
3. `{ORGANIZATION_ID}_API_KEY`: for an organization
4. `API_KEY`: for all

The IDs and the secret's name are upper-cased, and otherwise used as they are.

## Security Best Practices

1. **Don't hardcode secrets**: Never include actual secrets in your code or configuration files
2. **Use environment variables**: Set secrets as environment variables or use a secure secret management service
3. **Limit access**: Only provide access to secrets that agents actually need
4. **Rotate secrets**: Regularly update API keys and other credentials
5. **Review logs**: Ensure secrets aren't accidentally logged

## Examples

### Setting Environment Variables

```bash
# Set environment variables before starting your application
export API_KEY=your_api_key_here
export DATABASE_URL=postgresql://user:password@localhost/db
```

### Using Guild-Specific Secrets

To give a guild its own secret, put the organization's and the guild's IDs in the variable's name. For the guild `payment_guild` of the organization `acme`:

```bash
export ACME_PAYMENT_GUILD_API_KEY=the_payment_guilds_key
```

The agent's code stays the same:

```python
@agent.processor(clz=ConfigRequest, depends_on=["secrets"])
def handle_config(self, ctx: agent.ProcessContext, secrets: EnvSecretProvider):
    # ACME_PAYMENT_GUILD_API_KEY in payment_guild, API_KEY in guilds without their own key
    api_key = secrets.get_secret("api_key")
    
    ctx.send_dict({"configured": api_key is not None})
```

### Fallback to Default Values

```python
@agent.processor(clz=ServerRequest, depends_on=["secrets"])
def handle_server_request(self, ctx: agent.ProcessContext, secrets: EnvSecretProvider):
    # get_secret returns None if SERVER_URL isn't set
    server_url = secrets.get_secret("server_url") or "http://localhost:8080"
    
    ctx.send_dict({"server": server_url})
```

## Use Cases

- **API Integration**: Securely use API keys for external services
- **Database Access**: Store database connection credentials
- **Authentication**: Manage authentication tokens for services
- **Configuration**: Centralize sensitive configuration
- **Multi-Environment Setup**: Different secrets for development, testing, and production

## Alternative Secret Managers

For more advanced secret management needs, consider:

- Using a cloud-based secret manager (AWS Secrets Manager, Google Secret Manager, Azure Key Vault)
- Implementing a custom `DependencyResolver` that integrates with your preferred secret management solution
- Using Hashicorp Vault or similar tools for enterprise-grade secret management 