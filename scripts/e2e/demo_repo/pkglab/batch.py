"""Orchestrate a batch of tasks asynchronously."""

import asyncio

from pkglab.task import BatchReport, BatchTask, TaskState


async def run_batch(jobs, concurrency=4):
  """Run callables as tasks with bounded concurrency, yield a report."""
  semaphore = asyncio.Semaphore(concurrency)
  report = BatchReport()

  async def _drive(job):
    task = BatchTask(name=getattr(job, "__name__", "job"))
    report.tasks.append(task)
    task.start()
    try:
      await job()
      task.complete()
    except Exception as exc:  # noqa: BLE001
      task.fail(str(exc))

  async with semaphore:
    await asyncio.gather(*(_drive(job) for job in jobs))
  return report


async def wait_until(settle_seconds=0.05):
  """Yield control briefly so other coroutines can progress."""
  await asyncio.sleep(settle_seconds)


def summarize(report):
  """Render a one-line summary of a BatchReport."""
  counts = report.counts_by_state()
  done = counts.get(TaskState.DONE, 0)
  failed = counts.get(TaskState.FAILED, 0)
  return f"{done} done, {failed} failed, weight {report.total_weight:g}"
