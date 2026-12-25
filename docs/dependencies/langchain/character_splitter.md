# CharacterSplitterResolver

The `CharacterSplitterResolver` provides a text splitting service that divides text into smaller chunks based on character separators. This is particularly useful for processing large documents before embedding or generating summaries.

## Overview

- **Type**: `DependencyResolver[TextSplitter]`
- **Provided Dependency**: `CharacterSplitter`
- **Package**: `rustic_ai.langchain.agent_ext.text_splitter.character_splitter`

## Features

- **Character-Based Splitting**: Split text at specified separator characters
- **Configurable Chunk Size**: Control the approximate size of each text chunk
- **Chunk Overlap**: Define overlap between chunks to maintain context
- **Regular Expressions**: Split at a pattern instead of a fixed separator

## Configuration

The resolver takes:

| Parameter | Type | Description | Default |
|-----------|------|-------------|---------|
| `conf` | `dict` | The splitter's settings (`CharacterSplitterConf`, below) | `{}` |
| `embeddings_key` | `str` | Key of the embeddings whose input limit chunks fit | `"embeddings"` |
| `fit_to_embeddings` | `bool` | Lower `chunk_size` to the embeddings' input limit | `True` |

`conf` holds:

| Field | Type | Description | Default |
|-------|------|-------------|---------|
| `separator` | `str` | Character(s) to split on | `"\n\n"` (blank line) |
| `is_separator_regex` | `bool` | Treat the separator as a regular expression | `False` |
| `chunk_size` | `int` | Most characters in a chunk; an upper bound when fitting | `1000` |
| `chunk_overlap` | `int` | Characters repeated between consecutive chunks | `100` |
| `keep_separator` | `bool \| "start" \| "end"` | Whether to keep the separator in chunks, and at which end | `False` |
| `add_start_index` | `bool` | Add chunk start index to metadata | `False` |
| `strip_whitespace` | `bool` | Strip whitespace from chunk beginnings/ends | `True` |

## Usage

### Guild Configuration

```python
from rustic_ai.core.guild.builders import GuildBuilder
from rustic_ai.core.guild.dsl import DependencySpec

guild_builder = (
    GuildBuilder("text_processing_guild", "Text Processing Guild", "Guild with text processing capabilities")
    .add_dependency_resolver(
        "text_splitter",
        DependencySpec(
            class_name="rustic_ai.langchain.agent_ext.text_splitter.character_splitter.CharacterSplitterResolver",
            properties={
                "conf": {
                    "separator": "\n\n",  # Split on blank lines
                    "chunk_size": 1000,
                    "chunk_overlap": 200,
                }
            }
        )
    )
)
```

### Agent Usage

```python
from rustic_ai.core.guild import Agent, agent
from rustic_ai.langchain.agent_ext.text_splitter.character_splitter import CharacterSplitter
from rustic_ai.core.agents.commons.media import Document

class TextProcessingAgent(Agent):
    @agent.processor(clz=DocumentChunkRequest, depends_on=["text_splitter"])
    def split_document(self, ctx: agent.ProcessContext, text_splitter: CharacterSplitter):
        # Split the text, and make a Document of each chunk
        chunks = [
            Document(content=chunk, metadata={"source": ctx.payload.source, "chunk_index": index})
            for index, chunk in enumerate(text_splitter.split(ctx.payload.text))
        ]
        
        # Each chunk is a Document object with its own ID and metadata
        ctx.send_dict({
            "chunk_count": len(chunks),
            "chunks": [
                {
                    "id": chunk.id,
                    "text": chunk.content,
                    "metadata": chunk.metadata
                }
                for chunk in chunks
            ]
        })
        
    @agent.processor(clz=TextChunkRequest, depends_on=["text_splitter"])
    def split_text(self, ctx: agent.ProcessContext, text_splitter: CharacterSplitter):
        # Split raw text (without creating a Document)
        text = ctx.payload.text
        chunks = text_splitter.split(text)
        
        ctx.send_dict({
            "chunk_count": len(chunks),
            "chunks": chunks
        })
```

## API Reference

The `CharacterSplitter` class provides this method:

| Method | Description |
|--------|-------------|
| `split(text: str) -> List[str]` | Split text into chunks |

## Working with Document Objects

The splitter takes and returns plain text. To store chunks in a vector store, make a `Document` of each one, as above. Copy the metadata you need into it: the original document's metadata isn't added for you. A `Document` without an `id` gets a unique one.

## Example: Processing Large Documents for RAG

