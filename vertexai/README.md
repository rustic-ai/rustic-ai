# Rustic AI VertexAI

Rustic AI module supporting integration with [Vertex AI](https://cloud.google.com/vertex-ai)

## Prerequisites
1. Using this module requires a Google Cloud Account project with Vertex AI API enabled. The account must have the role `Vertex AI User`.
2. `gcloud CLI` for local development.

## Installing

```shell
pip install rusticai-vertexai
```
**Note:** It depends on [rusticai-core](https://pypi.org/project/rusticai-core/)

## Building from Source

```shell
poetry install --with dev
poetry build
```

## The Vertex AI project dependency

`ContentModerationAgent` and `VertexAiImagenAgent` take their project from a `vertex_project` dependency, served by
`rustic_ai.vertexai.agent_ext.project.VertexAIProjectResolver`:

```python
dependency_map = {
    "vertex_project": DependencySpec(
        class_name="rustic_ai.vertexai.agent_ext.project.VertexAIProjectResolver",
        properties={"project_id": "<project-id>", "location": "us-central1"},
    )
}
```

The resolver reads a service account key's content (its JSON, not a path) from `GOOGLE_CLOUD_SERVICE_ACCOUNT_KEY`.
Without it, Google's application default credentials are used.

A guild that binds no `vertex_project` can set the agents' `project_id` and `location` properties, or the
environment variables below, instead.

## Usage
The library also supports using environment variables `VERTEXAI_PROJECT` and `VERTEXAI_LOCATION` in addition to the ones supported by [Google Cloud AI Platform SDK](https://cloud.google.com/python/docs/reference/aiplatform/latest) 
```shell
export VERTEXAI_PROJECT=<project-id>
export VERTEXAI_LOCATION=<location>
```

For local development/use, ensure the account you are using has the roles/permissions of `Vertex AI User` and `Service Usage Consumer` at the minimum.
Login using `gcloud CLI` in a terminal
```shell
gcloud auth application-default login
gcloud auth application-default set-quota-project <project-id>
```
For more options/details, [refer Google Cloud docs](https://cloud.google.com/docs/authentication/set-up-adc-local-dev-environment).

On Cloud, It's recommended to use Google Workload Identity.
