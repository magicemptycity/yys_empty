import copy
import re
from datetime import datetime, time, timedelta
from pathlib import Path
from uuid import uuid4

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ValidationError

from module.config.model_overrides import model_with_field_overrides, model_with_group_overrides
from module.config.utils import convert_to_underscore
from module.config.multi_account_scheduler import quick_schedule_next_run
from module.config.multi_account_scheduler import earliest_account_run
from module.server.api_logger import ApiLoggingRoute
from module.server.multi_account_schedule_commit import broadcast_schedule_overview, broadcast_schedule_overviews, commit_schedule_change
from module.server.multi_account_copy_service import copy_group_configuration, copy_task_configuration
from module.server.multi_account_account_write_service import (
    add_account as _add_account,
    remove_running_account,
    save_independent_task_copy,
    refresh_account_queue, save_account_enabled,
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
from module.server.multi_account_independent_scheduler import (
    set_private_scheduler_enabled as _set_private_scheduler_enabled,
)
from module.server.multi_account_group_schedule import (
    edit_group_scheduler_arg, group_scheduler_args, save_group_feature_public_arg, set_group_run_time, set_group_schedule,
)
from module.server.multi_account_schedule_views import account_rows, group_account_view, entry_scheduler, single_view
from module.server.multi_account_copy_router_factory import register_account_copy_route
from module.server.multi_account_feature_registry import FEATURE_BY_KEY
from module.server.multi_account_read_router_factory import register_account_read_routes, summarize_group_account
from module.server.main_manager import mm
from module.server.multi_account_router_support import is_multi_account_task, runnable_account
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
from module.server.multi_account_feature_registry import MULTI_ACCOUNT_FEATURES
from tasks.MultiAccountTaskOrchestration.config import (
    MultiAccountRepeatNewAccount,
    MultiAccountRepeatNewFixedTimeBatch,
    MultiAccountRepeatNewFixedTimeBatchTask,
    MultiAccountRepeatNewTask,
)
from tasks.Component.MultiAccount.shared_public_accounts import SharedPublicAccount
from tasks.Component.config_scheduler import Scheduler
from tasks.MultiAccountTaskOrchestration.task_name_resolver import TASK_NAME_ALIASES, TaskNameResolver


multi_account_task_orchestration_app = APIRouter(route_class=ApiLoggingRoute)
multi_account_shared_account_app = APIRouter(route_class=ApiLoggingRoute)


class CopyOrchestrationItemsRequest(BaseModel):
    item_keys: list[str]
    target_account_indexes: list[int]
    overwrite_existing: bool = False


def _section(script_name: str, *, model=None):
    if model is None:
        model = mm.config_cache(script_name).model
    section = getattr(model, "multi_account_task_orchestration", None)
    if section is None:
        raise HTTPException(status_code=404, detail="当前配置没有多账号任务编排")
    return section


def _all_shared_account_sections(script_name: str) -> dict[str, object]:
    """公共账号库变更时，同步所有仍在使用通用账号库的多账号功能。"""
    model = mm.config_cache(script_name).model
    names = tuple(feature.key for feature in MULTI_ACCOUNT_FEATURES)
    return {
        name: section
        for name in names
        if (section := getattr(model, name, None)) is not None
    }


def _section_accounts(section):
    """Yield mutable account lists, including every normal instance in a collection."""
    instances = getattr(section, "instance_list", None)
    if instances is not None:
        for instance in instances:
            yield instance.normal.account_list
    else:
        yield section.account_list


def _library(script_name: str):
    library = getattr(mm.config_cache(script_name).model, "multi_account_shared_accounts", None)
    if library is None:
        raise HTTPException(status_code=404, detail="当前配置没有公共账号库")
    return library


def _save(script_name: str, **fields) -> None:
    mm.config_cache(script_name).save_selected_fields(fields)


def _refresh_all_outer_schedulers(script_name: str, sections: dict[str, object]) -> None:
    """公共账号总开关变化后，立即重算所有新版多账号外层时间。"""
    timed = sections.get("multi_account_repeat_timed")
    if timed is not None:
        from module.server.multi_account_repeat_timed_router import _refresh_outer_scheduler

        _refresh_outer_scheduler(script_name, timed)

    fixed = sections.get("multi_account_repeat_new_fixed")
    if fixed is not None:
        from module.server.multi_account_repeat_new_fixed_router import refresh_fixed_time_scheduler

        refresh_fixed_time_scheduler(script_name, fixed)

    orchestration = sections.get("multi_account_task_orchestration")
    if orchestration is not None:
        _refresh_orchestration_scheduler(orchestration, script_name)

    for key in (
        "multi_account_kekkai_utilize_new",
        "multi_account_kekkai_activation_new",
    ):
        section = sections.get(key)
        if section is None:
            continue
        next_runs = [
            account.scheduler.next_run
            for account in section.account_list
            if runnable_account(script_name, account) and account.scheduler.enable
        ]
        section.scheduler.next_run = (
            min(next_runs).replace(microsecond=0)
            if next_runs
            else datetime.max.replace(microsecond=0)
        )


async def _broadcast_multi_account_overview(script_name: str) -> None:
    await broadcast_schedule_overview(script_name, "orchestration", mm)


async def _broadcast_shared_account_overviews(script_name: str, sections: dict[str, object]) -> None:
    kinds = tuple(kind for key, kind in (
        ("multi_account_repeat_timed", "timed"),
        ("multi_account_repeat_new_fixed", "fixed"),
        ("multi_account_task_orchestration", "orchestration"),
        ("multi_account_repeat_new_collection", "normal_collection"),
        ("multi_account_kekkai_utilize_new", "utilize"),
        ("multi_account_kekkai_activation_new", "activation"),
    ) if key in sections)
    await broadcast_schedule_overviews(script_name, kinds, mm)


def _normalize_batch_task_names(script_name: str, task_names: str) -> list[str]:
    return _normalize_group_names(mm.config_cache(script_name).model, task_names, '顺序任务组')


def _batch(account: MultiAccountRepeatNewAccount, batch_id: str) -> MultiAccountRepeatNewFixedTimeBatch:
    return _find_group_batch(account, batch_id, '该账号没有此顺序任务组')


def _find_batch_task_entry(
    batch: MultiAccountRepeatNewFixedTimeBatch,
    task_name: str,
) -> MultiAccountRepeatNewFixedTimeBatchTask | None:
    return batch.task_entry(task_name)


def _batch_task_entry(
    batch: MultiAccountRepeatNewFixedTimeBatch,
    task_name: str,
) -> MultiAccountRepeatNewFixedTimeBatchTask:
    return _require_group_task(batch, task_name, '该顺序任务组没有配置此任务')


def _ensure_disabled_batch_task_entry(
    batch: MultiAccountRepeatNewFixedTimeBatch,
    task_name: str,
) -> MultiAccountRepeatNewFixedTimeBatchTask:
    return _ensure_group_task(batch, task_name, MultiAccountRepeatNewFixedTimeBatchTask)




def _scheduler_next_run(scheduler: Scheduler, *, run_now: bool) -> datetime:
    return quick_schedule_next_run(scheduler, run_now=run_now)


def _fixed_batch_target(script_name: str, section) -> datetime | None:
    return earliest_account_run(section, mm.config_cache(script_name).model, "orchestration")


def _refresh_fixed_batch_next_run(batch: MultiAccountRepeatNewFixedTimeBatch, *, now: datetime | None = None, force: bool = False) -> None:
    """任务组直接持有 Scheduler.NextRun；此函数保留为旧调用兼容。"""
    if not batch.scheduler.enable or not batch.task_names:
        return
    if batch.scheduler.next_run.year <= 2023 and force:
        batch.scheduler.next_run = (now or datetime.now()).replace(microsecond=0)


def _refresh_orchestration_scheduler(section, script_name: str) -> None:
    target = _fixed_batch_target(script_name, section)
    section.scheduler.next_run = (target or (datetime.now() + timedelta(days=1))).replace(microsecond=0)


def _serialize_fixed_batch(batch):
    return _serialize_group_batch(batch, display_name=_task_display_name, default_name="未命名顺序任务组",
                                  include_item_type=True)


def _single_task_scheduler(script_name: str, entry: MultiAccountRepeatNewTask) -> Scheduler | None:
    return entry_scheduler(mm.config_cache(script_name).model, entry)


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


def _ensure_disabled_single_task_entry(
    account: MultiAccountRepeatNewAccount,
    task_name: str,
) -> MultiAccountRepeatNewTask:
    """首次保存独立任务私有配置时创建停用的原生 Scheduler 覆盖。"""
    entry = _find_task_entry(account, task_name)
    if entry is None:
        entry = MultiAccountRepeatNewTask(
            task_name=convert_to_underscore(task_name.strip()),
            private_config={"scheduler": {"enable": False}},
        )
        account.task_list.append(entry)
    return entry















def _default_private_config(script_name: str, task_name: str) -> dict:
    return _build_default_private_config(
        script_name, task_name, include_scheduler=False
    )

@multi_account_shared_account_app.get('/{script_name}/shared-accounts')
async def list_public_accounts(script_name: str):
    library = _library(script_name)
    accounts = []
    for item in library.account_list:
        if not item.identifier.strip():
            continue
        accounts.append({
            "identifier": item.identifier,
            "character": item.character,
            "svr": item.svr,
            "account": item.account,
            "account_alias": item.account_alias,
            "apple_or_android": item.apple_or_android,
            "enabled": item.enabled,
        })
    return {"accounts": accounts}


@multi_account_shared_account_app.post('/{script_name}/shared-accounts')
async def add_public_account(script_name: str, identifier: str):
    library = _library(script_name)
    normalized = identifier.strip()
    if not normalized:
        raise HTTPException(status_code=400, detail="账号标识不能为空")
    if library.find(normalized) is not None:
        raise HTTPException(status_code=400, detail="账号标识已存在")
    library.account_list = [item for item in library.account_list if item.identifier.strip()]
    library.account_list.append(SharedPublicAccount(identifier=normalized))
    library.account_count = max(1, len(library.account_list))
    _save(script_name, multi_account_shared_accounts=library)
    return True


@multi_account_shared_account_app.put('/{script_name}/shared-accounts/{identifier}/{field}/value')
async def set_public_account_value(script_name: str, identifier: str, field: str, types: str, value):
    field_name = convert_to_underscore(field)
    if field_name not in {"identifier", "character", "svr", "account", "account_alias", "apple_or_android"}:
        raise HTTPException(status_code=400, detail="不支持修改该字段")

    def edit(model):
        # Read and validate both the public row and its references under the same
        # lock as runner checkpoints. Never write sections read before the lock.
        library = model.multi_account_shared_accounts
        original = _public_account(library, identifier)
        try:
            replacement = str(value).strip() if field_name == "identifier" else _convert_argument(types, value)
            updated = model_with_field_overrides(original, {field_name: replacement})
        except (ValidationError, ValueError, TypeError) as exc:
            raise HTTPException(status_code=400, detail=f"公共账号参数无效：{exc}") from exc
        if field_name == "identifier":
            if not updated.identifier:
                raise HTTPException(status_code=400, detail="账号标识不能为空")
            other = library.find(updated.identifier)
            if other is not None and other is not original:
                raise HTTPException(status_code=400, detail="账号标识已存在")
        library.account_list = [updated if item is original else item for item in library.account_list]
        fields = {"multi_account_shared_accounts": library}
        renamed = original.identifier != updated.identifier
        for feature in MULTI_ACCOUNT_FEATURES:
            section = getattr(model, feature.key, None)
            if section is None:
                continue
            referenced = False
            for accounts in _section_accounts(section):
                for task_account in accounts:
                    if task_account.public_account_identifier == original.identifier:
                        _sync_task_account(task_account, updated)
                        referenced = True
            records = getattr(section, "shared_runtime_records", None)
            if renamed and records is not None and original.identifier in records:
                records[updated.identifier] = records.pop(original.identifier)
                fields[feature.key] = section
            if referenced:
                if original.is_valid() != updated.is_valid():
                    refresh_account_queue(section, model, feature)
                fields[feature.key] = section
        return fields

    mm.config_cache(script_name).update_selected_fields(edit)
    await _broadcast_shared_account_overviews(script_name, FEATURE_BY_KEY)
    return True


def _copy_missing_public_accounts(config, sources):
    """Append missing identifiers to this target; existing accounts are never synchronized."""
    identifiers = [item.identifier.strip() for item in sources]
    if all(config.multi_account_shared_accounts.find(key) is not None for key in identifiers):
        # Repeating a copy normally needs neither a file write nor a schedule refresh.
        return {"added": [], "skipped": identifiers}

    added = {}
    skipped = []

    def append_missing(model):
        library = model.multi_account_shared_accounts
        for key, source in zip(identifiers, sources):
            if library.find(key) is not None:  # Check again under the target's file lock.
                skipped.append(key)
                continue
            account = source.model_copy(update={"identifier": key, "enabled": True}, deep=True)
            library.account_list.append(account)
            added[key] = account
        if not added:
            return {}
        library.account_list = [item for item in library.account_list if item.identifier.strip()]
        library.account_count = len(library.account_list)
        fields = {"multi_account_shared_accounts": library}
        # A previously unresolved reference may now be runnable. Do not touch
        # references to skipped accounts or create/copy any task or runtime row.
        for feature in MULTI_ACCOUNT_FEATURES:
            section = getattr(model, feature.key, None)
            if section is None:
                continue
            for rows in _section_accounts(section):
                for row in rows:
                    source = added.get(row.public_account_identifier.strip())
                    if source is not None:
                        _sync_task_account(row, source)
                        fields[feature.key] = section
            if feature.key in fields:
                refresh_account_queue(section, model, feature)
        return fields

    config.update_selected_fields(append_missing)
    return {"added": list(added), "skipped": skipped}


@multi_account_shared_account_app.post('/{script_name}/shared-accounts/copy')
async def copy_public_accounts_to_scripts(
        script_name: str,
        identifiers: str,
        target_script_names: str,
):
    """兼容旧客户端的逗号分隔参数；同样只新增，不覆盖。"""
    return await copy_missing_public_accounts_to_scripts(script_name, identifiers.split(','), target_script_names.split(','))


@multi_account_shared_account_app.post('/{script_name}/shared-accounts/copy-missing')
async def copy_missing_public_accounts_to_scripts(script_name: str, identifiers: list[str], target_script_names: list[str]):
    """按目标脚本分别跳过重复标识，不复制任务、调度和运行记录。"""
    source_library = _library(script_name)
    source_identifiers = list(dict.fromkeys(item.strip() for item in identifiers if item.strip()))
    if not source_identifiers:
        raise HTTPException(status_code=400, detail="请至少选择一个公共账号")
    source_accounts = [_public_account(source_library, identifier) for identifier in source_identifiers]

    target_names = [
        item.strip()
        for item in target_script_names
        if item.strip() and item.strip() != script_name and item.strip() != "template"
    ]
    target_names = list(dict.fromkeys(target_names))
    if not target_names:
        raise HTTPException(status_code=400, detail="请至少选择一个其他脚本")
    available_names = set(mm.all_script_files())
    unknown_names = [name for name in target_names if name not in available_names]
    if unknown_names:
        raise HTTPException(status_code=404, detail=f"目标脚本不存在：{', '.join(unknown_names)}")

    results = {}
    for target_name in target_names:
        result = _copy_missing_public_accounts(mm.config_cache(target_name), source_accounts)
        results[target_name] = result
        if result["added"]:
            await _broadcast_shared_account_overviews(target_name, FEATURE_BY_KEY)
    return {"target_count": len(target_names), "account_count": len(source_accounts), "results": results}


@multi_account_shared_account_app.put('/{script_name}/shared-accounts/{identifier}/enable')
async def set_public_account_enabled(script_name: str, identifier: str, enable: bool):
    """切换当前 OAS 实例内的账号总开关，不触碰任一功能的私有任务配置。"""
    def toggle(model):
        library = model.multi_account_shared_accounts
        _public_account(library, identifier).enabled = enable
        fields = {"multi_account_shared_accounts": library}
        for feature in MULTI_ACCOUNT_FEATURES:
            section = getattr(model, feature.key, None)
            if section is not None and refresh_account_queue(section, model, feature, identifier=identifier):
                fields[feature.key] = section
        return fields

    mm.config_cache(script_name).update_selected_fields(toggle)
    await _broadcast_shared_account_overviews(script_name, FEATURE_BY_KEY)
    return True


@multi_account_shared_account_app.delete('/{script_name}/shared-accounts/{identifier}')
async def delete_public_account(script_name: str, identifier: str):
    library = _library(script_name)
    _public_account(library, identifier)
    sections = _all_shared_account_sections(script_name)
    library.account_list = [item for item in library.account_list if item.identifier != identifier]
    library.account_count = max(1, len(library.account_list))
    for section in sections.values():
        if hasattr(section, "instance_list"):
            for instance in section.instance_list:
                instance.normal.account_list = [
                    item for item in instance.normal.account_list
                    if item.public_account_identifier != identifier
                ]
            section.shared_runtime_records.pop(identifier, None)
        else:
            section.account_list = [
                item for item in section.account_list
                if item.public_account_identifier != identifier
            ]
    _refresh_all_outer_schedulers(script_name, sections)
    _save(script_name, multi_account_shared_accounts=library, **sections)
    await _broadcast_shared_account_overviews(script_name, sections)
    return True


@multi_account_task_orchestration_app.get('/{script_name}/multi_account_task_orchestration/accounts')
async def list_task_accounts(script_name: str, account_index: int | None = None, summary: bool = False):
    model = mm.config_cache(script_name).model
    section = _section(script_name, model=model)
    now = datetime.now()
    return {"accounts": [
        identity | group_account_view(model, row, runnable, summary, now, _task_display_name,
                                     mixed=True, default_name="未命名顺序任务组")
        for row, runnable, identity in account_rows(model, section, account_index)
    ]}


list_task_account_summaries, get_task_account = register_account_read_routes(
    multi_account_task_orchestration_app, FEATURE_BY_KEY["multi_account_task_orchestration"],
    list_task_accounts, summarize_group_account,
    list_summaries=lambda script_name: list_task_accounts(script_name, summary=True),
)


async def copy_account_items_to_accounts(
    script_name: str, account_index: int, request: CopyOrchestrationItemsRequest,
):
    """Atomically copy selected groups and independent tasks, excluding runtime."""
    section = _section(script_name)
    source = _task_account(section, account_index)
    requested = list(dict.fromkeys(request.item_keys))
    groups = {f"group:{item.batch_id}": item for item in source.fixed_time_batch_list}
    singles = {f"single:{convert_to_underscore(item.task_name)}": item
               for item in source.task_list if item.task_name}
    if not requested or any(key not in groups and key not in singles for key in requested):
        raise HTTPException(status_code=400, detail="所选编排项不属于来源账号")
    selected_groups = [groups[key] for key in requested if key in groups]
    if len({group.name for group in selected_groups}) != len(selected_groups):
        raise HTTPException(status_code=400, detail="所选任务组存在同名项，请先重命名")
    targets = list(dict.fromkeys(request.target_account_indexes))
    if not targets or account_index in targets:
        raise HTTPException(status_code=400, detail="目标账号无效")
    for index in targets:
        target = _task_account(section, index)
        collisions = any(
            (key in groups and any(item.name == groups[key].name
                                   for item in target.fixed_time_batch_list)) or
            (key in singles and any(convert_to_underscore(item.task_name) ==
                                    convert_to_underscore(singles[key].task_name)
                                    for item in target.task_list))
            for key in requested
        )
        if collisions and not request.overwrite_existing:
            raise HTTPException(status_code=409, detail="目标账号已有同名编排项，请确认覆盖")
    candidate = copy.deepcopy(section)
    copied = {}
    for index in targets:
        target = _task_account(candidate, index)
        for key in requested:
            if key in groups:
                source_group = groups[key]
                copy_group_configuration(source_group, target)
            else:
                source_task = singles[key]
                task = next((item for item in target.task_list
                             if convert_to_underscore(item.task_name) ==
                             convert_to_underscore(source_task.task_name)), None)
                if task is None:
                    task = MultiAccountRepeatNewTask(task_name=source_task.task_name)
                    target.task_list.append(task)
                task.enable = source_task.enable
                copy_task_configuration(source_task, task)
                # Preserve existing status, progress, times and runtime records.
        copied[index] = requested
    await commit_schedule_change(
        script_name, candidate,
        refresh=lambda name, value: _refresh_orchestration_scheduler(value, name),
        save=lambda name, value: _save(name, multi_account_task_orchestration=value),
        broadcast=_broadcast_multi_account_overview,
    )
    return {"success": True, "copied": copied, "failed": {}}


@multi_account_task_orchestration_app.post('/{script_name}/multi_account_task_orchestration/accounts')
async def add_task_account(script_name: str, public_account_identifier: str):
    section = _section(script_name)
    source = _public_account(_library(script_name), public_account_identifier)
    if _add_account(section, source, MultiAccountRepeatNewAccount):
        _refresh_orchestration_scheduler(section, script_name)
        _save(script_name, multi_account_task_orchestration=section)
        await _broadcast_multi_account_overview(script_name)
    return True


@multi_account_task_orchestration_app.put('/{script_name}/multi_account_task_orchestration/accounts/{account_index}/enable')
async def set_task_account_enabled(script_name: str, account_index: int, enable: bool, identifier: str | None = None):
    """仅切换当前功能内的账号开关，保留该账号全部任务、调度和运行记录。"""
    save_account_enabled(mm.config_cache(script_name), FEATURE_BY_KEY["multi_account_task_orchestration"],
                         account_index, enable, identifier)
    await _broadcast_multi_account_overview(script_name)
    return True


@multi_account_task_orchestration_app.delete('/{script_name}/multi_account_task_orchestration/accounts/by-identifier/remove')
async def delete_task_account(script_name: str, identifier: str):
    remove_running_account(mm.config_cache(script_name), FEATURE_BY_KEY["multi_account_task_orchestration"], identifier)
    await _broadcast_multi_account_overview(script_name)
    return True


@multi_account_task_orchestration_app.post('/{script_name}/multi_account_task_orchestration/accounts/{account_index}/tasks')
async def add_task(script_name: str, account_index: int, task_name: str):
    section = _section(script_name)
    account = _task_account(section, account_index)
    key = _validate_task_name(script_name, task_name)
    if _add_task_entry(account, key, MultiAccountRepeatNewTask, mode="group"):
        _save(script_name, multi_account_task_orchestration=section)
    return True

@multi_account_task_orchestration_app.post('/{script_name}/multi_account_task_orchestration/accounts/{account_index}/single-tasks')
async def add_single_task(script_name: str, account_index: int, task_name: str):
    """新增独立单任务：一个任务、一份私有配置、一个原生 Scheduler。"""
    section = _section(script_name)
    account = _task_account(section, account_index)
    normalized = _normalize_batch_task_names(script_name, task_name)
    if not normalized:
        raise HTTPException(status_code=400, detail="请选择要添加的任务")
    key = normalized[0]
    entry = next((item for item in account.task_list if item.task_name == key), None)
    if entry is None:
        # “启用任务”直接创建为启用状态；其下次运行时间完全按 OAS 原生
        # Scheduler 的等待规则计算，避免沿用配置默认的历史 next_run。
        entry = MultiAccountRepeatNewTask(
            task_name=key,
            private_config={"scheduler": {"enable": True}},
        )
        account.task_list.append(entry)
    else:
        _set_private_scheduler_enabled(entry.private_config, True)

    scheduler = _single_task_scheduler(script_name, entry)
    if scheduler is not None and scheduler.enable and scheduler.next_run.year <= 2023:
        scheduler.next_run = _scheduler_next_run(scheduler, run_now=False)
        entry.private_config.setdefault("scheduler", {}).update(
            scheduler.model_dump(mode="json")
        )
    _refresh_orchestration_scheduler(section, script_name)
    _save(script_name, multi_account_task_orchestration=section)
    await _broadcast_multi_account_overview(script_name)
    return single_view(mm.config_cache(script_name).model, entry, datetime.now(), _task_display_name)


@multi_account_task_orchestration_app.delete('/{script_name}/multi_account_task_orchestration/accounts/{account_index}/tasks/{task_name}')
async def delete_task(script_name: str, account_index: int, task_name: str):
    section = _section(script_name)
    account = _task_account(section, account_index)
    entry = _task_entry(account, task_name)
    _delete_task_entry(account, entry, mode="group")
    _save(script_name, multi_account_task_orchestration=section)
    return True

@multi_account_task_orchestration_app.get('/{script_name}/multi_account_task_orchestration/fixed-time-tasks')
async def list_fixed_time_tasks(script_name: str):
    """返回所有可编排的普通任务；任务组不依赖账号普通任务列表。"""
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


@multi_account_task_orchestration_app.post('/{script_name}/multi_account_task_orchestration/accounts/{account_index}/fixed-time-batches')
async def add_fixed_time_batch(script_name: str, account_index: int, name: str | None = None, run_time: str | None = None):
    section = _section(script_name)
    account = _task_account(section, account_index)
    # “添加顺序任务组”即创建一个可运行的虚拟 OAS 任务：默认启用，
    # 并立即以原生 Scheduler 的等待规则生成下一次运行时间。
    scheduler = Scheduler(enable=True)
    if run_time:
        try:
            scheduler.server_update = time.fromisoformat(run_time)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="运行时间格式错误，应为 HH:MM") from exc
    scheduler.next_run = _scheduler_next_run(scheduler, run_now=False)
    batch_name = (name or "").strip() or "未命名顺序任务组"
    if len(batch_name) > 40:
        raise HTTPException(status_code=400, detail="顺序任务组名称不能超过 40 个字符")
    batch = MultiAccountRepeatNewFixedTimeBatch(
        batch_id=uuid4().hex,
        name=batch_name,
        scheduler=scheduler,
    )
    account.fixed_time_batch_list.append(batch)
    _refresh_orchestration_scheduler(section, script_name)
    _save(script_name, multi_account_task_orchestration=section)
    await _broadcast_multi_account_overview(script_name)
    return _serialize_fixed_batch(batch)


