from __future__ import annotations

import random
from datetime import datetime, time, timedelta
from typing import ClassVar

from module.config.multi_account_task_progress import set_task_local_status
from module.config.multi_account_scheduler import resolve_independent_scheduler, timed_next_run, set_timed_next_run
from module.config.utils import (
    convert_to_underscore,
    parse_next_server_schedule,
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

        # 只对已到运行时间的账号任务按优先级排序；相同优先级时保持账号、
        # 任务列表原有顺序。这样 scheduler.priority 才会在定时版真正生效。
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
                {"account_index": account_index + 1, "task_name": entry.task_name},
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
            target = self._next_run_from_scheduler(scheduler, now, False, True, None)
            self._sync_entry_scheduler_next_run(entry, target if target > now else now + timedelta(minutes=1))

    def _build_due_task_plan(
        self,
        now: datetime,
    ) -> list[tuple[int, int, int, MultiAccountRepeatTimedAccount, MultiAccountRepeatTimedTask]]:
        """获取已到期任务，并按“优先级、账号顺序、任务顺序”排序。"""
        due_plan: list[
            tuple[int, int, int, MultiAccountRepeatTimedAccount, MultiAccountRepeatTimedTask]
        ] = []
        for account_index, account, live in self._planning_accounts():
            latest = {entry.task_name: entry for entry in live.task_list}
            for task_index, entry in enumerate(account.task_list):
                current = latest.get(entry.task_name)
                if current is None or not entry.task_name:
                    continue
                scheduler = self._entry_scheduler(current.task_name, current)
                if not getattr(scheduler, "enable", False) or timed_next_run(current) > now:
                    continue
                try:
                    priority = int(getattr(scheduler, "priority", 5))
                except (TypeError, ValueError):
                    priority = 5
                due_plan.append((account_index, task_index, priority, account, entry))

        return sorted(due_plan, key=lambda item: (item[2], item[0], item[1]))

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

    def _sync_entry_scheduler_next_run(
        self, entry: MultiAccountRepeatTimedTask, next_run: datetime
    ) -> None:
        """任务实际下次时间同时保存到私有调度器，供设置页读取和比较。"""
        set_timed_next_run(entry, next_run)

    def _next_run_from_scheduler(
        self,
        scheduler,
        start_time: datetime,
        success: bool | None,
        server: bool,
        target: datetime | None,
    ) -> datetime:
        """按 OAS 原生 Config.task_delay 规则计算账号任务下次运行时间。

        账号任务虽然使用自己的 next_run 存储，但 scheduler 的所有时间字段
        仍然必须保持和普通 OAS 实例一致：间隔、强制服务时间、日期间隔
        和随机延迟都在这里统一处理。
        """
        candidates: list[datetime] = []
        if success is not None:
            interval = getattr(
                scheduler,
                "success_interval" if success else "failure_interval",
                None,
            )
            if interval is None:
                interval = timedelta(minutes=10)
            candidates.append(start_time + interval)
        if target is not None:
            candidates.append(target)
        if not candidates:
            candidates.append(start_time + timedelta(minutes=10))

        next_run = min(candidates).replace(microsecond=0)
        if not server or scheduler is None or not hasattr(scheduler, "server_update"):
            return next_run

        float_time = getattr(scheduler, "float_time", time.min)
        float_seconds = (
            float_time.hour * 3600 + float_time.minute * 60 + float_time.second
        )
        random_float = random.randint(0, float_seconds)
        server_update = scheduler.server_update
        if server_update == time(hour=9):
            # 与 OAS 默认 09:00 规则一致：在间隔结果上增加随机延迟。
            return next_run + timedelta(seconds=random_float)

        return parse_next_server_schedule(scheduler, random_float)

    def _fallback_next_run(
        self, task_name: str, entry: MultiAccountRepeatTimedTask, success: bool
    ) -> datetime:
        """任务未主动设置下次运行时间时，按 OAS 调度器规则推算。"""
        scheduler = self._entry_scheduler(task_name, entry)
        return self._next_run_from_scheduler(
            scheduler, datetime.now(), success, server=True, target=None
        )

    def _tasks_for_link(self, account):
        return [entry.task_name for entry in account.task_list
                if entry.task_name and getattr(self._entry_scheduler(entry.task_name, entry), 'enable', False)]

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
        last_exception: Exception | None = None
        for attempt in range(1, self.task_retry_limit + 1):
            run_config = self._task_run_config(task_name, entry, private_scheduler=True)
            task_success = False
            captured = {"next_run": None}
            try:
                task_obj = self.create_task_object(
                    task_name,
                    config=run_config,
                    device=self.device,
                    current_account_info=account,
                )

                task_success = self._call_account_task(
                    task_obj, task_name, account, check_due=attempt == 1,
                    resolve_next=lambda start, success, server, target: self._next_run_from_scheduler(
                        run_config.task_settings.scheduler,
                        start, success, server, target,
                    ),
                )
                captured["next_run"] = self._task_next_run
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
                    self._sync_entry_scheduler_next_run(
                        entry, captured["next_run"] or self._fallback_next_run(task_name, entry, success=True),
                    )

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
        self._sync_entry_scheduler_next_run(
            entry, self._fallback_next_run(task_name, entry, success=False)
        )
        return False
