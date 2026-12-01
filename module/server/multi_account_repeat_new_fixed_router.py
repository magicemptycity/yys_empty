import copy
import re
from datetime import datetime, time
from pathlib import Path
from uuid import uuid4

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ValidationError

from module.config.model_overrides import model_with_group_overrides
from module.config.utils import convert_to_underscore
from module.config.multi_account_scheduler import quick_schedule_next_run
from module.config.multi_account_scheduler import earliest_account_run
from module.server.api_logger import ApiLoggingRoute
from module.server.multi_account_schedule_commit import broadcast_schedule_overview, commit_schedule_change
from module.server.multi_account_copy_service import copy_group_configuration, copy_task_configuration
from module.server.multi_account_account_write_service import (
    add_account as _add_account,
    remove_running_account,
    save_account_enabled,
)
from module.server.multi_account_task_write_service import (
    add_task_entry as _add_task_entry,
    delete_task_entry as _delete_task_entry,
    validate_task_name as _validate_task_name,
)
from module.server.multi_account_task_list_service import (
    add_group_task as _add_group_task,
    reorder_enabled_tasks as _reorder_enabled_tasks,
    set_entry_enabled as _set_entry_enabled,
)
from module.server.multi_account_progress_service import (
    save_daily_task_status,
)
from module.server.multi_account_group_adapter import (
    ensure_disabled_group_task as _ensure_group_task,
    find_group as _find_group_batch,
    normalize_group_task_names as _normalize_group_names,
    require_group_task as _require_group_task,
    serialize_group as _serialize_group_batch,
)
from module.server.multi_account_group_schedule import (
    edit_group_scheduler_arg, group_scheduler_args, save_group_feature_public_arg, set_group_run_time, set_group_schedule,
)
from module.server.multi_account_schedule_views import account_rows, group_account_view
from module.server.multi_account_copy_router_factory import register_account_copy_route
from module.server.multi_account_feature_registry import FEATURE_BY_KEY
from module.server.multi_account_read_router_factory import register_account_read_routes, summarize_group_account
from module.server.main_manager import mm
from module.server.multi_account_router_support import is_multi_account_task
from module.server.multi_account_task_config_service import (
    apply_private_args as _apply_private_args,
    convert_argument as _convert_argument,
    default_private_config as _build_default_private_config,
    default_task_args as _default_task_args,
    find_group as _find_group,
    has_task_script as _has_task_script,
    public_account as _public_account,
    serialize_group as _serialize_group,
    sync_task_account as _sync_task_account,
    task_account as _task_account,
)
from module.server.multi_account_config_mode import is_config_mode_field, parse_config_mode, with_config_mode_group
from tasks.MultiAccountTaskOrchestration.config import (
    MultiAccountRepeatNewAccount,
    MultiAccountRepeatNewFixedTimeBatch,
    MultiAccountRepeatNewFixedTimeBatchTask,
    MultiAccountRepeatNewTask,
)
from tasks.Component.config_scheduler import Scheduler
from tasks.MultiAccountTaskOrchestration.task_name_resolver import TASK_NAME_ALIASES, TaskNameResolver


multi_account_repeat_new_fixed_app = APIRouter(route_class=ApiLoggingRoute)


class CopyFixedAccountGroupsRequest(BaseModel):
    batch_ids: list[str]
    target_account_indexes: list[int]
    overwrite_existing: bool = False


def _section(script_name: str, *, model=None):
    if model is None:
        model = mm.config_cache(script_name).model
    section = getattr(model, "multi_account_repeat_new_fixed", None)
    if section is None:
        raise HTTPException(status_code=404, detail="当前配置没有「多账号多任务顺序任务」")
    return section


def _library(script_name: str):
    library = getattr(mm.config_cache(script_name).model, "multi_account_shared_accounts", None)
    if library is None:
        raise HTTPException(status_code=404, detail="当前配置没有公共账号库")
    return library


def _save(script_name: str, **fields) -> None:
    mm.config_cache(script_name).save_selected_fields(fields)


async def _broadcast_multi_account_overview(script_name: str) -> None:
    await broadcast_schedule_overview(script_name, "fixed", mm)


def _normalize_batch_task_names(script_name: str, task_names: str) -> list[str]:
    return _normalize_group_names(mm.config_cache(script_name).model, task_names, '固定时间批次')


def _batch(account: MultiAccountRepeatNewAccount, batch_id: str) -> MultiAccountRepeatNewFixedTimeBatch:
    return _find_group_batch(account, batch_id, '该账号没有此固定时间批次')