```python
@agent.processor(clz=PrepareForRAGRequest, depends_on=["text_splitter", "vectorstore"])
def prepare_for_rag(self, ctx: agent.ProcessContext, text_splitter: CharacterSplitter, vectorstore: VectorStore):
    # Split into manageable chunks, each with the metadata of the whole text
    document_id = f"doc-{uuid.uuid4()}"
    chunks = [
        Document(
            id=f"{document_id}-{index}",
            content=chunk,
            metadata={
                "source": ctx.payload.source,
                "author": ctx.payload.author,
                "date": ctx.payload.date,
                "chunk_index": index
            }
        )
        for index, chunk in enumerate(text_splitter.split(ctx.payload.text))
    ]
    
    # Store chunks in vector database for later retrieval
    result = vectorstore.upsert(chunks)
    
    ctx.send_dict({
        "processed": True,
        "document_id": document_id,
        "chunk_count": len(chunks),
        "success_count": len(result.succeeded),
        "failed_count": len(result.failed)
    })
```

## Custom Separators

The splitter uses one separator. It can be a regular expression, for example to split after each sentence:

```python
DependencySpec(
    class_name="rustic_ai.langchain.agent_ext.text_splitter.character_splitter.CharacterSplitterResolver",
    properties={
        "conf": {
            "separator": r"(?<=[.!?])\s+",  # The space after a sentence
            "is_separator_regex": True,
            "keep_separator": True,
            "chunk_size": 800,
            "chunk_overlap": 150
        }
    }
)
```

With this configuration, the splitter cuts the text into sentences, then joins them into chunks of at most 800 characters.

To try several separators in order, use the [RecursiveSplitterResolver](recursive_splitter.md).

## When to Use Character Splitting

Character splitting works well when:

- Documents have natural separators (paragraphs, lines, etc.)
- You need simple, fast splitting without complex logic
- Text is relatively well-structured

For more complex splitting needs involving recursive separators or language-aware splitting, consider using [RecursiveSplitterResolver](recursive_splitter.md).

## Fitting Chunks to the Embeddings

A chunk longer than the embeddings model takes is truncated or refused when
the vector store embeds it. So when the agent or guild also has embeddings
under `embeddings_key` (`embeddings` by default, the key `ChromaResolver`
injects its embeddings under) and the model reports `max_input_tokens`, the
resolver lowers `chunk_size` to one character per token, less 8 for the
model's own markers: `(max_input_tokens - 8) × 1` (`SPECIAL_TOKENS`,
`CHARS_PER_TOKEN`). English prose runs four to five characters a token, but
web pages full of links, identifiers, numbers, and scripts such as Chinese or
Japanese run near one, and tokenizers rarely make more than one token of a
character. Only models with small limits are affected: a 512-token model gets
504-character chunks, while an 8191-token model keeps a chunk size of 1000.
For exact sizes, count tokens with the recursive splitter.

This splitter cuts only at its separator, so a single passage longer than the
chunk size stays whole (LangChain logs a warning). Use the
[RecursiveSplitterResolver](recursive_splitter.md) where every chunk must fit.

The size is only ever lowered, `chunk_overlap` shrinks in proportion, and an
info log line reports the change. The size stays as set when nothing is bound
under the key, when the model reports no limit, when the embeddings can't be
built here (a warning is logged; the agent that embeds reports the error), or
with `fit_to_embeddings: false`, for embeddings that split long inputs
themselves.

The splitter never binds embeddings of its own: it reads the ones the agent
already has. In Rustic Forge its implementation declares the need as optional,
so a splitter alone brings no embeddings model, credentials or packages.

```python
guild_builder.add_dependency_resolver(
    "embeddings",
    DependencySpec(
        class_name="rustic_ai.langchain.agent_ext.embeddings.openai.OpenAIEmbeddingsResolver",
        properties={"model_name": "bge-small-en-v1.5", "max_input_tokens": 512},
    ),
)
guild_builder.add_dependency_resolver(
    "textsplitter",
    DependencySpec(
        class_name="rustic_ai.langchain.agent_ext.text_splitter.character_splitter.CharacterSplitterResolver",
        properties={"conf": {"chunk_size": 4000, "chunk_overlap": 200}},
    ),
)
# Chunks are at most 504 characters, with an overlap of 25.
```

The fitting lives in core
(`rustic_ai.core.guild.agent_ext.depends.text_splitter.EmbeddingsFittedSplitterResolver`),
so another splitter resolver gets it by subclassing that and building its
splitter in `build_splitter(chunk_size, chunk_overlap)`.

## Related Resolvers

- [RecursiveSplitterResolver](recursive_splitter.md) - More advanced text splitting with recursive separator logic
- [OpenAIEmbeddingsResolver](openai_embeddings.md) - For embedding the split chunks
- [ChromaResolver](../chroma/chroma_resolver.md) - For storing embedded chunks in a vector database 