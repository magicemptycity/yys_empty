from __future__ import annotations

import copy
from datetime import datetime, timedelta
from typing import Any, ClassVar

from module.config.account_run_config import AccountRunConfig
from module.config.model_overrides import model_with_field_overrides
from module.config.multi_account_scheduler import copy_week_draw, earliest_account_run
from module.config.utils import (
    convert_to_underscore,
    next_run_from_scheduler,
)
from module.exception import RequestHumanTakeover, TaskEnd
from module.logger import logger
from pydantic import ValidationError
from tasks.Component.MultiAccount.multi_account_config import find_account
from tasks.MultiAccountTaskOrchestration.script_task import ScriptTask as MultiAccountRepeatNewBase
from tasks.Restart.server_update import build_server_update_delay_target, is_server_update_window


class AccountSchedulerTaskBase(MultiAccountRepeatNewBase):
    """账号独立调度型多账号任务的通用执行骨架。"""

    task_name: ClassVar[str]
    multi_account_config_attr: ClassVar[str]
    priority_config_attr: ClassVar[str]
    task_display_names: ClassVar[dict[str, str]]
    inner_task_name: ClassVar[str]
    inner_task_config_attr: ClassVar[str]
    settings_group: ClassVar[str]
    settings_model: ClassVar[type]
    next_run_field: ClassVar[str]
    overview_kind: ClassVar[str]
    action_label: ClassVar[str]
    retry_delay: ClassVar[timedelta] = timedelta(minutes=10)

    def run(self) -> None:
        logger.hr(self._current_task_display_name(), 1)
        self._load_account_plan()
        self._account_scope = getattr(self, "current_account_info", None)
        now = datetime.now()

        if self._defer_for_server_update(now):
            self._refresh_outer_next_run()
            self._publish_overview(None)
            raise TaskEnd(self.task_name)

        pending = self._collect_pending_accounts(now)
        overall_failed = False
        for index, account in pending:
            self._yield_to_higher_priority_task()
            if not self._ready_or_defer(self._prepare_runnable_account(account, log_skip=True)):
                continue
            self.current_account_info = account
            self._publish_overview(self._active_account_event(index, account))
            logger.hr(f"处理账号 {account.character}-{account.svr}", 2)

            switched = self._switch_account(account)
            launch = self._card_account_at_launch(account)
            if not self._ready_or_defer(launch):
                self._publish_overview(None)
                continue
            if not switched:
                overall_failed = True
                self._push_error_notification(
                    account,
                    "切换账号",
                    getattr(self, "_last_switch_error", None),
                )
                self._schedule_account_next_run(account, launch, success=False, start_time=datetime.now())
                self._refresh_outer_next_run()
                self._publish_overview(None)
                continue

            # Inner card tasks call config.save(); scope those writes too.
            previous = getattr(self.config, "_save_selected_fields", None)
            self.config._save_selected_fields = {self.inner_task_config_attr}
            try:
                if self._run_inner_with_retry(account, launch) is False:
                    overall_failed = True
            finally:
                self.config._save_selected_fields = previous
            self._refresh_outer_next_run()
            self._publish_overview(None)

        self._refresh_outer_next_run()
        self._publish_overview(None)
        if overall_failed:
            logger.warning(f"{self._current_task_display_name()}本轮存在失败账号，已分别安排重试")
        raise TaskEnd(self.task_name)

    def _forbidden_target(self, account, now: datetime, *, planning: bool = False) -> datetime | None:
        if account.scheduler.next_run <= now:
            deferred = self._deferred_forbidden_time(account, now)
            if deferred is not None:
                return deferred
        if planning:
            # A future slot inside a window can be moved without waking up for it.
            deferred = self._deferred_forbidden_time(account, account.scheduler.next_run)
            if deferred is not None and deferred > now:
                return deferred
        return None

    def _defer_blocked_accounts(self, blocked, now: datetime, *, planning: bool = False) -> None:
        # Recheck under the file lock so a stale decision cannot overwrite a page edit.
        def defer(root, model):
            for candidate in blocked:
                row = find_account(root, candidate.public_account_identifier)
                row = self._runnable_row(candidate, row, model.multi_account_shared_accounts)
                if row is None or not row.scheduler.enable:
                    continue
                target = self._forbidden_target(row, now, planning=planning)
                if target is not None:
                    self._set_account_next_run(row, target)
                    logger.info("%s-%s 命中禁止%s时段，顺延到 %s", row.character, row.svr, self.action_label, target)
            earliest = earliest_account_run(root, model, "account_scheduler", in_scope=self._is_account_in_scope)
            root.scheduler.next_run = (earliest or datetime.max).replace(microsecond=0)
            return root

        self.config.update_selected_field(self.multi_account_config_attr, defer, with_model=True)

    def _ready_or_defer(self, live) -> bool:
        """实际切号、启动或重试前，按最新账号配置和当前时间决定是否放行。"""
        now = datetime.now()
        if live is None or not live.scheduler.enable or live.scheduler.next_run > now:
            return False
        if self._forbidden_target(live, now) is None:
            return True
        self._defer_blocked_accounts([live], now)
        return False

    def _collect_pending_accounts(self, now: datetime) -> list[tuple[int, Any]]:
        pending, blocked = [], []
        for index, account, live in self._planning_accounts():
            if not live.scheduler.enable:
                continue
            if self._forbidden_target(live, now, planning=True) is not None:
                blocked.append(live)
            elif live.scheduler.next_run <= now:
                pending.append((live.scheduler.priority, live.scheduler.next_run, index, account))
        if blocked:
            self._defer_blocked_accounts(blocked, now, planning=True)
        pending.sort(key=lambda item: item[:3])
        return [(index, account) for _, _, index, account in pending]

    def _card_account_at_launch(self, planned):
        # One post-switch read for the public settings, account settings and guards.
        # Keep the planned row exclusively as the checkpoint target.
        try:
            self.config.reload()
            root = getattr(self.config.model, self.multi_account_config_attr)
            row = find_account(root, planned.public_account_identifier)
            return self._runnable_row(planned, row, self.config.model.multi_account_shared_accounts, log_skip=True)
        except (OSError, ValueError, KeyError) as exc:
            logger.warning("无法读取账号 %s 的启动配置，跳过执行：%s", planned.public_account_identifier, type(exc).__name__)
            return None

    def _run_inner_with_retry(self, account: Any, launch: Any) -> bool | None:
        """执行内层业务任务；失败重启并按统一上限重试。"""
        last_exception: Exception | None = None
        for attempt in range(1, self.task_retry_limit + 1):
            run_config = self._card_run_config(launch)
            public_backup = (copy.deepcopy(getattr(getattr(self.config, self.inner_task_config_attr), self.settings_group))
                             if run_config is self.config else None)
            captured: dict[str, datetime | None] = {"next_run": None}
            started = False
            success = False
            try:
                task_obj = self.create_task_object(
                    self.inner_task_name,
                    config=run_config,
                    device=self.device,
                    current_account_info=account,
                )

                def capture(
                    task=None,
                    finish=False,
                    success=None,
                    server=True,
                    target=None,
                    **kwargs,
                ) -> None:
                    if task is not None and convert_to_underscore(str(task)) != convert_to_underscore(self.inner_task_name):
                        return
                    if isinstance(target, datetime):
                        captured["next_run"] = target
                        return
                    captured["next_run"] = self._calculate_account_next_run(
                        launch,
                        success=success is not False,
                        start_time=datetime.now() if finish else task_obj.start_time,
                    )

                # 内层只计算当前账号下次运行时间，不能写入公共任务 Scheduler。
                task_obj.set_next_run = capture
                # Task initialization (or a retry restart) can itself cross the boundary.
                if not self._ready_or_defer(self._prepare_runnable_account(account, log_skip=True)):
                    return None
                started = True
                task_obj.run()
                success = True
            except TaskEnd:
                success = True
            except RequestHumanTakeover:
                raise
            except Exception as exc:
                self.save_error_log()
                last_exception = exc
                logger.exception(
                    "%s失败（%s-%s），第%s/%s次",
                    self.action_label, account.character, account.svr,
                    attempt, self.task_retry_limit,
                )
            finally:
                if public_backup is not None:
                    # Public-mode card tasks retain their existing public save policy.
                    setattr(getattr(self.config, self.inner_task_config_attr), self.settings_group, public_backup)
                elif started:
                    self._save_card_changes(launch, run_config)

            if success:
                next_time = captured["next_run"] or self._calculate_account_next_run(
                    launch, success=True, start_time=datetime.now()
                )
                deferred = self._deferred_forbidden_time(launch, next_time)
                copy_week_draw(launch.scheduler, account.scheduler)
                self._set_account_next_run(account, deferred or next_time)
                account.last_complete_time = datetime.now()
                logger.info(
                    "%s-%s %s完成，下次运行：%s",
                    account.character, account.svr, self.action_label,
                    getattr(account, self.next_run_field),
                )
                return True
            if not self._after_failed_attempt(account, attempt, self._ready_or_defer):
                return None

        self._schedule_account_next_run(account, launch, success=False, start_time=datetime.now())
        self._push_error_notification(account, self.action_label, last_exception)
        logger.warning(
            "%s-%s %s连续失败，安排在 %s 重试",
            account.character, account.svr, self.action_label,
            getattr(account, self.next_run_field),
        )
        return False

    def _save_card_changes(self, launch, run_config):
        """Hook for inner tasks with account-specific progress; utilize has none."""

    def _card_run_config(self, account: Any):
        """临时套用账号私有配置，并由 Pydantic 统一转换存储格式。"""
        if account.config_mode == "public":
            public = getattr(getattr(self.config, self.inner_task_config_attr), self.settings_group)
            active = account.public_settings(public)
            if active is public:  # Features without per-account public progress retain native saves.
                return self.config
        else:
            overrides = account.private_config.get(self.settings_group, {})
            if not isinstance(overrides, dict):
                raise ValueError(f"账号私有{self.action_label}配置无效：{self.settings_group} 必须是对象")

            # 私有配置来自 JSON/API，TimeDelta 等字段是字符串；不能先 setattr 到
            # 已类型化的模型后再 model_dump，否则序列化器会把字符串当 timedelta 使用。
            try:
                active = model_with_field_overrides(
                    self.settings_model(),
                    overrides,
                    # 兼容历史配置中已经从当前业务模型移除的字段。
                    ignore_unknown=True,
                )
            except (ValidationError, ValueError) as exc:
                raise ValueError(f"账号私有{self.action_label}配置无效：{exc}") from exc
        section = getattr(self.config, self.inner_task_config_attr).model_copy(deep=True)
        setattr(section, self.settings_group, active)
        return AccountRunConfig(self.config, self.inner_task_config_attr, section)

    def _active_forbid_windows(
        self,
        account: Any,
    ) -> list[tuple[Any, Any]]:
        """读取当前账号自行维护的禁止运行时段。"""
        return [
            (period.start, period.end)
            for period in account.forbid_periods
            if period.start != period.end
        ]

    def _deferred_forbidden_time(
        self,
        account: Any,
        reference_time: datetime,
    ) -> datetime | None:
        windows = self._active_forbid_windows(account)
        if not windows:
            return None
        intervals: list[tuple[datetime, datetime]] = []
        for offset in (-1, 0, 1):
            date = reference_time.date() + timedelta(days=offset)
            for start, end in windows:
                start_at = datetime.combine(date, start)
                end_at = datetime.combine(date, end)
                if end <= start:
                    end_at += timedelta(days=1)
                intervals.append((start_at, end_at))
        active = [(start, end) for start, end in intervals if start <= reference_time < end]
        if not active:
            return None
        forbidden_end = max(end for _, end in active)
        while True:
            extended = max(
                (end for start, end in intervals if start <= forbidden_end),
                default=forbidden_end,
            )
            if extended <= forbidden_end:
                break
            forbidden_end = extended
        return forbidden_end + timedelta(minutes=10)

    def _defer_for_server_update(self, now: datetime) -> bool:
        """维护期间顺延当前功能所有即将运行的账号，避免无效切号。"""
        if not is_server_update_window(now):
            return False
        target = build_server_update_delay_target(now)
        delayed = 0
        for account in self.fade_conf.account_list:
            if not self._prepare_runnable_account(account):
                continue
            if account.scheduler.enable and account.scheduler.next_run < target:
                self._set_account_next_run(account, target)
                delayed += 1
        if not delayed:
            return False
        logger.warning("服务器维护期间，已将 %s 个账号的%s时间顺延到 %s", delayed, self.action_label, target)
        self._save_repeat_config()
        return True

    def _refresh_outer_next_run(self) -> None:
        self._refresh_scheduled_queue("account_scheduler")

    def _set_account_next_run(
        self, account: Any, next_run: datetime
    ) -> None:
        next_run = next_run.replace(microsecond=0)
        account.scheduler.next_run = next_run
        setattr(account, self.next_run_field, next_run)

    def _calculate_account_next_run(
        self,
        account: Any,
        *,
        success: bool,
        start_time: datetime,
        target: datetime | None = None,
    ) -> datetime:
        """将 OAS Config.task_delay 规则应用到账号虚拟 Scheduler。"""
        return next_run_from_scheduler(account.scheduler, start_time, success if target is None else None, target=target)

    def _schedule_account_next_run(
        self, account: Any, launch: Any, *, success: bool, start_time: datetime
    ) -> None:
        self._set_account_next_run(
            account,
            self._calculate_account_next_run(
                launch, success=success, start_time=start_time
            ),
        )
        copy_week_draw(launch.scheduler, account.scheduler)

    def _publish_overview(self, active: dict[str, Any] | None) -> None:
        state_queue = getattr(self, "state_queue", None)
        if state_queue is not None:
            state_queue.put({
                "multi_account_overview": {"kind": self.overview_kind, "active": active}
            })