def _find_batch_task_entry(
    batch: MultiAccountRepeatNewFixedTimeBatch,
    task_name: str,
) -> MultiAccountRepeatNewFixedTimeBatchTask | None:
    return batch.task_entry(task_name)


def _batch_task_entry(
    batch: MultiAccountRepeatNewFixedTimeBatch,
    task_name: str,
) -> MultiAccountRepeatNewFixedTimeBatchTask:
    return _require_group_task(batch, task_name, '该时间批次没有配置此任务')


def _ensure_disabled_batch_task_entry(
    batch: MultiAccountRepeatNewFixedTimeBatch,
    task_name: str,
) -> MultiAccountRepeatNewFixedTimeBatchTask:
    return _ensure_group_task(batch, task_name, MultiAccountRepeatNewFixedTimeBatchTask)




def _scheduler_next_run(scheduler: Scheduler, *, run_now: bool) -> datetime:
    return quick_schedule_next_run(scheduler, run_now=run_now)


def _fixed_batch_target(script_name: str, section) -> datetime | None:
    return earliest_account_run(section, mm.config_cache(script_name).model, "fixed_group")


def _refresh_fixed_batch_next_run(batch: MultiAccountRepeatNewFixedTimeBatch, *, now: datetime | None = None, force: bool = False) -> None:
    """新特殊任务直接持有 Scheduler.NextRun；此函数保留为旧调用兼容。"""
    if not batch.scheduler.enable or not batch.task_names:
        return
    if batch.scheduler.next_run.year <= 2023 and force:
        batch.scheduler.next_run = (now or datetime.now()).replace(microsecond=0)


def refresh_fixed_time_scheduler(script_name: str, section) -> None:
    target = _fixed_batch_target(script_name, section)
    section.scheduler.next_run = (
        target.replace(microsecond=0)
        if target is not None
        else datetime.max.replace(microsecond=0)
    )


def _serialize_fixed_batch(batch):
    return _serialize_group_batch(batch, display_name=_task_display_name, default_name="固定时间特殊任务",
                                  include_item_type=False)


def _task_display_name(task_name: str) -> str:
    """返回任务在多账号页面使用的中文显示名称，内部任务标识仍保持不变。"""
    canonical_name = TaskNameResolver.resolve(task_name) or task_name.strip()
    aliases = TASK_NAME_ALIASES.get(canonical_name, [])
    return aliases[0] if aliases else canonical_name






def _task_entry(account: MultiAccountRepeatNewAccount, task_name: str) -> MultiAccountRepeatNewTask:
    key = convert_to_underscore(task_name.strip())
    for entry in account.task_list:
        if convert_to_underscore(entry.task_name) == key:
            return entry
    raise HTTPException(status_code=404, detail="账号没有配置该任务")















def _default_private_config(script_name: str, task_name: str) -> dict:
    return _build_default_private_config(
        script_name, task_name, include_scheduler=False
    )

@multi_account_repeat_new_fixed_app.get('/{script_name}/multi_account_repeat_new_fixed/accounts')
async def list_task_accounts(script_name: str, account_index: int | None = None, summary: bool = False):
    model = mm.config_cache(script_name).model
    section = _section(script_name, model=model)
    now = datetime.now()
    return {"accounts": [
        identity | group_account_view(model, row, runnable, summary, now, _task_display_name,
                                     mixed=False, default_name="固定时间特殊任务")
        for row, runnable, identity in account_rows(model, section, account_index)
    ]}


list_task_account_summaries, get_task_account = register_account_read_routes(
    multi_account_repeat_new_fixed_app, FEATURE_BY_KEY["multi_account_repeat_new_fixed"],
    list_task_accounts, summarize_group_account,
    list_summaries=lambda script_name: list_task_accounts(script_name, summary=True),
)


@multi_account_repeat_new_fixed_app.post('/{script_name}/multi_account_repeat_new_fixed/accounts')
async def add_task_account(script_name: str, public_account_identifier: str):
    section = _section(script_name)
    source = _public_account(_library(script_name), public_account_identifier)
    if _add_account(section, source, MultiAccountRepeatNewAccount):
        refresh_fixed_time_scheduler(script_name, section)
        _save(script_name, multi_account_repeat_new_fixed=section)
        await _broadcast_multi_account_overview(script_name)
    return True


@multi_account_repeat_new_fixed_app.put('/{script_name}/multi_account_repeat_new_fixed/accounts/{account_index}/enable')
async def set_task_account_enabled(script_name: str, account_index: int, enable: bool, identifier: str | None = None):
    """仅切换当前功能内的账号开关，保留该账号全部任务、调度和运行记录。"""
    save_account_enabled(mm.config_cache(script_name), FEATURE_BY_KEY["multi_account_repeat_new_fixed"],
                         account_index, enable, identifier)
    await _broadcast_multi_account_overview(script_name)
    return True