@multi_account_task_orchestration_app.delete('/{script_name}/multi_account_task_orchestration/accounts/{account_index}/fixed-time-batches/{batch_id}')
async def delete_fixed_time_batch(script_name: str, account_index: int, batch_id: str):
    section = _section(script_name)
    account = _task_account(section, account_index)
    batch = _batch(account, batch_id)
    account.fixed_time_batch_list.remove(batch)
    _refresh_orchestration_scheduler(section, script_name)
    _save(script_name, multi_account_task_orchestration=section)
    await _broadcast_multi_account_overview(script_name)
    return True


@multi_account_task_orchestration_app.post('/{script_name}/multi_account_task_orchestration/accounts/{account_index}/fixed-time-batches/{batch_id}/copy')
async def copy_fixed_time_batch_to_accounts(
        script_name: str,
        account_index: int,
        batch_id: str,
        target_account_indexes: str,
):
    """复制顺序任务组的调度、任务及私有配置，不复制运行记录。"""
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
        # 每个目标账号都创建独立任务组，避免标识、进度和私有配置互相串用。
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
    _refresh_orchestration_scheduler(section, script_name)
    _save(script_name, multi_account_task_orchestration=section)
    await _broadcast_multi_account_overview(script_name)
    return True
@multi_account_task_orchestration_app.put('/{script_name}/multi_account_task_orchestration/accounts/{account_index}/fixed-time-batches/{batch_id}/enable')
async def set_fixed_time_batch_enable(script_name: str, account_index: int, batch_id: str, value: str):
    section = _section(script_name)
    batch = _batch(_task_account(section, account_index), batch_id)
    batch.scheduler.enable = _convert_argument("boolean", value)
    _refresh_orchestration_scheduler(section, script_name)
    _save(script_name, multi_account_task_orchestration=section)
    await _broadcast_multi_account_overview(script_name)
    return True


