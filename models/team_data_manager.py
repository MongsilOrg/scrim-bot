import asyncio
import os
from datetime import datetime
from typing import Callable, Dict, Iterable, List, Optional, Tuple

import discord

from bot.manager import BotManager
from config.logging_config import get_logger
from config.settings import settings
from services import labs_logs
from utils.helpers import build_member_lookup, effective_scrim_date, get_current_kst_time
from utils.validators import member_name_keys, normalize_nickname_for_comparison, normalize_team_name

from .team_data import TeamData
from .warning_manager import MASTERS_NOT_DEDUCTED
from .team_backup import TeamBackup
from .scrim_orchestrator import ScrimOrchestrator
from .mmr_updater import MmrUpdater

logger = get_logger('team_data_manager')


NEXT_OPEN_NOTICE = f"다음 스크림 신청은 {settings.NEXT_SCRIM_OPEN_HOUR}시에 열립니다."
DEADLINE_PASSED_MSG = (
    f"{settings.TEAM_REGISTRATION_DEADLINE_HOUR}시에 신청과 수정이 마감되었습니다.\n{NEXT_OPEN_NOTICE}"
)
ASSIGNMENT_CLOSED_MSG = f"조편성이 끝나 신청과 수정이 마감되었습니다.\n{NEXT_OPEN_NOTICE}"

PHASE_OPEN = 'open'
PHASE_CLOSED = 'closed'
PHASE_ASSIGNED = 'assigned'
PHASE_CANCELLED = 'cancelled'

# 스크림 대시보드 갱신 요청, 등록은 commands.scrim 몫
_dashboard_refresh_hook: Optional[Callable[[], None]] = None


def set_dashboard_refresh_hook(hook: Optional[Callable[[], None]]) -> None:
    global _dashboard_refresh_hook
    _dashboard_refresh_hook = hook


WEEKDAY_NAMES = ('월요일', '화요일', '수요일', '목요일', '금요일', '토요일', '일요일')


def format_korean_date(value: Optional[str]) -> str:
    """'2026-10-06'을 '10월 6일 화요일'로, 형식이 다르면 그대로."""
    try:
        parsed = datetime.strptime(value or '', '%Y-%m-%d')
    except ValueError:
        return value or ''
    return f"{parsed.month}월 {parsed.day}일 {WEEKDAY_NAMES[parsed.weekday()]}"


