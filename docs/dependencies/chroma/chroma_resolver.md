# ChromaResolver

The `ChromaResolver` provides a vector database for storing, retrieving, and searching vector embeddings. It leverages the [Chroma](https://docs.trychroma.com/) vector database to enable semantic search and retrieval-augmented generation (RAG) capabilities for agents.

## Overview

- **Type**: `DependencyResolver[VectorStore]`
- **Provided Dependency**: `Chroma`, a `VectorStore`
- **Package**: `rustic_ai.chroma.agent_ext.vectorstore`

## Features

- **Vector Storage**: Store document embeddings in a persistent database
- **Semantic Search**: Find semantically similar documents based on vector similarity
- **Metadata Filtering**: Filter search results based on metadata
- **Document Management**: Add, update, delete, and retrieve documents

## Configuration

| Parameter | Type | Description | Default |
|-----------|------|-------------|---------|
| `chroma_settings` | `Dict[str, Any]` | Chroma's own client settings, such as `persist_directory` | `{}` |

It also needs an `embeddings` dependency, which turns text into vectors. Each agent gets a collection of its own.

## Usage

### Guild Configuration

```python
from rustic_ai.core.guild.builders import GuildBuilder
from rustic_ai.core.guild.dsl import DependencySpec

guild_builder = (
    GuildBuilder("vector_guild", "Vector Search Guild", "Guild with vector search capabilities")
    .add_dependency_resolver(
        "vectorstore",
        DependencySpec(
            class_name="rustic_ai.chroma.agent_ext.vectorstore.ChromaResolver",
            properties={"chroma_settings": {"persist_directory": "/path/to/chroma_db"}}
        )
    )
    .add_dependency_resolver(
        "embeddings",
        DependencySpec(
            class_name="rustic_ai.langchain.agent_ext.embeddings.openai.OpenAIEmbeddingsResolver",
            properties={"model_name": "text-embedding-3-small"}
        )
    )
)
```

### Agent Usage

```python
from rustic_ai.core.guild import Agent, agent
from rustic_ai.core.guild.agent_ext.depends.vectorstore import VectorStore
from rustic_ai.core.agents.commons.media import Document

class VectorSearchAgent(Agent):
    @agent.processor(clz=DocumentUpsertRequest, depends_on=["vectorstore"])
    def add_documents(self, ctx: agent.ProcessContext, vectorstore: VectorStore):
        # Create documents
        documents = [
            Document(
                id="doc1",
                content="Artificial intelligence is transforming industries worldwide.",
                metadata={"source": "article", "category": "technology"}
            ),
            Document(
                id="doc2",
                content="Machine learning models require large amounts of training data.",
                metadata={"source": "textbook", "category": "technology"}
            )
        ]
        
        # Add documents to vector store
        response = vectorstore.upsert(documents)
        
        ctx.send_dict({
            "success_count": len(response.succeeded),
            "failed_count": len(response.failed)
        })
    
    @agent.processor(clz=SearchRequest, depends_on=["vectorstore"])
    def search_documents(self, ctx: agent.ProcessContext, vectorstore: VectorStore):
        query = ctx.payload.query
        
        # Perform semantic search
        results = vectorstore.similarity_search(
            query=query,
            k=5,  # Number of results to return
            metadata_filter={"category": "technology"}  # Optional metadata filter
        )
        
        # Send back search results
        ctx.send_dict({
            "query": query,
            "results": [
                {
                    "text": result.document.content,
                    "metadata": result.document.metadata,
                    "score": result.score
                }
                for result in results.results
            ]
        })
```

## Document Structure

Documents in the vector store have these components:

- **ID**: Unique identifier for the document
- **Content**: The document's text
- **Metadata**: Key-value pairs of additional information about the document
- **Embedding**: Vector representation of the document (generated automatically)

## API Reference

The `Chroma` class provides these primary methods:

| Method | Description |
|--------|-------------|
| `upsert(documents: List[Document]) -> UpsertResponse` | Add or update documents |
| `similarity_search(query: str, k: int = 4, metadata_filter: Optional[Dict[str, str]] = None) -> VectorSearchResults` | Search for similar documents |
| `delete(ids: Optional[List[str]] = None) -> Optional[bool]` | Delete documents by IDs (or all if None) |
| `get_by_ids(ids: List[str]) -> List[Document]` | Retrieve documents by IDs |

## Example: Retrieval-Augmented Generation (RAG)

```python
@agent.processor(clz=RAGRequest, depends_on=["vectorstore", "llm"])
def answer_with_rag(self, ctx: agent.ProcessContext, vectorstore: VectorStore, llm: LLM):
    query = ctx.payload.query
    
    # Step 1: Retrieve relevant documents
    search_results = vectorstore.similarity_search(query, k=3)
    
    # Step 2: Build context from retrieved documents
    context = "\n\n".join([result.document.content for result in search_results.results])
    
    # Step 3: Generate answer using LLM with context
    request = ChatCompletionRequest(
        messages=[
            SystemMessage(
                content=f"Answer the question based on the following context:\n\n{context}"
            ),
            UserMessage(content=query)
        ]
    )
    
    response = llm.completion(request)
    
    # Step 4: Return the answer with sources
    ctx.send_dict({
        "answer": response.choices[0].message.content,
        "sources": [
            {"text": result.document.content, "metadata": result.document.metadata}
            for result in search_results.results
        ]
    })
```

## Persistence

The database is saved to disk, in `persist_directory`. Without one, it goes to a `chroma` folder in the directory the process runs in.

For production use, always specify a `persist_directory` so that data is kept where you expect it.

## Embeddings

The `embeddings` dependency decides how text becomes vectors. `rustic_ai.langchain.agent_ext.embeddings.openai.OpenAIEmbeddingsResolver` uses OpenAI's models, and `rustic_ai.vertexai.agent_ext.embeddings.VertexAIEmbeddingsResolver` uses Google's.

## Performance Considerations

- **Document Size**: Keep documents reasonably sized (chunking large documents is recommended)
- **Collection Size**: Very large collections may require more resources
- **Query Frequency**: High-volume search may require scaling the Chroma backend

## Related Resolvers

- [OpenAIEmbeddingsResolver](../langchain/openai_embeddings.md) - For generating embeddings with OpenAI models 