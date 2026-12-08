import copy
import importlib.util
import re
from hashlib import sha256
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from enum import Enum
from pathlib import Path
from typing import Any, ClassVar

from module.exception import (
    GameNotRunningError,
    GamePageUnknownError,
    GameStuckError,
    GameTooManyClickError,
    RequestHumanTakeover,
    TaskEnd,
)
from module.logger import logger
from module.config.account_task_schedule import AccountTaskScheduleMixin
from pydantic import BaseModel, ValidationError
from module.config.multi_account_task_progress import (
    checkpoint_daily_outcome, daily_task_plan, set_task_local_status, settle_completed_group,
    reconcile_normal_account_completion,
)
from module.config.account_run_config import AccountRunConfig
from module.config.multi_account_scheduler import copy_week_draw, earliest_account_run, resolve_independent_scheduler, save_independent_schedule
from module.config.multi_account_task_source import effective_task_config, uses_private_config
from module.config.utils import convert_to_underscore, next_run_from_scheduler
from tasks.MultiAccountTaskOrchestration.task_name_resolver import TaskNameResolver
from tasks.Restart.server_update import build_server_update_delay_target, is_server_update_window
from tasks.Component.MultiAccount.multi_account_config import find_account
from tasks.Component.MultiAccount.run_checkpoint import save_checkpoint, snapshot
from tasks.Component.MultiAccount.multi_account_priority import MultiAccountPriorityMixin
from tasks.Component.MultiAccount.shared_public_accounts import SharedPublicAccounts
from tasks.Component.SwitchAccount.assets import SwitchAccountAssets
from tasks.Component.SwitchAccount.tree_switch_account import TreeSwitchAccount
from tasks.GameUi.game_ui import GameUi
from tasks.MultiAccountTaskOrchestration.assets import MultiAccountRepeatNewAssets
from tasks.MultiAccountTaskOrchestration.config import (
    MultiAccountTaskOrchestration,
    MultiAccountRepeatNewAccount,
    MultiAccountRepeatNewFixedTimeBatch,
    MultiAccountRepeatNewFixedTimeBatchTask,
    MultiAccountRepeatNewTask,
)


class _GroupFailureNotice(Enum):
    DEFERRED = 'deferred'
    SENT = 'sent'


@dataclass(frozen=True)
class _GroupRerun:
    # In-memory ticket for this pass only. The real failure schedule stays on disk
    # so interruption is safe and a later manual reschedule always wins.
    day: date
    failure_next_run: datetime
    names: tuple[str, ...]
    # The switch can turn on after an earlier member has already reported exhaustion.
    already_notified: frozenset[str]

    def matches(self, batch):
        return (batch is not None and batch.scheduler.enable
                and batch.scheduler.next_run == self.failure_next_run
                and batch.task_progress_time.date() == self.day == datetime.now().date())