@multi_account_task_orchestration_app.put('/{script_name}/multi_account_task_orchestration/accounts/{account_index}/fixed-time-batches/{batch_id}/run-time')
async def set_fixed_time_batch_run_time(script_name: str, account_index: int, batch_id: str, value: str):
    section = _section(script_name)
    batch = _batch(_task_account(section, account_index), batch_id)
    set_group_run_time(batch.scheduler, value)
    _refresh_orchestration_scheduler(section, script_name)
    _save(script_name, multi_account_task_orchestration=section)
    await _broadcast_multi_account_overview(script_name)
    return True


@multi_account_task_orchestration_app.put('/{script_name}/multi_account_task_orchestration/accounts/{account_index}/fixed-time-batches/{batch_id}/schedule')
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
    """兼容旧接口：一次性更新任务组调度器的时间和周期。"""
    section = _section(script_name)
    batch = _batch(_task_account(section, account_index), batch_id)
    set_group_schedule(batch.scheduler, run_time, schedule_mode, interval_days, weekdays, random_week_days)
    _refresh_orchestration_scheduler(section, script_name)
    _save(script_name, multi_account_task_orchestration=section)
    await _broadcast_multi_account_overview(script_name)
    return True


@multi_account_task_orchestration_app.get('/{script_name}/multi_account_task_orchestration/accounts/{account_index}/fixed-time-batches/{batch_id}/scheduler/args')
async def get_fixed_time_batch_scheduler_args(script_name: str, account_index: int, batch_id: str):
    """直接返回顺序任务组持有的原生 OAS Scheduler 表单数据。"""
    account = _task_account(_section(script_name), account_index)
    batch = _batch(account, batch_id)
    return group_scheduler_args(batch.scheduler)


