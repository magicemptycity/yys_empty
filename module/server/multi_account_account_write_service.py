"""Common account-list mutations; callers retain mode-specific save and broadcast hooks."""

from datetime import datetime, timedelta
from typing import Any, Callable

from fastapi import HTTPException

from module.config.multi_account_scheduler import earliest_account_run
from module.config.utils import convert_to_underscore
from module.server.multi_account_copy_service import copy_task_configuration, copy_timed_task_configuration
from tasks.Component.MultiAccount.multi_account_config import find_account
from module.server.multi_account_identity import validate_refs
from module.server.multi_account_task_config_service import task_account


def add_account(section: Any, source: Any, account_factory: Callable[[], Any]) -> bool:
    """Return whether the list changed. Duplicate identifiers are a no-op."""
    if find_account(section, source.identifier) is not None:
        return False
    account = account_factory()
    account.sync_public_account(source)
    section.account_list = [
        item for item in section.account_list if item.public_account_identifier.strip()
    ]
    section.account_list.append(account)
    return True


def refresh_account_queue(section, model, feature, *, identifier=None):
    """List/collection schedules have their own cadence, not a minimum over account tasks."""
    if feature.mode not in {"timed", "fixed_group", "orchestration", "account_scheduler"}:
        return False
    if identifier is not None and find_account(section, identifier) is None:
        return False  # This public account does not participate in the queue.
    target = earliest_account_run(section, model, feature.mode)
    fallback = datetime.now() + timedelta(days=1) if feature.orchestration else datetime.max
    section.scheduler.next_run = (target or fallback).replace(microsecond=0)
    return True


def save_account_enabled(config, feature, account_index, enable, identifier=None):
    if identifier is None:  # Older clients only send the visible row number.
        section = getattr(config.model, feature.key)
        identifier = task_account(section, account_index).public_account_identifier

    def apply(section, model):
        validate_refs(section)
        account = find_account(section, identifier)
        if account is None:
            raise HTTPException(status_code=404, detail="运行账号已删除或重命名，请刷新")
        account.enabled = enable
        refresh_account_queue(section, model, feature)
        return section

    config.update_selected_field(feature.key, apply, with_model=True)


def remove_running_account(config, feature, identifier: str, *, instance_id=None):
    """Remove only the identified feature row; never delete a public library entry."""
    key = identifier.strip()
    if not key:
        raise HTTPException(status_code=400, detail="缺少账号标识，请刷新")

    def apply(root, model):
        section = root
        if instance_id is not None:
            instance = root.find_instance(instance_id)
            if instance is None:
                raise HTTPException(status_code=404, detail="集合实例已删除")
            section = instance.normal
        matches = [a for a in section.account_list if a.public_account_identifier.strip() == key]
        if not matches:
            raise HTTPException(status_code=404, detail="运行账号已删除或重命名，请刷新")
        if len(matches) != 1:
            raise HTTPException(status_code=409, detail="运行账号标识重复，未删除")
        section.account_list.remove(matches[0])
        refresh_account_queue(section, model, feature)
        return root

    config.update_selected_field(feature.key, apply, with_model=True)


def save_independent_task_copy(config, feature, account_index: int,
                               task_name: str, target_account_indexes: str) -> None:
    """Copy one independent scheduler and its parameters, never an account's progress."""
    try:
        indexes = list(dict.fromkeys(int(item) for item in target_account_indexes.split(',') if item.strip()))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="目标账号序号格式错误") from exc
    if not indexes:
        raise HTTPException(status_code=400, detail="请至少选择一个目标账号")
    section = getattr(config.model, feature.key)
    source_id = task_account(section, account_index).public_account_identifier
    target_ids = [task_account(section, i).public_account_identifier for i in indexes if i != account_index]
    if not target_ids:
        raise HTTPException(status_code=400, detail="没有可复制的目标账号")
    key = convert_to_underscore(task_name.strip())

    def find_entry(account):
        return next((e for e in account.task_list if convert_to_underscore(e.task_name) == key), None)

    def apply(latest, model):
        validate_refs(latest)
        # Resolve stable account identities again under the file lock. In particular,
        # don't roll back progress just saved by a running task on a target account.
        source = find_account(latest, source_id)
        entry = find_entry(source) if source is not None else None
        if entry is None:
            raise HTTPException(status_code=404, detail="来源账号或任务不存在，请刷新")
        copy_entry = copy_timed_task_configuration if feature.mode == 'timed' else copy_task_configuration
        for identifier in target_ids:
            account = find_account(latest, identifier)
            if account is None:
                raise HTTPException(status_code=404, detail="目标账号不存在，请刷新")
            target = find_entry(account)
            if target is None:
                target = type(entry)(task_name=entry.task_name)
                account.task_list.append(target)
            copy_entry(entry, target)
        refresh_account_queue(latest, model, feature)
        return latest

    config.update_selected_field(feature.key, apply, with_model=True)
