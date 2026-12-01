"""Shared edits of a sequential group's Scheduler. The caller owns the outer queue."""
from datetime import time

from fastapi import HTTPException
from pydantic import ValidationError

from module.config.model_overrides import model_with_group_overrides
from module.config.multi_account_scheduler import quick_schedule_next_run
from module.config.utils import apply_random_week_schedule_edit, convert_to_underscore
from module.server.multi_account_task_config_service import convert_argument, serialize_group
from tasks.Component.config_scheduler import ScheduleMode, Scheduler


_FIELDS = {"enable", "next_run", "priority", "success_interval", "failure_interval", "server_update",
           "schedule_mode", "delay_date", "weekdays", "random_week_days", "float_time"}


def save_group_feature_public_arg(config, section_field, group, argument, types, value):
    """Save the setting against the latest section, never an earlier copy of its group progress."""
    key = convert_to_underscore(group)
    if key not in {"scheduler", "multi_account_repeat_new_config"}:
        raise HTTPException(status_code=400, detail="不支持修改该公共配置")

    def apply(latest):
        try:
            return model_with_group_overrides(latest, {key: {argument: convert_argument(types, value)}})
        except (ValidationError, ValueError, TypeError) as exc:
            raise HTTPException(status_code=400, detail=f"公共参数无效：{exc}") from exc

    config.update_selected_field(section_field, apply)


def group_scheduler_args(scheduler):
    return {"scheduler": [item for item in serialize_group(scheduler) if item.get("name") in _FIELDS]}


def edit_group_scheduler_arg(batch, argument, types, value, *, initialize_on_enable):
    field = convert_to_underscore(argument)
    if field not in _FIELDS:
        raise HTTPException(status_code=400, detail="该任务组不支持修改此调度器参数")
    try:
        data = batch.scheduler.model_dump(mode="json")
        data[field] = convert_argument(types, value)
        scheduler = Scheduler.model_validate(data)
        apply_random_week_schedule_edit(scheduler, field, getattr(scheduler, field))
        if (field in {"schedule_mode", "weekdays", "random_week_days"} or
                (initialize_on_enable and field == "enable" and scheduler.enable and scheduler.next_run.year <= 2023)):
            scheduler.next_run = quick_schedule_next_run(scheduler, run_now=False)
        batch.scheduler = scheduler
    except (ValidationError, ValueError, TypeError) as exc:
        raise HTTPException(status_code=400, detail=f"任务组调度器参数无效：{exc}") from exc


def set_group_run_time(scheduler, value):
    try:
        scheduler.server_update = time.fromisoformat(value)
        scheduler.next_run = quick_schedule_next_run(scheduler, run_now=False)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="运行时间格式错误，应为 HH:MM") from exc


def set_group_schedule(scheduler, run_time, schedule_mode, interval_days, weekdays, random_week_days):
    try:
        parsed_time = time.fromisoformat(run_time)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="运行时间格式错误，应为 HH:MM") from exc
    mode = schedule_mode.strip().lower()
    if mode not in {"daily", "interval", "weekday", "random_week"}:
        raise HTTPException(status_code=400, detail="运行周期只能是每天、间隔天数、指定星期或每周随机")
    if not 1 <= interval_days <= 365:
        raise HTTPException(status_code=400, detail="间隔天数必须在 1 到 365 之间")
    try:
        parsed_weekdays = sorted({
            int(item.strip())
            for item in weekdays.split(",")
            if item.strip()
        })
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="星期格式错误") from exc
    if any(day < 1 or day > 7 for day in parsed_weekdays):
        raise HTTPException(status_code=400, detail="星期只能选择周一到周日")
    if mode in {"weekday", "random_week"} and not parsed_weekdays:
        raise HTTPException(status_code=400, detail="指定星期或每周随机至少选择一天")

    if not 1 <= random_week_days <= len(parsed_weekdays or list(range(1, 8))):
        raise HTTPException(status_code=400, detail="随机运行天数不能超过候选星期数量")
    scheduler.server_update = parsed_time
    scheduler.schedule_mode = (
        ScheduleMode.RANDOM_WEEK if mode == "random_week"
        else ScheduleMode.WEEKDAY if mode == "weekday"
        else ScheduleMode.INTERVAL
    )
    scheduler.delay_date = interval_days
    scheduler.weekdays = parsed_weekdays or list(range(1, 8))
    scheduler.random_week_days = random_week_days
    scheduler.random_week_key = ""
    scheduler.random_weekdays = []
    scheduler.random_week_rule = ""
    scheduler.next_run = quick_schedule_next_run(scheduler, run_now=False)
