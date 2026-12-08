from __future__ import annotations

from datetime import datetime, timedelta
from typing import ClassVar

from module.config.multi_account_task_progress import set_task_local_status
from module.config.multi_account_scheduler import resolve_independent_scheduler, timed_next_run, save_independent_schedule
from module.config.utils import (
    convert_to_underscore,
    next_run_from_scheduler,
)
from module.exception import RequestHumanTakeover, TaskEnd
from module.logger import logger
from tasks.MultiAccountTaskOrchestration.script_task import ScriptTask as MultiAccountRepeatNewBase
from tasks.Restart.server_update import (
    build_server_update_delay_target,
    is_server_update_window,
)
from tasks.MultiAccountRepeatTimed.config import (
    MultiAccountRepeatTimed,
    MultiAccountRepeatTimedAccount,
    MultiAccountRepeatTimedTask,
)


class ScriptTask(MultiAccountRepeatNewBase):
    """按“账号 × 任务”分别调度，并隔离任务运行记录的多账号执行器。"""

    task_name: ClassVar[str] = "MultiAccountRepeatTimed"
    multi_account_config_attr: ClassVar[str] = "multi_account_repeat_timed"
    priority_config_attr: ClassVar[str] = "multi_account_repeat_timed_config"
    fade_conf: MultiAccountRepeatTimed = None
    task_display_names: ClassVar[dict[str, str]] = {"MultiAccountRepeatTimed": "多账号多任务独立任务"}

    def run(self):
        logger.hr(self._current_task_display_name(), 1)
        self._load_account_plan()
        self._account_scope = getattr(self, "current_account_info", None)
        now = datetime.now()
        overall_failed = False

        # 维护期间不进入任何账号任务，先把本 OAS 中所有到维护结束前的
        # 账号任务统一顺延，避免逐个账号尝试后重复报错。
        if self._defer_tasks_for_server_update(now):
            self._refresh_outer_next_run()
            raise TaskEnd(self.task_name)

        # 和账号任务列表一致：先比优先级，再比到期时间。
        due_plan = self._build_due_task_plan(now)
        if due_plan:
            logger.info(
                "本轮到期账号任务按优先级执行：%s",
                ", ".join(
                    f"{account.character}-{account.svr}/{entry.task_name}(P{priority})"
                    for _, _, priority, account, entry in due_plan
                ),
            )

        failed_account_ids: set[int] = set()
        current_account_id: int | None = None
        for plan_index, (account_index, _, _, account, entry) in enumerate(due_plan):
            self._yield_to_higher_priority_task()
            account_id = id(account)
            if account_id in failed_account_ids:
                continue
            live = self._prepare_runnable_account(account, log_skip=True)
            if self._due_single_scheduler(live, entry.task_name) is None:
                continue

            # 只有需要处理另一个账号时才切号；因全局优先级排序可能在账号间往返。
            if current_account_id != account_id:
                logger.hr(f"处理账号 {account.character}-{account.svr}", 2)
                self.current_account_info = account
                if not self._switch_account(account):
                    overall_failed = True
                    self._push_error_notification(
                        account,
                        "切换账号",
                        getattr(self, "_last_switch_error", None),
                    )
                    self._defer_timed_switch_failure(account, due_plan[plan_index:])
                    failed_account_ids.add(account_id)
                    current_account_id = None
                    self._refresh_outer_next_run(success=False)
                    continue
                current_account_id = account_id
                live = self._prepare_runnable_account(account, log_skip=True)
                if self._due_single_scheduler(live, entry.task_name) is None:
                    continue
            self._publish_multi_account_overview(
                "timed",
                self._active_account_event(account_index, account, task_name=entry.task_name),
            )
            set_task_local_status(entry, "running")
            self._save_repeat_config()
            success = self._run_timed_task(account, entry)
            if success is None:
                entry.status = "pending"
            else:
                set_task_local_status(entry, "completed" if success else "failed")
            if success is False:
                overall_failed = True
            # 每个账号任务结束后立即落盘，避免等待该账号其他任务结束，
            # 也避免外层调度器继续使用旧的 next_run 反复循环。状态保存
            # 完成后再通知页面重新读取，避免读取到任务结束前的旧数据。
            self._refresh_outer_next_run(success=not overall_failed)
            self._publish_multi_account_overview("timed", None)

        self._refresh_outer_next_run(success=not overall_failed)
        raise TaskEnd(self.task_name)

    def _defer_timed_switch_failure(self, account, remaining_plan):
        live = self._prepare_runnable_account(account)
        now = datetime.now().replace(microsecond=0)
        for _, _, _, planned_account, entry in remaining_plan:
            if planned_account is not account:
                continue
            scheduler = self._due_single_scheduler(live, entry.task_name, now=now)
            if scheduler is None:
                continue  # Removed, disabled or postponed while switching.
            set_task_local_status(entry, "failed", now=now)
            target = next_run_from_scheduler(scheduler, now, success=False)
            self._sync_entry_scheduler_next_run(entry, target if target > now else now + timedelta(minutes=1), scheduler)

    def _build_due_task_plan(
        self,
        now: datetime,
    ) -> list[tuple[int, int, int, MultiAccountRepeatTimedAccount, MultiAccountRepeatTimedTask]]:
        """优先级、到期时间均相同时，保留账号和任务的原顺序。"""
        due_plan = []
        for account_index, account, live in self._planning_accounts():
            latest = {entry.task_name: entry for entry in live.task_list}
            for task_index, entry in enumerate(account.task_list):
                current = latest.get(entry.task_name)
                if current is None or not entry.task_name:
                    continue
                scheduler = self._entry_scheduler(current.task_name, current)
                if not getattr(scheduler, "enable", False):
                    continue
                next_run = timed_next_run(current)
                if next_run > now:
                    continue
                try:
                    priority = int(getattr(scheduler, "priority", 5))
                except (TypeError, ValueError):
                    priority = 5
                key = (priority, next_run, account_index, task_index)
                due_plan.append((key, (account_index, task_index, priority, account, entry)))

        return [entry for _, entry in sorted(due_plan, key=lambda item: item[0])]

    def _defer_tasks_for_server_update(self, now: datetime) -> bool:
        """维护期间顺延本 OAS 中所有即将运行的账号任务。"""
        if not is_server_update_window(now):
            return False

        delay_target = build_server_update_delay_target(now)
        delayed_tasks: list[str] = []
        for account in self.fade_conf.account_list:
            if not self._prepare_runnable_account(account):
                continue
            for entry in account.task_list:
                scheduler = self._entry_scheduler(entry.task_name, entry)
                if not getattr(scheduler, "enable", False) or not entry.task_name or timed_next_run(entry) >= delay_target:
                    continue
                self._sync_entry_scheduler_next_run(entry, delay_target)
                delayed_tasks.append(
                    f"{account.character}-{account.svr}/{entry.task_name}"
                )

        if not delayed_tasks:
            return False

        logger.warning(
            "当前处于服务器维护时间，已将本 OAS 的 %s 个账号任务顺延到 %s：%s",
            len(delayed_tasks),
            delay_target,
            ", ".join(delayed_tasks),
        )
        self._save_repeat_config()
        return True

    def _refresh_outer_next_run(self, success: bool | None = None) -> None:
        """立即刷新并保存外层任务的 next_run，取所有账号任务的最早时间。"""
        self._refresh_scheduled_queue("timed", success=success)

    def _entry_scheduler(self, task_name: str, entry: MultiAccountRepeatTimedTask):
        task_config = getattr(self.config.model, convert_to_underscore(task_name), None)
        return resolve_independent_scheduler(getattr(task_config, "scheduler", None), entry)

    _sync_entry_scheduler_next_run = staticmethod(save_independent_schedule)

    def _scheduler_for_link(self, account, task_name):
        key = convert_to_underscore(task_name)
        entry = next((item for item in account.task_list if convert_to_underscore(item.task_name) == key), None)
        return self._entry_scheduler(task_name, entry) if entry is not None else None

    def _run_timed_task(
        self,
        account: MultiAccountRepeatTimedAccount,
        entry: MultiAccountRepeatTimedTask,
    ) -> bool | None:
        """运行一项到期任务，并把配置型运行记录保存到该账号的任务项中。"""
        task_name = entry.task_name
        inputs, peers = self._task_inputs_for_launch(account, task_name, entry)
        if inputs is None:
            return None
        last_exception: Exception | None = None
        for attempt in range(1, self.task_retry_limit + 1):
            run_config = self._task_run_config(task_name, inputs, private_scheduler=True)
            run_config.use_peer_settings(peers)
            task_success = False
            scheduler = run_config.task_settings.scheduler
            try:
                task_obj = self.create_task_object(
                    task_name,
                    config=run_config,
                    device=self.device,
                    current_account_info=account,
                )

                task_success = self._call_account_task(
                    task_obj, task_name, account, own_scheduler=scheduler, check_due=attempt == 1,
                )
                if task_success is None:
                    if self._task_next_run is not None:
                        self._sync_entry_scheduler_next_run(entry, self._task_next_run)
                    return None
            except RequestHumanTakeover:
                raise
            except Exception as exc:
                self.save_error_log()
                last_exception = exc
                logger.exception(
                    "独立任务 %s（%s-%s）失败，第%s/%s次",
                    task_name,
                    account.character,
                    account.svr,
                    attempt,
                    self.task_retry_limit,
                )
                task_success = False
            finally:
                if task_success:
                    self._save_private_runtime_record(entry, run_config)
                    target = self._task_next_run or next_run_from_scheduler(scheduler, datetime.now(), success=True)
                    self._sync_entry_scheduler_next_run(entry, target, scheduler)

            if task_success:
                logger.info(
                    "%s-%s 的独立任务 %s 执行结束，下次运行：%s",
                    account.character,
                    account.svr,
                    task_name,
                    timed_next_run(entry),
                )
                return True
            if not self._after_failed_attempt(
                account, attempt, lambda live: self._due_single_scheduler(live, task_name) is not None,
            ):
                return None

        self._push_error_notification(account, self._task_display_name(task_name), last_exception)
        scheduler = self._entry_scheduler(task_name, inputs)
        target = next_run_from_scheduler(scheduler, datetime.now(), success=False)
        self._sync_entry_scheduler_next_run(entry, target, scheduler)
        return False