@multi_account_repeat_new_fixed_app.delete('/{script_name}/multi_account_repeat_new_fixed/accounts/by-identifier/remove')
async def delete_task_account(script_name: str, identifier: str):
    remove_running_account(mm.config_cache(script_name), FEATURE_BY_KEY["multi_account_repeat_new_fixed"], identifier)
    await _broadcast_multi_account_overview(script_name)
    return True


@multi_account_repeat_new_fixed_app.post('/{script_name}/multi_account_repeat_new_fixed/accounts/{account_index}/tasks')
async def add_task(script_name: str, account_index: int, task_name: str):
    section = _section(script_name)
    account = _task_account(section, account_index)
    key = _validate_task_name(script_name, task_name)
    if _add_task_entry(account, key, MultiAccountRepeatNewTask, mode="group"):
        _save(script_name, multi_account_repeat_new_fixed=section)
    return True

@multi_account_repeat_new_fixed_app.delete('/{script_name}/multi_account_repeat_new_fixed/accounts/{account_index}/tasks/{task_name}')
async def delete_task(script_name: str, account_index: int, task_name: str):
    section = _section(script_name)
    account = _task_account(section, account_index)
    entry = _task_entry(account, task_name)
    _delete_task_entry(account, entry, mode="group")
    _save(script_name, multi_account_repeat_new_fixed=section)
    return True

@multi_account_repeat_new_fixed_app.get('/{script_name}/multi_account_repeat_new_fixed/fixed-time-tasks')
async def list_fixed_time_tasks(script_name: str):
    """返回所有可执行的普通任务，固定时间任务不再依赖账号普通任务列表。"""
    model = mm.config_cache(script_name).model
    tasks_root = Path.cwd() / "tasks"
    tasks = []
    for directory in tasks_root.iterdir():
        task_key = convert_to_underscore(directory.name)
        if (
            not directory.is_dir()
            or is_multi_account_task(task_key)
            or task_key == "multi_account_task_orchestration"
            or not (directory / "script_task.py").is_file()
            or getattr(model, task_key, None) is None
        ):
            continue
        tasks.append({
            "task_name": task_key,
            "task_display_name": _task_display_name(task_key),
        })
    tasks.sort(key=lambda item: item["task_display_name"])
    return {"tasks": tasks}


@multi_account_repeat_new_fixed_app.post('/{script_name}/multi_account_repeat_new_fixed/accounts/{account_index}/fixed-time-batches')
async def add_fixed_time_batch(
        script_name: str,
        account_index: int,
        name: str | None = None,
        run_time: str | None = None,
):
    section = _section(script_name)
    account = _task_account(section, account_index)
    batch_name = (name or "").strip() or "固定时间特殊任务"
    if len(batch_name) > 40:
        raise HTTPException(status_code=400, detail="特殊任务名称不能超过 40 个字符")
    scheduler = Scheduler(enable=True)
    if run_time:
        try:
            scheduler.server_update = time.fromisoformat(run_time)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="运行时间格式错误，应为 HH:MM") from exc
    # 与“多账号任务编排”的顺序任务组一致：新建即启用，并按 OAS
    # Scheduler 的立即等待规则生成下一次运行时间，而不是留下 2023 默认值。
    scheduler.next_run = _scheduler_next_run(scheduler, run_now=False)
    batch = MultiAccountRepeatNewFixedTimeBatch(
        batch_id=uuid4().hex,
        name=batch_name,
        scheduler=scheduler,
    )
    account.fixed_time_batch_list.append(batch)
    refresh_fixed_time_scheduler(script_name, section)
    _save(script_name, multi_account_repeat_new_fixed=section)
    await _broadcast_multi_account_overview(script_name)
    return _serialize_fixed_batch(batch)


@multi_account_repeat_new_fixed_app.delete('/{script_name}/multi_account_repeat_new_fixed/accounts/{account_index}/fixed-time-batches/{batch_id}')
async def delete_fixed_time_batch(script_name: str, account_index: int, batch_id: str):
    section = _section(script_name)
    account = _task_account(section, account_index)
    batch = _batch(account, batch_id)
    account.fixed_time_batch_list.remove(batch)
    refresh_fixed_time_scheduler(script_name, section)
    _save(script_name, multi_account_repeat_new_fixed=section)
    await _broadcast_multi_account_overview(script_name)
    return True


