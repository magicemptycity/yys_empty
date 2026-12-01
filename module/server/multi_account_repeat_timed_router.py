import copy
import re
from datetime import datetime

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ValidationError

from module.config.model_overrides import model_with_group_overrides
from module.config.multi_account_scheduler import set_timed_next_run, quick_schedule_next_run
from module.config.utils import (
    convert_to_underscore,
)
from module.config.multi_account_scheduler import earliest_account_run
from module.server.api_logger import ApiLoggingRoute
from module.server.multi_account_schedule_commit import broadcast_schedule_overview, commit_schedule_change
from module.server.multi_account_copy_service import copy_timed_task_configuration
from module.server.multi_account_account_write_service import (
    add_account as _add_account,
    remove_running_account,
    save_independent_task_copy,
    save_account_enabled,
)
from module.server.multi_account_task_write_service import (
    add_task_entry as _add_task_entry,
    delete_task_entry as _delete_task_entry,
    validate_task_name as _validate_task_name,
)
from module.server.multi_account_independent_scheduler import (
    set_private_scheduler_enabled as _set_private_scheduler_enabled,
)
from module.server.multi_account_copy_router_factory import register_account_copy_route
from module.server.multi_account_feature_registry import FEATURE_BY_KEY
from module.server.multi_account_read_router_factory import register_account_read_routes, summarize_task_account
from module.server.multi_account_schedule_views import account_rows, entry_scheduler, timed_account_view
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
from tasks.MultiAccountRepeatTimed.config import (
    MultiAccountRepeatTimedAccount,
    MultiAccountRepeatTimedTask,
)
from tasks.Component.config_base import TimeDelta
from tasks.MultiAccountRepeatTimed.task_name_resolver import TASK_NAME_ALIASES, TaskNameResolver


multi_account_repeat_timed_app = APIRouter(route_class=ApiLoggingRoute)


class CopyTimedAccountTasksRequest(BaseModel):
    task_names: list[str]
    target_account_indexes: list[int]
    overwrite_existing: bool = False


def _section(script_name: str, *, model=None):
    if model is None:
        model = mm.config_cache(script_name).model
    section = getattr(model, "multi_account_repeat_timed", None)
    if section is None:
        raise HTTPException(status_code=404, detail="当前配置没有「多账号多任务独立任务」")
    return section


def _library(script_name: str):
    library = getattr(mm.config_cache(script_name).model, "multi_account_shared_accounts", None)
    if library is None:
        raise HTTPException(status_code=404, detail="当前配置没有公共账号库")
    return library


def _save(script_name: str, **fields) -> None:
    mm.config_cache(script_name).save_selected_fields(fields)


async def _broadcast_multi_account_overview(script_name: str) -> None:
    await broadcast_schedule_overview(script_name, "timed", mm)


def _entry_scheduler_enabled(script_name: str, entry: MultiAccountRepeatTimedTask) -> bool:
    scheduler = _entry_scheduler(script_name, entry)
    return bool(scheduler and scheduler.enable)


def _entry_scheduler(script_name: str, entry: MultiAccountRepeatTimedTask):
    return entry_scheduler(mm.config_cache(script_name).model, entry)


def _scheduler_next_run(scheduler, *, run_now: bool) -> datetime:
    return quick_schedule_next_run(scheduler, run_now=run_now)


def _refresh_outer_scheduler(script_name: str, section) -> None:
    """保存前刷新外层任务时间，使其始终指向账号任务的最早时间。"""
    target = earliest_account_run(section, mm.config_cache(script_name).model, "timed")
    section.scheduler.next_run = (target or datetime.max).replace(microsecond=0)


def _save_timed_section(script_name: str, section) -> None:
    """保存定时版配置，并同步外层多账号任务的 next_run。"""
    _refresh_outer_scheduler(script_name, section)
    _save(script_name, multi_account_repeat_timed=section)



def _task_display_name(task_name: str) -> str:
    """返回任务在多账号页面使用的中文显示名称，内部任务标识仍保持不变。"""
    canonical_name = TaskNameResolver.resolve(task_name) or task_name.strip()
    aliases = TASK_NAME_ALIASES.get(canonical_name, [])
    return aliases[0] if aliases else canonical_name






def _find_task_entry(account: MultiAccountRepeatTimedAccount, task_name: str) -> MultiAccountRepeatTimedTask | None:
    key = convert_to_underscore(task_name.strip())
    return next(
        (entry for entry in account.task_list if convert_to_underscore(entry.task_name) == key),
        None,
    )


def _task_entry(account: MultiAccountRepeatTimedAccount, task_name: str) -> MultiAccountRepeatTimedTask:
    entry = _find_task_entry(account, task_name)
    if entry is None:
        raise HTTPException(status_code=404, detail="账号没有配置该任务")
    return entry


