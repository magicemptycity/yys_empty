from typing import ClassVar

from tasks.Component.MultiAccount.account_scheduler_task import AccountSchedulerTaskBase
from tasks.Component.MultiAccount.multi_account_config import find_account
from tasks.KekkaiActivation.config import ActivationConfig
from tasks.MultiAccountKekkaiActivationNew.config import PublicActivationProgress


class ScriptTask(AccountSchedulerTaskBase):
    """使用公共账号库和账号独立调度执行结界挂卡。"""

    task_name: ClassVar[str] = "MultiAccountKekkaiActivationNew"
    multi_account_config_attr: ClassVar[str] = "multi_account_kekkai_activation_new"
    priority_config_attr: ClassVar[str] = "multi_account_kekkai_activation_new_config"
    task_display_names: ClassVar[dict[str, str]] = {
        task_name: "多账号多任务挂卡新",
    }
    inner_task_name: ClassVar[str] = "KekkaiActivation"
    inner_task_config_attr: ClassVar[str] = "kekkai_activation"
    settings_group: ClassVar[str] = "activation_config"
    settings_model: ClassVar[type] = ActivationConfig
    next_run_field: ClassVar[str] = "next_activation_time"
    overview_kind: ClassVar[str] = "activation"
    action_label: ClassVar[str] = "结界挂卡"

    def _card_run_config(self, account):
        run_config = super()._card_run_config(account)
        run_config.public_card_type_revision = self.config.multi_account_kekkai_activation_new.public_card_type_revision
        return run_config

    def _save_card_changes(self, launch, run_config):
        before = run_config.baseline[self.settings_group]
        after = run_config.task_settings.activation_config
        pair_at_launch = before['card_not_found_count'], before['card_type']
        if (after.card_not_found_count, after.card_type) == pair_at_launch:
            return
        preferred_at_launch = self.config.kekkai_activation.activation_config.card_type

        def edit(root, model):
            row = find_account(root, launch.public_account_identifier)
            if row is None or row.config_mode != launch.config_mode:
                return root
            if row.config_mode == 'private':
                # The two values are ONE retry position. Don't merge half a stale miss
                # with half a newer copy, or overwrite an unrelated setting edited in OASX.
                data = row.private_config.setdefault(self.settings_group, {})
                current = ActivationConfig.model_validate(data)
                if (current.card_not_found_count, current.card_type) == pair_at_launch:
                    current = after
                    data.update(card_not_found_count=after.card_not_found_count, card_type=after.card_type)
                launch.private_config.setdefault(self.settings_group, {}).update(
                    card_not_found_count=current.card_not_found_count, card_type=current.card_type)
            else:
                preference_changed = root.public_card_type_revision != run_config.public_card_type_revision
                expected = launch.public_activation_progress
                if preference_changed and expected:
                    expected = expected.model_copy(update={'preferred_card_type': None})
                if row.public_activation_progress == expected:
                    preferred = model.kekkai_activation.activation_config.card_type
                    row.public_activation_progress = PublicActivationProgress(
                        card_not_found_count=after.card_not_found_count, preferred_card_type=preferred,
                        card_type=after.card_type if not preference_changed and preferred == preferred_at_launch else preferred,
                    )
                launch.public_activation_progress = row.public_activation_progress
            return root

        self.config.update_selected_field(self.multi_account_config_attr, edit, with_model=True)
