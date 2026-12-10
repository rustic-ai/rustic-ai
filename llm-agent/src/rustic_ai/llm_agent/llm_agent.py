import base64
import mimetypes
from typing import Optional

from fsspec.implementations.dirfs import DirFileSystem as FileSystem

from rustic_ai.core.guild.agent import (
    Agent,
    ProcessContext,
    SelfReadyNotification,
    processor,
)
from rustic_ai.core.guild.agent_ext.depends.llm.llm import LLM
from rustic_ai.core.guild.agent_ext.depends.llm.models import (
    ArrayOfContentParts,
    ChatCompletionError,
    ChatCompletionRequest,
    FileContentPart,
    ImageContentPart,
    ImageUrl,
    ResponseCodes,
    SystemMessage,
    TextContentPart,
    UserMessage,
)
from rustic_ai.core.messaging.core.message import Message
from rustic_ai.core.utils.json_utils import JsonDict
from rustic_ai.llm_agent.llm_agent_conf import LLMAgentConfig
from rustic_ai.llm_agent.llm_agent_helper import LLMAgentHelper
from rustic_ai.llm_agent.llm_agent_utils import LLMAgentUtils


class LLMAgent(Agent[LLMAgentConfig]):
    """
    A simple LLM Agent that simply invokes an LLM.
    """

    _system_prompt: Optional[str] = None
    _updated: bool = False

    @processor(
        ChatCompletionRequest,
        predicate=lambda self, msg: LLMAgentUtils.has_no_attachments(msg),
        depends_on=["llm"],
    )
    def invoke_llm(self, ctx: ProcessContext[ChatCompletionRequest], llm: LLM):
        """
        Invoke the LLM with the given context. All the LLM configuration parameters are passed along.
        """
        prompt = ctx.payload

        self.logger.debug(f"Invoking LLM with prompt: {prompt.messages}")

        if self._system_prompt:
            # If the system prompt was updated, add it to the messages.
            messages = [SystemMessage(content=self._system_prompt)] + prompt.messages
            prompt = prompt.model_copy(update={"messages": messages})
        elif self.config.default_system_prompt:
            # If there is a default system prompt, use it.
            messages = [SystemMessage(content=self.config.default_system_prompt)] + prompt.messages
            prompt = prompt.model_copy(update={"messages": messages})

        resp = LLMAgentHelper.invoke_llm_and_handle_response(
            self,
            self.config,
            llm,
            ctx,
            prompt,
        )

        self.logger.debug(f"LLM response: {resp}")

    @processor(
        ChatCompletionRequest,
        predicate=lambda self, msg: LLMAgentUtils.has_attachments(msg),
        depends_on=["llm", "filesystem:guild_fs:True"],
    )
    async def invoke_llm_with_attachments(
        self,
        ctx: ProcessContext[ChatCompletionRequest],
        llm: LLM,
        guild_fs: FileSystem,
    ):
        """
        Invoke the LLM with attachments. Converts filesystem image paths to base64 data URLs.
        """
        try:
            prompt = await self._convert_filesystem_images_to_base64(ctx.payload, guild_fs)
        except (OSError, UnicodeError, ValueError):
            # File paths, file contents, and backend exceptions may contain sensitive
            # user data. Publish only a fixed category and omit request messages.
            self.logger.warning("Unable to prepare an attachment for the model request")
            ctx.send_error(
                ChatCompletionError(
                    status_code=ResponseCodes.RESPONSE_PROCESSING_ERROR,
                    message="attachment_read_failed",
                    model=self.name,
                    request_messages=[],
                )
            )
            return

        if self._system_prompt:
            messages = [SystemMessage(content=self._system_prompt)] + prompt.messages
            prompt = prompt.model_copy(update={"messages": messages})
        elif self.config.default_system_prompt:
            messages = [SystemMessage(content=self.config.default_system_prompt)] + prompt.messages
            prompt = prompt.model_copy(update={"messages": messages})

        LLMAgentHelper.invoke_llm_and_handle_response(
            self,
            self.config,
            llm,
            ctx,
            prompt,
        )

    async def _convert_filesystem_images_to_base64(
        self, request: ChatCompletionRequest, filesystem: FileSystem
    ) -> ChatCompletionRequest:
        """
        Convert filesystem image paths to base64 data URLs and file_url content to text in the request.
        """
        request_copy = request.model_copy(deep=True)
        converted_messages = []

        for message in request_copy.messages:
            if not isinstance(message, UserMessage):
                converted_messages.append(message)
                continue

            content = message.content
            if not isinstance(content, ArrayOfContentParts):
                converted_messages.append(message)
                continue

            converted_parts = []
            for part in content.root or []:
                if isinstance(part, ImageContentPart) and part.image_url and part.image_url.url:
                    url = str(part.image_url.url)
                    # Check if this is a filesystem path (not an HTTP URL or data URL)
                    if not url.startswith(("http://", "https://", "data:")):
                        if getattr(filesystem, "asynchronous", False):
                            image_bytes = await filesystem._cat_file(url)
                        else:
                            with filesystem.open(url, "rb") as f:
                                image_bytes = f.read()
                        b64_content = base64.b64encode(image_bytes).decode("utf-8")
                        mimetype = mimetypes.guess_type(url)[0] or "image/png"
                        data_url = f"data:{mimetype};base64,{b64_content}"
                        converted_part = ImageContentPart(
                            image_url=ImageUrl(url=data_url, detail=part.image_url.detail)
                        )
                        converted_parts.append(converted_part)
                        continue
                elif isinstance(part, FileContentPart) and part.file_url and part.file_url.url:
                    url = str(part.file_url.url)
                    # Check if this is a filesystem path (not an HTTP URL)
                    if not url.startswith(("http://", "https://")):
                        if getattr(filesystem, "asynchronous", False):
                            file_bytes = await filesystem._cat_file(url)
                        else:
                            with filesystem.open(url, "r", encoding="utf-8") as f:
                                file_bytes = f.read().encode("utf-8")
                        file_content = file_bytes.decode("utf-8")
                        filename = url.split("/")[-1] if "/" in url else url
                        text_content = f"--- Content of {filename} ---\n{file_content}\n--- End of {filename} ---"
                        converted_part = TextContentPart(text=text_content)
                        converted_parts.append(converted_part)
                        continue
                converted_parts.append(part)

            new_content = content.model_copy(update={"root": converted_parts})
            converted_messages.append(message.model_copy(update={"content": new_content}))

        request_copy.messages = converted_messages
        return request_copy

    @processor(
        SelfReadyNotification,
        predicate=lambda self, msg: msg.sender == self.get_agent_tag()
        and any(getattr(plugin, "loads_agent_state", False) for plugin in self.config.llm_request_wrappers or []),
        handle_essential=True,
    )
    def load_state_when_ready(self, ctx: ProcessContext[SelfReadyNotification]):
        """
        Load the agent's state as soon as it starts, for a plugin that keeps data there (the state-backed
        memories store). Nothing loads an agent's state otherwise, so after a restart its first request
        would see none of it.
        """
        self.request_state(ctx)  # type: ignore[attr-defined]

    def _is_system_prompt_update(self, msg: Message) -> bool:
        config = self.config
        if config.system_prompt_generator and msg.format == config.system_prompt_generator.update_on_message_format:
            return True
        return False

    @processor(JsonDict, predicate=lambda self, msg: self._is_system_prompt_update(msg))
    def update_system_prompt(self, ctx: ProcessContext[JsonDict]):
        """
        Update the system prompt using the system prompt generator.
        """
        if not self.config.system_prompt_generator:
            return

        self._system_prompt = (
            self.config.system_prompt_generator.generate_prompt(ctx.payload)
            if self.config.system_prompt_generator
            else self.config.default_system_prompt
        )
        self._updated = True