def _ensure_disabled_task_entry(
    account: MultiAccountRepeatTimedAccount,
    task_name: str,
) -> MultiAccountRepeatTimedTask:
    """首次保存私有配置时创建任务项，并显式保持任务调度器停用。"""
    entry = _find_task_entry(account, task_name)
    if entry is None:
        entry = MultiAccountRepeatTimedTask(
            task_name=convert_to_underscore(task_name.strip()),
            private_config={"scheduler": {"enable": False}},
        )
        account.task_list.append(entry)
    return entry












def _default_private_config(script_name: str, task_name: str) -> dict:
    return _build_default_private_config(
        script_name, task_name, include_scheduler=True
    )

@multi_account_repeat_timed_app.get('/{script_name}/multi_account_repeat_timed/accounts')
async def list_task_accounts(script_name: str, account_index: int | None = None, summary: bool = False):
    model = mm.config_cache(script_name).model
    section = _section(script_name, model=model)
    now = datetime.now()
    return {"accounts": [
        identity | timed_account_view(model, row, runnable, summary, now, _task_display_name)
        for row, runnable, identity in account_rows(model, section, account_index)
    ]}


list_task_account_summaries, get_task_account = register_account_read_routes(
    multi_account_repeat_timed_app, FEATURE_BY_KEY["multi_account_repeat_timed"],
    list_task_accounts, summarize_task_account,
    list_summaries=lambda script_name: list_task_accounts(script_name, summary=True),
)


@multi_account_repeat_timed_app.post('/{script_name}/multi_account_repeat_timed/accounts')
async def add_task_account(script_name: str, public_account_identifier: str):
    section = _section(script_name)
    source = _public_account(_library(script_name), public_account_identifier)
    if _add_account(section, source, MultiAccountRepeatTimedAccount):
        _save_timed_section(script_name, section)
        await _broadcast_multi_account_overview(script_name)
    return True


@multi_account_repeat_timed_app.put('/{script_name}/multi_account_repeat_timed/accounts/{account_index}/enable')
async def set_task_account_enabled(script_name: str, account_index: int, enable: bool, identifier: str | None = None):
    """仅切换当前功能内的账号开关，保留该账号全部任务、调度和运行记录。"""
    save_account_enabled(mm.config_cache(script_name), FEATURE_BY_KEY["multi_account_repeat_timed"],
                         account_index, enable, identifier)
    await _broadcast_multi_account_overview(script_name)
    return True


@multi_account_repeat_timed_app.delete('/{script_name}/multi_account_repeat_timed/accounts/by-identifier/remove')
async def delete_task_account(script_name: str, identifier: str):
    remove_running_account(mm.config_cache(script_name), FEATURE_BY_KEY["multi_account_repeat_timed"], identifier)
    await _broadcast_multi_account_overview(script_name)
    return True


@multi_account_repeat_timed_app.post('/{script_name}/multi_account_repeat_timed/accounts/{account_index}/tasks')
async def add_task(script_name: str, account_index: int, task_name: str):
    section = _section(script_name)
    account = _task_account(section, account_index)
    key = _validate_task_name(script_name, task_name)
    if _add_task_entry(account, key, MultiAccountRepeatTimedTask, mode="timed"):
        _save_timed_section(script_name, section)
        await _broadcast_multi_account_overview(script_name)
    return True

@multi_account_repeat_timed_app.delete('/{script_name}/multi_account_repeat_timed/accounts/{account_index}/tasks/{task_name}')
async def delete_task(script_name: str, account_index: int, task_name: str):
    section = _section(script_name)
    account = _task_account(section, account_index)
    entry = _task_entry(account, task_name)
    # DELETE retains the private scheduler and other task configuration.
    _delete_task_entry(account, entry, mode="timed")
    _save_timed_section(script_name, section)
    await _broadcast_multi_account_overview(script_name)
    return True

@multi_account_repeat_timed_app.put('/{script_name}/multi_account_repeat_timed/accounts/{account_index}/tasks/{task_name}/enable')
async def set_task_enable(script_name: str, account_index: int, task_name: str, value: str):
    section = _section(script_name)
    entry = _task_entry(_task_account(section, account_index), task_name)
    _set_private_scheduler_enabled(entry.private_config, _convert_argument("boolean", value))
    _save_timed_section(script_name, section)
    await _broadcast_multi_account_overview(script_name)
    return True


