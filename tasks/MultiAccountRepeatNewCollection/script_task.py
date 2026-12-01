"""Sequential named normal instances within one OAS scheduler task."""
import copy
from datetime import datetime, timedelta
from typing import ClassVar

from module.config.utils import convert_to_underscore
from module.exception import TaskEnd
from module.logger import logger
from tasks.MultiAccountRepeatNewCollection.config import InstanceRunResult
from tasks.MultiAccountRepeatNewNormal.script_task import ScriptTask as NormalScriptTask


class ScriptTask(NormalScriptTask):
    task_name: ClassVar[str] = "MultiAccountRepeatNewCollection"
    multi_account_config_attr: ClassVar[str] = "multi_account_repeat_new_collection"
    overview_kind: ClassVar[str] = "normal_collection"
    task_display_names: ClassVar[dict[str, str]] = {
        "MultiAccountRepeatNewCollection": "多账号多任务新集合",
    }

    def _live_instance(self, instance_id):
        raw = self.config.model.read_json(self.config.config_name)
        return type(self.collection).model_validate(raw[self.multi_account_config_attr]).find_instance(instance_id)

    @staticmethod
    def _instance_due(instance):
        return instance is not None and instance.normal.scheduler.enable and instance.normal.scheduler.next_run <= datetime.now()

    def _normal_section(self, root, *, for_execution=False):
        instance = root.find_instance(self._active_instance.instance_id)
        if instance is None or (for_execution and not self._instance_due(instance)):
            return None
        return instance.normal

    def _publish_multi_account_overview(self, kind, active) -> None:
        if active is not None and getattr(self, "_active_instance", None) is not None:
            active = {**active, "instance_id": self._active_instance.instance_id}
        super()._publish_multi_account_overview(kind, active)

    def _task_run_config(self, task_name, task_entry, *, private_scheduler=False):
        if task_entry is None or not self.collection.share_runtime_records:
            return super()._task_run_config(task_name, task_entry, private_scheduler=private_scheduler)
        account = getattr(self, "current_account_info", None)
        identifier = getattr(account, "public_account_identifier", "").strip()
        shared = self.collection.shared_runtime_records.get(identifier, {}).get(
            convert_to_underscore(task_name), {}
        )
        if not identifier or not shared:
            return super()._task_run_config(task_name, task_entry, private_scheduler=private_scheduler)
        local = task_entry.runtime_record
        try:
            # Shared values win over older instance-local records. The task's own
            # today_is_done logic still determines which actions are skipped.
            task_entry.runtime_record = self._merge_runtime(local, shared)
            return super()._task_run_config(task_name, task_entry, private_scheduler=private_scheduler)
        finally:
            task_entry.runtime_record = local

    @staticmethod
    def _merge_runtime(local: dict, shared: dict) -> dict:
        result = copy.deepcopy(local)
        for key, value in shared.items():
            if key == "scheduler":
                continue
            if isinstance(value, dict) and isinstance(result.get(key), dict):
                result[key] = ScriptTask._merge_runtime(result[key], value)
            else:
                result[key] = copy.deepcopy(value)
        return result

    def _persist_partial_runtime_record(self) -> bool:
        # A completed subaction can write its record before a later subaction fails.
        return self.collection.share_runtime_records

    def _merge_shared_changes(self, root, identifier, task_name, changes):
        if root.share_runtime_records and self.collection.share_runtime_records:
            key = convert_to_underscore(task_name)
            records = root.shared_runtime_records.setdefault(identifier, {})
            records[key] = self._merge_runtime(records.get(key, {}), changes)
            # Later instances of this execution must also see the committed changes.
            self.collection.shared_runtime_records.setdefault(identifier, {})[key] = copy.deepcopy(records[key])

    @staticmethod
    def _sync_collection_time(root):
        targets = [i.normal.scheduler.next_run for i in root.instance_list if i.normal.scheduler.enable]
        root.scheduler.next_run = min(targets) if targets else datetime.now() + timedelta(days=1)

    def _finish_instance(self, instance, *, failed, reschedule):
        scheduled_for = instance.normal.scheduler.next_run

        def edit(root):
            current = root.find_instance(instance.instance_id)
            if self._instance_due(current):
                current.last_finished_run = InstanceRunResult(
                    finished_at=datetime.now(), result="failed" if failed else "completed",
                )
                scheduler = current.normal.scheduler
                if reschedule and scheduler.next_run == scheduled_for:
                    scheduler.next_run = self._scheduler_next_run(scheduler, success=not failed)
            self._sync_collection_time(root)

        self._edit_normal_root(edit)

    def run(self):
        self.collection = getattr(self.config, self.multi_account_config_attr)
        self._account_scope = getattr(self, "current_account_info", None)
        if self._delay_for_server_update_before_accounts():
            raise TaskEnd(self.task_name)
        now = datetime.now()
        due = sorted(
            (instance for instance in self.collection.instance_list
             if instance.normal.scheduler.enable and instance.normal.scheduler.next_run <= now),
            key=lambda instance: (
                instance.normal.scheduler.next_run,
                instance.normal.scheduler.priority,
            ),
        )
        for planned in due:
            instance = self._live_instance(planned.instance_id)
            if not self._instance_due(instance):
                continue
            self._active_instance = instance
            self.fade_conf = instance.normal
            self._rerun_incomplete_accounts_done = False
            logger.hr(f"集合实例：{instance.name}", 2)
            try:
                failed = self._run_normal_accounts()
            except TaskEnd:
                # Yielding at an account boundary does not finish the instance.
                raise
            except Exception:
                self._finish_instance(instance, failed=True, reschedule=False)
                raise
            finally:
                self._active_instance = None
            self._finish_instance(instance, failed=failed, reschedule=True)
        if not due:
            self._edit_normal_root(self._sync_collection_time)
        raise TaskEnd(self.task_name)