async def copy_account_groups_to_accounts(
    script_name: str, account_index: int, request: CopyFixedAccountGroupsRequest,
):
    """Copy selected schedule groups atomically; target runtime is never overwritten."""
    section = _section(script_name)
    source = _task_account(section, account_index)
    requested = list(dict.fromkeys(request.batch_ids))
    groups = [batch for batch in source.fixed_time_batch_list if batch.batch_id in requested]
    if not requested or len(groups) != len(requested):
        raise HTTPException(status_code=400, detail="所选任务组不属于来源账号")
    if len({group.name for group in groups}) != len(groups):
        raise HTTPException(status_code=400, detail="所选任务组存在同名项，请先重命名")
    targets = list(dict.fromkeys(request.target_account_indexes))
    if not targets or account_index in targets:
        raise HTTPException(status_code=400, detail="目标账号无效")
    for index in targets:
        target = _task_account(section, index)
        if not request.overwrite_existing and any(
            batch.name == source_batch.name
            for batch in target.fixed_time_batch_list for source_batch in groups
        ):
            raise HTTPException(status_code=409, detail="目标账号已有同名任务组，请确认覆盖")
    candidate = copy.deepcopy(section)
    copied = {}
    for index in targets:
        target = _task_account(candidate, index)
        for source_batch in groups:
            copy_group_configuration(source_batch, target)
        copied[index] = [batch.name for batch in groups]
    await commit_schedule_change(
        script_name, candidate,
        refresh=refresh_fixed_time_scheduler,
        save=lambda name, value: _save(name, multi_account_repeat_new_fixed=value),
        broadcast=_broadcast_multi_account_overview,
    )
    return {"success": True, "copied": copied, "failed": {}}


@multi_account_repeat_new_fixed_app.post('/{script_name}/multi_account_repeat_new_fixed/accounts/{account_index}/fixed-time-batches/{batch_id}/copy')
async def copy_fixed_time_batch_to_accounts(
        script_name: str,
        account_index: int,
        batch_id: str,
        target_account_indexes: str,
):
    """复制固定时间批次的周期、任务及批次私有配置，不复制运行记录。"""
    section = _section(script_name)
    source_account = _task_account(section, account_index)
    source_batch = _batch(source_account, batch_id)
    try:
        target_indexes = {
            int(item.strip())
            for item in target_account_indexes.split(',')
            if item.strip()
        }
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="目标账号序号格式错误") from exc
    if not target_indexes:
        raise HTTPException(status_code=400, detail="请至少选择一个目标账号")

    copied_count = 0
    for target_index in target_indexes:
        if target_index == account_index:
            continue
        target_account = _task_account(section, target_index)
        # 每个目标账号都创建独立批次，避免批次标识、进度和私有配置互相串用。
        copied_batch = source_batch.model_copy(deep=True)
        copied_batch.batch_id = uuid4().hex
        copied_batch.last_complete_time = datetime(2023, 1, 1)
        copied_batch.task_progress_time = datetime(2023, 1, 1)
        copied_batch.completed_task_list = ""
        copied_batch.failed_task_list = ""
        copied_batch.unfinished_task_list = ""
        copied_batch.scheduler.next_run = _scheduler_next_run(copied_batch.scheduler, run_now=False)
        for task in copied_batch.task_list:
            task.runtime_record = {}
        _refresh_fixed_batch_next_run(copied_batch, force=True)
        target_account.fixed_time_batch_list.append(copied_batch)
        copied_count += 1
    if not copied_count:
        raise HTTPException(status_code=400, detail="没有可复制的目标账号")
    refresh_fixed_time_scheduler(script_name, section)
    _save(script_name, multi_account_repeat_new_fixed=section)
    await _broadcast_multi_account_overview(script_name)
    return True
@multi_account_repeat_new_fixed_app.put('/{script_name}/multi_account_repeat_new_fixed/accounts/{account_index}/fixed-time-batches/{batch_id}/enable')
async def set_fixed_time_batch_enable(script_name: str, account_index: int, batch_id: str, value: str):
    section = _section(script_name)
    batch = _batch(_task_account(section, account_index), batch_id)
    batch.scheduler.enable = _convert_argument("boolean", value)
    refresh_fixed_time_scheduler(script_name, section)
    _save(script_name, multi_account_repeat_new_fixed=section)
    await _broadcast_multi_account_overview(script_name)
    return True


@multi_account_repeat_new_fixed_app.put('/{script_name}/multi_account_repeat_new_fixed/accounts/{account_index}/fixed-time-batches/{batch_id}/run-time')
async def set_fixed_time_batch_run_time(script_name: str, account_index: int, batch_id: str, value: str):
    section = _section(script_name)
    batch = _batch(_task_account(section, account_index), batch_id)
    set_group_run_time(batch.scheduler, value)
    refresh_fixed_time_scheduler(script_name, section)
    _save(script_name, multi_account_repeat_new_fixed=section)
    await _broadcast_multi_account_overview(script_name)
    return True