@multi_account_task_orchestration_app.put('/{script_name}/multi_account_task_orchestration/accounts/{account_index}/fixed-time-batches/{batch_id}/scheduler/{argument}/value')
async def set_fixed_time_batch_scheduler_arg(
    script_name: str,
    account_index: int,
    batch_id: str,
    argument: str,
    types: str,
    value,
):
    """使用 OAS 原生 Scheduler 的校验规则更新一个顺序任务组。"""
    section = _section(script_name)
    account = _task_account(section, account_index)
    batch = _batch(account, batch_id)
    edit_group_scheduler_arg(batch, argument, types, value, initialize_on_enable=True)
    _refresh_orchestration_scheduler(section, script_name)
    _save(script_name, multi_account_task_orchestration=section)
    await _broadcast_multi_account_overview(script_name)
    return True


@multi_account_task_orchestration_app.put('/{script_name}/multi_account_task_orchestration/accounts/{account_index}/fixed-time-batches/{batch_id}/quick-schedule')
async def quick_schedule_fixed_time_batch(script_name: str, account_index: int, batch_id: str, run_now: bool = True):
    section = _section(script_name)
    batch = _batch(_task_account(section, account_index), batch_id)
    batch.scheduler.next_run = _scheduler_next_run(batch.scheduler, run_now=run_now)
    _refresh_orchestration_scheduler(section, script_name)
    _save(script_name, multi_account_task_orchestration=section)
    await _broadcast_multi_account_overview(script_name)
    return True


