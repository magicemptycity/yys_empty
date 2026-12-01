import copy
from contextvars import ContextVar
import re
from datetime import datetime

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ValidationError

from module.config.model_overrides import model_with_group_overrides
from module.config.multi_account_task_progress import reconcile_normal_account_completion
from module.config.utils import convert_to_underscore
from module.server.api_logger import ApiLoggingRoute
from module.server.multi_account_account_write_service import (
    add_account as _add_account,
    remove_running_account,
)
from module.server.multi_account_task_write_service import (
    add_task_entry as _add_task_entry,
    delete_task_entry as _delete_task_entry,
    validate_task_name as _validate_task_name,
)
from module.server.multi_account_task_list_service import reorder_enabled_tasks as _reorder_enabled_tasks
from module.server.multi_account_progress_service import (
    editable_daily_progress, save_daily_task_status,
)
from module.server.multi_account_copy_router_factory import register_normal_account_copy_route
from module.server.multi_account_normal_copy import CopyAccountTasksRequest
from module.server.multi_account_feature_registry import FEATURE_BY_KEY
from module.server.multi_account_read_router_factory import register_account_read_routes, summarize_task_account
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
    MultiAccountRepeatNewTask,
)
from tasks.MultiAccountTaskOrchestration.task_name_resolver import TASK_NAME_ALIASES, TaskNameResolver


multi_account_repeat_new_normal_app = APIRouter(route_class=ApiLoggingRoute)
# When a collection instance delegates to these normal-mode routes, keep the
# selected instance scoped to this request. Ordinary routes remain unaffected.
_active_collection_instance: ContextVar[str | None] = ContextVar(
    "normal_collection_instance", default=None
)
_edit_base = ContextVar("normal_collection_edit_base", default=None)


def _section(script_name: str):
    instance_id = _active_collection_instance.get()
    if instance_id is not None:
        from tasks.MultiAccountRepeatNewCollection.service import get_instance
        collection = mm.config_cache(script_name).model.multi_account_repeat_new_collection
        try:
            return get_instance(collection, instance_id).normal
        except ValueError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
    section = getattr(mm.config_cache(script_name).model, "multi_account_repeat_new_normal", None)
    if section is None:
        raise HTTPException(status_code=404, detail="当前配置没有多账号多任务新")
    return section


def _section_for_edit(script_name: str):
    section = _section(script_name)
    if _active_collection_instance.get() is not None:
        _edit_base.set(section.model_dump())
    return section


def _library(script_name: str):
    library = getattr(mm.config_cache(script_name).model, "multi_account_shared_accounts", None)
    if library is None:
        raise HTTPException(status_code=404, detail="当前配置没有公共账号库")
    return library


def _save(script_name: str, **fields) -> None:
    instance_id = _active_collection_instance.get()
    if instance_id is not None and "multi_account_repeat_new_normal" in fields:
        from module.server.multi_account_repeat_new_collection_router import _edit, _instance

        def change(collection):
            item = _instance(collection, instance_id)
            if item.normal.model_dump() != _edit_base.get():
                raise HTTPException(status_code=409, detail="该集合的设置或运行进度已变化，请刷新后重试")
            item.normal = fields["multi_account_repeat_new_normal"]

        _edit(script_name, change, sync_schedule=True)
        return
    mm.config_cache(script_name).save_selected_fields(fields)


async def _broadcast_schedule(script_name: str) -> None:
    process = mm.script_process.get(script_name)
    if process is None:
        return
    config = mm.config_cache(script_name)
    config.get_next()
    await process.broadcast_state({"schedule": config.get_schedule_data()})






def _task_display_name(task_name: str) -> str:
    """返回任务在多账号页面使用的中文显示名称，内部任务标识仍保持不变。"""
    canonical_name = TaskNameResolver.resolve(task_name) or task_name.strip()
    aliases = TASK_NAME_ALIASES.get(canonical_name, [])
    return aliases[0] if aliases else canonical_name






def _find_task_entry(account: MultiAccountRepeatNewAccount, task_name: str) -> MultiAccountRepeatNewTask | None:
    key = convert_to_underscore(task_name.strip())
    return next(
        (entry for entry in account.task_list if convert_to_underscore(entry.task_name) == key),
        None,
    )


def _task_entry(account: MultiAccountRepeatNewAccount, task_name: str) -> MultiAccountRepeatNewTask:
    entry = _find_task_entry(account, task_name)
    if entry is None:
        raise HTTPException(status_code=404, detail="账号没有配置该任务")
    return entry


