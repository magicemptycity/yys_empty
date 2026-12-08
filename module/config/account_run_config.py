"""A disposable Config for an account subtask; only the outer runner owns persistence."""
from pydantic import BaseModel, PrivateAttr

from module.config.config import Config
from module.config.config_model import ConfigModel
from module.config.multi_account_task_source import effective_task_config


class _RunModel(ConfigModel):
    # Keep normal model/attribute access for legacy helpers, without copying every
    # configured account. Detach other sections only if a helper actually uses them.
    _shared: set[str] = PrivateAttr(default_factory=set)
    _peers: dict = PrivateAttr(default_factory=dict)

    def __getattribute__(self, name):
        value = super().__getattribute__(name)
        if isinstance(value, BaseModel) and name in self._shared:
            entry = self._peers.get(name)
            value = (value.model_copy(deep=True) if entry is None else effective_task_config(
                value, entry, private_scheduler=isinstance(entry.private_config.get("scheduler"), dict)))
            BaseModel.__setattr__(self, name, value)
            self._shared.remove(name)
        return value

    # ConfigModel normally autosaves even a top-level attribute assignment.
    __setattr__ = BaseModel.__setattr__

    def save(self):
        pass

    @staticmethod
    def write_json(config_name, data):
        raise RuntimeError("An account run cannot write a public config file")


class AccountRunConfig(Config):
    """Inner saves/reloads stay local. The public Config is never given private settings."""

    def __init__(self, public, key: str, active: BaseModel):
        self._public = public
        self.config_name = getattr(public, 'config_name', None)
        self.task = getattr(public, 'task', None)
        self.pending_task = getattr(public, 'pending_task', [])
        self.waiting_task = getattr(public, 'waiting_task', [])
        self.scheduler_update_dt = getattr(public, 'scheduler_update_dt', None)
        fields = dict(vars(public.model))
        fields[key] = active
        self.model = _RunModel.model_construct(**fields)
        self.model._shared = fields.keys() - {key}
        self._key = key
        self.baseline = active.model_dump()

    def use_peer_settings(self, peers):
        # Only consulted when a helper actually reads another task. Neither its
        # settings nor any temporary changes enter the running task's checkpoint.
        self.model._peers = peers

    @property
    def task_settings(self):
        return getattr(self.model, self._key)

    def save(self):
        # Runtime changes remain in task_settings until the runner's normal checkpoint.
        pass

    def reload(self):
        # Config.task_delay reloads before calculating; don't discard the account view.
        pass

    def save_selected_fields(self, values=None, *fields):
        for key, value in (values or {}).items():
            current = getattr(self.model, key)
            if isinstance(current, BaseModel) and isinstance(value, dict):
                value = type(current).model_validate(value)
            setattr(self.model, key, value)

    def update_selected_fields(self, updater):
        self.save_selected_fields(updater(self.model))

    def update_scheduler(self):
        # Priority checks concern the real public queue, not this task's virtual policy.
        self._public.update_scheduler()
        self.pending_task = self._public.pending_task
        self.waiting_task = self._public.waiting_task
        self.scheduler_update_dt = self._public.scheduler_update_dt

    def apply_weekly_schedule_today(self, *args, **kwargs):
        return self._public.apply_weekly_schedule_today(*args, **kwargs)
