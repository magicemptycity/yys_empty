"""Common fixed-time group adapter; outer scheduler and persistence stay mode-specific."""
import re
from datetime import datetime, time
from typing import Any, Callable

from fastapi import HTTPException

from module.config.utils import convert_to_underscore
from module.server.multi_account_router_support import is_multi_account_task
from module.server.multi_account_task_config_service import has_task_script


def normalize_group_task_names(model: Any, task_names: str, group_label: str) -> list[str]:
    result: list[str] = []
    for raw_name in re.split(r"[,\n]", task_names or ""):
        key = convert_to_underscore(raw_name.strip())
        if not key:
            continue
        if is_multi_account_task(key):
            raise HTTPException(status_code=400, detail=f"不能在{group_label}中嵌套多账号任务")
        if getattr(model, key, None) is None or not has_task_script(key):
            raise HTTPException(status_code=400, detail=f"任务不可执行：{raw_name.strip()}")
        if key not in result:
            result.append(key)
    return result


def find_group(account: Any, group_id: str, missing_detail: str) -> Any:
    for group in account.fixed_time_batch_list:
        if group.batch_id == group_id:
            return group
    raise HTTPException(status_code=404, detail=missing_detail)


def require_group_task(group: Any, task_name: str, missing_detail: str) -> Any:
    task = group.task_entry(task_name)
    if task is None:
        raise HTTPException(status_code=404, detail=missing_detail)
    return task


def ensure_disabled_group_task(group: Any, task_name: str, factory: Callable[..., Any]) -> Any:
    task = group.task_entry(task_name)
    if task is None:
        task = factory(task_name=convert_to_underscore(task_name.strip()), enable=False)
        group.task_list.append(task)
    return task


def group_next_run(group):
    return group.scheduler.next_run if group.scheduler.enable and group.task_names else None


def group_sort_key(group, now: datetime) -> tuple:
    next_run = group_next_run(group)
    if next_run is not None and next_run <= now:
        return (0, group.scheduler.priority, next_run)
    return (1, next_run or datetime.max)


def serialize_group(group: Any, *, display_name: Callable[[str], str], default_name: str,
                    include_item_type: bool = False, summary: bool = False, now: datetime | None = None) -> dict:
    now = now or datetime.now()
    today = group.task_progress_time.date() == now.date()
    completed = set(group.completed_task_names) if today else set()
    failed = set(group.failed_task_names) if today else set()
    unfinished = set(group.unfinished_task_names) if today else set()
    next_run = group_next_run(group)
    scheduler = group.scheduler
    data = {
        "batch_id": group.batch_id,
        "name": group.name or default_name,
        "enable": scheduler.enable,
        "run_time": scheduler.server_update.strftime("%H:%M"),
        "uses_date_rule": scheduler.server_update != time(hour=9),
        "schedule_mode": getattr(scheduler.schedule_mode, "value", scheduler.schedule_mode),
        "interval_days": scheduler.delay_date,
        "weekdays": scheduler.weekdays,
        "random_week_days": scheduler.random_week_days,
        "last_complete_time": group.last_complete_time.isoformat(sep=" ", timespec="seconds"),
        "task_progress_time": group.task_progress_time.isoformat(sep=" ", timespec="seconds"),
        "next_run": next_run.isoformat(sep=" ", timespec="seconds") if next_run else None,
        "due": bool(next_run and next_run <= now),
        "schedule_status": "pending" if next_run and next_run <= now else "waiting",
        "priority": scheduler.priority,
        "task_progress": {
            "completed_task_list": str(group.completed_task_list),
            "failed_task_list": str(group.failed_task_list),
            "unfinished_task_list": str(group.unfinished_task_list),
        },
    }

    def task_status(name):
        return ("failed" if name in failed else "unfinished" if name in unfinished else
                "completed" if name in completed else "pending")

    if summary:
        statuses = [task_status(task.task_name) for task in group.task_list if task.task_name and task.enable]
        data.update(enabled_task_count=len(statuses), completed_task_count=statuses.count("completed"),
                    failed_task_count=sum(status in {"failed", "unfinished"} for status in statuses))
    else:
        data["tasks"] = [{
            "task_name": task.task_name,
            "task_display_name": display_name(task.task_name),
            "enable": task.enable,
            "has_private_config": bool(task.private_config),
            "status": task_status(task.task_name),
        } for task in group.task_list if task.task_name]
    if include_item_type:
        # Preserve the original orchestration response key order and metadata.
        data = {"batch_id": data.pop("batch_id"), "item_type": group.item_type, **data}
    return data