def _ensure_disabled_task_entry(
    account: MultiAccountRepeatNewAccount,
    task_name: str,
) -> MultiAccountRepeatNewTask:
    """首次保存私有配置时创建任务项，但绝不因此启用任务。"""
    entry = _find_task_entry(account, task_name)
    if entry is None:
        entry = MultiAccountRepeatNewTask(
            task_name=convert_to_underscore(task_name.strip()),
            enable=False,
        )
        account.task_list.append(entry)
    return entry














def _parse_account_progress_task_names(
    account: MultiAccountRepeatNewAccount,
    raw_names: str,
    label: str,
) -> list[str]:
    """Parse Chinese aliases/internal names and only accept enabled tasks of this account."""
    enabled_names = {
        convert_to_underscore(task.task_name)
        for task in account.task_list
        if task.task_name and task.enable
    }
    names: list[str] = []
    invalid: list[str] = []
    for raw_name in re.split(r"[,\n]", raw_names or ""):
        value = raw_name.strip()
        if not value:
            continue
        task_key = convert_to_underscore(TaskNameResolver.resolve(value) or value)
        if task_key not in enabled_names:
            invalid.append(value)
            continue
        if task_key not in names:
            names.append(task_key)
    if invalid:
        raise HTTPException(
            status_code=400,
            detail=f"{label}包含当前账号未启用或不存在的任务：{', '.join(invalid)}",
        )
    return names


def _save_account_task_progress(
    account: MultiAccountRepeatNewAccount,
    completed: list[str],
    failed: list[str],
    unfinished: list[str],
) -> None:
    """Persist the normal-mode recovery lists using the same display names as its runner."""
    account.completed_task_list = "\n".join(
        _task_display_name(name) for name in dict.fromkeys(completed)
    )
    account.failed_task_list = "\n".join(
        _task_display_name(name) for name in dict.fromkeys(failed)
    )
    account.unfinished_task_list = "\n".join(
        _task_display_name(name) for name in dict.fromkeys(unfinished)
    )
    account.task_progress_time = datetime.now()



def _default_private_config(script_name: str, task_name: str) -> dict:
    return _build_default_private_config(
        script_name, task_name, include_scheduler=False
    )

@multi_account_repeat_new_normal_app.get('/{script_name}/multi_account_repeat_new_normal/accounts')
async def list_task_accounts(script_name: str, account_index: int | None = None, summary: bool = False):
    section = _section(script_name)
    accounts = []
    for index, item in enumerate([entry for entry in section.account_list if entry.public_account_identifier.strip()], start=1):
        if account_index is not None and index != account_index:
            continue
        completed = set(item.completed_task_names)
        failed = set(item.failed_task_names)
        unfinished = set(item.unfinished_task_names)
        # 旧的完成清单可能来自昨天；只有当天记录过进度才用于页面状态。
        progress_is_today = item.task_progress_time.date() == datetime.now().date()
        if summary:
            enabled_tasks = [task for task in item.task_list if task.task_name and task.enable]
            status = lambda task: (
                "failed" if progress_is_today and task.task_name in failed
                else "unfinished" if progress_is_today and task.task_name in unfinished
                else "completed" if progress_is_today and task.task_name in completed
                else "pending"
            )
            accounts.append({
                "index": index,
                "public_account_identifier": item.public_account_identifier,
                "character": item.character,
                "svr": item.svr,
                "account": item.account,
                "account_alias": item.account_alias,
                "apple_or_android": item.apple_or_android,
                "enabled": item.enabled,
                "last_complete_time": item.last_complete_time.isoformat(sep=" ", timespec="seconds"),
                "task_progress_time": item.task_progress_time.isoformat(sep=" ", timespec="seconds"),
                "task_progress": editable_daily_progress(item, is_today=progress_is_today),
                "enabled_task_count": len(enabled_tasks),
                "completed_task_count": sum(status(task) == "completed" for task in enabled_tasks),
                "failed_task_count": sum(status(task) in {"failed", "unfinished"} for task in enabled_tasks),
            })
            continue
        accounts.append({
            "index": index,
            "public_account_identifier": item.public_account_identifier,
            "character": item.character,
            "svr": item.svr,
            "account": item.account,
            "account_alias": item.account_alias,
            "apple_or_android": item.apple_or_android,
            "enabled": item.enabled,
            "last_complete_time": item.last_complete_time.isoformat(sep=" ", timespec="seconds"),
            "task_progress_time": item.task_progress_time.isoformat(sep=" ", timespec="seconds"),
            "task_progress": editable_daily_progress(item, is_today=progress_is_today),
            "tasks": [
                {
                    "task_name": task.task_name,
                    "task_display_name": _task_display_name(task.task_name),
                    "enabled": task.enable,
                    "has_private_config": bool(task.private_config),
                    "status": (
                        "failed" if progress_is_today and task.task_name in failed
                        else "unfinished" if progress_is_today and task.task_name in unfinished
                        else "completed" if progress_is_today and task.task_name in completed
                        else "pending"
                    ),
                }
                for task in item.task_list if task.task_name
            ],
        })
    return {"accounts": accounts}