class ScriptTask(AccountTaskScheduleMixin, MultiAccountPriorityMixin, GameUi, MultiAccountRepeatNewAssets, SwitchAccountAssets):
    """多账号任务编排的统一执行器。"""

    task_name: ClassVar[str] = "MultiAccountTaskOrchestration"
    multi_account_config_attr: ClassVar[str] = "multi_account_task_orchestration"
    priority_config_attr: ClassVar[str] = "multi_account_repeat_new_config"
    fade_conf: MultiAccountTaskOrchestration = None
    overview_kind: ClassVar[str] = "orchestration"
    queue_mode: ClassVar[str] = "orchestration"
    task_retry_limit: ClassVar[int] = 3
    task_display_names: ClassVar[dict[str, str]] = {
        "MultiAccountTaskOrchestration": "多账号任务编排",
    }

    @staticmethod
    def _active_account_event(index, account, **details) -> dict:
        # Keep the plan index for old clients; it is not a stable identity after a deletion.
        return {"account_index": index + 1, "public_account_identifier": account.public_account_identifier.strip(), **details}

    def _publish_multi_account_overview(
        self,
        kind: str,
        active: dict[str, Any] | None,
    ) -> None:
        """Publishes virtual multi-account execution state over OAS's native queue."""
        self._overview_active = active
        state_queue = getattr(self, "state_queue", None)
        if state_queue is not None:
            state_queue.put({"multi_account_overview": {"kind": kind, "active": active}})

    def run(self):
        logger.hr(self._current_task_display_name(), 1)
        self._load_account_plan()
        self._account_scope = getattr(self, "current_account_info", None)
        # 普通列表和混合版进入账号前统一拦截维护时间，避免切号后才发现停服。
        if self._delay_for_server_update_before_accounts():
            raise TaskEnd(self.task_name)
        if self._has_orchestration_items():
            return self._run_orchestration_items()
        overall_failed = self._run_normal_accounts()
        self.set_next_run(self.task_name, success=not overall_failed)
        raise TaskEnd(self.task_name)

    def _run_normal_accounts(self) -> bool:
        """Run a normal account list without rescheduling the outer OAS task."""
        overall_failed = False

        for account_index, account_info in enumerate(self.fade_conf.account_list):
            self._yield_to_higher_priority_task()
            live = self._prepare_runnable_account(account_info, log_skip=True)
            if live is None:
                continue
            self._publish_multi_account_overview(
                self.overview_kind, self._active_account_event(account_index, account_info)
            )
            logger.hr(f"处理账号 {account_info.character}-{account_info.svr}", 2)
            logger.info("开始处理账号 %s-%s", account_info.character, account_info.svr)

            now = datetime.now()
            completed_task_names, _, task_names = daily_task_plan(live, now=now)
            if not task_names:
                if completed_task_names and (live.last_complete_time.date() != now.date()
                                             or live.failed_task_names or live.unfinished_task_names):
                    self._run_daily_tasks(account_info, account_info, [])
                continue
            if self._skip_by_completion_time(live, now):
                continue

            if not self._prepare_runnable_account(account_info, log_skip=True):
                continue
            if not self._switch_account(account_info):
                overall_failed = True
                logger.warning(
                    "切换到账号 %s-%s 失败",
                    account_info.character,
                    account_info.svr,
                )
                self._push_error_notification(account_info, "切换账号", getattr(self, "_last_switch_error", None))
                continue

            if self._run_daily_tasks(account_info, account_info, task_names) is False:
                overall_failed = True

        # 账号状态已逐项保存，清除活动账号并通知页面重新读取最终状态。
        self._publish_multi_account_overview(self.overview_kind, None)

        if (
            self.fade_conf.multi_account_repeat_new_config.rerun_incomplete_accounts
            and not getattr(self, "_rerun_incomplete_accounts_done", False)
            and (incomplete_accounts := self._get_incomplete_accounts_today())
        ):
            logger.warning(
                "本轮结束后仍有账号今天未完成任务，重新执行一次多账号任务编排: %s",
                ", ".join(incomplete_accounts),
            )
            # 第二次直接复用完整流程，由“今日已执行则跳过”自动跳过已完成账号。
            self._rerun_incomplete_accounts_done = True
            return self._run_normal_accounts()

        return overall_failed

    def _delay_for_server_update_before_accounts(self) -> bool:
        """维护期间不进入账号列表，外层任务延后到维护结束后再统一执行。"""
        now = datetime.now()
        if not is_server_update_window(now):
            return False

        delay_target = build_server_update_delay_target(now)
        logger.warning(
            "%s 当前处于服务器维护时间，跳过本轮账号任务，延后到 %s",
            self._current_task_display_name(),
            delay_target,
        )
        # 此时尚未修改账号进度，直接写外层 scheduler 即可，不记录任务成功。
        self.set_next_run(self.task_name, success=None, server=False, target=delay_target)
        return True

    def _single_task_scheduler(self, entry: MultiAccountRepeatNewTask):
        task_config = getattr(self.config.model, convert_to_underscore(entry.task_name), None)
        return resolve_independent_scheduler(getattr(task_config, "scheduler", None), entry)

    def _enabled_single_tasks(self, account_info: MultiAccountRepeatNewAccount):
        return [
            entry for entry in account_info.task_list
            if entry.task_name
            and (scheduler := self._single_task_scheduler(entry)) is not None
            and scheduler.enable
        ]

    def _has_orchestration_items(self) -> bool:
        """只要配置过任务组或独立单任务，就使用编排模式；未启用项绝不回退为旧普通任务执行。"""
        return any(
            batch.batch_id or batch.task_list
            for account in self.fade_conf.account_list
            for batch in account.fixed_time_batch_list
        ) or any(
            entry.task_name and isinstance(entry.private_config.get("scheduler"), dict)
            for account in self.fade_conf.account_list
            for entry in account.task_list
        )

    @staticmethod
    def _enabled_fixed_time_batches(account_info: MultiAccountRepeatNewAccount) -> list[MultiAccountRepeatNewFixedTimeBatch]:
        return [batch for batch in account_info.fixed_time_batch_list if batch.scheduler.enable and batch.task_names]

    @staticmethod
    def _skip_by_completion_time(owner, now: datetime) -> bool:
        # 手动设置今日完成仍可跳过；今日有失败/中断记录时则按启用清单恢复。
        return owner.last_complete_time.date() == now.date() and (
            owner.task_progress_time.date() != now.date()
            or not (owner.failed_task_names or owner.unfinished_task_names)
        )

    def _fixed_batch_task_names_to_run(self, batch: MultiAccountRepeatNewFixedTimeBatch) -> list[str]:
        now = datetime.now()
        if batch.last_complete_time.date() == now.date() and batch.task_progress_time.date() != now.date():
            return []
        _, _, pending = daily_task_plan(batch, now=now)
        return pending

    @staticmethod
    def _scheduler_next_run(scheduler, *, success: bool) -> datetime:
        """复用 OAS Scheduler 成功/失败后的完整时间计算语义。"""
        return next_run_from_scheduler(scheduler, datetime.now(), success=success)

    def _planning_accounts(self, *, log_skip=True):
        """共用一次账号快照筛选候选项；此快照不用于授权切号或执行。"""
        if not self.fade_conf.account_list:
            return
        try:
            section, library = self._read_account_snapshot()
        except (OSError, ValueError, KeyError) as exc:
            logger.warning("无法读取最新账号配置，跳过本轮排队：%s", type(exc).__name__)
            return
        if section is None:
            return

        # Match find_account/library.find: trim identifiers, keep the first match.
        rows, public_accounts = {}, {}
        for row in section.account_list:
            rows.setdefault(row.public_account_identifier.strip(), row)
        for public in library.account_list:
            public_accounts.setdefault(public.identifier.strip(), public)

        for account_index, account_info in enumerate(self.fade_conf.account_list):
            key = account_info.public_account_identifier.strip()
            live = self._runnable_with_public(account_info, rows.get(key), public_accounts.get(key), log_skip=log_skip)
            if live is not None:
                yield account_index, account_info, live

    def _build_orchestration_plan(self, now: datetime):
        due_plan = []
        for account_index, account_info, _ in self._planning_accounts():
            for item_index, batch in enumerate(self._enabled_fixed_time_batches(account_info)):
                if batch.scheduler.next_run > now:
                    continue
                task_names = self._fixed_batch_task_names_to_run(batch)
                if not task_names:
                    self._settle_due_batch(account_info, batch.batch_id)
                    continue
                due_plan.append((batch.scheduler.priority, batch.scheduler.next_run, account_index, item_index, "group", account_info, batch, task_names))
            for item_index, entry in enumerate(self._enabled_single_tasks(account_info)):
                scheduler = self._single_task_scheduler(entry)
                if scheduler is not None and scheduler.next_run <= now:
                    due_plan.append((scheduler.priority, scheduler.next_run, account_index, item_index, "single", account_info, entry, [entry.task_name]))
        due_plan.sort(key=lambda item: item[:4])
        return due_plan

    def _run_orchestration_items(self):
        """按同一 Scheduler 队列运行任务组与独立单任务。"""
        now = datetime.now()
        if self._delay_for_server_update_before_accounts():
            raise TaskEnd(self.task_name)
        due_plan = self._build_orchestration_plan(now)
        failed_account_ids: set[int] = set()
        current_account_id: int | None = None
        overall_failed = False
        reruns = []
        for plan_index, (_, _, account_index, _, item_type, account_info, item, task_names) in enumerate(due_plan):
            self._yield_to_higher_priority_task()
            account_id = id(account_info)
            if account_id in failed_account_ids:
                continue
            live = self._prepare_runnable_account(account_info, log_skip=True)
            if live is None:
                continue
            if item_type == "single" and self._due_single_scheduler(live, item.task_name) is None:
                continue
            if item_type == "group" and self._due_batch(live, item.batch_id) is None:
                continue
            if current_account_id != account_id:
                self.current_account_info = account_info
                if not self._switch_account(account_info):
                    overall_failed = True
                    self._defer_after_switch_failure(account_info, due_plan[plan_index:])
                    self._push_error_notification(account_info, "切换账号", getattr(self, "_last_switch_error", None))
                    failed_account_ids.add(account_id)
                    current_account_id = None
                    continue
                current_account_id = account_id
                if item_type == "single" and self._due_single_scheduler(
                    self._prepare_runnable_account(account_info, log_skip=True), item.task_name
                ) is None:
                    continue
            payload = self._active_account_event(account_index, account_info)
            if item_type == "group":
                payload["batch_id"] = item.batch_id
            else:
                payload["task_name"] = item.task_name
            self._publish_multi_account_overview(self.overview_kind, payload)
            if item_type == "group":
                result = self._run_daily_tasks(account_info, item, task_names, batch_id=item.batch_id)
            else:
                result = self._run_single_orchestration_task(account_info, item)
            if isinstance(result, _GroupRerun):
                reruns.append((account_index, account_info, item, result))
            elif result is False:
                overall_failed = True
            self._publish_multi_account_overview(self.overview_kind, None)
        if reruns:
            rerun_failed = self._run_group_reruns(reruns, current_account_id, failed_account_ids)
            overall_failed |= rerun_failed
        self._refresh_scheduled_queue(self.queue_mode, success=not overall_failed)
        raise TaskEnd(self.task_name)

    def _run_group_reruns(self, reruns, current_account_id, failed_account_ids):
        """One pass over this run's incomplete groups, never the mixed/single-task queue."""
        failed = False
        for account_index, account, group, ticket in reruns:
            self._yield_to_higher_priority_task()
            if self._delay_for_server_update_before_accounts():
                raise TaskEnd(self.task_name)
            account_id = id(account)
            live = self._prepare_runnable_account(account, for_group_rerun=True)
            batch = self._active_batch(live, group.batch_id) if live is not None else None
            if not ticket.matches(batch) or not set(ticket.names).intersection(self._fixed_batch_task_names_to_run(batch)):
                continue
            if account_id in failed_account_ids:
                failed = True
                self._defer_overdue_rerun(account, group.batch_id, ticket)
                continue
            if account_id != current_account_id:
                self.current_account_info = account
                if not self._switch_account(account):
                    failed = True
                    failed_account_ids.add(account_id)
                    current_account_id = None
                    self._push_error_notification(account, "切换账号", getattr(self, "_last_switch_error", None))
                    self._defer_overdue_rerun(account, group.batch_id, ticket)
                    continue
                current_account_id = account_id
            self._publish_multi_account_overview(self.overview_kind, self._active_account_event(
                account_index, account, batch_id=group.batch_id,
            ))
            logger.info("%s 的顺序组 %s 开始轮末补跑，仅尝试仍未完成的项一次", account.character, group.name)
            result = self._run_daily_tasks(account, group, ticket.names, batch_id=group.batch_id, rerun=ticket)
            failed |= result is False
            self._publish_multi_account_overview(self.overview_kind, None)
        return failed

    def _defer_overdue_rerun(self, account, batch_id, ticket):
        # Normally the first pass already left a future fallback. For a long round
        # or a zero failure interval, don't leave a failed switch due immediately.
        if ticket.failure_next_run > datetime.now():
            return

        def edit(root, model):
            row = find_account(root, account.public_account_identifier)
            group = self._active_batch(row, batch_id) if row is not None else None
            if (self._group_rerun_enabled(root) and ticket.matches(group)
                    and self._runnable_row(account, row, model.multi_account_shared_accounts) is not None
                    and set(ticket.names).intersection(self._fixed_batch_task_names_to_run(group))):
                now = datetime.now().replace(microsecond=0)
                target = self._scheduler_next_run(group.scheduler, success=False)
                group.scheduler.next_run = target if target > now else now + timedelta(minutes=1)
        self._commit_daily(edit)

    def _due_single_scheduler(self, live_account, name, *, now=None):
        if live_account is not None:
            scheduler = self._scheduler_for_link(live_account, name)
            if scheduler is not None and scheduler.enable and scheduler.next_run <= (now or datetime.now()):
                return scheduler
        return None

    def _defer_after_switch_failure(self, account_info, remaining_plan) -> None:
        """只顺延该账号尚未处理、仍然启用且到期的项；保留组内任务检查点。"""
        live = self._prepare_runnable_account(account_info)
        if live is None:
            return
        now = datetime.now()
        for _, _, _, _, kind, account, item, planned in remaining_plan:
            if account is not account_info:
                continue
            if kind == "group":
                batch = self._active_batch(live, item.batch_id)
                if batch is None or batch.scheduler.next_run > now or not set(planned).intersection(batch.task_names):
                    continue
                scheduler = batch.scheduler
            else:
                scheduler = self._due_single_scheduler(live, item.task_name, now=now)
                if scheduler is None:
                    continue
            target = self._scheduler_next_run(scheduler, success=False)
            # 零失败间隔也不能让无法登录的账号持续抢占队列。
            if target <= now:
                target = now.replace(microsecond=0) + timedelta(minutes=1)
            if kind == "group":
                copy_week_draw(scheduler, item.scheduler)
                item.scheduler.next_run = target
            else:
                set_task_local_status(item, "failed", now=now)
                save_independent_schedule(item, target, scheduler)
            logger.warning("切换账号 %s-%s 失败，%s 顺延至 %s", account.character, account.svr,
                           item.name if kind == "group" else item.task_name, target)
        self._save_repeat_config()

    def _run_single_orchestration_task(self, account_info: MultiAccountRepeatNewAccount, entry: MultiAccountRepeatNewTask) -> bool | None:
        set_task_local_status(entry, "running")
        self._save_repeat_config()
        success = self._run_task_with_retry(account_info, entry.task_name, entry, independent=True)
        if success is None:
            entry.status = "pending"
        else:
            set_task_local_status(entry, "completed" if success else "failed")
        if self._task_next_run is not None:
            entry.private_config.setdefault("scheduler", {})["next_run"] = self._task_next_run.isoformat()
        self._save_repeat_config()
        return success

    @staticmethod
    def _active_batch(account, batch_id):
        return next((b for b in account.fixed_time_batch_list
                     if b.batch_id == batch_id and b.scheduler.enable), None)

    @classmethod
    def _due_batch(cls, account, batch_id):
        batch = cls._active_batch(account, batch_id) if account is not None else None
        return batch if batch is not None and batch.scheduler.next_run <= datetime.now() else None

    def _commit_daily(self, edit):
        # Group task runtime deltas and today's checkpoint commit together.
        self._save_repeat_config(refresh=edit)

    def _settle_due_batch(self, account, batch_id):
        def edit(root, model):
            row = find_account(root, account.public_account_identifier)
            if self._runnable_row(account, row, model.multi_account_shared_accounts) is None:
                return
            group = self._due_batch(row, batch_id)
            if group is None:
                return
            now = datetime.now()
            if group.task_progress_time.date() != now.date() and group.last_complete_time.date() == now.date():
                # An explicit completion date without today's itemized checkpoint.
                group.scheduler.next_run = self._scheduler_next_run(group.scheduler, success=True)
            else:
                settle_completed_group(group, now=now)
        self._commit_daily(edit)

    def _run_daily_tasks(self, account, owner, planned, *, batch_id=None, rerun: _GroupRerun | None = None):
        """Commit one outcome and select the next item from the *latest* daily progress."""
        remaining = list(planned)  # Do not unexpectedly start work added mid-run.
        attempted = set()
        already_notified = set()
        outcome = None
        had_failure = False
        while True:
            next_name = final_result = None

            def checkpoint(root, model):
                nonlocal next_name, final_result
                section = self._normal_section(root)
                row = find_account(section, account.public_account_identifier) if section is not None else None
                if row is None:
                    return
                current = row if batch_id is None else next((g for g in row.fixed_time_batch_list
                                                             if g.batch_id == batch_id), None)
                if current is None:
                    return
                active = (self._normal_section(root, for_execution=True) is not None
                          and self._runnable_row(account, row, model.multi_account_shared_accounts) is not None)
                if rerun is not None:
                    # Recheck under the same lock as the checkpoint, including after switching accounts.
                    if rerun.day != datetime.now().date():
                        return
                    active = active and self._group_rerun_enabled(section) and rerun.matches(current)
                elif batch_id is not None:
                    active = active and self._due_batch(row, batch_id) is not None
                if not active and outcome is None:
                    return

                if rerun is not None and outcome is None and not set(remaining).intersection(daily_task_plan(current)[2]):
                    return  # All candidates removed/settled while switching; don't change progress or schedule.
                pending = checkpoint_daily_outcome(current, outcome, self._task_display_name)
                if not active:
                    return  # Keep the finished attempt, not a new completion/next_run.
                if rerun is not None:
                    next_name = next((n for n in pending if n in remaining), None)  # Latest group order.
                else:
                    next_name = next((n for n in remaining if n in pending), None)
                if next_name is not None or not current.task_names:
                    return
                if batch_id is None:
                    reconcile_normal_account_completion(current)
                    final_result = not had_failure
                else:
                    final_result = not pending
                    if final_result:
                        current.last_complete_time = datetime.now()
                    current.scheduler.next_run = self._scheduler_next_run(current.scheduler, success=final_result)
                    if rerun is None and not final_result and self._group_rerun_enabled(section):
                        names = tuple(name for name in pending if name in attempted)
                        if names:
                            final_result = _GroupRerun(current.task_progress_time.date(), current.scheduler.next_run,
                                                       names, frozenset(already_notified))

            self._commit_daily(checkpoint)
            if getattr(self, "_overview_active", None) is not None:
                self._publish_multi_account_overview(self.overview_kind, self._overview_active)
            if next_name is None:
                if isinstance(final_result, _GroupRerun):
                    return final_result
                return False if had_failure else final_result
            remaining.remove(next_name)
            kwargs = {"batch_id": batch_id}
            if rerun is not None:
                kwargs["rerun"] = rerun
            result = self._run_task_with_retry(account, next_name, self._get_task_entry(owner, next_name), **kwargs)
            if isinstance(result, _GroupFailureNotice):
                if result is _GroupFailureNotice.SENT:
                    already_notified.add(next_name)
                result = False  # Notification timing never changes the progress or schedule.
            if result is not None:
                attempted.add(next_name)
            outcome = None if result is None else (next_name, result)
            had_failure |= result is False

    @staticmethod
    def _is_account_completed_today(account_info: MultiAccountRepeatNewAccount) -> bool:
        """根据上次完整完成时间判断账号今天是否已完成。"""
        return account_info.last_complete_time.date() == datetime.now().date()

    def _get_incomplete_accounts_today(self) -> list[str]:
        """返回当前执行范围内今天尚未完整完成任务的有效账号。"""
        return [f"{account.character}-{account.svr}" for _, account, live in self._planning_accounts(log_skip=False)
                if not self._is_account_completed_today(live)]

    def _edit_normal_root(self, edit) -> None:
        # Resolve only existing accounts/tasks in the locked, latest section. Never
        # use fade_conf as the value to write: it belongs to the running plan.
        def apply(root):
            edit(root)
            return root

        self.config.update_selected_field(self.multi_account_config_attr, apply)

    def _normal_section(self, root, *, for_execution=False):
        return root

    def _group_rerun_enabled(self, section):
        # A manual run may start with the outer scheduler off. If it was on when
        # we started, turning the feature off during the round cancels extra work.
        return (section is not None and section.multi_account_repeat_new_config.rerun_incomplete_accounts
                and (section.scheduler.enable or not self.fade_conf.scheduler.enable))

    def _read_account_snapshot(self):
        raw = self.config.model.read_json(self.config.config_name)
        section_type = type(getattr(self.config.model, self.multi_account_config_attr))
        section = self._normal_section(section_type.model_validate(raw[self.multi_account_config_attr]),
                                       for_execution=True)
        return section, SharedPublicAccounts.model_validate(raw.get("multi_account_shared_accounts", {}))

    def _prepare_runnable_account(self, account_info, *, log_skip=False, for_group_rerun=False):
        """Return the current runnable account row; never authorize from the old plan."""
        identifier = account_info.public_account_identifier
        try:
            section, library = self._read_account_snapshot()
            if for_group_rerun and not self._group_rerun_enabled(section):
                return None
            account = find_account(section, identifier) if section is not None else None
        except (OSError, ValueError, KeyError) as exc:
            logger.warning("无法确认账号 %s 的最新开关，跳过执行：%s", identifier, type(exc).__name__)
            return None
        return self._runnable_row(account_info, account, library, log_skip=log_skip)

    def _runnable_row(self, account_info, account, library, *, log_skip=False):
        return self._runnable_with_public(account_info, account, library.find(account_info.public_account_identifier),
                                          log_skip=log_skip)

    def _runnable_with_public(self, account_info, account, public, *, log_skip=False):
        if account is None or not account.enabled or public is None or not public.enabled:
            if log_skip:
                logger.info("账号 %s 已停用或不在当前清单，跳过执行", account_info.public_account_identifier)
            return None
        account_info.sync_public_account(public)
        return account if account_info.is_valid() and self._is_account_in_scope(account_info) else None

    def set_next_run(self, task, finish=False, success=None, server=True, target=None):
        if task != self.task_name:
            return super().set_next_run(task, finish, success, server, target)
        # The native task_delay reloads then saves the entire file. A page toggle
        # between those operations would otherwise be lost even after the last checkpoint.
        start = datetime.now() if finish else self.start_time

        def edit(root):
            root.scheduler.next_run = next_run_from_scheduler(root.scheduler, start, success, server, target)

        self._edit_normal_root(edit)

    def _load_account_plan(self):
        self.fade_conf = getattr(self.config, self.multi_account_config_attr)
        self._last_checkpoint = snapshot(self.fade_conf)

    def _save_repeat_config(self, *, refresh=None) -> None:
        self._last_checkpoint = save_checkpoint(self.config, self.multi_account_config_attr,
                                                self.fade_conf, self._last_checkpoint, refresh)

    def _refresh_scheduled_queue(self, mode, *, success=None):
        # An account may have been enabled/disabled or added since planning.
        # Compute the wake-up time after merging progress, under the same lock.
        def refresh(root, model):
            target = earliest_account_run(root, model, mode, in_scope=self._is_account_in_scope)
            if target is None:
                target = (datetime.max if success is None else next_run_from_scheduler(
                    root.scheduler, self.start_time, success, server=False))
            root.scheduler.next_run = target.replace(microsecond=0)

        self._save_repeat_config(refresh=refresh)

    @staticmethod
    def _task_display_name(task_name: str) -> str:
        """将内部任务名转换为配置中使用的中文任务名。"""
        aliases = TaskNameResolver._build_aliases(task_name)
        return next((name for name in aliases if any('\u4e00' <= char <= '\u9fff' for char in name)), task_name)

    def _current_task_display_name(self) -> str:
        return self.task_display_names.get(self.task_name, self.task_name)

    def _push_error_notification(self, account_info, failed_task: str, exc: Exception | None = None) -> None:
        account_name = f"{account_info.character}-{account_info.svr}"
        error_type = type(exc).__name__ if exc is not None else "切换失败"
        current_task = self._current_task_display_name()
        self.config.notifier.push(
            title=f"{current_task}报错：{account_name}",
            content=(
                f"当前功能：{current_task}\n"
                f"报错账号：{account_name}\n"
                f"报错功能：{failed_task}\n"
                f"报错类型：{error_type}"
            ),
        )

    def _scheduler_for_link(self, account, task_name):
        entry = self._schedule_entry(account, task_name)
        return self._single_task_scheduler(entry) if entry is not None else None

    def _after_failed_attempt(self, account, attempt, still_enabled) -> bool:
        """False means paused, not exhausted. Recheck on both sides of a retry restart."""
        def allowed():
            live = self._prepare_runnable_account(account, log_skip=True)
            return live is not None and still_enabled(live)

        if not allowed():
            return False
        if attempt < self.task_retry_limit:
            self._restart_game()
            return allowed()
        return True

    def _run_task_with_retry(
        self,
        account_info: MultiAccountRepeatNewAccount,
        task_name: str,
        task_entry: MultiAccountRepeatNewTask | MultiAccountRepeatNewFixedTimeBatchTask | None = None,
        *, independent: bool = False, batch_id: str | None = None, rerun: _GroupRerun | None = None,
    ) -> bool | None | _GroupFailureNotice:
        """执行单个任务，含首次最多尝试三次；停用时取消后续重试。"""
        self.current_account_info = account_info
        last_exception: Exception | None = None
        inputs, peers = self._task_inputs_for_launch(account_info, task_name, task_entry, batch_id=batch_id)
        if inputs is None:
            self._task_next_run = None
            return None

        def still_enabled(live):
            if independent:
                return self._due_single_scheduler(live, task_name) is not None
            owner = self._due_batch(live, batch_id) if batch_id is not None else live
            return owner is not None and task_name in daily_task_plan(owner)[2]

        attempt_limit = 1 if rerun is not None else self.task_retry_limit
        for attempt in range(1, attempt_limit + 1):
            if attempt > 1:
                logger.warning(
                    "%s-%s 的任务 %s 失败，重启游戏后重试（第 %s/%s 次）",
                    account_info.character,
                    account_info.svr,
                    task_name,
                    attempt,
                    self.task_retry_limit,
                )

            logger.info(
                "为账号 %s-%s 执行多账号多任务项 %s（第 %s/%s 次）",
                account_info.character,
                account_info.svr,
                task_name,
                attempt,
                attempt_limit,
            )
            # Collections may checkpoint partial progress between attempts; keep
            # that progress without changing the user settings frozen at launch.
            if task_entry is not None:
                inputs.runtime_record = task_entry.runtime_record
            run_config = self._task_run_config(task_name, inputs, private_scheduler=independent)
            run_config.use_peer_settings(peers)
            task_success = False
            try:
                task_obj = self.create_task_object(
                    task_name,
                    config=run_config,
                    device=self.device,
                    current_account_info=account_info,
                )
                if independent:
                    task_success = self._call_account_task(
                        task_obj, task_name, account_info, own_scheduler=run_config.task_settings.scheduler, check_due=attempt == 1,
                    )
                    if task_success is None:
                        return None
                    if task_success:
                        scheduler = run_config.task_settings.scheduler
                        if self._task_next_run is None:
                            self._task_next_run = self._scheduler_next_run(scheduler, success=True)
                        copy_week_draw(scheduler, task_entry.private_config.setdefault("scheduler", {}))
                else:
                    # Ordinary lists and group members keep their original callbacks.
                    value = None
                    try:
                        value = task_obj.run()
                    except TaskEnd:
                        pass
                    task_success = value is not False
                if task_success:
                    logger.info("%s-%s 的任务 %s 执行结束", account_info.character, account_info.svr, task_name)
                    if getattr(task_obj, "_restart_before_next_task", False):
                        self._restart_game()
                    return True
                last_exception = RuntimeError(f"任务 {task_name} 返回失败状态")
            except RequestHumanTakeover:
                raise
            except Exception as exc:
                self.save_error_log()
                last_exception = exc
                logger.exception(
                    "执行%s失败（%s-%s），第 %s/%s 次：%s",
                    task_name,
                    account_info.character,
                    account_info.svr,
                    attempt,
                    attempt_limit,
                    exc,
                )
            finally:
                if task_success or self._persist_partial_runtime_record():
                    self._save_private_runtime_record(task_entry, run_config)

            if rerun is not None:
                logger.warning("%s 的 %s 轮末补跑仍失败，按组调度等待下次执行", account_info.character, task_name)
                if task_name not in rerun.already_notified:
                    self._push_error_notification(account_info, self._task_display_name(task_name), last_exception)
                return False
            if not self._after_failed_attempt(account_info, attempt, still_enabled):
                self._task_next_run = None  # A paused retry has no schedule to commit.
                return None

        task_display_name = self._task_display_name(task_name)
        if batch_id is not None and self._prepare_runnable_account(account_info, for_group_rerun=True) is not None:
            logger.warning("%s-%s 的任务 %s 连续运行 %s 次失败，等待轮末补跑，暂不发送报错通知",
                           account_info.character, account_info.svr, task_display_name, self.task_retry_limit)
            notice = _GroupFailureNotice.DEFERRED
        else:
            logger.error("%s-%s 的任务 %s 连续运行 %s 次失败",
                         account_info.character, account_info.svr, task_display_name, self.task_retry_limit)
            self._push_error_notification(account_info, task_display_name, last_exception)
            notice = _GroupFailureNotice.SENT
        self._restart_game()
        if independent:
            scheduler = self._single_task_scheduler(inputs)
            self._task_next_run = self._scheduler_next_run(scheduler, success=False)
            copy_week_draw(scheduler, task_entry.private_config.setdefault("scheduler", {}))
        return notice if batch_id is not None else False

    def _task_inputs_for_launch(self, account, name, planned, *, batch_id=None):
        """Read user settings from the just-committed start checkpoint, not the queue."""
        # Both the daily checkpoint and an independent task's running checkpoint
        # refresh config.model under the file lock. No extra disk read per task.
        root = getattr(self.config.model, self.multi_account_config_attr)
        section = self._normal_section(root, for_execution=True)
        row = find_account(section, account.public_account_identifier) if section is not None else None
        owner = self._active_batch(row, batch_id) if row is not None and batch_id is not None else row
        live = self._get_task_entry(owner, name) if owner is not None else None
        if live is None:
            return None, {}  # Removed before dispatch; don't fall back to stale inputs.
        # A nested helper (e.g. Pets running Orochi) uses the enclosing list's
        # entry first. Outside that list there must be a unique same-account
        # entry; never borrow another account/collection instance or guess a group.
        peers = {}
        for scope in (row, *getattr(row, 'fixed_time_batch_list', ())):
            if scope is not owner:
                for item in scope.task_list:
                    peers[item.task_name] = item if item.task_name not in peers else None
        peers.update((item.task_name, item) for item in owner.task_list)
        inputs = live.model_copy(update={'runtime_record': planned.runtime_record} if planned is not None else {})
        return inputs, peers

    def _get_task_entry(
        self,
        account_info: MultiAccountRepeatNewAccount,
        task_name: str,
    ) -> MultiAccountRepeatNewTask | None:
        """取得当前账号对应的结构化任务配置。"""
        for entry in account_info.task_list:
            if entry.task_name == task_name:
                return entry
        return None

    @staticmethod
    def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
        """递归套用该账号该任务已经保存的运行记录。"""
        result = copy.deepcopy(base)
        for key, value in override.items():
            if isinstance(value, dict) and isinstance(result.get(key), dict):
                result[key] = ScriptTask._deep_merge(result[key], value)
            else:
                result[key] = copy.deepcopy(value)
        return result

    @classmethod
    def _runtime_diff(cls, before: Any, after: Any, path: tuple[str, ...] = ()) -> Any:
        """保存任务运行中改变的配置字段；公共 scheduler 不属于账号私有记录。"""
        if path == ("scheduler",):
            return None
        if isinstance(before, dict) and isinstance(after, dict):
            diff: dict[str, Any] = {}
            for key, value in after.items():
                changed = cls._runtime_diff(before.get(key), value, path + (str(key),))
                if changed is not None:
                    diff[key] = changed
            return diff or None
        if before != after:
            return copy.deepcopy(after)
        return None

    @staticmethod
    def _has_private_task_overrides(private_config: dict[str, Any]) -> bool:
        """判断私有配置是否包含用户设置，自动记录的 next_run 不算私有覆盖。"""
        for group_name, arguments in private_config.items():
            if not isinstance(arguments, dict):
                continue
            if convert_to_underscore(group_name) == "scheduler" and set(arguments) <= {"next_run"}:
                continue
            return True
        return False

    def _task_run_config(self, task_name, task_entry, *, private_scheduler=False) -> AccountRunConfig:
        task_key = convert_to_underscore(task_name)
        public = getattr(self.config.model, task_key, None)
        if not isinstance(public, BaseModel):
            raise ValueError(f"找不到任务配置：{task_name}")
        try:
            active = (effective_task_config(public, task_entry, private_scheduler=private_scheduler)
                      if task_entry is not None else public.model_copy(deep=True))
        except (ValidationError, ValueError) as exc:
            raise ValueError(f"账号私有配置无效：{task_name}: {exc}") from exc
        source = "私有配置" if task_entry and uses_private_config(task_entry.config_mode) else "公共配置"
        logger.info("为当前账号套用任务 %s 的%s和独立运行记录", self._task_display_name(task_name), source)
        return AccountRunConfig(self.config, task_key, active)

    def _persist_partial_runtime_record(self) -> bool:
        """Ordinary modes retain success-only persistence; collections may opt in."""
        return False

    def _save_private_runtime_record(self, task_entry, run_config: AccountRunConfig) -> dict[str, Any]:
        """只提交本次执行副本中的运行增量，不写回公共任务配置。"""
        if task_entry is None:
            return {}
        changes = self._runtime_diff(run_config.baseline, run_config.task_settings.model_dump()) or {}
        if changes:
            task_entry.runtime_record = self._deep_merge(task_entry.runtime_record, changes)
        return changes

    def _restart_game(self) -> None:
        """重启游戏并等待启动就绪，供任务失败后的恢复流程使用。"""
        logger.info("多账号多任务新：重启游戏以恢复后续执行")
        self.device.app_stop()
        self.device.app_start()
        self.device.wait_app_start_ready()
        # 与单独调度任务一致：进入任务前先走一次正式截图，刷新图片服务帧缓存。
        # 避免启动就绪探测后的页面识别复用重启前已过期的截图帧。
        self.device.screenshot()

    def _is_account_in_scope(self, account_info) -> bool:
        """判断循环任务账号是否属于外层传入的当前账号。"""
        scope = getattr(self, "_account_scope", None)
        if scope is None or account_info is scope:
            return True

        scope_account = getattr(scope, "account", "") or ""
        account_value = getattr(account_info, "account", "") or ""
        if scope_account and account_value:
            return scope_account == account_value

        scope_character = getattr(scope, "character", "") or ""
        scope_svr = getattr(scope, "svr", "") or ""
        if scope_character and scope_svr:
            return (
                account_info.character == scope_character
                and account_info.svr == scope_svr
            )
        if scope_character:
            return account_info.character == scope_character
        return False

    def _switch_account(self, account_info) -> bool:
        """切换到循环任务当前账号。"""
        self._last_switch_error = None
        try:
            return TreeSwitchAccount(
                self.config,
                self.device,
                account_info,
            ).switchAccount()
        except RequestHumanTakeover:
            raise
        except (
            GameNotRunningError,
            GamePageUnknownError,
            GameStuckError,
            GameTooManyClickError,
        ):
            # 切号环境异常交回原生 Restart 流程，不转换为失败并顺延当前账号。
            raise
        except Exception as exc:
            self._last_switch_error = exc
            self.save_error_log()
            logger.exception(
                "切换账号时发生异常（%s-%s）：%s",
                account_info.character,
                account_info.svr,
                exc,
            )
            return False

    @staticmethod
    def _resolve_task_module_path(task_name: str) -> Path:
        """将配置中的内部任务标识解析为实际任务目录，兼容驼峰目录名。"""
        tasks_root = Path.cwd() / "tasks"
        direct_path = tasks_root / task_name / "script_task.py"
        if direct_path.is_file():
            return direct_path

        task_key = convert_to_underscore(task_name)
        candidates = [
            directory / "script_task.py"
            for directory in tasks_root.iterdir()
            if directory.is_dir()
            and convert_to_underscore(directory.name) == task_key
            and (directory / "script_task.py").is_file()
        ]
        if len(candidates) == 1:
            logger.info("内层任务目录解析：%s -> %s", task_name, candidates[0].parent.name)
            return candidates[0]
        if len(candidates) > 1:
            raise ImportError(
                f"任务 {task_name} 对应多个目录：{', '.join(str(path.parent) for path in candidates)}"
            )
        raise ImportError(f"找不到任务 {task_name} 的 script_task.py")

    def create_task_object(self, task_name: str, **kwargs):
        """加载任务，并把当前循环账号传给多账号任务。"""
        current_account_info = kwargs.pop("current_account_info", None)
        module_path = self._resolve_task_module_path(task_name)
        module_name = f"multi_account_repeat_inner_{convert_to_underscore(task_name)}"
        spec = importlib.util.spec_from_file_location(module_name, module_path)
        if spec is None or spec.loader is None:
            raise ImportError(f"无法加载任务：{module_path}")

        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        task_obj = module.ScriptTask(**kwargs)
        if current_account_info is not None:
            # 只传递当前账号，不设置 current_account_index，避免内层任务把
            # 外层循环账号下标误认为是自己的配置下标。
            task_obj.current_account_info = current_account_info
        return task_obj

