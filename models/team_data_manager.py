import asyncio
import os
from datetime import datetime
from typing import Callable, Dict, Iterable, List, Optional, Tuple

import discord

from bot.manager import BotManager
from config.logging_config import get_logger
from config.settings import settings
from services import alerts, labs_logs
from utils.helpers import effective_scrim_date, get_current_kst_time
from utils.layout_helpers import format_kr_date, inline_code, warning_view
from utils.validators import normalize_nickname_for_comparison, normalize_team_name, validate_discord_user_in_team

from . import team_accounts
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


RESTRICTED_NAMES_TEXT = "명단에 참가가 제한된 선수와 이름이 같은 사람이 있습니다."


class TeamDataManager:
    BACKUP_FILE = os.getenv('TEAM_BACKUP_PATH', 'data/teams_backup.json')

    def __init__(self, client=None):
        self.client = client
        self._teams_lock = asyncio.Lock()
        self.teams: Dict[str, TeamData] = {}
        self.scrim_day: Optional[int] = None
        self.scrim_month: Optional[int] = None
        self.auto_assignment_task: Optional[asyncio.Task] = None
        self.mmr_update_task: Optional[asyncio.Task] = None
        self.last_auto_assignment: Optional[datetime] = None
        self.is_team_assignment_started: bool = False
        # 신청 메시지와 합치기 전에 올린 팀 MMR 메시지. 대시보드를 고친 뒤 삭제
        self.mmr_message_id: Optional[int] = None
        self.cancel_message_id: Optional[int] = None
        self._pending_tasks: set = set()
        self._kept_tasks: set = set()
        self._reported_names: set = set()
        self.groups: Optional[List[List[Tuple[str, TeamData, float]]]] = None
        self.group_message_ids: Dict[str, int] = {}
        # 조 공지를 올릴 때의 자율 진행 여부. 다시 조회하면 외부 API 장애 때 평일로 판정됨
        self.group_rest: Dict[str, dict] = {}
        self.dashboard_message_id: Optional[int] = None
        self.unverified_teams: set = set()
        self.is_maintenance: bool = False
        self._last_success_at: int | None = None
        self.mmr_fail_count: int = 0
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

    def mark_seeds(self) -> None:
        """시드 명단을 바꾸기 전후에 부름. 바뀌기 전에 시드였던 팀의 선수를 백업에 남겨 시드권을 유지"""
        if self.is_team_assignment_started or self.groups is not None or not self.teams:
            return
        before = {name: (team.is_seed, team.seed_name, team.kept_seed) for name, team in self.teams.items()}
        BotManager.get_instance().get_team_processor().ensure_seeds_marked(self.teams)
        if before != {name: (team.is_seed, team.seed_name, team.kept_seed) for name, team in self.teams.items()}:
            self._mmr_dirty = True
            self.save_backup()
            self.request_dashboard_refresh()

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

    def restore_group_roster_views(self, client) -> None:
        self._orchestrator.restore_group_roster_views(client)

    def resume_labs_link(self) -> None:
        self._orchestrator.resume_labs_link()

    async def mmr_update_loop(self) -> None:
        await self._mmr_updater.mmr_update_loop()

    async def update_all_team_mmr(self, force: bool = False) -> Tuple[int, int]:
        return await self._mmr_updater.update_all_team_mmr(force=force)

    def mark_mmr_success(self) -> None:
        self._last_success_at = int(get_current_kst_time().timestamp())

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

    def _guild(self) -> Optional[discord.Guild]:
        return self.client.get_guild(settings.GUILD_ID) if self.client else None

    def fill_accounts(self, *, assigning: bool = False) -> None:
        """계정이 비어 있는 이름을 채움. 계정을 저장하기 전에 만든 백업과, 신청 때 서버에 없던 이름이 해당"""
        grouped = [team for group in self.groups or [] for _, team, _ in group]
        # 조편성 뒤 나간 선수의 계정을 바꾸면 그 선수의 제재가 이름이 같은 다른 사람에게 부여됨
        assigned = self.is_team_assignment_started and not assigning
        filled = team_accounts.fill(self._guild(), [*self.teams.values(), *grouped], replace_left=not assigned)
        if filled:
            for team, name in filled:
                team.late_accounts[normalize_nickname_for_comparison(name)] = team.account(name)
            self.save_backup()
            self._report_filled(filled)
        if filled and assigned:
            self._grant_group_roles(filled)

    def _report_filled(self, filled: List[Tuple[TeamData, str]]) -> None:
        """신청자가 확인하지 않은 계정이라, 별명을 명단의 이름으로 바꾼 다른 사람인지 운영진이 확인"""
        lines = []
        for team, name in filled:
            key = (normalize_nickname_for_comparison(name), team.account(name))
            if key not in self._reported_names:
                self._reported_names.add(key)
                lines.append(f"{inline_code(team.name)} {inline_code(name)} <@{team.account(name)}>")
        self._alert_same_person(
            ("팀을 신청한 뒤에 계정이 연결된 팀원이 있습니다.", lines),
            (RESTRICTED_NAMES_TEXT, [line for team, name in filled for line in self._restricted_lines(team, [name])]),
        )

    def _alert_same_person(self, *sections: Tuple[str, List[str]]) -> None:
        """함께 확인할 내용은 메시지 하나로 보냄. 메시지 하나의 글자 수 제한이 4,000자라 40줄마다 나눔"""
        rows = [(title, line) for title, lines in sections for line in lines]
        for start in range(0, len(rows), 40):
            text = []
            for title, line in rows[start:start + 40]:
                if title not in text:
                    text.append(title)
                text.append(line)
            text.append("같은 사람인지 확인해주세요.")
            self.spawn_task(alerts.send(self.client, warning_view("\n".join(text))), keep=True)

    def _grant_group_roles(self, filled: List[Tuple[TeamData, str]]) -> None:
        for index, group in enumerate(self.groups or []):
            joined = {team.account(name) for team, name in filled if any(team is grouped for _, grouped, _ in group)}
            if joined:
                service = BotManager.get_instance().get_team_processor().discord_service
                self.spawn_task(service.change_group_role(self._guild(), chr(65 + index), joined))

    def report_restricted(self, team: TeamData, names: List[str]) -> None:
        """정한 계정이 아니어도 이름이 같은 계정의 참가가 제한되어 있으면 막지 않고 운영진에게 확인을 요청"""
        self._alert_same_person((RESTRICTED_NAMES_TEXT, self._restricted_lines(team, names)))

    def _restricted_lines(self, team: TeamData, names: List[str]) -> List[str]:
        lines = []
        try:
            warning_manager = BotManager.get_instance().get_warning_manager()
            now = get_current_kst_time()
            check_time = datetime.combine(effective_scrim_date(now), now.timetz())
            for match in team_accounts.find_matches(self._guild(), team, names):
                ids = [str(member.id) for member in match.members]
                key = (match.key, frozenset(ids))
                # 재신청마다 같은 알림이 되풀이되지 않게 스크림마다 한 번만 보냄
                if key in self._reported_names:
                    continue
                for user_id in [*ids, None]:
                    found, until = warning_manager.is_restricted(user_id, match.name, check_time)
                    if found:
                        who = f" <@{user_id}>" if user_id else ""
                        lines.append(f"{inline_code(team.name)} {inline_code(match.name)}{who} {format_kr_date(until)}까지")
                        self._reported_names.add(key)
                        break
        except Exception as e:
            logger.error(f"[팀데이터] 참가 제한 조회 실패: {e}", exc_info=True)
        return lines

    def is_team_account(self, team: TeamData, user_id: str) -> bool:
        return team.user_id == user_id or user_id in team_accounts.account_ids(team)

    def can_cancel(self, team: TeamData, user_id: str) -> bool:
        return team.user_id == user_id or user_id in team_accounts.confirmed_ids(team)

    def find_team_to_cancel(self, member: discord.Member) -> Optional[str]:
        """취소할 수 있는 팀이 먼저이고, 없으면 거절 이유를 안내하도록 명단에 이름이 있는 팀. 계정은 연결하지 않음"""
        user_id = str(member.id)
        found = (
            next((name for name, team in self.teams.items() if team.user_id == user_id), None)
            or next((name for name, team in self.teams.items() if self.can_cancel(team, user_id)), None)
        )
        return found or next((name for name, team in self.teams.items() if validate_discord_user_in_team(team, member)), None)

    async def reset_team_data(self) -> None:
        try:
            logger.debug("[팀데이터] 초기화 시작")

            running = {task for task in (self.auto_assignment_task, self.mmr_update_task) if task and not task.done()}
            for task in running:
                task.cancel()
            if running:
                _, unfinished = await asyncio.wait(running, timeout=10)
                if unfinished:
                    logger.warning(f"[팀데이터] 태스크 {len(unfinished)}개가 10초 안에 종료되지 않음")

            for task in self._pending_tasks:
                if not task.done():
                    task.cancel()
            self._pending_tasks.clear()

            self.teams.clear()
            self._reported_names.clear()
            self.last_auto_assignment = None

            self.auto_assignment_task = None
            self.mmr_update_task = None

            self.mmr_message_id = None
            self.cancel_message_id = None
            self.is_team_assignment_started = False
            self.scrim_day = None
            self.scrim_month = None
            self.groups = None
            self.group_message_ids = {}
            self.group_rest = {}
            self.dashboard_message_id = None
            self.unverified_teams.clear()
            self.is_maintenance = False
            self._last_success_at = None
            self.mmr_fail_count = 0
            self._mmr_dirty = True

            self.clear_backup()
            self.log_state_snapshot(prefix="초기화")
            logger.info("[팀데이터] 초기화 완료")
        except Exception as e:
            logger.error(f"[팀데이터] 초기화 실패: {e}", exc_info=True)

    async def initialize_new_scrim(self, scrim_day: int, scrim_month: int) -> None:
        self.scrim_day = scrim_day
        self.scrim_month = scrim_month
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

    def check_team_time_rules(self, current_time: datetime) -> Tuple[bool, str]:
        """신청과 수정은 같은 마감을 따름"""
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
        new_team: TeamData,
        previous: Optional[TeamData] = None,
    ) -> Tuple[bool, str]:
        """previous가 있으면 새로 들어왔거나 계정이 바뀐 이름만 확인"""
        names = team_accounts.changed_names(new_team, [previous] if previous else [])
        # 계정을 고르기 전에 이름만으로 막으면 이름이 같은 다른 사람의 제한이 적용됨
        skipped = {match.name for match in team_accounts.undecided(self._guild(), new_team)}
        blocked = await self.find_restricted_members(
            current_time, [(name, new_team.account(name)) for name in names if name not in skipped],
        )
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
        self, current_time: datetime, members: Iterable[Tuple[str, str]]
    ) -> List[Tuple[str, str]]:
        """members는 닉네임과 디스코드 ID. 반환: 닉네임과 제한 해제일 문구. 판정 기준은 신청 중인 스크림 날짜."""
        warning_manager = BotManager.get_instance().get_warning_manager()

        # 22시 이후 신청은 다음 날 스크림이라 오늘까지인 제한은 적용하지 않음
        check_time = datetime.combine(effective_scrim_date(current_time), current_time.timetz())

        found = []
        for name, user_id in members:
            # 닉네임만으로 검사하면 개명으로 우회 가능
            restricted, restricted_until = warning_manager.is_restricted(user_id or None, name, check_time)
            if restricted:
                found.append((name, format_kr_date(restricted_until)))
        return found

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
                f"auto_task_alive={auto_alive}, mmr_task_alive={mmr_alive}"
            )
        except Exception as exc:
            logger.warning(f"[팀데이터] 상태 스냅샷 로깅 실패: {exc}")

    def log_action(self, action_type: str, user: discord.abc.User, team_name: str, *,
                   players: Iterable[str] = (), staff: Iterable[str] = (), change: str = '',
                   ids: Optional[Dict[str, str]] = None, applicant_id: Optional[object] = None) -> None:
        """팀 신청, 수정, 취소를 Labs 운영 화면의 기록에 남김"""
        try:
            labs_logs.record(
                action_type, user, team_name, players=players, staff=staff, change=change, ids=ids, applicant_id=applicant_id,
            )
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
                team_accounts.fill(self._guild(), [team])
                self.teams[team_name] = team
                self._mmr_dirty = True

            self.save_backup()
            self.report_restricted(team, team.all_members)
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
        own = next((name for name, team in self.teams.items() if team.user_id == user_id), None)
        if member is None or (own and not self.is_reserve(own)):
            return own
        self.fill_accounts()
        # 예비팀에서 온 대타는 두 팀에 있고, 나중에 저장한 팀이 지금 팀
        for team_name, team_data in reversed(self.teams.items()):
            if user_id in team_accounts.account_ids(team_data):
                return team_name
        return own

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
                is_allowed, reason = self.check_team_time_rules(get_current_kst_time())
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

            previous = [self.teams[name] for name in (reserve, old_team_name) if name]
            team_accounts.carry(new_team, previous)
            team_accounts.fill(self._guild(), [new_team], replace_left=enforce_rules)
            changed = team_accounts.changed_names(new_team, previous)

            del self.teams[old_team_name]
            if reserve:
                logger.info(f"[팀데이터] 예비팀 교체 - {old_team_name} 자리에 {reserve}")
                del self.teams[reserve]
                self.unverified_teams.discard(old_team_name)

            self.teams[new_team.name] = new_team
            new_team.mmr = new_mmr
            self._mmr_dirty = True
        self.save_backup()
        # 조편성 뒤 로스터 변경은 결과 카드가 참가 제한을 이미 표시
        if enforce_rules:
            self.report_restricted(new_team, changed)
            self.request_dashboard_refresh()
        return True, ""

    def check_duplicate_with_bot_teams(self, team_name: str, team_members: List[str], exclude_team: str = None) -> Tuple[bool, str]:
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