list_task_account_summaries, get_task_account = register_account_read_routes(
    multi_account_repeat_new_normal_app, FEATURE_BY_KEY["multi_account_repeat_new_normal"],
    list_task_accounts, summarize_task_account,
    list_summaries=lambda script_name: list_task_accounts(script_name, summary=True),
)


@multi_account_repeat_new_normal_app.post('/{script_name}/multi_account_repeat_new_normal/accounts')
async def add_task_account(script_name: str, public_account_identifier: str):
    section = _section_for_edit(script_name)
    source = _public_account(_library(script_name), public_account_identifier)
    if _add_account(section, source, MultiAccountRepeatNewAccount):
        _save(script_name, multi_account_repeat_new_normal=section)
    return True


@multi_account_repeat_new_normal_app.put('/{script_name}/multi_account_repeat_new_normal/accounts/{account_index}/enable')
async def set_task_account_enabled(script_name: str, account_index: int, enable: bool, identifier: str | None = None):
    """Only change this account's local switch, within the same transaction as the disk read."""
    if identifier is None:  # Older clients only send the row index.
        identifier = _task_account(_section(script_name), account_index).public_account_identifier
    instance_id = _active_collection_instance.get()
    field = "multi_account_repeat_new_normal" if instance_id is None else "multi_account_repeat_new_collection"

    def apply(root):
        section = root
        if instance_id is not None:
            instance = root.find_instance(instance_id)
            if instance is None:
                raise HTTPException(status_code=404, detail="集合实例已删除")
            section = instance.normal
        account = section.find_account(identifier)
        if account is None:
            raise HTTPException(status_code=404, detail="运行账号已删除或重命名，请刷新")
        account.enabled = enable
        return root

    mm.config_cache(script_name).update_selected_field(field, apply)
    return True


@multi_account_repeat_new_normal_app.delete('/{script_name}/multi_account_repeat_new_normal/accounts/by-identifier/remove')
async def delete_task_account(script_name: str, identifier: str):
    instance_id = _active_collection_instance.get()
    key = "multi_account_repeat_new_normal" if instance_id is None else "multi_account_repeat_new_collection"
    remove_running_account(mm.config_cache(script_name), FEATURE_BY_KEY[key], identifier, instance_id=instance_id)
    return True


@multi_account_repeat_new_normal_app.post('/{script_name}/multi_account_repeat_new_normal/accounts/{account_index}/tasks')
async def add_task(script_name: str, account_index: int, task_name: str):
    section = _section_for_edit(script_name)
    account = _task_account(section, account_index)
    key = _validate_task_name(script_name, task_name)
    if _add_task_entry(account, key, MultiAccountRepeatNewTask, mode="normal"):
        reconcile_normal_account_completion(account)
        _save(script_name, multi_account_repeat_new_normal=section)
    return True

@multi_account_repeat_new_normal_app.put('/{script_name}/multi_account_repeat_new_normal/accounts/{account_index}/tasks/order')
async def reorder_tasks(script_name: str, account_index: int, task_names: str):
    """保存已启用任务的执行顺序，不触碰停用任务及其私有配置。"""
    section = _section_for_edit(script_name)
    account = _task_account(section, account_index)
    account.task_list = _reorder_enabled_tasks(account.task_list, task_names)
    _save(script_name, multi_account_repeat_new_normal=section)
    return True


@multi_account_repeat_new_normal_app.delete('/{script_name}/multi_account_repeat_new_normal/accounts/{account_index}/tasks/{task_name}')
async def delete_task(script_name: str, account_index: int, task_name: str):
    section = _section_for_edit(script_name)
    account = _task_account(section, account_index)
    entry = _task_entry(account, task_name)
    _delete_task_entry(account, entry, mode="normal")
    reconcile_normal_account_completion(account, invalidate_on_incomplete=False)
    _save(script_name, multi_account_repeat_new_normal=section)
    return True

