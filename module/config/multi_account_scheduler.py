"""Independent per-account task Scheduler helpers.

Timed and orchestration tasks share the private scheduler switch, but the
base Scheduler policy (inherit public vs. reset to defaults) stays explicit.
"""
import re
from datetime import datetime, timedelta
from typing import Any

from module.config.model_overrides import model_with_field_overrides
from module.config.utils import WEEK_DRAW_FIELDS, convert_to_underscore, next_run_from_scheduler


def private_scheduler_enabled(private_config: dict, public_scheduler: Any) -> bool:
    override = private_config.get("scheduler", {})
    if isinstance(override, dict) and "enable" in override:
        return bool(override["enable"])
    return bool(getattr(public_scheduler, "enable", False))


def set_private_scheduler_enabled(private_config: dict, enabled: bool) -> None:
    private_config.setdefault("scheduler", {})["enable"] = enabled


def resolve_private_scheduler(public_scheduler: Any, private_config: dict, *,
                              inherit_public: bool = True, validate_raw_merge: bool = False) -> Any:
    if public_scheduler is None:
        return None
    override = private_config.get("scheduler", {})
    base = public_scheduler if inherit_public else public_scheduler.__class__()
    if validate_raw_merge:
        # Orchestration historically validates a JSON merge, including legacy extra fields.
        data = base.model_dump(mode="json")
        if isinstance(override, dict):
            data.update(override)
        return base.__class__.model_validate(data)
    return model_with_field_overrides(base, override if isinstance(override, dict) else {})


def has_private_task_overrides(private_config: dict) -> bool:
    """Keep timed runner policy: routing-only overrides do not reset public defaults."""
    for name, values in private_config.items():
        if not isinstance(values, dict):
            continue
        if convert_to_underscore(name) == "scheduler" and set(values) <= {"enable", "next_run"}:
            continue
        return True
    return False


def resolve_timed_scheduler(public_scheduler: Any, private_config: dict) -> Any:
    return resolve_private_scheduler(
        public_scheduler, private_config,
        inherit_public=not has_private_task_overrides(private_config), validate_raw_merge=True,
    )


def resolve_orchestration_scheduler(public_scheduler: Any, private_config: dict) -> Any:
    return resolve_private_scheduler(public_scheduler, private_config, validate_raw_merge=True)


def resolve_independent_scheduler(public_scheduler: Any, entry: Any) -> Any:
    """Scheduler is always private; config_mode only selects task parameters."""
    private = entry.private_config
    raw = private.get("scheduler")
    scheduler = dict(raw) if isinstance(raw, dict) else {}
    # Older account forms stored str(timedelta), e.g. "3:00:00" or "2 days, 3:00:00".
    # The typed Scheduler expects "DD HH:MM:SS"; leave the stored profile untouched.
    for key in ("success_interval", "failure_interval"):
        value = scheduler.get(key)
        if isinstance(value, str) and (m := re.fullmatch(r"(?:(\d+) days?, )?(\d{1,2}):(\d\d):(\d\d)", value)):
            days, hours, minutes, seconds = m.groups()
            scheduler[key] = f"{int(days or 0):02} {int(hours):02}:{minutes}:{seconds}"
    return resolve_private_scheduler(
        public_scheduler, {**private, "scheduler": scheduler},
        inherit_public=False,
        validate_raw_merge=True,
    )


def timed_next_run(entry: Any) -> Any:
    """The private Scheduler owns NextRun; the legacy task field is only a mirror."""
    from datetime import datetime
    raw = entry.private_config.get("scheduler", {}).get("next_run")
    if raw is None:
        return entry.next_run  # Transient objects created before the migration validator.
    return raw if isinstance(raw, datetime) else datetime.fromisoformat(str(raw).replace('Z', '+00:00'))


def set_timed_next_run(entry: Any, value: Any) -> None:
    entry.private_config.setdefault("scheduler", {})["next_run"] = value.strftime("%Y-%m-%d %H:%M:%S")
    entry.next_run = value


def copy_week_draw(scheduler, destination):
    """Copy only the native draw when a detached Scheduler is checkpointed."""
    if scheduler is None or not getattr(scheduler, 'random_week_key', ''):
        return
    for key in WEEK_DRAW_FIELDS:
        value = getattr(scheduler, key)
        if isinstance(destination, dict):
            destination[key] = value
        else:
            setattr(destination, key, value)


def save_independent_schedule(entry, value, scheduler=None):
    private = entry.private_config.setdefault('scheduler', {})
    if hasattr(entry, 'next_run'):
        set_timed_next_run(entry, value)
    else:
        private['next_run'] = value.isoformat()
    copy_week_draw(scheduler, private)


def quick_schedule_next_run(scheduler: Any, *, run_now: bool) -> datetime:
    """OAS quick-run/quick-wait policy shared by per-account schedulers."""
    now = datetime.now().replace(microsecond=0)
    if run_now:
        return now - timedelta(days=1)
    return next_run_from_scheduler(scheduler, now, success=True)


def earliest_account_run(section, model, mode: str, *, in_scope=None) -> datetime | None:
    """Compute the virtual queue from one snapshot (safe inside a config transaction)."""
    targets = []
    public_rows = model.multi_account_shared_accounts.by_identifier()
    for account in section.account_list:
        public = public_rows.get(account.public_account_identifier.strip())
        if not account.enabled or not public or not public.enabled or not public.is_valid():
            continue
        if in_scope is not None and not in_scope(public):
            continue
        if mode == 'account_scheduler' and account.scheduler.enable:
            targets.append(account.scheduler.next_run)
        if mode in ('fixed_group', 'orchestration'):
            targets.extend(batch.scheduler.next_run for batch in account.fixed_time_batch_list
                           if batch.scheduler.enable and batch.task_names)
        if mode in ('timed', 'orchestration'):
            for entry in account.task_list:
                task = getattr(model, convert_to_underscore(entry.task_name), None)
                scheduler = resolve_independent_scheduler(getattr(task, 'scheduler', None), entry)
                if scheduler and scheduler.enable:
                    targets.append(timed_next_run(entry) if mode == 'timed' else scheduler.next_run)
    return min(targets, default=None)
