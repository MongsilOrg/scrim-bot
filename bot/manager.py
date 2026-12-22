from typing import Optional, TYPE_CHECKING

from bot.client import ScrimBot

if TYPE_CHECKING:
    from models.schedule_manager import ScheduleManager
    from models.team_data_manager import TeamDataManager
    from models.team_processor import TeamProcessor
    from models.warning_manager import WarningManager


class BotManager:
    _instance: Optional["BotManager"] = None

    def __init__(self):
        self._client: Optional[ScrimBot] = None
        self._team_data_manager: Optional["TeamDataManager"] = None
        self._team_processor: Optional["TeamProcessor"] = None
        self._warning_manager: Optional["WarningManager"] = None
        self._schedule_manager: Optional["ScheduleManager"] = None

    @classmethod
    def get_instance(cls) -> "BotManager":
        if cls._instance is None:
            cls._instance = cls()
        return cls._instance

    def set_client(self, client: ScrimBot) -> None:
        self._client = client

    def get_client(self) -> Optional[ScrimBot]:
        return self._client

    def get_team_data_manager(self) -> "TeamDataManager":
        if self._team_data_manager is None:
            from models.team_data_manager import TeamDataManager

            self._team_data_manager = TeamDataManager(self._client)
        return self._team_data_manager

    async def reset_team_data_manager(self) -> "TeamDataManager":
        """인스턴스를 교체하면 위임 모듈이 보관한 참조가 끊김."""
        manager = self.get_team_data_manager()
        await manager.reset_team_data()
        if self._team_processor:
            self._team_processor.group_image_cache.clear()
        return manager

    def get_schedule_manager(self) -> "ScheduleManager":
        if self._schedule_manager is None:
            from models.schedule_manager import ScheduleManager

            self._schedule_manager = ScheduleManager()
            self._schedule_manager.load_backup()
        return self._schedule_manager

    def get_warning_manager(self):
        if self._warning_manager is None:
            from models.warning_manager import WarningManager

            self._warning_manager = WarningManager()
        return self._warning_manager

    def get_team_processor(self) -> "TeamProcessor":
        if self._team_processor is None:
            from models.team_processor import TeamProcessor

            self._team_processor = TeamProcessor(self._client, self.get_team_data_manager())
        return self._team_processor

