from abc import ABC, abstractmethod
import asyncio
import errno
import logging
import socket
import threading
from typing import Any, Dict, Optional, Tuple, Type

from pydantic import ValidationError

from rustic_ai.core.agents.system.launch import (
    AgentLaunchEvent,
    AgentLaunchPhase,
    LaunchFailureCause,
    LaunchFailureError,
    LaunchFailureReason,
    failure_is_terminal,
    new_launch_id,
)
from rustic_ai.core.guild.agent import Agent, AgentSpec
from rustic_ai.core.guild.agent_ext.depends.dependency_resolver import (
    DependencyResolver,
)
from rustic_ai.core.guild.dsl import GuildSpec, GuildTopics
from rustic_ai.core.guild.execution.utils import (
    build_agent_from_spec,
    subscribe_agent_with_messaging,
)
from rustic_ai.core.messaging import (
    Client,
    MessagingConfig,
    MessagingInterface,
    SimpleClient,
)
from rustic_ai.core.messaging.core.message import AgentTag, Message
from rustic_ai.core.utils.basic_class_utils import get_qualified_class_name
from rustic_ai.core.utils.class_utils import get_agent_class
from rustic_ai.core.utils.gemstone_id import GemstoneGenerator
from rustic_ai.core.utils.priority import Priority

# Errors a network outage raises, which a retry can clear.
_NETWORK_ERRNOS = frozenset(
    code
    for code in (
        getattr(errno, name, None)
        for name in (
            "ECONNREFUSED",
            "ECONNRESET",
            "ECONNABORTED",
            "EHOSTUNREACH",
            "ENETUNREACH",
            "ENETDOWN",
            "EHOSTDOWN",
            "ETIMEDOUT",
            "EPIPE",
        )
    )
    if code is not None
)


def _is_timeout(error: BaseException) -> bool:
    return isinstance(error, (TimeoutError, socket.timeout, asyncio.TimeoutError)) or (
        isinstance(error, OSError) and error.errno == errno.ETIMEDOUT
    )


def _is_network(error: BaseException) -> bool:
    if isinstance(error, (ConnectionError, socket.gaierror, socket.herror)):
        return True
    return isinstance(error, OSError) and error.errno in _NETWORK_ERRNOS


def classify_launch_error(error: BaseException) -> Tuple[LaunchFailureReason, Optional[LaunchFailureCause]]:
    """The reason and the cause of an exception raised while constructing an agent.

    A failure in the agent's constructor is ``agent_error``, which no retry clears, unless the
    exception, or one it was raised from, is a network error or a timeout. Reasons that are final
    already (an import failure, an invalid spec) need no cause. A ``LaunchFailureError`` with a cause
    carries its own.
    """
    if isinstance(error, LaunchFailureError) and error.cause is not None:
        return error.reason, error.cause
    reason = classify_launch_failure(error)
    if reason != LaunchFailureReason.AGENT_INIT_FAILED:
        return reason, None
    seen: set = set()
    current: Optional[BaseException] = error
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if _is_timeout(current):
            return reason, LaunchFailureCause.TIMEOUT
        if _is_network(current):
            return reason, LaunchFailureCause.NETWORK
        current = current.__cause__ or current.__context__
    return reason, LaunchFailureCause.AGENT_ERROR


def classify_launch_failure(error: BaseException) -> LaunchFailureReason:
    """Map an exception raised while constructing an agent to a launch failure reason."""
    if isinstance(error, LaunchFailureError):
        return error.reason
    if isinstance(error, ValidationError):
        return LaunchFailureReason.INVALID_SPEC
    if isinstance(error, (ImportError, ModuleNotFoundError)):
        return LaunchFailureReason.AGENT_IMPORT_FAILED
    if isinstance(error, (AttributeError, ValueError)) and "agent class" in str(error).lower():
        return LaunchFailureReason.AGENT_IMPORT_FAILED
    return LaunchFailureReason.AGENT_INIT_FAILED