@multi_account_task_orchestration_app.post('/{script_name}/multi_account_task_orchestration/accounts/{account_index}/fixed-time-batches/{batch_id}/rerun')
async def rerun_fixed_time_batch(script_name: str, account_index: int, batch_id: str):
    section = _section(script_name)
    batch = _batch(_task_account(section, account_index), batch_id)
    batch.last_complete_time = datetime(2023, 1, 1)
    batch.task_progress_time = datetime.now()
    batch.completed_task_list = ""
    batch.failed_task_list = ""
    batch.unfinished_task_list = ""
    _save(script_name, multi_account_task_orchestration=section)
    return True


@multi_account_task_orchestration_app.put('/{script_name}/multi_account_task_orchestration/accounts/{account_index}/fixed-time-batches/{batch_id}/last-complete-time')
async def set_fixed_time_batch_last_complete_time(script_name: str, account_index: int, batch_id: str, value: str):
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        if parsed.tzinfo is not None:
            parsed = parsed.replace(tzinfo=None)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="完成时间格式错误，应为 YYYY-MM-DD HH:MM:SS") from exc
    section = _section(script_name)
    _batch(_task_account(section, account_index), batch_id).last_complete_time = parsed
    _save(script_name, multi_account_task_orchestration=section)
    return True


@multi_account_task_orchestration_app.put('/{script_name}/multi_account_task_orchestration/accounts/{account_index}/fixed-time-batches/{batch_id}/tasks/order')
async def reorder_fixed_time_batch_tasks(script_name: str, account_index: int, batch_id: str, task_names: str):
    section = _section(script_name)
    batch = _batch(_task_account(section, account_index), batch_id)
    batch.task_list = _reorder_enabled_tasks(batch.task_list, task_names)
    _save(script_name, multi_account_task_orchestration=section)
    return True


