from datetime import datetime, time, timezone
from enum import StrEnum
import re
from typing import Any, Dict, Iterable, List, Literal, Optional
from uuid import uuid4

from pydantic import (
    BaseModel,
    Field,
    ValidationError,
    ValidationInfo,
    field_validator,
    model_validator,
)

from rustic_ai.core.guild import agent
from rustic_ai.core.guild.agent import Agent, ProcessContext
from rustic_ai.core.state.models import (
    StateOwner,
    StateUpdateFormat,
    StateUpdateResponse,
)
from rustic_ai.core.utils.dates import is_shift, resolve
from rustic_ai.core.utils.json_utils import JsonDict


class TaskStatus(StrEnum):
    PENDING = "pending"
    IN_PROGRESS = "in_progress"
    BLOCKED = "blocked"
    DONE = "done"
    OVERDUE = "overdue"
    ALL = "all"


def new_task_id() -> str:
    return f"task_{uuid4().hex[:8]}"


def local_now_iso() -> str:
    """Now on the system clock, with the system's UTC offset, so the date is the user's."""
    return datetime.now().astimezone().isoformat()


def parse_task_time(value: str) -> datetime:
    """Read an ISO 8601 date or date-time. A value without a time zone is read as UTC,
    so times written with and without a zone can be compared."""
    try:
        parsed = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        raise ValueError(f"'{value}' is not an ISO 8601 date or time.")
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def read_task_time(
    value: Any,
    edge: Literal["start", "end"],
    anchor: Optional[datetime] = None,
    not_before: Optional[datetime] = None,
    keep_time_of: Optional[datetime] = None,
) -> Any:
    """Keep an ISO 8601 value as written, and turn the user's words for a date ("friday",
    "Dec 15 3pm", "end of month") into ISO 8601 local time, so the model never works dates out.

    A phrase names a span of time: a start time takes its start and a deadline its end, so
    "friday" is due at the end of Friday. Words such as "asap" give None. Shifts such as
    "+2 days" move ``anchor``. A deadline such as "friday" that would come before
    ``not_before`` (the task's start) is read again from that start: "start monday, due
    friday" is the Friday after. Fixed offsets such as "tomorrow" are not. A date without a time
    takes the time of day of ``keep_time_of``, when given.
    """
    if not isinstance(value, str):
        return value
    try:
        datetime.fromisoformat(value)
        if len(value.strip()) != 10:
            return value
        # A date alone is a whole local day: it starts at midnight and is due at its end.
        whole_day = resolve(value)
        if whole_day is None:
            return value
        return (whole_day.start if edge == "start" else whole_day.end).isoformat()
    except ValueError:
        pass
    span = resolve(value, anchor=anchor)
    if span is None:
        return None
    moment = span.start if edge == "start" else span.end
    if keep_time_of is not None and _whole_days(span):
        # "move it to tuesday" keeps the task's 10:00.
        kept = keep_time_of.astimezone(moment.tzinfo)
        moment = moment.replace(hour=kept.hour, minute=kept.minute, second=kept.second)
    if edge == "end" and span.floating and not_before is not None and moment < not_before:
        later = resolve(value, now=not_before.astimezone(), anchor=anchor)
        if later is not None and later.end >= not_before:
            moment = later.end
    if edge == "end" and moment < datetime.now().astimezone():
        raise ValueError(f"The deadline '{value}' has already passed.")
    return moment.isoformat()


_DUE_WORDS = re.compile(r"^\s*(by|due|before|until|no later than)\b", re.IGNORECASE)


def place_due_words(data: Dict[str, Any]) -> Dict[str, Any]:
    """Move a start time phrased as a due date ("by tomorrow 9am") to the deadline.

    Models copy "by friday" into start_time, or into both fields. A deadline already given in
    other words is kept, and the start time with it.
    """
    start = data.get("start_time")
    if isinstance(start, str) and _DUE_WORDS.match(start):
        deadline = data.get("deadline")
        if deadline is None or (
            isinstance(deadline, str) and _DUE_WORDS.sub("", deadline).strip() == _DUE_WORDS.sub("", start).strip()
        ):
            data = {**data, "deadline": start}
            data.pop("start_time")
    return data


def _whole_days(span) -> bool:
    return span.start.time() == time.min and span.end.time() == time(23, 59, 59)


