import logging
from typing import Any, Dict, Optional, Type

from opentelemetry import trace
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
import ray

from rustic_ai.core.guild.agent import AgentSpec
from rustic_ai.core.guild.dsl import GuildSpec
from rustic_ai.core.guild.execution.agent_wrapper import AgentWrapper
from rustic_ai.core.messaging import Client, MessagingConfig, SimpleClient


@ray.remote
class RayAgentWrapper(AgentWrapper):
    def __init__(
        self,
        guild_spec: GuildSpec,
        agent_spec: AgentSpec,
        messaging_config: MessagingConfig,
        machine_id: int,
        client_type: Type[Client] = SimpleClient,
        client_properties: Dict[str, Any] = {},
        organization_id: Optional[str] = None,
    ):
        print("Setting up logging")
        logging_level = "INFO"
        handler = logging.StreamHandler()
        handler.setLevel(logging_level)

        root_logger = logging.getLogger()
        root_logger.setLevel(logging_level)
        root_logger.addHandler(handler)

        ray_logger = logging.getLogger("ray")
        ray_logger.setLevel(logging_level)
        ray_logger.addHandler(handler)

        print("Setting up tracing")
        provider = TracerProvider()
        span_processor = SimpleSpanProcessor(OTLPSpanExporter())
        provider.add_span_processor(span_processor)
        trace.set_tracer_provider(provider)
        print("Tracing setup complete")

        self._is_running = False

        super().__init__(
            guild_spec, agent_spec, messaging_config, machine_id, client_type, client_properties, organization_id
        )

    def run(self, launch_id: Optional[str] = None) -> None:
        """
        Initializes the agent with Messaging and its client, then runs the agent asynchronously using Ray.
        """
        if launch_id:
            self.launch_id = launch_id

        try:
            # Perform common initialization tasks
            # We skip coverage on this as it is run in a separate process and is not tracked by coverage
            logging.info(
                f"Initializing agent {self.agent_spec.name} from class {self.agent_spec.class_name}"
            )  # pragma: no cover
            logging.info(f"Agent properties: {self.agent_spec.properties}")
            logging.info(f"Agent client properties: {self.client_properties}")
            self.initialize_agent()  # pragma: no cover
            logging.info("Agent initialized")  # pragma: no cover

            self._is_running = True

        except Exception as e:
            # initialize_agent already published a typed launch failure for this launch.
            logging.error(f"Error initializing agent {self.agent_spec.name}: {e}", exc_info=True)
            ray.actor.exit_actor()

    def get_agent_spec(self):
        return self.agent_spec  # pragma: no cover

    def is_rustic_agent(self):
        return True

    def shutdown(self):
        logging.error(f"RayAgentWrapper.shutdown called on {self} of type {type(self)}")
        self._is_running = False
        return AgentWrapper.shutdown(self)  # pragma: no cover

    def is_running(self):
        return self._is_running

    def __repr__(self):
        return f"[{self.only_agent_class_name} | {self.guild_spec.name} | {self.agent_spec.name}]"