@multi_account_repeat_new_fixed_app.put('/{script_name}/multi_account_repeat_new_fixed/accounts/{account_index}/fixed-time-batches/{batch_id}/schedule')
async def set_fixed_time_batch_schedule(
        script_name: str,
        account_index: int,
        batch_id: str,
        run_time: str,
        schedule_mode: str = "daily",
        interval_days: int = 1,
        weekdays: str = "",
        random_week_days: int = 1,
):
    """一次性更新时间段的时间和运行周期。"""
    section = _section(script_name)
    batch = _batch(_task_account(section, account_index), batch_id)
    set_group_schedule(batch.scheduler, run_time, schedule_mode, interval_days, weekdays, random_week_days)
    refresh_fixed_time_scheduler(script_name, section)
    _save(script_name, multi_account_repeat_new_fixed=section)
    await _broadcast_multi_account_overview(script_name)
    return True


@multi_account_repeat_new_fixed_app.get('/{script_name}/multi_account_repeat_new_fixed/accounts/{account_index}/fixed-time-batches/{batch_id}/scheduler/args')
async def get_fixed_time_batch_scheduler_args(script_name: str, account_index: int, batch_id: str):
    """直接返回特殊任务持有的原生 OAS Scheduler 表单数据。"""
    account = _task_account(_section(script_name), account_index)
    batch = _batch(account, batch_id)
    return group_scheduler_args(batch.scheduler)


@multi_account_repeat_new_fixed_app.put('/{script_name}/multi_account_repeat_new_fixed/accounts/{account_index}/fixed-time-batches/{batch_id}/scheduler/{argument}/value')
async def set_fixed_time_batch_scheduler_arg(
    script_name: str,
    account_index: int,
    batch_id: str,
    argument: str,
    types: str,
    value,
):
    """使用 OAS 原生 Scheduler 的校验规则更新一个时间段。"""
    section = _section(script_name)
    account = _task_account(section, account_index)
    batch = _batch(account, batch_id)
    edit_group_scheduler_arg(batch, argument, types, value, initialize_on_enable=False)
    refresh_fixed_time_scheduler(script_name, section)
    _save(script_name, multi_account_repeat_new_fixed=section)
    await _broadcast_multi_account_overview(script_name)
    return True


@multi_account_repeat_new_fixed_app.put('/{script_name}/multi_account_repeat_new_fixed/accounts/{account_index}/fixed-time-batches/{batch_id}/quick-schedule')
async def quick_schedule_fixed_time_batch(script_name: str, account_index: int, batch_id: str, run_now: bool = True):
    section = _section(script_name)
    batch = _batch(_task_account(section, account_index), batch_id)
    batch.scheduler.next_run = _scheduler_next_run(batch.scheduler, run_now=run_now)
    refresh_fixed_time_scheduler(script_name, section)
    _save(script_name, multi_account_repeat_new_fixed=section)
    await _broadcast_multi_account_overview(script_name)
    return True


@multi_account_repeat_new_fixed_app.post('/{script_name}/multi_account_repeat_new_fixed/accounts/{account_index}/fixed-time-batches/{batch_id}/rerun')
async def rerun_fixed_time_batch(script_name: str, account_index: int, batch_id: str):
    section = _section(script_name)
    batch = _batch(_task_account(section, account_index), batch_id)
    batch.last_complete_time = datetime(2023, 1, 1)
    batch.task_progress_time = datetime.now()
    batch.completed_task_list = ""
    batch.failed_task_list = ""
    batch.unfinished_task_list = ""
    _save(script_name, multi_account_repeat_new_fixed=section)
    return True


@multi_account_repeat_new_fixed_app.put('/{script_name}/multi_account_repeat_new_fixed/accounts/{account_index}/fixed-time-batches/{batch_id}/last-complete-time')
async def set_fixed_time_batch_last_complete_time(script_name: str, account_index: int, batch_id: str, value: str):
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        if parsed.tzinfo is not None:
            parsed = parsed.replace(tzinfo=None)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="完成时间格式错误，应为 YYYY-MM-DD HH:MM:SS") from exc
    section = _section(script_name)
    _batch(_task_account(section, account_index), batch_id).last_complete_time = parsed
    _save(script_name, multi_account_repeat_new_fixed=section)
    return True


