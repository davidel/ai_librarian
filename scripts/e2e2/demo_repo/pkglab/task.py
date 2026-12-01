"""Batch task model: dataclasses, enum, and a small state machine."""

import dataclasses
import enum
import typing


class TaskState(enum.Enum):
  """Lifecycle of one batch task."""

  PENDING = "pending"
  RUNNING = "running"
  DONE = "done"
  FAILED = "failed"


@dataclasses.dataclass
class BatchTask:
  """One unit of batch work with a name, weight and lifecycle state."""

  name: str
  weight: float = 1.0
  state: TaskState = TaskState.PENDING
  error: typing.Optional[str] = None

  @property
  def is_finished(self):
    """True once the task reached a terminal state."""
    return self.state in (TaskState.DONE, TaskState.FAILED)

  def start(self):
    """Move a pending task into the running state."""
    if self.state is not TaskState.PENDING:
      raise ValueError(f"cannot start task in state {self.state}")
    self.state = TaskState.RUNNING

  def complete(self):
    """Mark a running task as done."""
    if self.state is not TaskState.RUNNING:
      raise ValueError(f"cannot complete task in state {self.state}")
    self.state = TaskState.DONE

  def fail(self, message):
    """Mark a running task as failed with an error message."""
    if self.state is not TaskState.RUNNING:
      raise ValueError(f"cannot fail task in state {self.state}")
    self.state = TaskState.FAILED
    self.error = message


@dataclasses.dataclass
class BatchReport:
  """Aggregated outcome of a batch run."""

  tasks: typing.List[BatchTask] = dataclasses.field(default_factory=list)

  @property
  def total_weight(self):
    """Sum of the weights of all tasks in the report."""
    return sum(task.weight for task in self.tasks)

  def counts_by_state(self):
    """Map each TaskState to the number of tasks currently in it."""
    counts = {}
    for task in self.tasks:
      counts[task.state] = counts.get(task.state, 0) + 1
    return counts