@multi_account_repeat_new_normal_app.put('/{script_name}/multi_account_repeat_new_normal/accounts/{account_index}/tasks/{task_name}/enable')
async def set_task_enable(script_name: str, account_index: int, task_name: str, value: str):
    section = _section_for_edit(script_name)
    account = _task_account(section, account_index)
    enabled = _convert_argument("boolean", value)
    _task_entry(account, task_name).enable = enabled
    reconcile_normal_account_completion(account, invalidate_on_incomplete=enabled)
    _save(script_name, multi_account_repeat_new_normal=section)
    return True


@multi_account_repeat_new_normal_app.put('/{script_name}/multi_account_repeat_new_normal/accounts/{account_index}/tasks/{task_name}/status')
async def set_task_status(script_name: str, account_index: int, task_name: str, value: str):
    """Manually correct one normal-mode task's recovery status without touching its private config."""
    instance_id = _active_collection_instance.get()
    field = "multi_account_repeat_new_collection" if instance_id is not None else "multi_account_repeat_new_normal"
    save_daily_task_status(mm.config_cache(script_name), FEATURE_BY_KEY[field],
                          account_index, task_name, value, _task_display_name, instance_id=instance_id)
    return True


@multi_account_repeat_new_normal_app.put('/{script_name}/multi_account_repeat_new_normal/accounts/{account_index}/task-progress')
async def set_account_task_progress(
    script_name: str,
    account_index: int,
    completed_task_list: str = "",
    failed_task_list: str = "",
    unfinished_task_list: str = "",
):
    """Bulk-edit normal-mode recovery lists with alias validation and exclusive task states."""
    section = _section_for_edit(script_name)
    account = _task_account(section, account_index)
    completed = _parse_account_progress_task_names(account, completed_task_list, "已完成任务列表")
    failed = _parse_account_progress_task_names(account, failed_task_list, "失败任务列表")
    unfinished = _parse_account_progress_task_names(account, unfinished_task_list, "未完成任务列表")

    # A task has exactly one state. Recovery states win over completed state.
    failed_set = set(failed)
    unfinished = [name for name in unfinished if name not in failed_set]
    recovery_set = failed_set | set(unfinished)
    completed = [name for name in completed if name not in recovery_set]
    _save_account_task_progress(account, completed, failed, unfinished)
    reconcile_normal_account_completion(account)
    _save(script_name, multi_account_repeat_new_normal=section)
    return True


@multi_account_repeat_new_normal_app.put('/{script_name}/multi_account_repeat_new_normal/accounts/{account_index}/last-complete-time')
async def set_account_last_complete_time(script_name: str, account_index: int, value: str):
    section = _section_for_edit(script_name)
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        if parsed.tzinfo is not None:
            parsed = parsed.replace(tzinfo=None)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="完成时间格式错误，应为 YYYY-MM-DD HH:MM:SS") from exc
    _task_account(section, account_index).last_complete_time = parsed
    _save(script_name, multi_account_repeat_new_normal=section)
    return True


@multi_account_repeat_new_normal_app.post('/{script_name}/multi_account_repeat_new_normal/accounts/{account_index}/rerun')
async def rerun_account_tasks(script_name: str, account_index: int):
    """Make one account eligible for a complete normal-mode run while retaining all task/private settings."""
    section = _section_for_edit(script_name)
    account = _task_account(section, account_index)
    account.last_complete_time = datetime(2023, 1, 1)
    _save_account_task_progress(account, [], [], [])
    _save(script_name, multi_account_repeat_new_normal=section)
    return True


@multi_account_repeat_new_normal_app.get('/{script_name}/multi_account_repeat_new_normal/public-args')
async def get_public_args(script_name: str):
    section = _section(script_name)
    return {
        "scheduler": _serialize_group(section.scheduler),
        "multi_account_repeat_new_config": _serialize_group(section.multi_account_repeat_new_config),
    }


@multi_account_repeat_new_normal_app.put('/{script_name}/multi_account_repeat_new_normal/public-args/{group}/{argument}/value')
async def set_public_arg(script_name: str, group: str, argument: str, types: str, value):
    section = _section_for_edit(script_name)
    group_name = convert_to_underscore(group)
    if group_name not in {"scheduler", "multi_account_repeat_new_config"}:
        raise HTTPException(status_code=400, detail="不支持修改该公共配置")
    candidate = copy.deepcopy(section)
    try:
        candidate = model_with_group_overrides(candidate, {
            group_name: {argument: _convert_argument(types, value)},
        })
    except (ValidationError, ValueError, TypeError) as exc:
        raise HTTPException(status_code=400, detail=f"公共参数无效：{exc}") from exc
    _save(script_name, multi_account_repeat_new_normal=candidate)
    await _broadcast_schedule(script_name)
    return True