@multi_account_repeat_new_fixed_app.put('/{script_name}/multi_account_repeat_new_fixed/accounts/{account_index}/fixed-time-batches/{batch_id}/tasks/order')
async def reorder_fixed_time_batch_tasks(script_name: str, account_index: int, batch_id: str, task_names: str):
    section = _section(script_name)
    batch = _batch(_task_account(section, account_index), batch_id)
    batch.task_list = _reorder_enabled_tasks(batch.task_list, task_names)
    _save(script_name, multi_account_repeat_new_fixed=section)
    return True


@multi_account_repeat_new_fixed_app.put('/{script_name}/multi_account_repeat_new_fixed/accounts/{account_index}/fixed-time-batches/{batch_id}/tasks/{task_name}/status')
async def set_fixed_time_batch_task_status(script_name: str, account_index: int, batch_id: str, task_name: str, value: str):
    save_daily_task_status(mm.config_cache(script_name), FEATURE_BY_KEY["multi_account_repeat_new_fixed"],
                          account_index, task_name, value, _task_display_name, batch_id=batch_id)
    await _broadcast_multi_account_overview(script_name)
    return True


@multi_account_repeat_new_fixed_app.post('/{script_name}/multi_account_repeat_new_fixed/accounts/{account_index}/fixed-time-batches/{batch_id}/tasks')
async def add_fixed_time_batch_task(script_name: str, account_index: int, batch_id: str, task_name: str):
    section = _section(script_name)
    account = _task_account(section, account_index)
    batch = _batch(account, batch_id)
    normalized = _normalize_batch_task_names(script_name, task_name)
    if not normalized:
        raise HTTPException(status_code=400, detail="请选择要添加的任务")
    task_key = normalized[0]
    _add_group_task(batch, task_key, MultiAccountRepeatNewFixedTimeBatchTask)
    _refresh_fixed_batch_next_run(batch, force=True)
    refresh_fixed_time_scheduler(script_name, section)
    _save(script_name, multi_account_repeat_new_fixed=section)
    await _broadcast_multi_account_overview(script_name)
    return True


@multi_account_repeat_new_fixed_app.put('/{script_name}/multi_account_repeat_new_fixed/accounts/{account_index}/fixed-time-batches/{batch_id}/tasks/{task_name}/enable')
async def set_fixed_time_batch_task_enable(
    script_name: str,
    account_index: int,
    batch_id: str,
    task_name: str,
    value: str,
):
    """停用或恢复时间段任务，不删除其私有配置和运行记录。"""
    section = _section(script_name)
    account = _task_account(section, account_index)
    batch = _batch(account, batch_id)
    entry = _batch_task_entry(batch, task_name)
    _set_entry_enabled(entry, _convert_argument("boolean", value))
    _refresh_fixed_batch_next_run(batch, force=True)
    refresh_fixed_time_scheduler(script_name, section)
    _save(script_name, multi_account_repeat_new_fixed=section)
    await _broadcast_multi_account_overview(script_name)
    return True


@multi_account_repeat_new_fixed_app.delete('/{script_name}/multi_account_repeat_new_fixed/accounts/{account_index}/fixed-time-batches/{batch_id}/tasks/{task_name}')
async def delete_fixed_time_batch_task(script_name: str, account_index: int, batch_id: str, task_name: str):
    section = _section(script_name)
    account = _task_account(section, account_index)
    batch = _batch(account, batch_id)
    entry = _batch_task_entry(batch, task_name)
    # OAS 左滑停用语义：不删除任务私有配置，仅取消当前时间段的启用状态。
    _set_entry_enabled(entry, False)
    _refresh_fixed_batch_next_run(batch, force=True)
    refresh_fixed_time_scheduler(script_name, section)
    _save(script_name, multi_account_repeat_new_fixed=section)
    await _broadcast_multi_account_overview(script_name)
    return True


@multi_account_repeat_new_fixed_app.get('/{script_name}/multi_account_repeat_new_fixed/accounts/{account_index}/fixed-time-batches/{batch_id}/tasks/{task_name}/args')
async def get_fixed_time_batch_task_args(script_name: str, account_index: int, batch_id: str, task_name: str):
    account = _task_account(_section(script_name), account_index)
    entry = _find_batch_task_entry(_batch(account, batch_id), task_name)
    task_args = _default_task_args(
        script_name,
        entry.task_name if entry is not None else task_name,
        remove_scheduler=True,
    )
    if entry is None:
        entry = MultiAccountRepeatNewFixedTimeBatchTask(
            task_name=convert_to_underscore(task_name.strip()),
            enable=False,
        )
    if getattr(entry.config_mode, "value", entry.config_mode) == "private":
        task_args = _apply_private_args(task_args, entry.private_config)
    else:
        task_args = copy.deepcopy(mm.config_cache(script_name).model.script_task(entry.task_name))
        task_args.pop("scheduler", None)
    return with_config_mode_group(task_args, entry)


