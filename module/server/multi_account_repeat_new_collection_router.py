"""Named normal instances and their shared normal-mode account protocol."""
from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException
from fastapi.routing import APIRoute
from pydantic import BaseModel

from module.config.multi_account_scheduler import quick_schedule_next_run
from module.server.api_logger import ApiLoggingRoute
from module.server.main_manager import mm
from module.server import multi_account_repeat_new_normal_router as normal_routes
from tasks.Component.config_scheduler import Scheduler
from tasks.MultiAccountRepeatNewCollection.service import (
    add_instance, copy_instance, delete_instance, get_instance, next_instance_run, rename_instance, sync_collection_schedule,
)

multi_account_repeat_new_collection_app = APIRouter(route_class=ApiLoggingRoute)
BASE = "/{script_name}/multi_account_repeat_new_collection"


class InstanceName(BaseModel):
    name: str


class CollectionSettings(BaseModel):
    share_runtime_records: bool


class InstanceSchedule(BaseModel):
    scheduler: Scheduler


def _section(script_name: str):
    section = getattr(mm.config_cache(script_name).model, "multi_account_repeat_new_collection", None)
    if section is None:
        raise HTTPException(status_code=404, detail="当前配置没有多账号多任务新集合")
    return section


def _instance(section, instance_id: str):
    try:
        return get_instance(section, instance_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


def _edit(script_name, change, *, sync_schedule=False):
    """Resolve, validate and mutate the latest collection under one file lock."""
    result = None

    def apply(section):
        nonlocal result
        previous_run = next_instance_run(section) if sync_schedule else None
        try:
            result = change(section)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if sync_schedule:
            sync_collection_schedule(section, previous_run=previous_run)
        return section

    mm.config_cache(script_name).update_selected_field("multi_account_repeat_new_collection", apply)
    return result


async def _broadcast_schedule(script_name: str) -> None:
    process = mm.script_process.get(script_name)
    if process is None:
        return
    config = mm.config_cache(script_name)
    config.get_next()
    await process.broadcast_state({"schedule": config.get_schedule_data()})


def _last_run(item) -> tuple[datetime | None, str | None]:
    if item.last_finished_run is not None:
        return item.last_finished_run.finished_at, item.last_finished_run.result

    # Older configs only have daily account checkpoints, not instance-level outcomes.
    accounts = item.normal.account_list
    latest = max((stamp for a in accounts for stamp in (a.task_progress_time, a.last_complete_time)
                  if stamp.year > 2023), default=None)
    if latest is None:
        return None, None
    failed = any(a.task_progress_time.date() == latest.date() and (a.failed_task_names or a.unfinished_task_names)
                 for a in accounts)
    return latest, "failed" if failed else "completed"


def _summary(item) -> dict:
    latest, result = _last_run(item)
    return {
        "id": item.instance_id,
        "name": item.name,
        "enabled": item.normal.scheduler.enable,
        "next_run": item.normal.scheduler.next_run.isoformat(sep=" ", timespec="seconds"),
        "priority": item.normal.scheduler.priority,
        "account_count": len(item.normal.account_list),
        "task_count": sum(len(account.task_list) for account in item.normal.account_list),
        "last_run": latest.isoformat(sep=" ", timespec="seconds") if latest else None,
        "last_result": result,
    }


@multi_account_repeat_new_collection_app.get(BASE + "/instances")
def list_instances(script_name: str):
    section = _section(script_name)
    return {"share_runtime_records": section.share_runtime_records,
            "instances": [_summary(item) for item in section.instance_list]}


@multi_account_repeat_new_collection_app.put(BASE + "/settings")
def set_settings(script_name: str, request: CollectionSettings):
    def change(section):
        section.share_runtime_records = request.share_runtime_records
        return {"share_runtime_records": section.share_runtime_records}
    return _edit(script_name, change)


@multi_account_repeat_new_collection_app.post(BASE + "/instances")
def create_instance(script_name: str, request: InstanceName):
    return _summary(_edit(script_name, lambda section: add_instance(section, request.name)))


@multi_account_repeat_new_collection_app.post(BASE + "/instances/{instance_id}/copy")
def duplicate_instance(script_name: str, instance_id: str, request: InstanceName):
    def change(section):
        _instance(section, instance_id)
        return copy_instance(section, instance_id, request.name)
    return _summary(_edit(script_name, change))


@multi_account_repeat_new_collection_app.put(BASE + "/instances/{instance_id}/name")
def set_name(script_name: str, instance_id: str, request: InstanceName):
    def change(section):
        _instance(section, instance_id)
        return rename_instance(section, instance_id, request.name)
    return _summary(_edit(script_name, change))


@multi_account_repeat_new_collection_app.delete(BASE + "/instances/{instance_id}")
async def remove_instance(script_name: str, instance_id: str):
    def change(section):
        _instance(section, instance_id)
        return delete_instance(section, instance_id)
    removed = _edit(script_name, change, sync_schedule=True)
    await _broadcast_schedule(script_name)
    return _summary(removed)


@multi_account_repeat_new_collection_app.get(BASE + "/instances/{instance_id}/scheduler")
def get_scheduler(script_name: str, instance_id: str):
    item = _instance(_section(script_name), instance_id)
    return {"scheduler": item.normal.scheduler.model_dump(mode="json")}


@multi_account_repeat_new_collection_app.put(BASE + "/instances/{instance_id}/scheduler")
async def set_scheduler(script_name: str, instance_id: str, request: InstanceSchedule):
    def change(section):
        item = _instance(section, instance_id)
        item.normal.scheduler = request.scheduler
        return item
    item = _edit(script_name, change, sync_schedule=True)
    await _broadcast_schedule(script_name)
    return _summary(item)


@multi_account_repeat_new_collection_app.put(BASE + "/instances/{instance_id}/enable")
async def set_enabled(script_name: str, instance_id: str, enabled: bool):
    def change(section):
        item = _instance(section, instance_id)
        item.normal.scheduler.enable = enabled
        return item
    item = _edit(script_name, change, sync_schedule=True)
    await _broadcast_schedule(script_name)
    return _summary(item)


@multi_account_repeat_new_collection_app.post(BASE + "/instances/{instance_id}/quick-schedule")
async def quick_schedule(script_name: str, instance_id: str, run_now: bool = True):
    def change(section):
        item = _instance(section, instance_id)
        item.normal.scheduler.next_run = quick_schedule_next_run(item.normal.scheduler, run_now=run_now)
        return item
    item = _edit(script_name, change, sync_schedule=True)
    await _broadcast_schedule(script_name)
    return _summary(item)


async def _validate_normal_instance(script_name: str, instance_id: str):
    _instance(_section(script_name), instance_id)


async def _normal_instance_context(script_name: str, instance_id: str):
    # FastAPI's yield dependency restores context even if the endpoint fails.
    token = normal_routes._active_collection_instance.set(instance_id)
    try:
        yield
    finally:
        normal_routes._active_collection_instance.reset(token)


# Register the existing normal protocol under an instance-scoped prefix. The
# normal page, API client, and write validations stay identical for every instance.
for _route in normal_routes.multi_account_repeat_new_normal_app.routes:
    if not isinstance(_route, APIRoute):
        continue
    _path = _route.path.replace(
        "/{script_name}/multi_account_repeat_new_normal",
        BASE + "/instances/{instance_id}/normal",
        1,
    )
    # These views already resolve the instance and the public switches from one snapshot.
    guards = [] if _route.endpoint in (
        normal_routes.list_task_accounts, normal_routes.list_task_account_summaries, normal_routes.get_task_account,
    ) else [Depends(_validate_normal_instance)]
    multi_account_repeat_new_collection_app.add_api_route(
        _path, _route.endpoint, methods=list(_route.methods),
        dependencies=[*guards, Depends(_normal_instance_context), *_route.dependencies],
        name="collection_" + _route.name,
    )
