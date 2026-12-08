"""Pure copy edits; routers own validation, atomic section copies and scheduling.

Only configuration is copied. New groups get fresh identity and default progress;
existing groups keep their identity, progress and unrelated tasks.
"""
import copy
from datetime import datetime
from uuid import uuid4

from fastapi import HTTPException

from module.config.multi_account_scheduler import set_timed_next_run, timed_next_run
from module.config.utils import convert_to_underscore


def copy_task_configuration(source, target) -> None:
    """Do not copy status, completion/progress times or runtime_record."""
    target.config_mode = source.config_mode
    target.private_config = copy.deepcopy(source.private_config)


def copy_timed_task_configuration(source, target) -> None:
    copy_task_configuration(source, target)
    # The private scheduler owns the time; keep the timed entry's legacy mirror in sync.
    set_timed_next_run(target, timed_next_run(source))


def copy_group_configuration(source, target_account, *, overwrite_existing: bool) -> None:
    matches = [group for group in target_account.fixed_time_batch_list if group.name == source.name]
    if len(matches) > 1:
        raise HTTPException(status_code=409, detail=f"目标账号 {target_account.public_account_identifier} 有多个「{source.name}」组，请先重命名再复制")
    existing = matches[0] if matches else None
    if existing is not None and not overwrite_existing:
        raise HTTPException(status_code=409, detail="目标账号已有同名任务组，请确认覆盖")
    group = source.model_copy(deep=True)
    if existing is None:
        group.batch_id = uuid4().hex
        group.last_complete_time = datetime(2023, 1, 1)
        group.task_progress_time = datetime(2023, 1, 1)
        group.completed_task_list = ""
        group.failed_task_list = ""
        group.unfinished_task_list = ""
        for task in group.task_list:
            task.runtime_record = {}
        target_account.fixed_time_batch_list.append(group)
        return
    existing.scheduler = group.scheduler
    existing.item_type = group.item_type
    by_name = {convert_to_underscore(task.task_name): task for task in existing.task_list}
    copied_tasks = []
    for source_task in group.task_list:
        task = by_name.get(convert_to_underscore(source_task.task_name))
        if task is None:
            task = source_task
            task.runtime_record = {}
        else:
            task.enable = source_task.enable
            copy_task_configuration(source_task, task)
        copied_tasks.append(task)
    keys = {convert_to_underscore(task.task_name) for task in group.task_list}
    existing.task_list = [task for task in existing.task_list
                          if convert_to_underscore(task.task_name) not in keys] + copied_tasks