@multi_account_task_orchestration_app.put('/{script_name}/multi_account_task_orchestration/accounts/{account_index}/fixed-time-batches/{batch_id}/tasks/{task_name}/status')
async def set_fixed_time_batch_task_status(script_name: str, account_index: int, batch_id: str, task_name: str, value: str):
    save_daily_task_status(mm.config_cache(script_name), FEATURE_BY_KEY["multi_account_task_orchestration"],
                          account_index, task_name, value, _task_display_name, batch_id=batch_id)
    await _broadcast_multi_account_overview(script_name)
    return True


@multi_account_task_orchestration_app.post('/{script_name}/multi_account_task_orchestration/accounts/{account_index}/fixed-time-batches/{batch_id}/tasks')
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
    _refresh_orchestration_scheduler(section, script_name)
    _save(script_name, multi_account_task_orchestration=section)
    await _broadcast_multi_account_overview(script_name)
    return True


@multi_account_task_orchestration_app.put('/{script_name}/multi_account_task_orchestration/accounts/{account_index}/fixed-time-batches/{batch_id}/tasks/{task_name}/enable')
async def set_fixed_time_batch_task_enable(
    script_name: str,
    account_index: int,
    batch_id: str,
    task_name: str,
    value: str,
):
    """停用或恢复任务组内任务，不删除其私有配置和运行记录。"""
    section = _section(script_name)
    account = _task_account(section, account_index)
    batch = _batch(account, batch_id)
    entry = _batch_task_entry(batch, task_name)
    _set_entry_enabled(entry, _convert_argument("boolean", value))
    _refresh_fixed_batch_next_run(batch, force=True)
    _refresh_orchestration_scheduler(section, script_name)
    _save(script_name, multi_account_task_orchestration=section)
    await _broadcast_multi_account_overview(script_name)
    return True


