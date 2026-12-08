"""Optimistic account edits. Reads/validation and websocket I/O never hold the file lock."""
from module.server.multi_account_account_write_service import refresh_account_queue
from module.server.multi_account_identity import conflict, validate_refs
from tasks.MultiAccountRepeatNewCollection.service import next_instance_run, sync_collection_schedule


class AccountSectionEdit:
    def __init__(self, config, feature, instance_id=None):
        self.config, self.feature, self.instance_id = config, feature, instance_id
        self.section = self._section(getattr(config.model, feature.key))
        validate_refs(self.section)
        self.before = self.section.model_copy(deep=True)

    def _section(self, root):
        if self.instance_id is None:
            return root
        instance = root.find_instance(self.instance_id)
        if instance is None:
            raise conflict()
        return instance.normal

    def save(self, candidate):
        before = self.before
        def apply(root, model):
            section = self._section(root)
            validate_refs(section)
            def rows(value):
                result = {}
                for row in value.account_list:
                    key = row.public_account_identifier.strip()
                    if not key:
                        continue
                    if key in result:
                        raise conflict()
                    result[key] = row
                return result
            old, new, live = rows(before), rows(candidate), rows(section)
            # Deletion has its own identity-addressed transaction. Never resurrect a stale row.
            if old.keys() - new.keys():
                raise conflict()
            for key, row in new.items():
                if key not in old:
                    public = model.multi_account_shared_accounts.find(key)
                    if key in live or public is None:
                        raise conflict()
                    row.sync_public_account(public)
                    section.account_list.append(row)
                elif old[key] != row:
                    if key not in live:
                        raise conflict()
                    self._merge_fields(old[key], row, live[key])
            schedule_changed = self.instance_id is not None and (
                before.scheduler.enable != candidate.scheduler.enable or before.scheduler.next_run != candidate.scheduler.next_run
            )
            previous_run = next_instance_run(root) if schedule_changed else None
            self._merge_fields(before, candidate, section, skip={'account_list'})
            if schedule_changed:
                sync_collection_schedule(root, previous_run=previous_run)
            elif self.instance_id is None:
                refresh_account_queue(section, model, self.feature)
            return root
        self.config.update_selected_field(self.feature.key, apply, with_model=True)

    @staticmethod
    def _merge_fields(before, changed, live, skip=()):
        # A task list or Scheduler is one editing unit: reject a concurrent edit to it
        # rather than replacing a runner's new checkpoint or guessing how to merge it.
        for key in type(before).model_fields:
            if key in skip:
                continue
            previous, new = getattr(before, key), getattr(changed, key)
            if previous != new:
                if getattr(live, key) != previous:
                    raise conflict()
                setattr(live, key, new)