class AgentWrapper(ABC):
    """
    Abstract base class for agent wrappers that handles common initialization logic for agents and their connection to the Messaging Interface.
    """

    # Whether something above this wrapper retries a failed launch (a supervisor restarting the
    # process, say). rustic-ai's engines launch once, so for them every launch failure is final.
    launch_retried_by_runtime: bool = False

    def __init__(
        self,
        guild_spec: GuildSpec,
        agent_spec: AgentSpec,
        messaging_config: MessagingConfig,
        machine_id: int,
        client_type: Type[Client] = SimpleClient,
        client_properties: Dict[str, Any] = {},
        organization_id: Optional[str] = None,
        launch_id: Optional[str] = None,
    ):
        """
        Initializes a new instance of the AgentWrapper class.

        Args:
            guild_spec: The spec for the guild this agent is being launched in.
            agent_spec: The agent specification or instance to wrap.
                NOTE: Providing an Agent is only supported for testing and should not be used in production.
            messaging_config: The messaging configuration to use for the agent.
            machine_id: A unique identifier for the machine generating the ID.
            client_type: The type of client to use for the agent.
            client_properties: Properties to initialize the client with.
            dependencies: A dictionary of dependencies for the agent.
        """
        # Create a named logger for this class
        self.logger = logging.getLogger(f"{guild_spec.id}.{guild_spec.name}.{agent_spec.name}")

        self._shutdown_lock = threading.RLock()
        self._shutdown_complete = False
        self._shutdown_started = False
        self._shutdown_running = False
        self._shutdown_task: asyncio.Task | None = None
        self._shutdown_thread: threading.Thread | None = None
        self._pending_resolvers: list[DependencyResolver] = []
        self.agent: Optional[Agent] = None

        self.agent_spec = agent_spec

        self.guild_spec = guild_spec
        self.messaging_config = messaging_config
        self.machine_id = machine_id
        self.client_type = client_type
        self.client_properties = client_properties
        self.messaging: MessagingInterface
        self.messaging_owned = False
        self.dependencies = guild_spec.dependency_map | self.agent_spec.dependency_map
        self.only_agent_class_name = self.agent_spec.class_name.split(".")[-1]
        self.organization_id = organization_id
        # Identifies this launch of the agent in every launch event and heartbeat it produces.
        self.launch_id = launch_id or new_launch_id()
        # Set when initialization fails: the failure's reason, and whether its launch event was sent.
        self.launch_failure_reason: Optional[LaunchFailureReason] = None
        self.launch_failure_cause: Optional[LaunchFailureCause] = None
        self.launch_failure_reported = False

    def __getstate__(self):
        # Wrappers cross process/distributed execution boundaries before launch.
        state = self.__dict__.copy()
        state.pop("_shutdown_lock", None)
        state.pop("_shutdown_thread", None)
        state.pop("_shutdown_task", None)
        return state

    def __setstate__(self, state):
        self.__dict__.update(state)
        self._shutdown_lock = threading.RLock()
        self._shutdown_task = None
        self._shutdown_thread = None

    def initialize_agent(self) -> Agent:
        with self._shutdown_lock:
            if self._shutdown_started or self._shutdown_complete:
                raise RuntimeError("Cannot initialize a stopped agent wrapper")
            try:
                agent = self._initialize_agent()
            except BaseException as error:
                self._report_launch_failure(error)
                raise
        self._publish_launch_event(AgentLaunchPhase.READY)
        # Ready handlers may stop this wrapper from the coroutine bridge thread.
        # Resource setup is protected; message delivery must not hold its lock.
        if not self._shutdown_started:
            agent._notify_ready()
        return agent

    def _is_terminal(
        self,
        phase: AgentLaunchPhase,
        reason: Optional[LaunchFailureReason],
        cause: Optional[LaunchFailureCause] = None,
    ) -> bool:
        if phase not in (AgentLaunchPhase.FAILED, AgentLaunchPhase.CRASHED):
            return False
        if not self.launch_retried_by_runtime:
            return True
        return failure_is_terminal(reason, cause)

    def _publish_launch_event(
        self,
        phase: AgentLaunchPhase,
        reason: Optional[LaunchFailureReason] = None,
        message: str = "",
        detail: Optional[Dict[str, Any]] = None,
        cause: Optional[LaunchFailureCause] = None,
    ) -> bool:
        """Publish a typed launch event for this launch. Returns False if it could not be sent."""
        messaging = getattr(self, "messaging", None)
        if messaging is None:
            return False
        event = AgentLaunchEvent(
            guild_id=self.guild_spec.id,
            agent_id=self.agent_spec.id,
            launch_id=self.launch_id,
            phase=phase,
            reason=reason,
            cause=cause,
            terminal=self._is_terminal(phase, reason, cause),
            message=message,
            detail=detail or {},
            source="rustic_ai.core",
        )
        try:
            msg_id = GemstoneGenerator(self.machine_id % 256).get_id(Priority.HIGH)
            messaging.publish(
                None,  # type: ignore[arg-type]  # the sender client is not used by publish
                Message(
                    id_obj=msg_id,
                    topics=GuildTopics.AGENT_LIFECYCLE_TOPIC,
                    sender=AgentTag(id=self.agent_spec.id, name=self.agent_spec.name),
                    format=get_qualified_class_name(AgentLaunchEvent),
                    payload=event.model_dump(mode="json"),
                ),
            )
            return True
        except Exception:
            self.logger.exception("Could not publish launch event %s for %s", phase.value, self.agent_spec.id)
            return False

    def _report_launch_failure(self, error: BaseException) -> None:
        reason, cause = classify_launch_error(error)
        self.launch_failure_reason = reason
        self.launch_failure_cause = cause
        self.logger.error("Agent %s failed to launch (%s): %s", self.agent_spec.id, reason.value, error, exc_info=error)
        if getattr(self, "messaging", None) is None:
            # Messaging itself failed; nothing can be sent. The manager's deadline covers this.
            return
        self.launch_failure_reported = self._publish_launch_event(
            AgentLaunchPhase.FAILED,
            reason=reason,
            cause=cause,
            message=f"{self.agent_spec.name} could not start: {type(error).__name__}: {error}"[:500],
            detail={"exception_type": type(error).__name__},
        )
        # Nothing else will release messaging for an agent that never existed.
        if self.agent is None and self.messaging_owned:
            try:
                self.messaging.shutdown()
            except Exception:
                self.logger.exception("Failed to close messaging after a failed launch")
            finally:
                self.messaging_owned = False

    def _initialize_agent(self) -> Agent:
        """
        Common logic for initializing the agent with the Messaging and its client.
        """
        self.logger.info(
            f"Starting initialization of agent {self.agent_spec.name} from class {self.agent_spec.class_name}"
        )

        # Messaging comes first, so that a failure to import or construct the agent can be reported.
        self.logger.info(f"Initializing messaging from config: {self.messaging_config}")
        self.messaging = MessagingInterface(self.guild_spec.id, self.messaging_config)
        self.logger.debug(f"Messaging initialized: {self.messaging}")
        self.messaging_owned = True

        agent_class = get_agent_class(self.agent_spec.class_name)

        # Initialize the agent's dependencies
        self.logger.debug(f"Loading dependencies for agent {self.agent_spec.name}")
        agent_deps = agent_class.list_all_dependencies()

        self.logger.debug(f"Agent dependencies: {agent_deps}")

        self.agent = build_agent_from_spec(
            agent_spec=self.agent_spec,
            guild_spec=self.guild_spec,
            dependencies=self.dependencies,
            client_class=self.client_type,
            client_props=self.client_properties.copy(),
            machine_id=self.machine_id,
            organization_id=self.organization_id,
        )
        self.agent._launch_id = self.launch_id

        subscribe_agent_with_messaging(self.agent, self.messaging, self.organization_id)

        # Notify the agent that it is ready to process messages
        self.logger.info(f"Agent {self.agent_spec.name} is ready to process messages")
        return self.agent

    def _load_dependency_resolver(self, name: str) -> DependencyResolver:
        """
        Loads the dependency resolver for the given name.

        Args:
            name (str): The name of the dependency resolver.

        Returns:
            DependencyResolver: The dependency resolver for the agent.
        """
        if name in self.dependencies:
            resolver = self.dependencies[name].to_resolver()
            resolver.set_dependency_specs(self.dependencies)
            return resolver
        else:  # pragma: no cover
            raise ValueError(f"Dependency {name} not found in agent dependencies.")

    @abstractmethod
    def run(self) -> Optional[Agent]:
        """
        Runs the agent. This method should be implemented by concrete subclasses to define specific execution logic.
        """
        pass  # pragma: no cover

    def _claim_shutdown(self) -> bool | None:
        with self._shutdown_lock:
            if self._shutdown_complete or self._shutdown_running:
                return None
            self._shutdown_running = True
            first_stop = not self._shutdown_started
            self._shutdown_started = True
            self._shutdown_task = None
            return first_stop

    def shutdown(self) -> None:
        """Stop ingress immediately and drain owned resources.

        A synchronous call on an event loop drains on a separate thread so
        accepted work can finish on that loop. This worker outlives temporary
        processor loops. Await shutdown_async() to wait for resource release.
        Failed cleanup remains retryable without repeating the agent hook.
        """
        first_stop = self._claim_shutdown()
        if first_stop is None:
            return
        try:
            if first_stop:
                self._prepare_shutdown()
            try:
                asyncio.get_running_loop()
            except RuntimeError:
                self._finish_shutdown()
            else:
                if not self._pending_resolvers:
                    self._finish_shutdown()
                else:
                    self._shutdown_thread = threading.Thread(target=self._finish_shutdown, daemon=False)
                    self._shutdown_thread.start()
        except BaseException:
            with self._shutdown_lock:
                self._shutdown_running = False
            raise

    async def shutdown_async(self) -> None:
        """Wait for owned cleanup, leaving failed obligations available to retry."""
        first_stop = self._claim_shutdown()
        if first_stop is not None:
            try:
                if first_stop:
                    self._prepare_shutdown()
                self._shutdown_task = asyncio.create_task(self._finish_shutdown_async())
            except BaseException:
                with self._shutdown_lock:
                    self._shutdown_running = False
                raise
        task = self._shutdown_task
        if task is not None:
            await asyncio.shield(task)
        else:
            while self._shutdown_running:
                await asyncio.sleep(0.005)

    def _prepare_shutdown(self) -> None:
        seen: set[int] = set()

        def collect(resolver):
            if id(resolver) in seen:
                return
            seen.add(id(resolver))
            self._pending_resolvers.append(resolver)
            for child in tuple(getattr(resolver, "_injectors", {}).values()):
                collect(child)

        for resolver in getattr(self.agent, "_owned_dependency_resolvers", ()):
            collect(resolver)
        messaging = getattr(self, "messaging", None)
        if self.agent is not None:
            if messaging is not None:
                for topic in self.agent.subscribed_topics:
                    try:
                        messaging.unsubscribe(topic, self.agent._get_client())
                    except Exception:
                        self.logger.exception("Failed to unsubscribe topic %s during shutdown", topic)
            try:
                self.agent.on_shutdown()
            except Exception:
                self.logger.exception("Agent shutdown hook failed")

    def _disconnect(self) -> None:
        messaging = getattr(self, "messaging", None)
        if messaging is not None:
            try:
                if self.agent is not None:
                    messaging.unregister_client(self.agent._get_client())
            finally:
                if self.messaging_owned:
                    messaging.shutdown()
        self._shutdown_complete = True

    def _finish_shutdown(self) -> None:
        try:
            for resolver in tuple(self._pending_resolvers):
                try:
                    resolver.shutdown()
                except Exception:
                    self.logger.exception("Dependency shutdown failed: %s", type(resolver).__name__)
                else:
                    self._pending_resolvers.remove(resolver)
            if not self._pending_resolvers:
                self._disconnect()
        finally:
            with self._shutdown_lock:
                self._shutdown_running = False

    async def _finish_shutdown_async(self) -> None:
        try:
            for resolver in tuple(self._pending_resolvers):
                try:
                    close_async = getattr(resolver, "shutdown_async", None)
                    if close_async is not None:
                        await close_async()
                    else:
                        await asyncio.to_thread(resolver.shutdown)
                except Exception:
                    self.logger.exception("Dependency shutdown failed: %s", type(resolver).__name__)
                else:
                    self._pending_resolvers.remove(resolver)
            if not self._pending_resolvers:
                self._disconnect()
        finally:
            with self._shutdown_lock:
                self._shutdown_running = False
