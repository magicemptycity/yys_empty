"""Capture scheduling only for existing independently scheduled account tasks.

Timed entries and orchestration singles use their native private Scheduler.
Ordinary lists, group members and collections do not use this adapter; there
are no task_schedules overlays, group timestamps or separate runtime queues.
"""
from datetime import datetime

from module.config.multi_account_scheduler import resolve_independent_scheduler, save_independent_schedule
from module.config.utils import convert_to_underscore, next_run_from_scheduler
from module.exception import TaskEnd
from module.execution.schedule_capture import _capture
from tasks.Component.MultiAccount.multi_account_config import find_account
from tasks.Component.MultiAccount.run_checkpoint import adopt_committed_task_scheduler


class AccountTaskScheduleMixin:
    def _schedule_entry(self, account, task_name):
        key = convert_to_underscore(task_name)
        return next((item for item in account.task_list
                     if convert_to_underscore(item.task_name) == key), None)

    def _edit_linked_task(self, account, task_name, *, delay=None, enabled=None, require_enabled=False):
        # Resolve, calculate and persist under one file lock. The plan is an execution
        # snapshot, not authority for another task's membership, switch or intervals.
        committed = None
        key = convert_to_underscore(task_name)

        def edit(root, model):
            nonlocal committed
            row = find_account(root, account.public_account_identifier)
            entry = self._schedule_entry(row, key) if row is not None else None
            if entry is None or not isinstance(entry.private_config.get('scheduler'), dict):
                return  # Never create a task or fall back to a group member / public task.
            public = getattr(model, key, None)
            scheduler = resolve_independent_scheduler(getattr(public, 'scheduler', None), entry)
            if scheduler is None or (require_enabled and not scheduler.enable):
                return
            if enabled is not None:
                entry.private_config['scheduler']['enable'] = enabled
            else:
                save_independent_schedule(entry, next_run_from_scheduler(scheduler, **delay), scheduler)
            committed = entry

        self._save_repeat_config(refresh=edit)
        if committed is None:
            return False
        planned = self._schedule_entry(account, key)
        if planned is not None:
            adopt_committed_task_scheduler(self._last_checkpoint, account, planned, committed)
        return True

    def _call_account_task(self, task_obj, task_name, account, *, own_scheduler, check_due=True) -> bool | None:
        """Return the original bool result, or None when disabled/not due."""
        self._task_next_run = None
        key = convert_to_underscore(task_name)
        if not own_scheduler.enable:
            return None
        if check_due and own_scheduler.next_run > datetime.now():
            self._task_next_run = own_scheduler.next_run
            return None
        captured = []
        original = task_obj.__dict__.get('set_next_run')
        had_original = 'set_next_run' in task_obj.__dict__

        def capture(task=None, finish=False, success=None, server=True, target=None, start_time=None,
                    require_enabled=False, **kwargs):
            requested = str(task or task_name)
            requested_key = convert_to_underscore(requested)
            start = start_time or (datetime.now() if finish else task_obj.start_time)
            # Legacy wrappers still read their inner Scheduler during cleanup.
            inner = {'multi_account_kekkai_activation': 'kekkai_activation',
                     'multi_account_kekkai_utilize': 'kekkai_utilize'}.get(key)
            if requested_key == inner:
                scheduler = getattr(task_obj.config, inner).scheduler
                if require_enabled and not scheduler.enable:
                    return False
                scheduler.next_run = next_run_from_scheduler(scheduler, start, success, server, target)
                return True
            if requested_key != key:
                return self._edit_linked_task(account, requested, require_enabled=require_enabled,
                                              delay=dict(start=start, success=success, server=server, target=target))
            if require_enabled and not own_scheduler.enable:
                return False
            captured.append(next_run_from_scheduler(own_scheduler, start, success, server, target))
            return True

        def capture_enable(requested, enabled):
            self._edit_linked_task(account, requested, enabled=enabled)

        def set_next_run(*args, **kwargs):
            capture(*args, **kwargs)  # Native set_next_run is a command, not a task result.

        task_obj.set_next_run = set_next_run
        token = _capture.set((task_obj.config, capture, capture_enable))
        try:
            value = None
            try:
                value = task_obj.run()
            except TaskEnd:
                pass
            success = value is not False
            self._task_next_run = captured[-1] if captured else None
            return success
        finally:
            _capture.reset(token)
            if had_original:
                task_obj.set_next_run = original
            else:
                task_obj.__dict__.pop('set_next_run', None)