@multi_account_task_orchestration_app.delete('/{script_name}/multi_account_task_orchestration/accounts/{account_index}/fixed-time-batches/{batch_id}/tasks/{task_name}')
async def delete_fixed_time_batch_task(script_name: str, account_index: int, batch_id: str, task_name: str):
    section = _section(script_name)
    account = _task_account(section, account_index)
    batch = _batch(account, batch_id)
    entry = _batch_task_entry(batch, task_name)
    # OAS 左滑停用语义：不删除任务私有配置，仅取消当前任务组的启用状态。
    _set_entry_enabled(entry, False)
    _refresh_fixed_batch_next_run(batch, force=True)
    _refresh_orchestration_scheduler(section, script_name)
    _save(script_name, multi_account_task_orchestration=section)
    await _broadcast_multi_account_overview(script_name)
    return True


@multi_account_task_orchestration_app.get('/{script_name}/multi_account_task_orchestration/accounts/{account_index}/fixed-time-batches/{batch_id}/tasks/{task_name}/args')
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


@multi_account_task_orchestration_app.put('/{script_name}/multi_account_task_orchestration/accounts/{account_index}/fixed-time-batches/{batch_id}/tasks/{task_name}/{group}/{argument}/value')
async def set_fixed_time_batch_task_arg(
        script_name: str, account_index: int, batch_id: str, task_name: str,
        group: str, argument: str, types: str, value,
):
    section = _section(script_name)
    account = _task_account(section, account_index)
    batch = _batch(account, batch_id)
    if convert_to_underscore(group) == "scheduler":
        raise HTTPException(status_code=400, detail="不能在任务组私有配置中修改调度参数")
    entry = _ensure_disabled_batch_task_entry(batch, task_name)
    normalized_group = convert_to_underscore(group)
    normalized_argument = convert_to_underscore(argument)
    # 配置来源字段不依赖任务模型，必须在任务配置校验前处理。
    if is_config_mode_field(normalized_group, normalized_argument):
        mode = parse_config_mode(value)
        if mode is None:
            raise HTTPException(status_code=400, detail="配置来源无效")
        entry.config_mode = mode
        _save(script_name, multi_account_task_orchestration=section)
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
        raise HTTPException(status_code=400, detail=f"任务组私有参数无效：{exc}") from exc
    entry.private_config = private
    _save(script_name, multi_account_task_orchestration=section)
    return True


@multi_account_task_orchestration_app.put('/{script_name}/multi_account_task_orchestration/accounts/{account_index}/fixed-time-batches/{batch_id}/tasks/{task_name}/private/default')
async def reset_fixed_time_batch_task_private_config_to_default(script_name: str, account_index: int, batch_id: str, task_name: str):
    # 恢复任务模型的默认值，而不是清空后继续继承公共配置。
    section = _section(script_name)
    account = _task_account(section, account_index)
    entry = _find_batch_task_entry(_batch(account, batch_id), task_name)
    # 从未保存过私有配置的停用任务本来就在使用默认值。
    if entry is None:
        return True
    entry.private_config = _default_private_config(script_name, entry.task_name)
    _save(script_name, multi_account_task_orchestration=section)
    return True


@multi_account_task_orchestration_app.get('/{script_name}/multi_account_task_orchestration/public-args')
async def get_public_args(script_name: str):
    section = _section(script_name)
    return {
        "scheduler": _serialize_group(section.scheduler),
        "multi_account_repeat_new_config": _serialize_group(section.multi_account_repeat_new_config),
    }


@multi_account_task_orchestration_app.put('/{script_name}/multi_account_task_orchestration/public-args/{group}/{argument}/value')
async def set_public_arg(script_name: str, group: str, argument: str, types: str, value):
    save_group_feature_public_arg(mm.config_cache(script_name), "multi_account_task_orchestration", group, argument, types, value)
    await _broadcast_multi_account_overview(script_name)
    return True


@multi_account_task_orchestration_app.get('/{script_name}/multi_account_task_orchestration/accounts/{account_index}/tasks/{task_name}/args')
async def get_private_args(script_name: str, account_index: int, task_name: str):
    account = _task_account(_section(script_name), account_index)
    entry = _find_task_entry(account, task_name)
    task_args = _default_task_args(
        script_name,
        entry.task_name if entry is not None else task_name,
        remove_scheduler=False,
    )
    if entry is None:
        entry = _ensure_disabled_single_task_entry(account, task_name)
    if getattr(entry.config_mode, "value", entry.config_mode) == "private":
        task_args = _apply_private_args(task_args, entry.private_config)
    else:
        task_args = copy.deepcopy(mm.config_cache(script_name).model.script_task(entry.task_name))
        task_args = _apply_private_args(task_args, {
            "scheduler": entry.private_config.get("scheduler", {})
        })
    scheduler = _single_task_scheduler(script_name, entry)
    if scheduler is not None:
        task_args["scheduler"] = _serialize_group(scheduler)
    return with_config_mode_group(task_args, entry)