@multi_account_repeat_new_normal_app.get('/{script_name}/multi_account_repeat_new_normal/accounts/{account_index}/tasks/{task_name}/args')
async def get_private_args(script_name: str, account_index: int, task_name: str):
    account = _task_account(_section(script_name), account_index)
    entry = _find_task_entry(account, task_name)
    task_args = _default_task_args(
        script_name,
        entry.task_name if entry is not None else task_name,
        remove_scheduler=True,
    )
    if entry is None:
        entry = MultiAccountRepeatNewTask(
            task_name=convert_to_underscore(task_name.strip()),
            enable=False,
        )
    if getattr(entry.config_mode, "value", entry.config_mode) == "private":
        task_args = _apply_private_args(task_args, entry.private_config)
    else:
        task_args = copy.deepcopy(mm.config_cache(script_name).model.script_task(entry.task_name))
        task_args.pop("scheduler", None)
    return with_config_mode_group(task_args, entry)


@multi_account_repeat_new_normal_app.put('/{script_name}/multi_account_repeat_new_normal/accounts/{account_index}/tasks/{task_name}/{group}/{argument}/value')
async def set_private_arg(script_name: str, account_index: int, task_name: str, group: str, argument: str, types: str, value):
    section = _section_for_edit(script_name)
    account = _task_account(section, account_index)
    if convert_to_underscore(group) == "scheduler":
        raise HTTPException(status_code=400, detail="不能在私有配置中修改调度参数")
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
        _save(script_name, multi_account_repeat_new_normal=section)
        return True
    if getattr(entry.config_mode, "value", entry.config_mode) != "private":
        raise HTTPException(status_code=400, detail="当前使用公共配置，请先切换为私有配置")
    private = copy.deepcopy(entry.private_config)
    private.setdefault(convert_to_underscore(group), {})[convert_to_underscore(argument)] = _convert_argument(types, value)
    candidate = task_config.__class__()
    try:
        candidate = model_with_group_overrides(candidate, private)
    except (ValidationError, ValueError, TypeError) as exc:
        raise HTTPException(status_code=400, detail=f"私有参数无效：{exc}") from exc
    entry.private_config = private
    _save(script_name, multi_account_repeat_new_normal=section)
    return True


@multi_account_repeat_new_normal_app.post('/{script_name}/multi_account_repeat_new_normal/accounts/{account_index}/tasks/{task_name}/private/copy')
async def copy_private_args_to_accounts(
        script_name: str,
        account_index: int,
        task_name: str,
        target_account_indexes: str,
):
    """复制当前账号该任务的私有覆盖配置，不复制任务状态与调度信息。"""
    section = _section_for_edit(script_name)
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
    _save(script_name, multi_account_repeat_new_normal=section)
    return True


@multi_account_repeat_new_normal_app.put('/{script_name}/multi_account_repeat_new_normal/accounts/{account_index}/tasks/{task_name}/private/default')
async def reset_private_args_to_default(script_name: str, account_index: int, task_name: str):
    section = _section_for_edit(script_name)
    entry = _find_task_entry(_task_account(section, account_index), task_name)
    # 未启用且未保存过私有配置时，本来就在使用默认值，无需制造任务项。
    if entry is None:
        return True
    private = _default_private_config(script_name, entry.task_name)
    task_config = getattr(mm.config_cache(script_name).model, convert_to_underscore(entry.task_name), None)
    candidate = task_config.__class__()
    try:
        candidate = model_with_group_overrides(candidate, private)
    except (ValidationError, ValueError, TypeError) as exc:
        raise HTTPException(status_code=400, detail=f"默认私有参数无效：{exc}") from exc
    entry.private_config = private
    _save(script_name, multi_account_repeat_new_normal=section)
    return True




copy_account_tasks_to_accounts = register_normal_account_copy_route(
    multi_account_repeat_new_normal_app, FEATURE_BY_KEY["multi_account_repeat_new_normal"],
    load=lambda name: _section_for_edit(name),
    save=lambda name, candidate: _save(name, multi_account_repeat_new_normal=candidate),
)