def build_task(data: Dict[str, Any]) -> "Task":
    """Validate a task, turning validation errors into one readable sentence."""
    try:
        return Task.model_validate(data)
    except ValidationError as err:
        reasons = [str(error["msg"]).removeprefix("Value error, ") for error in err.errors()]
        raise ValueError(" ".join(reasons)) from None


def apply_task_update(task: "Task", changes: Dict[str, Any]) -> "Task":
    """Apply changed fields to a task. Date words are read against the task's own times, so
    "+2 days" or "push it back a week" moves its deadline, or its start when it has none. An
    appointment's new date moves its start, and a date without a time keeps the time of day."""
    changes = place_due_words(dict(changes))
    start = parse_task_time(task.start_time)
    # A start still to come is a time the user set; a past one is just when the task was added.
    scheduled = start if start > datetime.now(timezone.utc) else None
    if task.deadline is None and changes.get("start_time") is None and changes.get("deadline") is not None:
        # An appointment (a start to come, no deadline) moves when its date changes: "+2 days" or
        # "next tuesday" moves its start instead of giving it a deadline. So does a shift of any
        # task without a deadline, since there is no deadline to move.
        if scheduled is not None or is_shift(changes["deadline"]):
            changes["start_time"] = changes.pop("deadline")
    if changes.get("deadline") is not None:
        deadline = parse_task_time(task.deadline) if task.deadline else None
        changes["deadline"] = read_task_time(
            changes["deadline"], "end", anchor=deadline or start, keep_time_of=deadline
        )
    if changes.get("start_time") is not None:
        changes["start_time"] = read_task_time(changes["start_time"], "start", anchor=start, keep_time_of=scheduled)
    changes = {key: value for key, value in changes.items() if value is not None}
    # Validate the result, so a changed deadline is checked against the start time.
    return build_task({**task.model_dump(), **changes})


# Words that don't tell tasks apart: "the dentist task" is "dentist".
_FILLER_WORDS = {"the", "a", "an", "my", "task", "tasks", "todo", "item", "one"}


def _name_words(text: str) -> List[str]:
    return re.findall(r"[a-z0-9]+", text.lower())


def _stem(word: str) -> str:
    """Singular, roughly: "groceries" -> "grocery", "notes" -> "note"."""
    if word.endswith("ies") and len(word) > 4:
        return word[:-3] + "y"
    if word.endswith("s") and not word.endswith("ss") and len(word) > 3:
        return word[:-1]
    return word


def _same_word(a: str, b: str) -> bool:
    return _stem(a) == _stem(b)


def _key_words(text: str) -> List[str]:
    return [_stem(w) for w in _name_words(text) if w not in _FILLER_WORDS]


def find_task(tasks: List["Task"], task_ref: str) -> "Task":
    """Find a task by its id, or by the user's words for it ("the dentist appointment").

    A name that matches the words exactly wins; otherwise every word must be in the task's name.
    No match, or more than one, is an error that names the candidates, so the model can ask.
    """
    for task in tasks:
        if task.id == task_ref:
            return task
    words = [w for w in _name_words(task_ref) if w not in _FILLER_WORDS]
    if not words:
        raise ValueError(f"No task matches '{task_ref}'. Ask the user which task they mean, by its name.")
    exact = [t for t in tasks if [w for w in _name_words(t.todo) if w not in _FILLER_WORDS] == words]
    matches = exact or [t for t in tasks if all(any(_same_word(w, n) for n in _name_words(t.todo)) for w in words)]
    if len(matches) == 1:
        return matches[0]
    if not matches:
        raise ValueError(f"No task matches '{task_ref}'. Ask the user which task they mean, by its name.")
    names = ", ".join(f'"{t.todo}" ({t.id}, {t.status})' for t in matches)
    raise ValueError(f"'{task_ref}' matches more than one task: {names}. Ask the user which one they mean.")


