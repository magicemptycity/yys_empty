"""Merge runner-owned deltas into the current account, group and task rows.

The execution plan is a snapshot. Its row order, membership and account
switches never belong in a checkpoint, even when the UI hasn't changed them.
"""
from copy import deepcopy

from module.config.utils import WEEK_DRAW_FIELDS


_FIELDS = ('last_complete_time', 'task_progress_time', 'completed_task_list',
           'failed_task_list', 'unfinished_task_list', 'status', 'next_run',
           'runtime_record', 'private_config')


def _rows(section):
    for account in section.account_list:
        key = (account.public_account_identifier.strip(),)
        yield key, account
        for entry in getattr(account, 'task_list', ()):
            yield (*key, 'task', entry.task_name), entry
        for group in getattr(account, 'fixed_time_batch_list', ()):
            group_key = (*key, 'group', group.batch_id)
            yield group_key, group
            for entry in group.task_list:
                yield (*group_key, entry.task_name), entry


def _leaves(value, path):
    if isinstance(value, dict):
        for key, child in value.items():
            yield from _leaves(child, (*path, key))
    else:
        yield path, deepcopy(value)


def _row_fields(row):
    fields = {}
    if hasattr(row, 'scheduler'):
        fields[('scheduler', 'next_run')] = row.scheduler.next_run
        if getattr(row.scheduler, 'random_week_key', ''):
            for name in WEEK_DRAW_FIELDS:
                fields[('scheduler', name)] = deepcopy(getattr(row.scheduler, name))
    for field in _FIELDS:
        if hasattr(row, field):
            fields.update(_leaves(getattr(row, field), (field,)))
    return fields


def snapshot(section):
    return {key: _row_fields(row) for key, row in _rows(section)}


def adopt_committed_task_scheduler(checkpoint, account, planned, committed):
    # The linked edit was committed against the live row, after flushing plan deltas.
    # Adopt its baseline too: don't replay it over a later UI edit, or miss a later
    # task result that happens to equal the pre-link time.
    planned.private_config['scheduler'] = deepcopy(committed.private_config['scheduler'])
    if hasattr(planned, 'next_run'):
        planned.next_run = committed.next_run
    checkpoint[(account.public_account_identifier.strip(), 'task', planned.task_name)] = _row_fields(planned)


def save_checkpoint(config, field, plan, previous, refresh=None):
    current = snapshot(plan)
    missing = object()
    changed = {key: {path: value for path, value in fields.items()
                     if previous[key].get(path, missing) != value}
               for key, fields in current.items() if key in previous and fields != previous[key]}
    if changed or refresh is not None:
        def apply(latest, model):
            for key, row in _rows(latest):
                for path, value in changed.get(key, {}).items():
                    owner = row
                    for part in path[:-1]:
                        owner = owner.setdefault(part, {}) if isinstance(owner, dict) else getattr(owner, part)
                    if isinstance(owner, dict):
                        owner[path[-1]] = value
                    else:
                        setattr(owner, path[-1], value)
            if refresh is not None:
                refresh(latest, model)
            return latest
        config.update_selected_field(field, apply, with_model=True)
    return current
