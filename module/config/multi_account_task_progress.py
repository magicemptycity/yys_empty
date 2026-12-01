"""Shared runner task-local progress transitions for timed and orchestration singles.

Account/group completion lists and scheduler next-run remain mode-owned.
"""
from datetime import datetime
from typing import Any, Callable

from module.config.multi_account_scheduler import quick_schedule_next_run

def set_task_local_status(entry: Any, status: str, *, now: datetime | None = None) -> None:
    """Update only task-local progress; never touch scheduling or configuration."""
    if status not in {"completed", "failed", "running"}:
        raise ValueError(f"Invalid task status: {status}")
    stamp = now or datetime.now()
    entry.status = status
    entry.task_progress_time = stamp
    if status == "completed":
        entry.last_complete_time = stamp


def task_local_status_today(entry: Any, *, now: datetime | None = None) -> str:
    stamp = now or datetime.now()
    return entry.status if entry.task_progress_time.date() == stamp.date() else "pending"


def daily_task_plan(owner: Any, *, now: datetime | None = None) -> tuple[list[str], list[str], list[str]]:
    """Return confirmed successes, outstanding failures and work to run, in configured order."""
    names = owner.task_names  # Enabled tasks only, including ones added after a checkpoint.
    if owner.task_progress_time.date() != (now or datetime.now()).date():
        return [], [], names
    failed = set(owner.failed_task_names)
    done = set(owner.completed_task_names) - failed - set(owner.unfinished_task_names)
    return ([name for name in names if name in done],
            [name for name in names if name in failed],
            [name for name in names if name not in done])


def checkpoint_daily_outcome(owner, outcome: tuple[str, bool] | None, display: Callable[[str], str]) -> list[str]:
    """Apply only the finished item's result to the latest row and return today's outstanding work."""
    now = datetime.now()
    done, failures = set(), set()
    if owner.task_progress_time.date() == now.date():
        failures.update(owner.failed_task_names)
        done = set(owner.completed_task_names) - failures - set(owner.unfinished_task_names)
    if outcome is not None:
        name, success = outcome
        if success:
            done.add(name)
            failures.discard(name)
        elif name not in done:  # A manual completion takes precedence over a late failure.
            failures.add(name)
    names = owner.task_names
    pending = [n for n in names if n not in done]
    # A completed member can be temporarily disabled and later re-enabled today.
    owner.completed_task_list = "\n".join(display(e.task_name) for e in owner.task_list if e.task_name in done)
    owner.failed_task_list = "\n".join(display(n) for n in names if n in failures)
    owner.unfinished_task_list = "\n".join(display(n) for n in pending if n not in failures)
    owner.task_progress_time = now
    return pending


def settle_completed_group(owner: Any, *, now: datetime | None = None) -> bool:
    """Finish a group whose enabled tasks were all completed today, without rerunning them.

    Also repairs an already-completed group left with a past-due next_run.
    Never advances incomplete, failed, unfinished, or yesterday's progress.
    """
    now = now or datetime.now()
    done, _, pending = daily_task_plan(owner, now=now)
    if not done or pending:
        return False
    if owner.last_complete_time.date() == now.date() and owner.scheduler.next_run > now:
        return False
    owner.last_complete_time = now
    owner.scheduler.next_run = quick_schedule_next_run(owner.scheduler, run_now=False)
    return True


def normal_completed_today(account: Any, *, now: datetime | None = None) -> set[str]:
    """Only today's account-level completion list can suppress a normal task."""
    now = now or datetime.now()
    return set(account.completed_task_names) if account.task_progress_time.date() == now.date() else set()


def reconcile_normal_account_completion(
    account: Any, *, now: datetime | None = None, invalidate_on_incomplete: bool = True,
    enabled_names: list[str] | None = None,
) -> bool:
    """Keep the account's daily completion marker aligned with its enabled tasks.

    Return whether the marker changed; never alter scheduling or task runtime records.
    """
    now = now or datetime.now()
    names = set(account.task_names if enabled_names is None else enabled_names)
    complete = (bool(names) and account.task_progress_time.date() == now.date()
                and not account.failed_task_names and not account.unfinished_task_names
                and names.issubset(normal_completed_today(account, now=now)))
    if complete and account.last_complete_time.date() != now.date():
        account.last_complete_time = now
        return True
    if invalidate_on_incomplete and not complete and account.last_complete_time.date() == now.date():
        account.last_complete_time = datetime(2023, 1, 1)
        return True
    return False
