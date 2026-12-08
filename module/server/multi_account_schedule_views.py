"""Read-only views of one request's model. Never load or save configuration here."""
from dataclasses import dataclass
from datetime import datetime

from module.config.multi_account_scheduler import resolve_independent_scheduler
from module.config.multi_account_task_progress import task_local_status_today
from module.config.utils import convert_to_underscore
from module.server.multi_account_progress_service import editable_daily_progress
from module.server.multi_account_group_adapter import group_sort_key, serialize_group
from module.server.multi_account_schedule_summary import schedule_item_metrics


def account_rows(model, section, account_index):
    library = getattr(model, 'multi_account_shared_accounts', None)
    public = library.enabled_by_identifier() if library else {}
    rows = (row for row in section.account_list if row.public_account_identifier.strip())
    for index, row in enumerate(rows, 1):
        if account_index is None or account_index == index:
            shared_enabled = public.get(row.public_account_identifier.strip())
            # A missing public link is not an explicit off switch. It is still not runnable.
            runnable = row.enabled and row.is_valid() and shared_enabled is True
            yield row, runnable, {
                'index': index, 'public_account_identifier': row.public_account_identifier,
                'character': row.character, 'svr': row.svr, 'account': row.account,
                'account_alias': row.account_alias, 'apple_or_android': row.apple_or_android, 'enabled': row.enabled,
                'shared_account_enabled': shared_enabled,
            }


def normal_account_view(model, section, account_index, summary, display_name):
    today = datetime.now().date()
    accounts = []
    for row, _, identity in account_rows(model, section, account_index):
        current = row.task_progress_time.date() == today
        statuses = {}
        if current:
            # Preserve precedence when old records mention a task in multiple lists.
            for names, status in ((row.completed_task_names, 'completed'), (row.unfinished_task_names, 'unfinished'),
                                  (row.failed_task_names, 'failed')):
                statuses.update(dict.fromkeys(names, status))
        item = {**identity, 'last_complete_time': stamp(row.last_complete_time), 'task_progress_time': stamp(row.task_progress_time),
                'task_progress': editable_daily_progress(row, is_today=current)}
        if summary:
            enabled = [statuses.get(t.task_name) for t in row.task_list if t.task_name and t.enable]
            item.update(enabled_task_count=len(enabled), completed_task_count=enabled.count('completed'),
                        failed_task_count=sum(s in ('failed', 'unfinished') for s in enabled))
        else:
            item['tasks'] = [{'task_name': t.task_name, 'task_display_name': display_name(t.task_name),
                              'enabled': t.enable, 'has_private_config': bool(t.private_config),
                              'status': statuses.get(t.task_name, 'pending')} for t in row.task_list if t.task_name]
        accounts.append(item)
    return {'accounts': accounts}


def entry_scheduler(model, entry):
    task = getattr(model, convert_to_underscore(entry.task_name), None)
    return resolve_independent_scheduler(getattr(task, 'scheduler', None), entry)


def stamp(value):
    return value.isoformat(sep=' ', timespec='seconds') if value is not None else None


@dataclass(frozen=True)
class IndependentState:
    enabled: bool
    next_run: datetime | None
    priority: int
    due: bool
    status: str

    @classmethod
    def read(cls, model, entry, now):
        scheduler = entry_scheduler(model, entry)
        enabled = bool(scheduler and scheduler.enable)
        # A removed task may still have a legacy timed entry to display.
        next_run = scheduler.next_run if scheduler else getattr(entry, 'next_run', None)
        return cls(enabled, next_run, scheduler.priority if scheduler else 5,
                   bool(enabled and next_run and next_run <= now), task_local_status_today(entry, now=now))


def has_private_parameters(entry):
    # Even a fully serialized private Scheduler is not a task parameter override.
    return any(convert_to_underscore(key) != 'scheduler' and isinstance(value, dict) and value
               for key, value in entry.private_config.items())


def timed_account_view(model, row, runnable, summary, now, display_name):
    tasks = [(entry, IndependentState.read(model, entry, now)) for entry in row.task_list if entry.task_name]
    if summary:
        enabled = [state for _, state in tasks if state.enabled]
        return {
            'next_run': stamp(min((s.next_run for s in enabled if s.next_run is not None), default=None)),
            'enabled_task_count': len(enabled), 'due_task_count': sum(s.due for s in enabled) if runnable else 0,
            'completed_task_count': sum(s.status == 'completed' for s in enabled),
            'failed_task_count': sum(s.status in {'failed', 'unfinished'} for s in enabled),
        }

    def sort_key(item):
        state = item[1]
        return (0, state.priority, state.next_run) if runnable and state.due else (1, state.next_run or datetime.max)

    return {'tasks': [{
        'task_name': entry.task_name, 'task_display_name': display_name(entry.task_name),
        'has_private_config': has_private_parameters(entry), 'enabled': state.enabled,
        'next_run': stamp(state.next_run), 'schedule_status': 'pending' if runnable and state.due else 'waiting',
        'task_progress': {'status': state.status, 'task_progress_time': stamp(entry.task_progress_time),
                          'last_complete_time': stamp(entry.last_complete_time)}, 'status': state.status,
    } for entry, state in sorted(tasks, key=sort_key)]}


def single_view(model, entry, now, display_name, *, summary=False):
    state = IndependentState.read(model, entry, now)
    name = display_name(entry.task_name)
    result = {
        'task_name': entry.task_name, 'name': name, 'item_type': 'single', 'enable': state.enabled,
        'next_run': stamp(state.next_run), 'due': state.due, 'schedule_status': 'pending' if state.due else 'waiting',
        'priority': state.priority, 'last_complete_time': stamp(entry.last_complete_time),
        'task_progress': {'status': state.status},
    }
    if not summary:
        result['tasks'] = [{'task_name': entry.task_name, 'task_display_name': name, 'enable': state.enabled,
                            'has_private_config': has_private_parameters(entry), 'status': state.status}]
    return result


def group_account_view(model, row, runnable, summary, now, display_name, *, mixed, default_name):
    groups = [serialize_group(group, display_name=display_name, default_name=default_name,
                              include_item_type=mixed, summary=summary, now=now)
              for group in sorted(row.fixed_time_batch_list, key=lambda group: group_sort_key(group, now))]
    result = {'fixed_time_batches': groups}
    singles = []
    if mixed:
        result['single_tasks'] = singles = [single_view(model, entry, now, display_name, summary=summary)
                                            for entry in row.task_list if entry.task_name]
    if summary:
        active_groups = [group for group in groups if group['enable']]
        statuses = [single['task_progress']['status'] for single in singles if single['enable']]
        result.update(enabled_task_count=sum(g['enabled_task_count'] for g in active_groups) + len(statuses),
                      completed_task_count=sum(g['completed_task_count'] for g in active_groups) + statuses.count('completed'),
                      failed_task_count=sum(g['failed_task_count'] for g in active_groups) +
                                        sum(s in {'failed', 'unfinished'} for s in statuses),
                      **schedule_item_metrics(groups, singles, runnable=runnable, now=now))
    return result