class Task(BaseModel):
    id: str = Field(default_factory=new_task_id)
    todo: str
    start_time: str = Field(default_factory=local_now_iso)
    deadline: Optional[str] = None
    depends_on: List[str] = []
    status: TaskStatus = TaskStatus.PENDING  # pending | in_progress | blocked | done | overdue
    correlation_id: Optional[str] = Field(
        default=None,
        description="Groups related tasks together (e.g., company name for dossier workflow)",
    )
    metadata: Dict[str, Any] = Field(
        default_factory=dict,
        description="Arbitrary context data attached to the task",
    )
    result: Optional[JsonDict] = Field(
        default=None,
        description="Result data produced when the task is completed",
    )
    collected_results: JsonDict = Field(
        default_factory=dict,
        description="Aggregated results from completed dependencies, keyed by task_id",
    )

    @model_validator(mode="before")
    @classmethod
    def read_due_words(cls, data):
        return place_due_words(data) if isinstance(data, dict) else data

    @field_validator("start_time", mode="before")
    @classmethod
    def read_start_time(cls, start_value):
        # Vague words such as "asap" give no particular start, so the task starts now.
        return read_task_time(start_value, "start") or local_now_iso()

    @field_validator("deadline", mode="before")
    @classmethod
    def read_deadline(cls, deadline_value, info: ValidationInfo):
        start_time = info.data.get("start_time")
        not_before = parse_task_time(start_time) if isinstance(start_time, str) else None
        return read_task_time(deadline_value, "end", not_before=not_before)

    @field_validator("start_time")
    @classmethod
    def start_time_is_a_time(cls, start_value):
        parse_task_time(start_value)
        return start_value

    @field_validator("deadline")
    @classmethod
    def deadline_after_start(cls, deadline_value, info):
        if not deadline_value:
            return deadline_value
        deadline = parse_task_time(deadline_value)
        start_time = info.data.get("start_time")
        if start_time and deadline < parse_task_time(start_time):
            raise ValueError("The deadline must be after the start time.")
        return deadline_value


class AddTaskRequest(BaseModel):
    id: Optional[str] = Field(default=None, description="Task ID. A new one is generated when missing or taken.")
    todo: str
    start_time: Optional[str] = Field(
        default=None,
        description='The user\'s words for when to start, such as "tomorrow 9am" or "monday", or ISO 8601. Defaults to now.',
    )
    deadline: Optional[str] = Field(
        default=None,
        description=(
            'The user\'s words for when it is due, such as "friday", "Dec 15 3pm", "end of month" or '
            '"in 2 hours", or ISO 8601.'
        ),
    )
    depends_on: List[str] = Field(default_factory=list)
    correlation_id: Optional[str] = Field(default=None)
    metadata: Dict[str, Any] = Field(default_factory=dict)


class UpdateTaskRequest(BaseModel):
    id: str = Field(description="The task's id, or the user's words for it, such as \"the dentist appointment\".")
    todo: Optional[str]
    start_time: Optional[str] = Field(
        default=None, description='The user\'s words, such as "monday 9am" or "+1 day", or ISO 8601.'
    )
    deadline: Optional[str] = Field(
        default=None,
        description='The user\'s words, such as "friday", "end of month" or "+2 days" to move it, or ISO 8601.',
    )
    depends_on: Optional[List[str]] = Field(default=None)


class DeleteTaskRequest(BaseModel):
    id: str = Field(description="The task's id, or the user's words for it, such as \"the dentist appointment\".")


class GetTaskRequest(BaseModel):
    id: str = Field(description="The task's id, or the user's words for it, such as \"the dentist appointment\".")


class ListTasksRequest(BaseModel):
    status: Optional[TaskStatus] = Field(default=None)  # all, pending, done, etc.


class ListTasksResponse(BaseModel):
    tasks: List[Task]
    refresh: bool = Field(
        default=False,
        description="True when sent because the saved tasks changed, not in reply to a request",
    )


class GetTaskResponse(BaseModel):
    task: Task


class TaskChangedResponse(BaseModel):
    """The reply to a request that changes a task: add, update, status change or delete.

    Every such request gets exactly one, so the caller can tell the change was made. Completed and
    unblocked events are still sent as well.
    """

    action: Literal["added", "updated", "deleted"]
    task: Task = Field(description="The task after the change; for a delete, the task as it was")


class UpdateStatusRequest(BaseModel):
    id: str = Field(description="The task's id, or the user's words for it, such as \"the dentist appointment\".")
    status: TaskStatus  # "done", "pending", "in_progress", "blocked", "overdue"
    result: Optional[JsonDict] = Field(
        default=None,
        description="Result data to store when marking task as done",
    )


class NextTaskRequest(BaseModel):
    sort_by: Optional[str] = Field(default="start_time")  # can be start_time or deadline