class TeamDataManager:
    BACKUP_FILE = os.getenv('TEAM_BACKUP_PATH', 'data/teams_backup.json')

    def __init__(self, client=None):
        self.client = client
        self._teams_lock = asyncio.Lock()
        self.teams: Dict[str, TeamData] = {}
        self.team_by_member: Dict[str, str] = {}
        self.scrim_day: Optional[int] = None
        self.scrim_month: Optional[int] = None
        self.auto_assignment_task: Optional[asyncio.Task] = None
        self.mmr_update_task: Optional[asyncio.Task] = None
        self.last_auto_assignment: Optional[datetime] = None
        self.is_team_assignment_started: bool = False
        self.mmr_message: Optional[discord.Message] = None
        self.mmr_message_id: Optional[int] = None
        self.cancel_message_id: Optional[int] = None
        self.scrim_channel_id: Optional[int] = None
        self._pending_tasks: set = set()
        self._kept_tasks: set = set()
        self.groups: Optional[List[List[Tuple[str, TeamData, float]]]] = None
        self.group_message_ids: Dict[str, int] = {}
        self.group_message_texts: Dict[str, str] = {}
        self.dashboard_message_id: Optional[int] = None
        self.unverified_teams: set = set()
        self.is_maintenance: bool = False
        self._last_success_time: str = ""
        self._selected_weathers: Dict[str, List[str]] = {}
        self._mmr_dirty: bool = True

        self._backup = TeamBackup(self)
        self._orchestrator = ScrimOrchestrator(self)
        self._mmr_updater = MmrUpdater(self)

    def save_backup(self) -> None:
        self._backup.save()

    def request_dashboard_refresh(self) -> None:
        hook = _dashboard_refresh_hook
        if hook is None:
            return
        try:
            hook()
        except Exception as e:
            logger.warning(f"[팀데이터] 대시보드 갱신 요청 실패: {e}")

    def registration_phase(self, current_time: Optional[datetime] = None) -> str:
        """조편성 완료와 팀 부족 취소는 둘 다 last_auto_assignment를 남기고 조 저장 여부만 다름."""
        if current_time is None:
            current_time = get_current_kst_time()
        last = self.last_auto_assignment
        if (self.is_scrim_date_today(current_time)
                and last and last.date() == current_time.date()):
            return PHASE_ASSIGNED if self.groups is not None else PHASE_CANCELLED
        is_open, _ = self.check_team_time_rules(current_time)
        return PHASE_OPEN if is_open else PHASE_CLOSED

    def load_backup(self) -> bool:
        return self._backup.load()

    def should_restore_backup(self) -> bool:
        return self._backup.should_restore()

    def clear_backup(self) -> None:
        self._backup.clear()

    async def check_and_auto_assign(self) -> None:
        await self._orchestrator.check_and_auto_assign()

    def assignment_needs_rerun(self) -> bool:
        return self._orchestrator.needs_rerun()

    def rerun_team_assignment(self):
        return self._orchestrator.rerun_team_assignment()

    async def start_team_assignment(self) -> None:
        await self._orchestrator.start_team_assignment()

    async def execute_auto_assignment(self) -> None:
        await self._orchestrator.execute_auto_assignment()

    async def restore_group_roster_views(self, client) -> None:
        await self._orchestrator.restore_group_roster_views(client)

    def resume_labs_link(self) -> None:
        self._orchestrator.resume_labs_link()

    async def update_mmr_message(self, channel: discord.TextChannel, mmr_fail_count: int = 0) -> None:
        await self._mmr_updater.update_mmr_message(channel, mmr_fail_count)

    async def mmr_update_loop(self) -> None:
        await self._mmr_updater.mmr_update_loop()

    async def update_all_team_mmr(self, force: bool = False) -> Tuple[int, int]:
        return await self._mmr_updater.update_all_team_mmr(force=force)

    def mark_mmr_success(self) -> None:
        self._last_success_time = get_current_kst_time().strftime('%H:%M')

    def resolve_mmr_channel(self) -> Optional[discord.abc.Messageable]:
        if self.mmr_message and self.mmr_message.channel:
            return self.mmr_message.channel
        if self.scrim_channel_id and self.client:
            return self.client.get_channel(self.scrim_channel_id)
        return None

    def mark_unverified(self, team_name: str) -> None:
        if team_name in self.unverified_teams:
            return
        self.unverified_teams.add(team_name)
        self._mmr_dirty = True
        self.save_backup()

    def clear_unverified(self, team_name: str) -> None:
        if team_name not in self.unverified_teams:
            return
        self.unverified_teams.discard(team_name)
        self._mmr_dirty = True
        self.save_backup()

    def _update_member_index(self, team_name: str, team: TeamData) -> None:
        self._remove_member_index(team_name, team)
        self._add_member_index(team_name, team)

    def _remove_member_index(self, team_name: str, team: TeamData) -> None:
        for member in team.all_members:
            key = normalize_nickname_for_comparison(member)
            if self.team_by_member.get(key) == team_name:
                self.team_by_member.pop(key, None)

    def _add_member_index(self, team_name: str, team: TeamData) -> None:
        for member in team.all_members:
            key = normalize_nickname_for_comparison(member)
            self.team_by_member[key] = team_name

    async def reset_team_data(self) -> None:
        try:
            logger.debug("[팀데이터] 초기화 시작")

            await self._cancel_task_and_wait(self.auto_assignment_task, "auto_assignment_task")
            await self._cancel_task_and_wait(self.mmr_update_task, "mmr_update_task")

            for task in self._pending_tasks:
                if not task.done():
                    task.cancel()
            self._pending_tasks.clear()

            self.teams.clear()
            self.team_by_member.clear()
            self.last_auto_assignment = None

            self.auto_assignment_task = None
            self.mmr_update_task = None

            self.mmr_message = None
            self.mmr_message_id = None
            self.cancel_message_id = None
            self.is_team_assignment_started = False
            self.scrim_channel_id = None
            self.scrim_day = None
            self.scrim_month = None
            self.groups = None
            self.group_message_ids = {}
            self.group_message_texts = {}
            self.dashboard_message_id = None
            self.unverified_teams.clear()
            self.is_maintenance = False
            self._last_success_time = ""
            self._selected_weathers.clear()
            self._mmr_dirty = True

            self.clear_backup()
            self.log_state_snapshot(prefix="초기화")
            logger.info("[팀데이터] 초기화 완료")
        except Exception as e:
            logger.error(f"[팀데이터] 초기화 실패: {e}", exc_info=True)

    async def initialize_new_scrim(self, scrim_day: int, scrim_month: int, scrim_channel_id: int) -> None:
        self.scrim_day = scrim_day
        self.scrim_month = scrim_month
        self.scrim_channel_id = scrim_channel_id
        self.save_backup()
        self.log_state_snapshot(prefix="새스크림설정")

    def start_background_tasks(self) -> None:
        if not (self.auto_assignment_task and not self.auto_assignment_task.done()):
            self.auto_assignment_task = asyncio.create_task(self.check_and_auto_assign())
        if not (self.mmr_update_task and not self.mmr_update_task.done()):
            self.mmr_update_task = asyncio.create_task(self.mmr_update_loop())

    def spawn_task(self, coro, *, keep: bool = False) -> asyncio.Task:
        """keep이면 다음 스크림으로 넘어갈 때 취소하지 않음"""
        task = asyncio.create_task(coro)
        (self._kept_tasks if keep else self._pending_tasks).add(task)
        task.add_done_callback(self._on_task_done)
        return task

    def _on_task_done(self, task: asyncio.Task) -> None:
        self._pending_tasks.discard(task)
        self._kept_tasks.discard(task)
        if not task.cancelled() and task.exception() is not None:
            logger.error("[팀데이터] 백그라운드 태스크 실패", exc_info=task.exception())

    async def _cancel_task_and_wait(self, task: Optional[asyncio.Task], label: str, timeout: float = 10.0) -> None:
        if not task:
            return

        if task.done():
            logger.debug(f"{label}: 태스크가 이미 완료됨")
            return

        try:
            task.cancel()
            logger.info(f"{label}: 태스크 취소 요청됨, 종료 대기 중")

            try:
                await asyncio.wait_for(task, timeout=timeout)
            except asyncio.CancelledError:
                logger.info(f"{label}: 태스크 취소 완료")
            except asyncio.TimeoutError:
                logger.warning(f"{label}: 태스크 취소 타임아웃 ({timeout}초), 강제 종료 시도")
                if not task.done():
                    task.cancel()
                    try:
                        await asyncio.wait_for(task, timeout=2.0)
                    except (asyncio.CancelledError, asyncio.TimeoutError):
                        pass
            except Exception as e:
                logger.warning(f"{label}: 태스크 종료 중 예외 발생: {e}")

            if not task.done():
                logger.warning(f"{label}: 태스크가 완전히 종료되지 않았지만 계속 진행합니다.")
        except Exception as exc:
            logger.warning(f"{label}: 태스크 취소 중 예외 무시: {exc}")

    def check_team_time_rules(self, current_time: datetime, *, is_edit: bool = False) -> Tuple[bool, str]:
        """신청과 수정은 같은 마감을 따름. is_edit는 호출부 호환용."""
        if self.is_team_assignment_started:
            return False, ASSIGNMENT_CLOSED_MSG

        if not self.is_scrim_date_today(current_time):
            return True, ""

        if current_time.hour < settings.TEAM_REGISTRATION_DEADLINE_HOUR:
            return True, ""

        return False, DEADLINE_PASSED_MSG

    async def check_member_restrictions(
        self,
        current_time: datetime,
        new_team: Optional[TeamData] = None,
        previous_members: Optional[List[str]] = None,
    ) -> Tuple[bool, str]:
        member_names = list(new_team.all_members) if new_team else []
        if previous_members is not None:
            known = {normalize_nickname_for_comparison(name) for name in previous_members}
            member_names = [
                name for name in member_names
                if normalize_nickname_for_comparison(name) not in known
            ]
        blocked = await self.find_restricted_members(current_time, member_names)
        if not blocked:
            return True, ""
        lines = [f"**{member}**: {until}까지" for member, until in blocked]
        return False, (
            "경고로 참가가 제한된 닉네임이 있습니다.\n"
            + "\n".join(lines)
            + f"\n{MASTERS_NOT_DEDUCTED}"
            + "\n제한된 닉네임을 빼고 다시 입력해주세요."
        )

    async def find_restricted_members(
        self, current_time: datetime, member_names: List[str]
    ) -> List[Tuple[str, str]]:
        """반환: 닉네임과 제한 해제일 문구. 판정 기준은 신청 중인 스크림 날짜."""
        member_names = list(dict.fromkeys(member_names))
        if not member_names:
            return []
        warning_manager = BotManager.get_instance().get_warning_manager()

        # 22시 이후 신청은 다음 날 스크림이라 오늘까지인 제한은 적용하지 않음
        check_time = datetime.combine(effective_scrim_date(current_time), current_time.timetz())

        # 닉네임만으로 검사하면 개명으로 우회 가능
        client = self.client
        guild = client.get_guild(settings.GUILD_ID) if client else None
        member_map = build_member_lookup(guild)

        found = []
        for member in member_names:
            resolved = member_map.get(normalize_nickname_for_comparison(member))
            target_id = str(resolved.id) if resolved else None
            restricted, restricted_until = warning_manager.is_restricted(
                target_id, member, check_time
            )
            if restricted:
                found.append((member, format_korean_date(restricted_until)))
        return found

    def _should_check_auto_assign(self) -> bool:
        current_time = get_current_kst_time()

        if not self.is_scrim_date_today(current_time):
            return False

        if (self.last_auto_assignment and
            self.last_auto_assignment.date() == current_time.date()):
            return False

        return True

    def is_scrim_date_today(self, current_time: Optional[datetime] = None) -> bool:
        if not self.scrim_day or not self.scrim_month:
            return False
        if current_time is None:
            current_time = get_current_kst_time()
        return (
            current_time.day == self.scrim_day
            and current_time.month == self.scrim_month
        )

    def log_state_snapshot(self, prefix: str = "상태") -> None:
        try:
            auto_alive = bool(self.auto_assignment_task and not self.auto_assignment_task.done())
            mmr_alive = bool(self.mmr_update_task and not self.mmr_update_task.done())
            logger.debug(
                f"[{prefix}] teams={len(self.teams)}, scrim_date={self.scrim_month}/{self.scrim_day}, "
                f"scrim_channel={self.scrim_channel_id}, auto_task_alive={auto_alive}, mmr_task_alive={mmr_alive}"
            )
        except Exception as exc:
            logger.warning(f"[팀데이터] 상태 스냅샷 로깅 실패: {exc}")

    def log_action(self, action_type: str, user: discord.abc.User, team_name: str, *,
                   players: Iterable[str] = (), staff: Iterable[str] = (), change: str = '',
                   applicant_id: Optional[object] = None) -> None:
        """팀 신청, 수정, 취소를 Labs 운영 화면의 기록에 남김"""
        try:
            labs_logs.record(action_type, user, team_name, players=players, staff=staff, change=change, applicant_id=applicant_id)
            self.spawn_task(labs_logs.flush(), keep=True)
        except Exception as e:
            logger.error(f"[팀데이터] 기록 저장 실패: {e}", exc_info=True)

    async def add_team(
        self,
        team_name: str,
        team_data: TeamData,
        user: discord.Member
    ) -> Tuple[bool, str]:
        """반환: 성공 여부, 실패 사유 또는 빈 문자열."""
        try:
            team = team_data
            if team.name != team_name:
                team.name = team_name

            async with self._teams_lock:
                # 파이프라인 검증은 잠금 밖, 동시 신청이 같은 선수를 두 팀에 넣을 수 있음
                is_allowed, reason = self.check_team_time_rules(get_current_kst_time())
                if not is_allowed:
                    return False, reason
                is_unique, reason = self.check_duplicate_with_bot_teams(team_name, team.all_members)
                if not is_unique:
                    return False, reason

                team.user_id = str(user.id)
                self.teams[team_name] = team

                self._update_member_index(team_name, team)
                self._mmr_dirty = True

            self.save_backup()
            self.request_dashboard_refresh()
            return True, ""

        except Exception as e:
            logger.error(f"[팀데이터] 팀 추가 실패: {e}", exc_info=True)
            return False, "팀 신청 중 오류가 발생했습니다.\n잠시 후 다시 시도해주세요."

    async def remove_team(self, team_name: str) -> Tuple[bool, str]:
        """반환: 성공 여부, 실패 사유 또는 빈 문자열."""
        try:
            async with self._teams_lock:
                if team_name not in self.teams:
                    return False, "이미 취소된 팀입니다."

                team = self.teams[team_name]

                self._remove_member_index(team_name, team)

                del self.teams[team_name]
                self._mmr_dirty = True

            self.clear_unverified(team_name)
            self.save_backup()
            self.request_dashboard_refresh()
            return True, ""

        except Exception as e:
            logger.error(f"[팀데이터] 팀 제거 실패: {e}", exc_info=True)
            return False, "팀 취소 중 오류가 발생했습니다.\n잠시 후 다시 시도해주세요."

    def find_user_team(self, user_id: str, member: Optional[discord.Member] = None) -> Optional[str]:
        for team_name, team_data in self.teams.items():
            if team_data.user_id == user_id:
                return team_name
        if member is not None:
            for name_key in member_name_keys(member):
                team_name = self.team_by_member.get(name_key)
                if team_name:
                    return team_name
        return None

    def get_team_data(self, team_name: str) -> Optional[TeamData]:
        return self.teams.get(team_name)

    def get_all_teams(self) -> Dict[str, TeamData]:
        return self.teams.copy()

    def get_team_mmr(self, team_name: str) -> Optional[float]:
        team = self.teams.get(team_name)
        return team.mmr if team else None

    async def set_team_mmr(self, team_name: str, mmr: float) -> None:
        async with self._teams_lock:
            team = self.teams.get(team_name)
            if team:
                if team.mmr != mmr:
                    self._mmr_dirty = True
                team.mmr = mmr
                team.mmr_updated_at = get_current_kst_time()


    def is_reserve(self, team_name: str) -> bool:
        """조편성 뒤 어느 조에도 들지 못한 신청팀."""
        if not self.groups or team_name not in self.teams:
            return False
        key = normalize_team_name(team_name)
        return all(normalize_team_name(name) != key for group in self.groups for name, _, _ in group)

    def reserve_teams(self) -> List[TeamData]:
        return sorted(
            (team for name, team in self.teams.items() if self.is_reserve(name)),
            key=lambda team: -team.mmr,
        )

    def find_reserve(self, team_name: str) -> Optional[TeamData]:
        key = normalize_team_name(team_name)
        return next(
            (team for name, team in self.teams.items() if normalize_team_name(name) == key and self.is_reserve(name)),
            None,
        )

    async def replace_team(
        self,
        old_team_name: str,
        new_team: TeamData,
        new_mmr: float,
        *,
        enforce_rules: bool = True,
    ) -> Tuple[bool, str]:
        """반환: 성공 여부, 실패 사유. 조편성 뒤 관리자 로스터 변경은 enforce_rules=False."""
        async with self._teams_lock:
            if old_team_name not in self.teams:
                # 검증과 저장 사이에 취소된 팀, 여기서 추가하면 부활
                logger.warning(f"[팀데이터] 교체 대상 팀 없음 - 교체 중단: {old_team_name}")
                return False, f"**{old_team_name}** 팀을 찾지 못했습니다.\n이미 취소되었을 수 있습니다."

            if enforce_rules:
                is_allowed, reason = self.check_team_time_rules(get_current_kst_time(), is_edit=True)
                if not is_allowed:
                    return False, reason
                is_unique, reason = self.check_duplicate_with_bot_teams(
                    new_team.name, new_team.all_members, exclude_team=old_team_name
                )
                if not is_unique:
                    logger.info(f"[팀데이터] 교체 거부 - 중복: {new_team.name}")
                    return False, reason

            new_key = normalize_team_name(new_team.name)
            clash = next(
                (name for name in self.teams if name != old_team_name and normalize_team_name(name) == new_key),
                None,
            )
            # 조편성 뒤 취소팀 자리에 예비팀을 넣는 로스터 변경은 예비팀 신청을 그 자리로 옮김
            reserve = clash if clash and not enforce_rules and self.is_reserve(clash) else None
            if clash and not reserve:
                logger.info(f"[팀데이터] 교체 거부 - 이미 있는 팀명: {new_team.name}")
                return False, f"이미 신청된 팀명입니다: **{new_team.name}**\n다른 팀명을 입력해주세요."

            old_team = self.teams[old_team_name]
            self._remove_member_index(old_team_name, old_team)
            del self.teams[old_team_name]
            if reserve:
                logger.info(f"[팀데이터] 예비팀 교체 - {old_team_name} 자리에 {reserve}")
                self._remove_member_index(reserve, self.teams[reserve])
                del self.teams[reserve]
                self.unverified_teams.discard(old_team_name)

            self.teams[new_team.name] = new_team
            new_team.mmr = new_mmr
            self._add_member_index(new_team.name, new_team)
            self._mmr_dirty = True
        self.save_backup()
        if enforce_rules:
            self.request_dashboard_refresh()
        return True, ""

    def check_duplicate_with_bot_teams(self, team_name: str, team_members: List[str], exclude_team: str = None) -> Tuple[bool, str]:
        try:
            normalized_new_team_name = normalize_team_name(team_name)
            normalized_exclude = normalize_team_name(exclude_team) if exclude_team else None
            for existing_team_name in self.teams:
                existing_key = normalize_team_name(existing_team_name)
                if exclude_team and existing_key == normalized_exclude:
                    continue
                if existing_key == normalized_new_team_name:
                    return False, f"이미 신청된 팀명입니다: **{team_name}**\n다른 팀명을 입력해주세요."

            conflicts = self.find_member_conflicts(team_members, exclude_team=exclude_team)
            if conflicts:
                detail_str = "\n".join(f"**{member}**: {other}" for member, other in conflicts)
                return False, f"다른 팀에 이미 신청된 닉네임이 있습니다.\n{detail_str}\n위 닉네임을 빼거나 기존 팀에서 제외한 뒤 다시 입력해주세요."

            return True, ""

        except Exception as e:
            logger.error(f"[팀데이터] 봇 팀 중복 검사 실패: {e}", exc_info=True)
            return True, ""

    def find_member_conflicts(self, team_members: List[str], exclude_team: Optional[str] = None) -> List[Tuple[str, str]]:
        """반환: 다른 팀에 이미 있는 닉네임과 그 팀명."""
        normalized_exclude = normalize_team_name(exclude_team) if exclude_team else None
        owner_by_key: Dict[str, str] = {}
        for existing_team_name, existing_team in self.teams.items():
            if exclude_team and normalize_team_name(existing_team_name) == normalized_exclude:
                continue
            for member in existing_team.all_members:
                owner_by_key.setdefault(normalize_nickname_for_comparison(member), existing_team_name)
        conflicts = []
        for member in team_members:
            owner = owner_by_key.get(normalize_nickname_for_comparison(member))
            if owner:
                conflicts.append((member, owner))
        return conflicts