@multi_account_repeat_new_fixed_app.put('/{script_name}/multi_account_repeat_new_fixed/accounts/{account_index}/fixed-time-batches/{batch_id}/tasks/{task_name}/{group}/{argument}/value')
async def set_fixed_time_batch_task_arg(
        script_name: str, account_index: int, batch_id: str, task_name: str,
        group: str, argument: str, types: str, value,
):
    section = _section(script_name)
    account = _task_account(section, account_index)
    batch = _batch(account, batch_id)
    if convert_to_underscore(group) == "scheduler":
        raise HTTPException(status_code=400, detail="不能在批次私有配置中修改调度参数")
    entry = _ensure_disabled_batch_task_entry(batch, task_name)
    normalized_group = convert_to_underscore(group)
    normalized_argument = convert_to_underscore(argument)
    # 配置来源字段不依赖任务模型，必须在任务配置校验前处理。
    if is_config_mode_field(normalized_group, normalized_argument):
        mode = parse_config_mode(value)
        if mode is None:
            raise HTTPException(status_code=400, detail="配置来源无效")
        entry.config_mode = mode
        _save(script_name, multi_account_repeat_new_fixed=section)
        return True
    task_config = getattr(mm.config_cache(script_name).model, convert_to_underscore(task_name), None)
    if not isinstance(task_config, BaseModel):
        raise HTTPException(status_code=400, detail="任务配置不存在")
    if getattr(entry.config_mode, "value", entry.config_mode) != "private":
        raise HTTPException(status_code=400, detail="当前使用公共配置，请先切换为私有配置")

    private = copy.deepcopy(entry.private_config)
    private.setdefault(convert_to_underscore(group), {})[convert_to_underscore(argument)] = _convert_argument(types, value)
    candidate = task_config.__class__()
    try:
        candidate = model_with_group_overrides(candidate, private)
    except (ValidationError, ValueError, TypeError) as exc:
        raise HTTPException(status_code=400, detail=f"批次私有参数无效：{exc}") from exc
    entry.private_config = private
    _save(script_name, multi_account_repeat_new_fixed=section)
    return True


@multi_account_repeat_new_fixed_app.put('/{script_name}/multi_account_repeat_new_fixed/accounts/{account_index}/fixed-time-batches/{batch_id}/tasks/{task_name}/private/default')
async def reset_fixed_time_batch_task_private_config_to_default(script_name: str, account_index: int, batch_id: str, task_name: str):
    # 恢复任务模型的默认值，而不是清空后继续继承公共配置。
    section = _section(script_name)
    account = _task_account(section, account_index)
    entry = _find_batch_task_entry(_batch(account, batch_id), task_name)
    # 从未保存过私有配置的停用任务本来就在使用默认值。
    if entry is None:
        return True
    entry.private_config = _default_private_config(script_name, entry.task_name)
    _save(script_name, multi_account_repeat_new_fixed=section)
    return True


@multi_account_repeat_new_fixed_app.get('/{script_name}/multi_account_repeat_new_fixed/public-args')
async def get_public_args(script_name: str):
    section = _section(script_name)
    return {
        "scheduler": _serialize_group(section.scheduler),
        "multi_account_repeat_new_config": _serialize_group(section.multi_account_repeat_new_config),
    }


@multi_account_repeat_new_fixed_app.put('/{script_name}/multi_account_repeat_new_fixed/public-args/{group}/{argument}/value')
async def set_public_arg(script_name: str, group: str, argument: str, types: str, value):
    save_group_feature_public_arg(mm.config_cache(script_name), "multi_account_repeat_new_fixed", group, argument, types, value)
    await _broadcast_multi_account_overview(script_name)
    return True


@multi_account_repeat_new_fixed_app.get('/{script_name}/multi_account_repeat_new_fixed/accounts/{account_index}/tasks/{task_name}/args')
async def get_private_args(script_name: str, account_index: int, task_name: str):
    account = _task_account(_section(script_name), account_index)
    entry = _task_entry(account, task_name)
    task_args = _default_task_args(script_name, entry.task_name, remove_scheduler=True)
    if getattr(entry.config_mode, "value", entry.config_mode) == "private":
        task_args = _apply_private_args(task_args, entry.private_config)
    else:
        task_args = copy.deepcopy(mm.config_cache(script_name).model.script_task(entry.task_name))
        task_args.pop("scheduler", None)
    return with_config_mode_group(task_args, entry)