@multi_account_repeat_timed_app.put('/{script_name}/multi_account_repeat_timed/accounts/{account_index}/tasks/{task_name}/quick-schedule')
async def quick_schedule_task(
    script_name: str,
    account_index: int,
    task_name: str,
    run_now: bool = True,
):
    """提供与 OAS 任务行相同的立即执行/立即等待快捷调度。"""
    section = _section(script_name)
    entry = _task_entry(_task_account(section, account_index), task_name)
    scheduler = _entry_scheduler(script_name, entry)
    if scheduler is None:
        raise HTTPException(status_code=400, detail="任务调度器不存在")
    next_run = _scheduler_next_run(scheduler, run_now=run_now)
    set_timed_next_run(entry, next_run)
    _save_timed_section(script_name, section)
    await _broadcast_multi_account_overview(script_name)
    return True


@multi_account_repeat_timed_app.get('/{script_name}/multi_account_repeat_timed/public-args')
async def get_public_args(script_name: str):
    section = _section(script_name)
    return {
        "scheduler": _serialize_group(section.scheduler),
        "multi_account_repeat_timed_config": _serialize_group(section.multi_account_repeat_timed_config),
    }


@multi_account_repeat_timed_app.put('/{script_name}/multi_account_repeat_timed/public-args/{group}/{argument}/value')
async def set_public_arg(script_name: str, group: str, argument: str, types: str, value):
    section = _section(script_name)
    group_name = convert_to_underscore(group)
    if group_name not in {"scheduler", "multi_account_repeat_timed_config"}:
        raise HTTPException(status_code=400, detail="不支持修改该公共配置")
    candidate = copy.deepcopy(section)
    try:
        candidate = model_with_group_overrides(candidate, {
            group_name: {argument: _convert_argument(types, value)},
        })
    except (ValidationError, ValueError, TypeError) as exc:
        raise HTTPException(status_code=400, detail=f"公共参数无效：{exc}") from exc
    _save_timed_section(script_name, candidate)
    await _broadcast_multi_account_overview(script_name)
    return True


@multi_account_repeat_timed_app.get('/{script_name}/multi_account_repeat_timed/accounts/{account_index}/tasks/{task_name}/args')
async def get_private_args(script_name: str, account_index: int, task_name: str):
    account = _task_account(_section(script_name), account_index)
    entry = _find_task_entry(account, task_name)
    # 未启用任务先显示原生默认值；只有保存时才建立该账号的私有任务项。
    task_args = _default_task_args(
        script_name,
        entry.task_name if entry is not None else task_name,
        remove_scheduler=False,
    )
    if entry is None:
        entry = MultiAccountRepeatTimedTask(
            task_name=convert_to_underscore(task_name.strip()),
            private_config={"scheduler": {"enable": False}},
        )
    if getattr(entry.config_mode, "value", entry.config_mode) == "private":
        for group_name, arguments in entry.private_config.items():
            if not isinstance(arguments, dict) or group_name not in task_args:
                continue
            for argument in task_args[group_name]:
                if argument.get("name") in arguments:
                    argument["value"] = arguments[argument["name"]]
    else:
        task_args = copy.deepcopy(mm.config_cache(script_name).model.script_task(entry.task_name))
        scheduler_values = entry.private_config.get("scheduler", {})
        if isinstance(scheduler_values, dict) and "scheduler" in task_args:
            for item in task_args["scheduler"]:
                if item.get("name") in scheduler_values:
                    item["value"] = scheduler_values[item["name"]]
    scheduler = _entry_scheduler(script_name, entry)
    if scheduler is not None:
        task_args["scheduler"] = _serialize_group(scheduler)
    return with_config_mode_group(task_args, entry)


@multi_account_repeat_timed_app.put('/{script_name}/multi_account_repeat_timed/accounts/{account_index}/tasks/{task_name}/{group}/{argument}/value')
async def set_private_arg(script_name: str, account_index: int, task_name: str, group: str, argument: str, types: str, value):
    section = _section(script_name)
    account = _task_account(section, account_index)
    task_config = getattr(mm.config_cache(script_name).model, convert_to_underscore(task_name), None)
    if not isinstance(task_config, BaseModel):
        raise HTTPException(status_code=400, detail="任务配置不存在")
    entry = _ensure_disabled_task_entry(account, task_name)
    normalized_group = convert_to_underscore(group)
    normalized_argument = convert_to_underscore(argument)
    if is_config_mode_field(normalized_group, normalized_argument):
        mode = parse_config_mode(value)
        if mode is None:
            raise HTTPException(status_code=400, detail="配置来源无效")
        entry.config_mode = mode
        _save_timed_section(script_name, section)
        return True
    if normalized_group != "scheduler" and getattr(entry.config_mode, "value", entry.config_mode) != "private":
        raise HTTPException(status_code=400, detail="当前使用公共配置，请先切换为私有配置")
    private = copy.deepcopy(entry.private_config)
    private.setdefault(convert_to_underscore(group), {})[convert_to_underscore(argument)] = _convert_argument(types, value)
    candidate = task_config.__class__()
    try:
        candidate = model_with_group_overrides(candidate, private)
    except (ValidationError, ValueError, TypeError) as exc:
        raise HTTPException(status_code=400, detail=f"私有参数无效：{exc}") from exc
    entry.private_config = private
    # 私有 Scheduler 持有下次运行时间，任务项 next_run 仅保留兼容镜像。
    scheduler_changed = convert_to_underscore(group) == "scheduler"
    if scheduler_changed and convert_to_underscore(argument) == "next_run":
        set_timed_next_run(entry, candidate.scheduler.next_run)
    _save_timed_section(script_name, section)
    if scheduler_changed:
        await _broadcast_multi_account_overview(script_name)
    return True


