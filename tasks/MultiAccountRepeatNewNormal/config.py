from tasks.MultiAccountTaskOrchestration.config import MultiAccountTaskOrchestration


class MultiAccountRepeatNewNormal(MultiAccountTaskOrchestration):
    """多账号多任务新普通的独立配置。"""

    def find_account(self, identifier: str):
        return next((a for a in self.account_list if a.public_account_identifier.strip() == identifier.strip()), None)