@multi_account_repeat_new_fixed_app.put('/{script_name}/multi_account_repeat_new_fixed/accounts/{account_index}/tasks/{task_name}/{group}/{argument}/value')
async def set_private_arg(script_name: str, account_index: int, task_name: str, group: str, argument: str, types: str, value):
    section = _section(script_name)
    account = _task_account(section, account_index)
    entry = _task_entry(account, task_name)
    normalized_group = convert_to_underscore(group)
    normalized_argument = convert_to_underscore(argument)
    if is_config_mode_field(normalized_group, normalized_argument):
        mode = parse_config_mode(value)
        if mode is None:
            raise HTTPException(status_code=400, detail="配置来源无效")
        entry.config_mode = mode
        _save(script_name, multi_account_repeat_new_fixed=section)
        return True
    if getattr(entry.config_mode, "value", entry.config_mode) != "private":
        raise HTTPException(status_code=400, detail="当前使用公共配置，请先切换为私有配置")
    if normalized_group == "scheduler":
        raise HTTPException(status_code=400, detail="不能在私有配置中修改调度参数")
    task_config = getattr(mm.config_cache(script_name).model, convert_to_underscore(entry.task_name), None)
    if not isinstance(task_config, BaseModel):
        raise HTTPException(status_code=400, detail="任务配置不存在")
    private = copy.deepcopy(entry.private_config)
    private.setdefault(convert_to_underscore(group), {})[convert_to_underscore(argument)] = _convert_argument(types, value)
    candidate = task_config.__class__()
    try:
        candidate = model_with_group_overrides(candidate, private)
    except (ValidationError, ValueError, TypeError) as exc:
        raise HTTPException(status_code=400, detail=f"私有参数无效：{exc}") from exc
    entry.private_config = private
    _save(script_name, multi_account_repeat_new_fixed=section)
    return True


@multi_account_repeat_new_fixed_app.post('/{script_name}/multi_account_repeat_new_fixed/accounts/{account_index}/tasks/{task_name}/private/copy')
async def copy_private_args_to_accounts(
        script_name: str,
        account_index: int,
        task_name: str,
        target_account_indexes: str,
):
    """复制当前账号该任务的私有覆盖配置，不复制任务状态与调度信息。"""
    section = _section(script_name)
    source_account = _task_account(section, account_index)
    source_entry = _task_entry(source_account, task_name)
    try:
        target_indexes = {
            int(item.strip())
            for item in target_account_indexes.split(',')
            if item.strip()
        }
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="目标账号序号格式错误") from exc
    if not target_indexes:
        raise HTTPException(status_code=400, detail="请至少选择一个目标账号")

    copied_count = 0
    for target_index in target_indexes:
        if target_index == account_index:
            continue
        target_account = _task_account(section, target_index)
        target_entry = next(
            (
                entry
                for entry in target_account.task_list
                if convert_to_underscore(entry.task_name)
                == convert_to_underscore(source_entry.task_name)
            ),
            None,
        )
        if target_entry is None:
            # 目标账号未配置此任务时，先创建任务项，默认状态不继承源账号。
            target_entry = MultiAccountRepeatNewTask(task_name=source_entry.task_name)
            target_account.task_list.append(target_entry)
        target_entry.config_mode = source_entry.config_mode
        target_entry.private_config = copy.deepcopy(source_entry.private_config)
        copied_count += 1
    if not copied_count:
        raise HTTPException(status_code=400, detail="没有可复制的目标账号")
    _save(script_name, multi_account_repeat_new_fixed=section)
    return True


@multi_account_repeat_new_fixed_app.put('/{script_name}/multi_account_repeat_new_fixed/accounts/{account_index}/tasks/{task_name}/private/default')
async def reset_private_args_to_default(script_name: str, account_index: int, task_name: str):
    section = _section(script_name)
    entry = _task_entry(_task_account(section, account_index), task_name)
    private = _default_private_config(script_name, entry.task_name)
    task_config = getattr(mm.config_cache(script_name).model, convert_to_underscore(entry.task_name), None)
    candidate = task_config.__class__()
    try:
        candidate = model_with_group_overrides(candidate, private)
    except (ValidationError, ValueError, TypeError) as exc:
        raise HTTPException(status_code=400, detail=f"默认私有参数无效：{exc}") from exc
    entry.private_config = private
    _save(script_name, multi_account_repeat_new_fixed=section)
    return True





register_account_copy_route(
    multi_account_repeat_new_fixed_app, FEATURE_BY_KEY["multi_account_repeat_new_fixed"],
    copy_account_groups_to_accounts, kind="groups",
)