async def copy_account_tasks_to_accounts(
    script_name: str, account_index: int, request: CopyTimedAccountTasksRequest,
):
    """Atomically copy selected timed schedules, never copying runtime records."""
    section = _section(script_name)
    source = _task_account(section, account_index)
    keys = {convert_to_underscore(name.strip()) for name in request.task_names if name.strip()}
    entries = [entry for entry in source.task_list if convert_to_underscore(entry.task_name) in keys]
    if not keys or len(entries) != len(keys):
        raise HTTPException(status_code=400, detail="所选任务不属于来源账号")
    targets = list(dict.fromkeys(request.target_account_indexes))
    if not targets or account_index in targets:
        raise HTTPException(status_code=400, detail="目标账号无效")
    for index in targets:
        target = _task_account(section, index)
        if not request.overwrite_existing and any(
            convert_to_underscore(item.task_name) in keys for item in target.task_list
        ):
            raise HTTPException(status_code=409, detail="目标账号已有同名任务，请确认覆盖")
    candidate = copy.deepcopy(section)
    copied = {}
    for index in targets:
        target = _task_account(candidate, index)
        existing = {convert_to_underscore(item.task_name): item for item in target.task_list}
        for entry in entries:
            key = convert_to_underscore(entry.task_name)
            item = existing.get(key)
            if item is None:
                item = MultiAccountRepeatTimedTask(task_name=entry.task_name)
                target.task_list.append(item)
            item.task_name = entry.task_name
            copy_timed_task_configuration(entry, item)
            # Existing runtime state stays untouched; new items retain model defaults.
        copied[index] = [entry.task_name for entry in entries]
    await commit_schedule_change(
        script_name, candidate,
        # The timed save wrapper already refreshes the outer scheduler.
        save=_save_timed_section,
        broadcast=_broadcast_multi_account_overview,
    )
    return {"success": True, "copied": copied, "failed": {}}


@multi_account_repeat_timed_app.post('/{script_name}/multi_account_repeat_timed/accounts/{account_index}/tasks/{task_name}/private/copy')
async def copy_private_args_to_accounts(
        script_name: str,
        account_index: int,
        task_name: str,
        target_account_indexes: str,
):
    """复制独立任务的配置来源、私有参数和完整调度器，不复制运行状态或记录。"""
    save_independent_task_copy(mm.config_cache(script_name), FEATURE_BY_KEY["multi_account_repeat_timed"],
                               account_index, task_name, target_account_indexes)
    await _broadcast_multi_account_overview(script_name)
    return True


@multi_account_repeat_timed_app.put('/{script_name}/multi_account_repeat_timed/accounts/{account_index}/tasks/{task_name}/private/default')
async def reset_private_args_to_default(script_name: str, account_index: int, task_name: str):
    section = _section(script_name)
    entry = _find_task_entry(_task_account(section, account_index), task_name)
    # 未启用且从未保存过私有配置时，本来就在使用默认值。
    if entry is None:
        return True
    private = _default_private_config(script_name, entry.task_name)
    # 恢复参数默认值不应改变用户选择的启用状态。
    private.setdefault("scheduler", {})["enable"] = _entry_scheduler_enabled(script_name, entry)
    task_config = getattr(mm.config_cache(script_name).model, convert_to_underscore(entry.task_name), None)
    candidate = task_config.__class__()
    try:
        candidate = model_with_group_overrides(candidate, private)
    except (ValidationError, ValueError, TypeError) as exc:
        raise HTTPException(status_code=400, detail=f"默认私有参数无效：{exc}") from exc
    entry.private_config = private
    set_timed_next_run(entry, candidate.scheduler.next_run)
    _save_timed_section(script_name, section)
    await _broadcast_multi_account_overview(script_name)
    return True


register_account_copy_route(
    multi_account_repeat_timed_app, FEATURE_BY_KEY["multi_account_repeat_timed"],
    copy_account_tasks_to_accounts, kind="tasks",
)
