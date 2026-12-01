from typing import ClassVar

from tasks.Component.MultiAccount.multi_account_config import find_account
from tasks.MultiAccountTaskOrchestration.script_task import ScriptTask as MultiAccountRepeatNewBase
from tasks.MultiAccountRepeatNewNormal.config import MultiAccountRepeatNewNormal


class ScriptTask(MultiAccountRepeatNewBase):
    """仅运行账号普通任务列表的独立多账号任务。"""

    task_name: ClassVar[str] = "MultiAccountRepeatNewNormal"
    multi_account_config_attr: ClassVar[str] = "multi_account_repeat_new_normal"
    overview_kind: ClassVar[str] = "normal"
    fade_conf: MultiAccountRepeatNewNormal = None
    task_display_names: ClassVar[dict[str, str]] = {
        "MultiAccountRepeatNewNormal": "多账号多任务新普通",
    }

    def _has_orchestration_items(self) -> bool:
        # 普通版始终执行“账号 → 顺序任务列表”；即使旧数据残留任务组或
        # 私有 scheduler，也不能误切到编排模式。
        return False

    def _commit_daily(self, edit):
        def apply(root, model):
            edit(root, model)
            return root
        self.config.update_selected_field(self.multi_account_config_attr, apply, with_model=True)

    def _merge_shared_changes(self, root, identifier, task_name, changes):
        pass  # Only collections support cross-instance runtime records.

    def _save_private_runtime_record(self, task_entry, run_config):
        changes = super()._save_private_runtime_record(task_entry, run_config)
        if changes:
            identifier = self.current_account_info.public_account_identifier

            def edit(root):
                section = self._normal_section(root)
                account = find_account(section, identifier) if section is not None else None
                current = self._get_task_entry(account, task_entry.task_name) if account is not None else None
                if current is not None:
                    current.runtime_record = self._deep_merge(current.runtime_record, changes)
                    self._merge_shared_changes(root, identifier, task_entry.task_name, changes)

            self._edit_normal_root(edit)
        return changes