class TaskUnblockedEvent(BaseModel):
    """Emitted when a task transitions from blocked to pending."""

    task_id: str = Field(description="ID of the task that was unblocked")
    correlation_id: Optional[str] = Field(default=None, description="Correlation ID for workflow routing")
    unblocked_at: str = Field(
        default_factory=lambda: datetime.now().isoformat(),
        description="Timestamp when the task was unblocked",
    )
    task: Task = Field(description="The full unblocked task object")
    dependency_results: JsonDict = Field(
        default_factory=dict,
        description="Aggregated results from completed dependencies, keyed by task_id",
    )


class TaskCompletedEvent(BaseModel):
    """Emitted when a task is marked done."""

    task_id: str = Field(description="ID of the completed task")
    correlation_id: Optional[str] = Field(default=None, description="Correlation ID for workflow routing")
    completed_at: str = Field(
        default_factory=lambda: datetime.now().isoformat(),
        description="Timestamp when the task was completed",
    )
    task: Task = Field(description="The full completed task object")


class TodoListAgent(Agent):
    """Keeps a todo list in the agent's state.

    Tasks are stored by ID, and every change writes only the tasks it touches as
    a JSON merge patch. Changes that arrive before the agent sees the result of
    the previous one then add to the saved tasks instead of replacing them.
    """

    def _stored_tasks(self):
        agent_state = self.get_agent_state() or {}
        return agent_state.get("tasks") or {}

    def get_tasks(self) -> List[Task]:
        stored = self._stored_tasks()
        items = stored.values() if isinstance(stored, dict) else stored
        return [Task.model_validate(t) for t in items if t]

    def _find_task(self, task_ref: str) -> Task:
        return find_task(self.get_tasks(), task_ref)

    def _added_task_ids(self) -> set:
        # IDs this agent has assigned, including adds whose result it hasn't seen yet.
        if not hasattr(self, "_assigned_task_ids"):
            self._assigned_task_ids: set = set()
        return self._assigned_task_ids

    def _write_tasks(self, ctx, changed: Iterable[Task] = (), deleted: Iterable[str] = ()):
        patch: JsonDict = {task.id: task.model_dump() for task in changed}
        for task_id in deleted:
            patch[task_id] = None

        stored = self._stored_tasks()
        if isinstance(stored, list):
            # Earlier versions saved a list. Save every task by ID once; the merge
            # patch replaces the list with this object.
            tasks = {t["id"]: t for t in stored if isinstance(t, dict) and t.get("id")}
            tasks.update(patch)
            patch = {task_id: task for task_id, task in tasks.items() if task is not None}

        self.update_state(  # type: ignore
            ctx=ctx,
            update_format=StateUpdateFormat.JSON_MERGE_PATCH,
            update={"tasks": patch},
        )

    def save_tasks(self, tasks: List[Task], ctx):
        """Save the given tasks, leaving other saved tasks as they are."""
        self._write_tasks(ctx, changed=tasks)

    def on_state_updated(self, new_state: JsonDict, ctx: ProcessContext[StateUpdateResponse]):
        if ctx.payload.state_owner == StateOwner.AGENT and ctx.payload.agent_id == self.id:
            ctx.send(ListTasksResponse(tasks=self.get_tasks(), refresh=True))

    @agent.processor(AddTaskRequest)
    def add_task(self, ctx: ProcessContext[AddTaskRequest]):
        task_map = {t.id: t for t in self.get_tasks()}
        assigned = self._added_task_ids()

        task_id = ctx.payload.id
        if not task_id or task_id in task_map or task_id in assigned:
            task_id = new_task_id()
            while task_id in task_map or task_id in assigned:
                task_id = new_task_id()

        # Determine initial status based on dependencies
        status = TaskStatus.PENDING
        for dep_id in ctx.payload.depends_on:
            if dep_id not in task_map or task_map[dep_id].status != TaskStatus.DONE:
                status = TaskStatus.BLOCKED
                break

        task = build_task(
            {
                "id": task_id,
                "todo": ctx.payload.todo,
                "start_time": ctx.payload.start_time or local_now_iso(),
                "deadline": ctx.payload.deadline,
                "depends_on": ctx.payload.depends_on,
                "status": status,
                "correlation_id": ctx.payload.correlation_id,
                "metadata": ctx.payload.metadata,
            }
        )

        assigned.add(task.id)
        self._write_tasks(ctx, changed=[task])
        ctx.send(TaskChangedResponse(action="added", task=task))

    @agent.processor(UpdateTaskRequest)
    def update_task(self, ctx: ProcessContext[UpdateTaskRequest]):
        task = self._find_task(ctx.payload.id)
        # Only include fields that were provided AND not None
        updated_data = {
            k: v for k, v in ctx.payload.model_dump(exclude_unset=True).items() if k != "id" and v is not None
        }
        if "todo" in updated_data and _key_words(updated_data["todo"]) == _key_words(ctx.payload.id):
            # Models repeat the words they found the task by ("the report") as its new name.
            del updated_data["todo"]
        updated_task = apply_task_update(task, updated_data)
        self._write_tasks(ctx, changed=[updated_task])
        ctx.send(TaskChangedResponse(action="updated", task=updated_task))

    @agent.processor(DeleteTaskRequest)
    def delete_task(self, ctx: ProcessContext[DeleteTaskRequest]):
        deleted = self._find_task(ctx.payload.id)
        deleted_id = deleted.id

        # Dependent tasks no longer wait for the deleted task
        changed: List[Task] = []
        for task in self.get_tasks():
            if task.id != deleted_id and deleted_id in task.depends_on:
                task.depends_on = [dep for dep in task.depends_on if dep != deleted_id]
                if not task.depends_on:
                    task.status = TaskStatus.PENDING
                changed.append(task)

        self._write_tasks(ctx, changed=changed, deleted=[deleted_id])
        ctx.send(TaskChangedResponse(action="deleted", task=deleted))

    @agent.processor(GetTaskRequest)
    def get_task(self, ctx: ProcessContext[GetTaskRequest]):
        ctx.send(GetTaskResponse(task=self._find_task(ctx.payload.id)))

    @agent.processor(ListTasksRequest)
    def list_tasks(self, ctx: ProcessContext[ListTasksRequest]):
        tasks = self.get_tasks()
        status = ctx.payload.status
        # Return all tasks if status is None or ALL
        if status is not None and status != TaskStatus.ALL:
            tasks = [t for t in tasks if t.status == status]

        ctx.send(ListTasksResponse(tasks=tasks))

    @agent.processor(UpdateStatusRequest)
    def update_status(self, ctx: ProcessContext[UpdateStatusRequest]):
        updated = self._find_task(ctx.payload.id)
        updated.status = ctx.payload.status
        if ctx.payload.result is not None:
            updated.result = ctx.payload.result

        changed: List[Task] = [updated]
        # Track unblocked tasks for emitting events
        unblocked_tasks: List[Task] = []

        # Emit TaskCompletedEvent when a task is marked done
        if ctx.payload.status == TaskStatus.DONE:
            ctx.send(
                TaskCompletedEvent(
                    task_id=updated.id,
                    correlation_id=updated.correlation_id,
                    task=updated,
                )
            )

            # Check for dependent tasks that should be unblocked
            for task in self.get_tasks():
                if task.id != updated.id and updated.id in task.depends_on and task.status == TaskStatus.BLOCKED:
                    # Collect the result from this completed dependency
                    if updated.result is not None:
                        task.collected_results[updated.id] = updated.result

                    task.depends_on.remove(updated.id)

                    # If no more dependencies left, mark as pending and track for event
                    if not task.depends_on:
                        task.status = TaskStatus.PENDING
                        unblocked_tasks.append(task)

                    changed.append(task)

        self._write_tasks(ctx, changed=changed)
        ctx.send(TaskChangedResponse(action="updated", task=updated))

        # Emit TaskUnblockedEvent for each unblocked task with collected dependency results
        for task in unblocked_tasks:
            ctx.send(
                TaskUnblockedEvent(
                    task_id=task.id,
                    correlation_id=task.correlation_id,
                    task=task,
                    dependency_results=task.collected_results,
                )
            )

    @agent.processor(NextTaskRequest)
    def get_next_task(self, ctx: ProcessContext[NextTaskRequest]):
        pending_tasks = [t for t in self.get_tasks() if t.status == TaskStatus.PENDING]
        if not pending_tasks:
            raise ValueError("There are no pending tasks.")

        latest = datetime.max.replace(tzinfo=timezone.utc)
        sort_by = ctx.payload.sort_by or "start_time"
        if sort_by == "start_time":
            next_task = min(pending_tasks, key=lambda t: parse_task_time(t.start_time))
        elif sort_by == "deadline":
            next_task = min(pending_tasks, key=lambda t: parse_task_time(t.deadline) if t.deadline else latest)
        else:
            raise ValueError("Tasks can be sorted by start_time or deadline only.")

        ctx.send(GetTaskResponse(task=next_task))