@multi_account_task_orchestration_app.put('/{script_name}/multi_account_task_orchestration/accounts/{account_index}/tasks/{task_name}/{group}/{argument}/value')
async def set_private_arg(script_name: str, account_index: int, task_name: str, group: str, argument: str, types: str, value):
    section = _section(script_name)
    account = _task_account(section, account_index)
    group_name = convert_to_underscore(group)
    entry = _ensure_disabled_single_task_entry(account, task_name)
    normalized_argument = convert_to_underscore(argument)
    if is_config_mode_field(group_name, normalized_argument):
        mode = parse_config_mode(value)
        if mode is None:
            raise HTTPException(status_code=400, detail="配置来源无效")
        entry.config_mode = mode
        _save(script_name, multi_account_task_orchestration=section)
        return True
    task_config = getattr(mm.config_cache(script_name).model, convert_to_underscore(task_name), None)
    if not isinstance(task_config, BaseModel):
        raise HTTPException(status_code=400, detail="任务配置不存在")
    if group_name != "scheduler" and getattr(entry.config_mode, "value", entry.config_mode) != "private":
        raise HTTPException(status_code=400, detail="当前使用公共配置，请先切换为私有配置")
    private = copy.deepcopy(entry.private_config)
    private.setdefault(convert_to_underscore(group), {})[convert_to_underscore(argument)] = _convert_argument(types, value)
    candidate = task_config.__class__()
    try:
        candidate = model_with_group_overrides(candidate, private)
    except (ValidationError, ValueError, TypeError) as exc:
        raise HTTPException(status_code=400, detail=f"私有参数无效：{exc}") from exc
    entry.private_config = private
    if group_name == "scheduler":
        scheduler = _single_task_scheduler(script_name, entry)
        if scheduler is not None and scheduler.enable and scheduler.next_run.year <= 2023:
            scheduler.next_run = _scheduler_next_run(scheduler, run_now=False)
            entry.private_config.setdefault("scheduler", {}).update(
                scheduler.model_dump(mode="json")
            )
        _refresh_orchestration_scheduler(section, script_name)
    _save(script_name, multi_account_task_orchestration=section)
    if group_name == "scheduler":
        await _broadcast_multi_account_overview(script_name)
    return True


@multi_account_task_orchestration_app.put('/{script_name}/multi_account_task_orchestration/accounts/{account_index}/single-tasks/{task_name}/quick-schedule')
async def quick_schedule_single_task(script_name: str, account_index: int, task_name: str, run_now: bool = True):
    section = _section(script_name)
    entry = _task_entry(_task_account(section, account_index), task_name)
    scheduler = _single_task_scheduler(script_name, entry)
    if scheduler is None:
        raise HTTPException(status_code=400, detail="任务调度器不存在")
    scheduler.next_run = _scheduler_next_run(scheduler, run_now=run_now)
    entry.private_config.setdefault("scheduler", {}).update(scheduler.model_dump(mode="json"))
    _refresh_orchestration_scheduler(section, script_name)
    _save(script_name, multi_account_task_orchestration=section)
    await _broadcast_multi_account_overview(script_name)
    return True


@multi_account_task_orchestration_app.post('/{script_name}/multi_account_task_orchestration/accounts/{account_index}/tasks/{task_name}/private/copy')
async def copy_private_args_to_accounts(
        script_name: str,
        account_index: int,
        task_name: str,
        target_account_indexes: str,
):
    """复制独立任务的配置来源、私有参数和完整调度器，不复制运行状态或记录。"""
    save_independent_task_copy(mm.config_cache(script_name), FEATURE_BY_KEY["multi_account_task_orchestration"],
                               account_index, task_name, target_account_indexes)
    await _broadcast_multi_account_overview(script_name)
    return True


@multi_account_task_orchestration_app.put('/{script_name}/multi_account_task_orchestration/accounts/{account_index}/tasks/{task_name}/private/default')
async def reset_private_args_to_default(script_name: str, account_index: int, task_name: str):
    section = _section(script_name)
    entry = _find_task_entry(_task_account(section, account_index), task_name)
    # 未启用且从未保存过私有配置时，本来就在使用默认值。
    if entry is None:
        return True
    private = _default_private_config(script_name, entry.task_name)
    # 恢复参数默认值不应改变独立任务的启用状态。
    scheduler = _single_task_scheduler(script_name, entry)
    if scheduler is not None:
        private.setdefault("scheduler", {})["enable"] = scheduler.enable
    task_config = getattr(mm.config_cache(script_name).model, convert_to_underscore(entry.task_name), None)
    candidate = task_config.__class__()
    try:
        candidate = model_with_group_overrides(candidate, private)
    except (ValidationError, ValueError, TypeError) as exc:
        raise HTTPException(status_code=400, detail=f"默认私有参数无效：{exc}") from exc
    entry.private_config = private
    _refresh_orchestration_scheduler(section, script_name)
    _save(script_name, multi_account_task_orchestration=section)
    await _broadcast_multi_account_overview(script_name)
    return True





register_account_copy_route(
    multi_account_task_orchestration_app, FEATURE_BY_KEY["multi_account_task_orchestration"],
    copy_account_items_to_accounts, kind="items",
)
