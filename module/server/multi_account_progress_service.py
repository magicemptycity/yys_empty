"""Shared manual progress transition for normal accounts and fixed-time groups."""
from datetime import datetime
from typing import Any, Callable

from fastapi import HTTPException

from module.config.utils import convert_to_underscore
from module.config.multi_account_task_progress import reconcile_normal_account_completion, settle_completed_group
from module.server.multi_account_account_write_service import refresh_account_queue
from module.server.multi_account_group_adapter import find_group
from module.server.multi_account_task_config_service import task_account


def editable_daily_progress(owner: Any, *, is_today: bool) -> dict[str, str]:
    """Prefill the bulk editor with the same day-scoped lists as a single-task edit."""
    return {key: str(getattr(owner, key)) if is_today else ""
            for key in ("completed_task_list", "failed_task_list", "unfinished_task_list")}


def set_task_progress_status(
    owner: Any, task_name: str, value: str, display_name: Callable[[str], str],
) -> None:
    status = value.strip().lower()
    if status not in {"completed", "failed", "unfinished", "pending"}:
        raise HTTPException(status_code=400, detail="任务状态只能是 completed、failed、unfinished 或 pending")
    key = convert_to_underscore(task_name)
    now = datetime.now()
    is_today = owner.task_progress_time.date() == now.date()
    completed = [name for name in owner.completed_task_names if name != key] if is_today else []
    failed = [name for name in owner.failed_task_names if name != key] if is_today else []
    unfinished = [name for name in owner.unfinished_task_names if name != key] if is_today else []
    if status == "completed":
        completed.append(key)
    elif status == "failed":
        failed.append(key)
    elif status == "unfinished":
        unfinished.append(key)
    elif owner.last_complete_time.date() == now.date():
        # A manually pending task must not be skipped by today's completion marker.
        owner.last_complete_time = datetime(2023, 1, 1)
    owner.completed_task_list = "\n".join(display_name(name) for name in dict.fromkeys(completed))
    owner.failed_task_list = "\n".join(display_name(name) for name in dict.fromkeys(failed))
    owner.unfinished_task_list = "\n".join(display_name(name) for name in dict.fromkeys(unfinished))
    owner.task_progress_time = now


def save_daily_task_status(config, feature, account_index, task_name, value, display_name, *,
                           instance_id=None, batch_id=None):
    """Edit one item's status under the same lock as the running task's checkpoint."""
    def apply(root, model):
        section = root
        if instance_id is not None:
            instance = root.find_instance(instance_id)
            if instance is None:
                raise HTTPException(status_code=404, detail="集合实例已删除")
            section = instance.normal
        row = task_account(section, account_index)
        owner = row if batch_id is None else find_group(row, batch_id, '该顺序任务组不存在')
        key = convert_to_underscore(task_name.strip())
        if not any(convert_to_underscore(e.task_name) == key for e in owner.task_list):
            raise HTTPException(status_code=404, detail="未配置该任务")
        set_task_progress_status(owner, key, value, display_name)
        if batch_id is None:
            reconcile_normal_account_completion(owner)
        else:
            if value.strip().lower() == "completed":
                settle_completed_group(owner)
            refresh_account_queue(section, model, feature)
        return root

    config.update_selected_field(feature.key, apply, with_model=True)
