import asyncio
import dataclasses
import functools
import time
from typing import TYPE_CHECKING, Awaitable, Callable, Dict, List, Optional, Tuple

import discord

from bot.manager import BotManager
from commands.ui.account_views import NO_MENTIONS, AccountResultView, AccountSelectView, account_note
from commands.ui.seed_views import SeedCheckView, result_line
from commands.ui.warning_modals import REASON_TYPE, send_sanction_dm
from utils.scrim_history import record_assignment
from config.logging_config import get_logger
from config.settings import settings
from models import role_requests, team_accounts, user_team_cache
from models.team_data import TeamData
from services import alerts, seed_check
from utils.helpers import get_current_kst_time, get_group_role_mention
from utils.layout_helpers import error_view, info_view, inline_code, send_error_message, update_temp_message, warning_view
from utils.validators import (
    build_team_mmr_line,
    build_test_account_notice,
    check_duplicate_members,
    compose_member_check_error,
    normalize_nickname_for_comparison,
    split_test_nicknames,
    validate_discord_user_in_team,
    validate_members_api,
    validate_members_in_guild,
    validate_team_data,
    validate_team_name,
)

if TYPE_CHECKING:
    from models.team_data_manager import TeamDataManager
    from models.team_processor import TeamProcessor

logger = get_logger('team_pipeline')

MAINTENANCE_SKIP_NOTICE = (
    "게임 서버 점검 중이라 닉네임을 확인하지 못했습니다.\n"
    "점검이 끝나면 확인한 결과를 DM으로 보냅니다."
)


def _guild() -> Optional[discord.Guild]:
    client = BotManager.get_instance().get_client()
    return client.get_guild(settings.GUILD_ID) if client else None


async def _handle_pipeline_exception(
    interaction: discord.Interaction,
    exc: Exception,
    *,
    tag: str,
    action: str,
    team_name: str,
    generic_message: str,
    generic_log: str,
    saved: bool,
) -> None:
    if saved:
        # 신청이나 로스터가 이미 바뀐 뒤라 다시 시도하면 중복 신청이나 이중 제재로 이어짐
        logger.error(f"[{tag}] 저장 뒤 처리 실패 - 팀명: {team_name}: {exc}", exc_info=exc)
        await send_error_message(interaction, (
            f"**{team_name}** 팀은 저장했지만 이후 처리에서 오류가 발생했습니다.\n"
            "채널에 표시된 내용이 맞는지 확인해주세요."
        ))
    elif isinstance(exc, discord.NotFound):
        logger.warning(f"[{tag}] interaction 만료 - 팀명: {team_name}")
    elif isinstance(exc, discord.HTTPException):
        logger.error(f"[{tag}] Discord API 오류: {exc.status} {exc.text}", exc_info=exc)
        await send_error_message(interaction, f"{action} 중 Discord 오류가 발생했습니다.\n잠시 후 다시 시도해주세요.")
    else:
        logger.error(f"[{tag}] {generic_log}: {exc}", exc_info=exc)
        await send_error_message(interaction, generic_message)


@dataclasses.dataclass
class SeedQuestion:
    """시드 명단으로 바꿀지 물은 화면. 시드 명단으로 신청하지 못하면 이유와 함께 다시 표시"""
    team: TeamData
    found: seed_check.SeedCheck
    action: str
    loses: bool
    user: discord.abc.User
    check: Callable[[], seed_check.SeedCheck]
    # 명단, 확인을 마쳤는지, 실패하면 돌아올 화면
    run: Callable[[discord.Interaction, discord.Message, TeamData, bool, Optional["SeedQuestion"]], Awaitable[None]]

    async def show(self, temp_message: discord.Message, *, error: str = "", qna: str) -> None:
        view = SeedCheckView(
            self.found, action=self.action, loses=self.loses, user_id=self.user.id, message=temp_message,
            on_seed=self._use_seed, on_keep=self._keep, error=error, qna=qna,
        )
        await temp_message.edit(view=view, allowed_mentions=NO_MENTIONS)

    async def _use_seed(self, interaction: discord.Interaction, message: discord.Message) -> None:
        # 화면을 열어 둔 사이 시드 명단이 바뀌었으면 입력한 명단으로 처음부터 다시 판정
        if self.check() != self.found:
            await self.run(interaction, message, self.team, False, None)
            return
        await self.run(interaction, message, seed_check.with_seed_players(self.team, self.found, self.user), True, self)

    async def _keep(self, interaction: discord.Interaction, message: discord.Message) -> None:
        await self.run(interaction, message, self.team, True, None)


def _check_seed(
    team_data_manager: "TeamDataManager", team: TeamData, user: discord.abc.User, *, original_name: str = "",
) -> seed_check.SeedCheck:
    try:
        return seed_check.check(
            team, teams=team_data_manager.teams, guild=_guild(), applicant_id=str(user.id), original_name=original_name,
        )
    except Exception as e:
        # 시드 확인이 실패해도 신청은 받음
        logger.error(f"[시드확인] 판정 실패 - 팀명: {team.name}: {e}", exc_info=True)
        return seed_check.SeedCheck(seed_check.UNKNOWN)


async def _show_failure(
    temp_message: discord.Message, text: str, question: Optional[SeedQuestion] = None, *,
    again: bool = True, wrong_seed: bool = False,
) -> None:
    """again이면 두 버튼을 다시 표시, wrong_seed면 시드 명단이 잘못됐을 때의 안내도 표시"""
    if question is None or not again:
        await update_temp_message(temp_message, text, discord.Color.red())
        return
    try:
        await question.show(temp_message, error=text, qna=f"그대로 {question.action}" if wrong_seed else "")
    except Exception as e:
        logger.error(f"[시드확인] 실패 안내 표시 실패: {e}", exc_info=True)


async def _validate_inputs(
    team_data: TeamData, temp_message: discord.Message, question: Optional[SeedQuestion] = None,
) -> bool:
    is_name_valid, name_error = validate_team_name(team_data.name)
    if not is_name_valid:
        await _show_failure(temp_message, name_error, question)
        return False

    is_duplicate_valid, duplicate_error = check_duplicate_members(team_data.players, team_data.staff)
    if not is_duplicate_valid:
        await _show_failure(temp_message, duplicate_error, question)
        return False

    is_valid, error_message = validate_team_data(team_data)
    if not is_valid:
        await _show_failure(temp_message, error_message, question)
        return False

    return True


async def _validate_team_rules(
    team_data_manager: "TeamDataManager",
    team_processor: "TeamProcessor",
    team_data: TeamData,
    temp_message: discord.Message,
    *,
    is_edit: bool,
    original_team_name: Optional[str] = None,
    previous: Optional[TeamData] = None,
    question: Optional[SeedQuestion] = None,
) -> Tuple[bool, bool]:
    """반환: 통과 여부, 서버 점검 여부."""
    team_name = team_data.name
    fail_tag = "팀수정실패" if is_edit else "팀신청실패"
    current_time = get_current_kst_time()
    local_error: Optional[str] = None
    again = wrong_seed = False

    is_allowed, err = team_data_manager.check_team_time_rules(current_time)
    if not is_allowed:
        local_error = err

    if local_error is None:
        is_allowed, err = await team_data_manager.check_member_restrictions(
            current_time, team_data, previous
        )
        if not is_allowed:
            local_error = err
            again = True

    team_members = team_data.all_members
    real_members = [m for m in team_members if not team_processor.is_test_account(m)]

    if local_error is None:
        is_bot_valid, bot_error = team_data_manager.check_duplicate_with_bot_teams(
            team_name, team_members, exclude_team=original_team_name
        )
        if not is_bot_valid:
            local_error = bot_error
            again = wrong_seed = _has_conflicts(team_data_manager, team_data, original_team_name)

    if local_error is not None:
        logger.info(f"[{fail_tag}] {team_name} | 단계: 로컬검증 | 사유: {local_error}")
        await _show_failure(temp_message, local_error, question, again=again, wrong_seed=wrong_seed)
        return False, False

    if not real_members:
        return True, False

    # 서버 확인과 게임 확인을 모두 실행해 한 번에 모든 실패를 보여줌
    guild_missing: List[str] = []
    guild = _guild()
    if guild:
        _, guild_missing = validate_members_in_guild(guild, real_members)

    game_missing, is_maintenance = await validate_members_api(
        real_members, maintenance_hint=team_data_manager.is_maintenance
    )

    if guild_missing or game_missing:
        logger.info(
            f"[{fail_tag}] {team_name} | 단계: 닉네임확인 | 서버: [{', '.join(guild_missing)}] | "
            f"게임: [{', '.join(game_missing)}]"
        )
        msg = compose_member_check_error(guild_missing, game_missing)
        await _show_failure(temp_message, msg, question, wrong_seed=True)
        return False, False

    return True, is_maintenance


def _has_conflicts(team_data_manager: "TeamDataManager", team: TeamData, exclude_team: Optional[str] = None) -> bool:
    return bool(team_data_manager.find_member_conflicts(team.all_members, exclude_team=exclude_team))


async def _fetch_team_mmr_or(team_processor: "TeamProcessor", team_data: TeamData, fallback_mmr: float) -> float:
    try:
        _, _, fetched_mmr = await team_processor.fetch_team_mmr(team_data.name, team_data)
        if fetched_mmr > 0:
            return fetched_mmr
    except Exception as e:
        logger.error(f"[팀파이프라인] 팀 MMR 계산 실패 - 팀명: {team_data.name}: {e}", exc_info=True)
    return fallback_mmr


FAILED_INPUT_TTL_SECONDS = 30 * 60
_failed_inputs: Dict[str, Tuple[float, Optional[str], dict]] = {}


def remember_failed_input(user_id: str, team_data: TeamData, *, original_team_name: Optional[str] = None) -> None:
    """original_team_name이 없으면 신청 입력, 있으면 그 팀의 수정 입력."""
    _failed_inputs[user_id] = (
        time.monotonic(),
        original_team_name,
        {"team_name": team_data.name, "players": list(team_data.players), "staff": list(team_data.staff)},
    )


def recall_failed_input(user_id: str, *, original_team_name: Optional[str] = None) -> Optional[dict]:
    entry = _failed_inputs.get(user_id)
    if entry is None:
        return None
    saved_at, saved_for, draft = entry
    if time.monotonic() - saved_at > FAILED_INPUT_TTL_SECONDS:
        _failed_inputs.pop(user_id, None)
        return None
    if saved_for != original_team_name:
        return None
    return draft


def forget_failed_input(user_id: str) -> None:
    _failed_inputs.pop(user_id, None)


def schedule_mmr_refresh(team_data_manager: "TeamDataManager") -> None:
    team_data_manager.spawn_task(_update_mmr_background(team_data_manager))


async def _update_mmr_background(team_data_manager: "TeamDataManager") -> None:
    try:
        success, fail = await team_data_manager.update_all_team_mmr()
        # 실패한 팀이 취소하면 실패 수가 줄어듦
        if fail != team_data_manager.mmr_fail_count:
            team_data_manager.mmr_fail_count = fail
            team_data_manager._mmr_dirty = True
        if success and not team_data_manager._last_success_at:
            team_data_manager.mark_mmr_success()
            team_data_manager._mmr_dirty = True
    except Exception as e:
        logger.error(f"[팀파이프라인] 팀 MMR 갱신 실패: {e}", exc_info=True)
    if team_data_manager._mmr_dirty:
        team_data_manager.request_dashboard_refresh()


async def _ask_accounts(
    temp_message: discord.Message, team: TeamData, *, label: str, closed_text: str, keep_left: bool = False,
    retry: Callable[[discord.Interaction, discord.Message], Awaitable[None]],
) -> bool:
    """계정을 정하지 못한 이름이 있으면 선택 화면을 표시. 고른 뒤에는 마감과 중복까지 처음부터 다시 확인. keep_left면 서버를 나간 계정은 그대로 둠"""
    matches = [match for match in team_accounts.undecided(_guild(), team) if not (keep_left and team.account(match.name))]
    if not matches:
        return False

    async def on_submit(interaction: discord.Interaction, chosen: Dict[str, List[str]], message: discord.Message) -> None:
        team.accounts.update(chosen)
        await retry(interaction, message)

    view = AccountSelectView(matches, label=label, closed_text=closed_text, on_submit=on_submit)
    await view.show(temp_message.edit)
    logger.info(f"[계정선택] {team.name} | 이름: [{', '.join(match.name for match in matches)}]")
    return True


async def _show_result(
    temp_message: discord.Message, text: str, color: discord.Color, *,
    team: TeamData, viewer: discord.abc.User, is_roster_change: bool = False, group_letter: Optional[str] = None,
) -> None:
    """보는 사람이 아닌 팀원의 이름을 여러 계정이 쓰면 정한 계정을 함께 표시"""
    matches = _changeable(team, viewer)
    if not matches:
        await update_temp_message(temp_message, text, color)
        return

    async def on_change(interaction: discord.Interaction) -> None:
        await _open_account_change(interaction, team.name, is_roster_change=is_roster_change, group_letter=group_letter)

    text = "\n".join([text, "", *map(account_note, matches)])
    try:
        await temp_message.edit(
            view=AccountResultView(text, color, message=temp_message, on_change=on_change),
            allowed_mentions=discord.AllowedMentions.none(),
        )
    except Exception as e:
        logger.error(f"[팀파이프라인] 결과 카드 표시 실패: {e}", exc_info=True)


def _changeable(team: TeamData, viewer: discord.abc.User) -> List[team_accounts.NameMatch]:
    return [
        match for match in team_accounts.same_names(_guild(), team)
        if match.account and match.account != str(viewer.id)
    ]


async def _open_account_change(
    interaction: discord.Interaction, team_name: str, *, is_roster_change: bool, group_letter: Optional[str],
) -> None:
    # 응답은 한 번만 할 수 있어 시간 초과 안내까지 같은 메시지를 고치려면 먼저 응답
    await interaction.response.defer()
    team = BotManager.get_instance().get_team_data_manager().get_team_data(team_name)
    matches = _changeable(team, interaction.user) if team else []
    if not matches:
        await interaction.edit_original_response(view=error_view(NO_ACCOUNT_TO_CHANGE_TEXT))
        return

    async def on_submit(interaction: discord.Interaction, chosen: Dict[str, List[str]], message: discord.Message) -> None:
        # 화면을 열어 둔 사이 바뀐 명단을 덮어쓰지 않게 지금 팀에서 계정만 바꿈
        current = BotManager.get_instance().get_team_data_manager().get_team_data(team_name)
        if current is None:
            await update_temp_message(message, NO_ACCOUNT_TO_CHANGE_TEXT, discord.Color.red())
            return
        keys = {normalize_nickname_for_comparison(name) for name in current.all_members}
        await process_team_edit(
            interaction,
            group_letter=group_letter,
            original_team_name=team_name,
            original_team_data=current,
            new_team_data=dataclasses.replace(
                current, accounts={key: ids for key, ids in chosen.items() if key in keys}, late_accounts={},
            ),
            temp_message=message,
            is_roster_change=is_roster_change,
        )

    view = AccountSelectView(matches, label="저장", closed_text="10분 안에 저장하지 않아 계정을 변경하지 않았습니다.", on_submit=on_submit)
    await view.show(interaction.edit_original_response)


NO_ACCOUNT_TO_CHANGE_TEXT = "바꿀 수 있는 계정이 없습니다."
NOT_TEAM_ACCOUNT_TEXT = "이 팀의 신청자와 팀원만 수정할 수 있습니다."


async def _ask_seed(temp_message: discord.Message, question: SeedQuestion) -> None:
    await question.show(temp_message, qna=f"시드 명단으로 {question.action}")
    found = question.found
    logger.info(
        f"[시드확인] {question.team.name} | 시드팀: {found.seed_name} | 빠짐: [{', '.join(found.missing)}] | "
        f"스태프: [{', '.join(found.as_staff)}] | 명단에 없음: [{', '.join(found.extra)}]"
    )


def _remember_seed(team: TeamData, found: seed_check.SeedCheck) -> None:
    if found.status == seed_check.SEED:
        seed_check.remember(team, {'team_name': found.seed_name, 'players': found.players})


def _seed_log(found: seed_check.SeedCheck) -> str:
    return f"{found.status} {found.seed_name}".strip()


async def process_team_registration(
    interaction: discord.Interaction,
    team_data: TeamData,
    temp_message: discord.Message,
    *,
    seed_checked: bool = False,
    question: Optional[SeedQuestion] = None,
) -> None:
    """seed_checked는 시드 확인 화면에서 고른 뒤, question은 시드 명단으로 바꿔 신청할 때"""
    team_name = team_data.name
    user_id = str(interaction.user.id)
    registered = False
    try:
        team_data_manager = BotManager.get_instance().get_team_data_manager()
        team_processor = BotManager.get_instance().get_team_processor()

        if not await _validate_inputs(team_data, temp_message, question):
            return

        team_data.user_id = user_id
        team_accounts.fill(_guild(), [team_data])

        all_members = team_data.all_members
        has_test_account = any(team_processor.is_test_account(member) for member in all_members)
        if not has_test_account:
            submitter_name = interaction.user.display_name
            if not validate_discord_user_in_team(team_data, interaction.user):
                error_msg = (f"본인이 속한 팀만 신청할 수 있습니다.\n"
                             f"선수나 스태프 칸에 본인 서버 별명을 입력해주세요: {submitter_name}")
                notice = build_test_account_notice(split_test_nicknames(all_members)[1])
                if notice:
                    error_msg = f"{error_msg}\n\n{notice}"
                logger.info(f"[팀신청실패] {team_name} | 단계: 신청자확인 | 신청자: {submitter_name} | 팀원: [{', '.join(all_members)}]")
                await _show_failure(temp_message, error_msg, question)
                return

        passed, is_maintenance = await _validate_team_rules(
            team_data_manager, team_processor, team_data, temp_message, is_edit=False, question=question
        )
        if not passed:
            return

        if await _ask_accounts(
            temp_message, team_data, label="신청",
            closed_text="10분 안에 계정을 선택하지 않아 팀을 신청하지 못했습니다.\n신청 및 수정을 다시 눌러주세요.",
            retry=lambda new_interaction, message: process_team_registration(
                new_interaction, team_data, message, seed_checked=seed_checked, question=question,
            ),
        ):
            return

        check = functools.partial(_check_seed, team_data_manager, team_data, interaction.user)
        found = check()
        if found.status == seed_check.DIFFERS and not seed_checked:
            await _ask_seed(temp_message, SeedQuestion(
                team_data, found, "신청", False, interaction.user, check,
                lambda new_interaction, message, team, checked, back: process_team_registration(
                    new_interaction, team, message, seed_checked=checked, question=back,
                ),
            ))
            return

        team_mmr = await _fetch_team_mmr_or(team_processor, team_data, 0.0)
        team_data.mmr = team_mmr

        _remember_seed(team_data, found)
        success, failure_reason = await team_data_manager.add_team(team_name, team_data, interaction.user)
        if not success:
            logger.info(f"[팀신청실패] {team_name} | 단계: 저장 | 사유: {failure_reason}")
            conflict = _has_conflicts(team_data_manager, team_data)
            await _show_failure(temp_message, failure_reason, question, again=conflict, wrong_seed=conflict)
            return

        registered = True
        user_team_cache.save(user_id, team_data)

        players_str = ', '.join(team_data.players) if team_data.players else '없음'
        staff_str = ', '.join(team_data.staff) if team_data.staff else '없음'
        team_data_manager.log_action(
            "신청", interaction.user, team_name,
            players=team_data.players, staff=team_data.staff, ids=team_data.member_ids,
        )
        found = check()
        logger.info(
            f"[팀신청] {team_name} | MMR: {team_mmr:.2f} | 선수: [{players_str}] | 스태프: [{staff_str}] | "
            f"시드: {_seed_log(found)}"
        )

        if is_maintenance:
            team_data_manager.mark_unverified(team_name)
        success_msg = "\n".join(filter(None, [
            f"**{team_name}** 팀을 신청했습니다.",
            f"선수: {discord.utils.escape_markdown(players_str)}",
            f"스태프: {discord.utils.escape_markdown(staff_str)}",
            result_line(found),
            MAINTENANCE_SKIP_NOTICE if is_maintenance
            else build_team_mmr_line(team_mmr, team_data.players, team_processor.is_test_account),
        ]))
        await _show_result(temp_message, success_msg, discord.Color.green(), team=team_data, viewer=interaction.user)

        schedule_mmr_refresh(team_data_manager)

    except Exception as e:
        await _handle_pipeline_exception(
            interaction, e,
            tag="팀등록", action="팀 신청", team_name=team_name,
            generic_message="팀 신청 중 오류가 발생했습니다.\n잠시 후 다시 시도해주세요.",
            generic_log="팀 등록 실패",
            saved=registered,
        )
    finally:
        if registered:
            forget_failed_input(user_id)
        else:
            remember_failed_input(user_id, question.team if question else team_data)


async def process_team_edit(
    interaction: discord.Interaction,
    *,
    group_letter: Optional[str] = None,
    original_team_name: str,
    original_team_data: TeamData,
    new_team_data: TeamData,
    temp_message: discord.Message,
    is_roster_change: bool,
    apply_warning: bool = False,
    warning_reason: str = "대타",
    seed_checked: bool = False,
    question: Optional[SeedQuestion] = None,
) -> None:
    """seed_checked와 question은 process_team_registration과 같음"""
    new_team_name = new_team_data.name
    user_id = str(interaction.user.id)
    replaced = False
    try:
        team_data_manager = BotManager.get_instance().get_team_data_manager()
        team_processor = BotManager.get_instance().get_team_processor()

        current = team_data_manager.get_team_data(original_team_name)
        if not is_roster_change:
            # 창을 열어 둔 사이 팀이 바뀔 수 있어 제출할 때 다시 확인. 없어진 팀은 replace_team이 안내
            if current and not team_data_manager.is_team_account(current, user_id):
                logger.warning(f"[팀수정거부] {original_team_name} | 사유: 팀 계정 아님 | 요청자: {interaction.user}")
                await update_temp_message(temp_message, NOT_TEAM_ACCOUNT_TEXT, discord.Color.red())
                return
            if not await _validate_inputs(new_team_data, temp_message, question):
                return

        # 관리자가 수정해도 신청자 user_id 유지, 예비팀으로 바꾸면 신청자와 MMR 대체값은 예비팀 것
        reserve = team_data_manager.find_reserve(new_team_name) if is_roster_change else None
        owner = reserve or original_team_data
        new_team_data.user_id = owner.user_id or user_id
        new_team_data.created_at = owner.created_at
        new_team_data.kept_seed = new_team_data.kept_seed or owner.kept_seed
        team_accounts.carry(new_team_data, [team for team in (reserve, current) if team])
        # 조편성 뒤 나간 선수의 계정을 바꾸면 이름이 같은 다른 사람이 역할과 제재를 받음
        team_accounts.fill(_guild(), [new_team_data], replace_left=not is_roster_change)

        is_maintenance = False
        if not is_roster_change:
            passed, is_maintenance = await _validate_team_rules(
                team_data_manager, team_processor, new_team_data, temp_message,
                is_edit=True, original_team_name=original_team_name,
                previous=current or original_team_data, question=question,
            )
            if not passed:
                return

        if await _ask_accounts(
            temp_message, new_team_data, label="저장" if is_roster_change else "수정", keep_left=is_roster_change,
            closed_text=ROSTER_CLOSED_TEXT if is_roster_change else "10분 안에 계정을 선택하지 않아 팀을 수정하지 못했습니다.\n신청 및 수정을 다시 눌러주세요.",
            retry=lambda new_interaction, message: process_team_edit(
                new_interaction, group_letter=group_letter, original_team_name=original_team_name,
                original_team_data=original_team_data, new_team_data=new_team_data, temp_message=message,
                is_roster_change=is_roster_change, apply_warning=apply_warning, warning_reason=warning_reason,
                seed_checked=seed_checked, question=question,
            ),
        ):
            return

        check = functools.partial(
            _check_seed, team_data_manager, new_team_data, interaction.user, original_name=original_team_name,
        )
        # 조편성이 끝난 뒤에는 시드를 쓰지 않음
        found = None if is_roster_change else check()
        before = current or original_team_data
        if (
            found and found.status == seed_check.DIFFERS and not seed_checked
            and not seed_check.same_players(new_team_data.players, before.players)
        ):
            held = _check_seed(team_data_manager, before, interaction.user, original_name=original_team_name)
            await _ask_seed(temp_message, SeedQuestion(
                new_team_data, found, "수정",
                held.status == seed_check.SEED and held.seed_name == found.seed_name, interaction.user, check,
                lambda new_interaction, message, team, checked, back: process_team_edit(
                    new_interaction, original_team_name=original_team_name, original_team_data=original_team_data,
                    new_team_data=team, temp_message=message, is_roster_change=False,
                    seed_checked=checked, question=back,
                ),
            ))
            return

        new_team_mmr = await _fetch_team_mmr_or(team_processor, new_team_data, owner.mmr)

        if current and not is_roster_change and not team_data_manager.can_cancel(current, user_id):
            team_accounts.keep_late(new_team_data, current)
        new_team_data.updated_at = get_current_kst_time()
        if found:
            _remember_seed(new_team_data, found)
        replaced, replace_reason = await team_data_manager.replace_team(
            original_team_name, new_team_data, new_team_mmr, enforce_rules=not is_roster_change
        )
        if not replaced:
            # 모달이 열린 사이 팀이 취소, 개명되었거나 마감 시각, 중복 검사에 걸린 경우
            conflict = bool(question) and _has_conflicts(team_data_manager, new_team_data, original_team_name)
            await _show_failure(temp_message, replace_reason, question, again=conflict, wrong_seed=conflict)
            return

        user_team_cache.save(user_id, new_team_data)

        _apply_unverified_transition(
            team_data_manager,
            is_maintenance=is_maintenance,
            old_members=original_team_data.all_members,
            new_members=new_team_data.all_members,
            old_name=reserve.name if reserve else original_team_name,
            new_name=new_team_name,
            validated=not is_roster_change,
        )

        diff = _log_edit_diff(
            interaction, team_data_manager, original_team_name, original_team_data, new_team_data, new_team_mmr
        )

        swapped = bool(reserve) or _is_team_swap(original_team_data, new_team_data)
        if is_roster_change and group_letter:
            if not swapped:
                # 승인 기록이 새 팀명을 따라가야 조별 이미지의 대타 표시와 조 역할 유지가 이어짐
                role_requests.rename_team(group_letter, original_team_name, new_team_name)
            # 선수 교체로 빠진 선수의 조 역할은 남기고, 팀이 통째로 바뀌면 빠진 팀의 조 역할을 회수
            await _update_changed_team(
                group_letter, team_data_manager, original_team_name, new_team_name, new_team_mmr,
                revoke_previous=swapped,
            )
            _record_roster_change(team_data_manager, team_processor, new_team_name)

        roster_warnings: List[str] = []
        if is_roster_change:
            roster_warnings = await _collect_roster_warnings(team_data_manager, team_processor, new_team_data)
            if roster_warnings:
                logger.info(f"[로스터변경경고] {new_team_name} | {' / '.join(roster_warnings)}")

        show_result = functools.partial(
            _send_edit_result, temp_message, team_processor, new_team_data, new_team_mmr, diff, is_maintenance,
            roster_warnings=roster_warnings, viewer=interaction.user,
            seed_line=result_line(check()) if found else "",
            is_roster_change=is_roster_change, group_letter=group_letter,
        )
        # 버튼 화면이 둘이면 앞의 것이 10분 뒤 제재 결과를 덮어써서, 제재 뒤에 다시 그릴 카드에는 버튼을 넣지 않음
        await show_result(changeable=not (is_roster_change and apply_warning))

        if is_roster_change and apply_warning:
            # 권한 신청 승인으로 이미 제재를 받은 선수는 뺌. 팀이 그대로면 로스터에 남은 선수도 뺌
            skipped = {normalize_nickname_for_comparison(name) for name in role_requests.sanctioned_out()}
            if not swapped:
                skipped |= {normalize_nickname_for_comparison(player) for player in new_team_data.players}
            targets = [
                player for player in original_team_data.players
                if normalize_nickname_for_comparison(player) not in skipped
            ]
            sanction_line = NO_ROSTER_WARNING_TARGET_TEXT
            if targets:
                granted: List[str] = []
                sanction_line = await apply_roster_warnings(
                    interaction, original_team_data, targets, warning_reason, granted=granted,
                )
                role_requests.mark_roster_sanctioned(granted)
            await show_result(sanction_line=sanction_line)
        if is_roster_change:
            if group_letter:
                await update_group_announcement(group_letter)
                if swapped:
                    await _announce_team_swap(group_letter, original_team_name, new_team_name)

    except Exception as e:
        await _handle_pipeline_exception(
            interaction, e,
            tag="팀수정", action="팀 수정", team_name=new_team_name,
            generic_message="팀 수정 중 오류가 발생했습니다.\n잠시 후 다시 시도해주세요.",
            generic_log="팀 정보 수정 실패",
            saved=replaced,
        )
    finally:
        # 관리자 로스터 변경은 팀 정보에서 다시 채우므로 보관하지 않음
        if not is_roster_change:
            if replaced:
                forget_failed_input(user_id)
            else:
                remember_failed_input(
                    user_id, question.team if question else new_team_data, original_team_name=original_team_name,
                )


def _record_roster_change(
    team_data_manager: "TeamDataManager", team_processor: "TeamProcessor", team_name: str,
) -> None:
    # 대타가 시즌 통계에 포함되도록 바뀐 조 구성을 한 줄 더 남김
    team_data_manager.spawn_task(record_assignment(
        team_data_manager.groups, None, registered=None,
        is_test=team_processor.is_test_account,
        source='roster_change', changed_team=team_name,
    ), keep=True)


NO_ROSTER_WARNING_TARGET_TEXT = "로스터에서 빠진 선수 가운데 주의를 받을 선수가 없습니다."
ROSTER_CLOSED_TEXT = "10분 안에 계정을 선택하지 않아 로스터를 변경하지 못했습니다.\n로스터 변경을 다시 눌러주세요."
ROSTER_NOT_CHANGED_TEXT = "로스터를 바꾸지 못했습니다.\n로스터 변경에서 직접 바꿔주세요."


async def substitute_players(
    interaction: discord.Interaction, group_letter: str, team_name: str, out: List[str], subs: List[discord.Member],
) -> str:
    """권한 신청 승인: 출전하지 않는 선수를 빼고 대타를 넣음. 반환: 운영진에게 알릴 문제, 없으면 빈 문자열."""
    try:
        team_data_manager = BotManager.get_instance().get_team_data_manager()
        team_processor = BotManager.get_instance().get_team_processor()
        original = team_data_manager.get_team_data(team_name)
        if original is None or not set(out) <= set(original.players):
            return ROSTER_NOT_CHANGED_TEXT

        names = [member.display_name for member in subs]
        players = [player for player in original.players if player not in out] + names
        accounts = {normalize_nickname_for_comparison(member.display_name): [str(member.id)] for member in subs}
        new_team = dataclasses.replace(
            original, players=players, accounts=accounts, late_accounts={}, updated_at=get_current_kst_time(),
        )
        fetched_mmr = await _fetch_team_mmr_or(team_processor, new_team, 0.0)
        # 조편성이 끝난 뒤라 MMR은 표시에만 쓰임, 조회에 실패해도 대타가 조 채널에 들어가야 함
        new_mmr = fetched_mmr or original.mmr
        # MMR을 조회하는 동안 운영진이 저장한 로스터 변경을 덮어쓰지 않음
        if team_data_manager.get_team_data(team_name) is not original:
            return ROSTER_NOT_CHANGED_TEXT
        replaced, _ = await team_data_manager.replace_team(team_name, new_team, new_mmr, enforce_rules=False)
        if not replaced:
            return ROSTER_NOT_CHANGED_TEXT

        team_data_manager.report_restricted(new_team, names)
        _log_edit_diff(interaction, team_data_manager, team_name, original, new_team, new_mmr)
        # 대타의 역할은 승인이 멤버 ID로 직접 부여함
        await _update_changed_team(group_letter, team_data_manager, team_name, team_name, new_mmr, grant_roles=False)
        _record_roster_change(team_data_manager, team_processor, team_name)
        await update_group_announcement(group_letter)
        if fetched_mmr:
            return ""
        return f"MMR을 조회하지 못했습니다.\n로스터 변경에서 닉네임을 확인해주세요: {', '.join(names)}"
    except Exception as e:
        logger.error(f"[권한신청] 로스터 변경 실패 - 팀: {team_name}: {e}", exc_info=True)
        return ROSTER_NOT_CHANGED_TEXT


def _apply_unverified_transition(
    team_data_manager: "TeamDataManager",
    *,
    is_maintenance: bool,
    old_members: List[str],
    new_members: List[str],
    old_name: str,
    new_name: str,
    validated: bool = True,
) -> None:
    """validated=False는 닉네임 확인을 건너뛴 관리자 로스터 변경, 표시만 옮김."""
    was_unverified = old_name in team_data_manager.unverified_teams
    if not validated:
        keep_unverified = was_unverified
    elif is_maintenance:
        old_norm = {normalize_nickname_for_comparison(p) for p in old_members}
        new_norm = {normalize_nickname_for_comparison(p) for p in new_members}
        keep_unverified = was_unverified or old_norm != new_norm
    else:
        keep_unverified = False

    if new_name != old_name:
        team_data_manager.clear_unverified(old_name)
    if keep_unverified:
        team_data_manager.mark_unverified(new_name)
    else:
        team_data_manager.clear_unverified(new_name)


def _log_edit_diff(
    interaction: discord.Interaction,
    team_data_manager: "TeamDataManager",
    original_team_name: str,
    original_team_data: TeamData,
    new_team_data: TeamData,
    new_team_mmr: float,
) -> List[str]:
    """반환: 결과 카드에 표시할 바뀐 내용"""
    old_by_key = {
        normalize_nickname_for_comparison(name): name
        for name in original_team_data.players + original_team_data.staff
    }
    new_by_key = {
        normalize_nickname_for_comparison(name): name
        for name in new_team_data.players + new_team_data.staff
    }
    added = {new_by_key[key] for key in new_by_key.keys() - old_by_key.keys()}
    removed = {old_by_key[key] for key in old_by_key.keys() - new_by_key.keys()}

    switched = [
        name for name in team_accounts.changed_names(new_team_data, [original_team_data])
        if name not in added and new_team_data.account(name)
    ]

    new_team_name = new_team_data.name
    if (original_team_name != new_team_name) or added or removed or switched:
        parts = []
        if original_team_name != new_team_name:
            parts.append(f"이전 팀명 {original_team_name}")
        if removed:
            parts.append(f"-{', '.join(sorted(removed))} +{', '.join(sorted(added))}" if added else f"-{', '.join(sorted(removed))}")
        elif added:
            parts.append(f"+{', '.join(sorted(added))}")
        if switched:
            parts.append(f"계정 변경 {', '.join(switched)}")
        team_data_manager.log_action(
            "수정", interaction.user, new_team_name,
            players=new_team_data.players, staff=new_team_data.staff, change=' / '.join(parts),
            ids=new_team_data.member_ids,
        )

    original_players_str = ', '.join(original_team_data.players) if original_team_data.players else '(없음)'
    original_staff_str = ', '.join(original_team_data.staff) if original_team_data.staff else '(없음)'
    new_players_str = ', '.join(new_team_data.players) if new_team_data.players else '(없음)'
    new_staff_str = ', '.join(new_team_data.staff) if new_team_data.staff else '(없음)'
    logger.info(
        f"[팀수정] {original_team_name}, 수정 후 {new_team_name} | MMR: {new_team_mmr:.2f} | "
        f"선수: [{original_players_str}], 수정 후 [{new_players_str}] | "
        f"스태프: [{original_staff_str}], 수정 후 [{new_staff_str}]"
    )

    diff_parts = []
    if original_team_name != new_team_name:
        diff_parts.append(f"이전 팀명: {original_team_name}")
    if removed:
        diff_parts.append(f"제외: {discord.utils.escape_markdown(', '.join(sorted(removed)))}")
    if added:
        diff_parts.append(f"추가: {discord.utils.escape_markdown(', '.join(sorted(added)))}")
    if switched:
        diff_parts.append(f"계정 변경: {discord.utils.escape_markdown(', '.join(switched))}")
    return diff_parts


async def _send_edit_result(
    temp_message: discord.Message,
    team_processor: "TeamProcessor",
    new_team_data: TeamData,
    new_team_mmr: float,
    diff: List[str],
    is_maintenance: bool,
    *,
    viewer: discord.abc.User,
    is_roster_change: bool,
    group_letter: Optional[str],
    roster_warnings: List[str],
    seed_line: str = "",
    sanction_line: str = "",
    changeable: bool = True,
) -> None:
    if is_maintenance:
        rows = [seed_line, MAINTENANCE_SKIP_NOTICE]
    else:
        mmr_line = build_team_mmr_line(new_team_mmr, new_team_data.players, team_processor.is_test_account)
        rows = [*diff, seed_line, mmr_line]
    body = "\n".join(filter(None, [f"**{new_team_data.name}** 팀을 수정했습니다.", *rows]))
    if sanction_line:
        body += f"\n{sanction_line}"
    if roster_warnings:
        body += "\n\n확인이 필요한 닉네임이 있습니다.\n" + "\n".join(roster_warnings)
    color = discord.Color.orange() if roster_warnings else discord.Color.green()
    if not changeable:
        await update_temp_message(temp_message, body, color)
        return
    await _show_result(
        temp_message, body, color, team=new_team_data, viewer=viewer,
        is_roster_change=is_roster_change, group_letter=group_letter,
    )


async def _collect_roster_warnings(
    team_data_manager: "TeamDataManager",
    team_processor: "TeamProcessor",
    new_team_data: TeamData,
) -> List[str]:
    """조편성 뒤 관리자 로스터 변경은 막지 않고 결과 카드에 경고만 추가. 교체 저장 뒤 호출."""
    warnings: List[str] = []
    members = new_team_data.all_members
    try:
        restricted = await team_data_manager.find_restricted_members(
            get_current_kst_time(), [(name, new_team_data.account(name)) for name in members],
        )
        if restricted:
            warnings.append("참가 제한: " + ", ".join(f"**{m}** {until}까지" for m, until in restricted))
    except Exception as e:
        logger.warning(f"[로스터변경] 제한 확인 실패: {e}")

    conflicts = team_data_manager.find_member_conflicts(members, exclude_team=new_team_data.name)
    if conflicts:
        warnings.append("다른 팀과 중복: " + ", ".join(f"**{m}** {team}" for m, team in conflicts))

    real_members = [m for m in members if not team_processor.is_test_account(m)]
    guild = _guild()
    if guild and real_members:
        _, not_found = validate_members_in_guild(guild, real_members)
        if not_found:
            warnings.append("서버에서 찾지 못한 닉네임: " + ", ".join(f"**{m}**" for m in not_found))
    return warnings


def _get_group_teams(team_data_manager: "TeamDataManager", group_letter: str) -> Optional[list]:
    group_index = ord(group_letter) - ord('A')
    if team_data_manager.groups and 0 <= group_index < len(team_data_manager.groups):
        return team_data_manager.groups[group_index]
    return None


async def _update_changed_team(
    group_letter: str,
    team_data_manager: "TeamDataManager",
    original_team_name: str,
    new_team_name: str,
    new_team_mmr: float,
    *,
    grant_roles: bool = True,
    revoke_previous: bool = False,
) -> None:
    try:
        current_teams = _get_group_teams(team_data_manager, group_letter)
        if current_teams is None:
            logger.warning(f"[팀수정] 조 데이터를 찾을 수 없음: {group_letter}조")
            return

        changed_index = None
        previous = None
        for i, (team_name, team_data, mmr) in enumerate(current_teams):
            if team_name == original_team_name:
                changed_index = i
                previous = team_data
                break

        if changed_index is None:
            logger.warning(f"[팀수정] 변경된 팀을 찾을 수 없음: {original_team_name}")
            return

        updated_team_data = team_data_manager.teams[new_team_name]
        group_teams = list(current_teams)
        group_teams[changed_index] = (new_team_name, updated_team_data, new_team_mmr)

        # 조별 공지 갱신이 groups를 읽음
        team_data_manager.groups[ord(group_letter) - ord('A')] = group_teams
        team_data_manager.save_backup()

        guild = _guild()
        if not guild:
            logger.warning("[팀수정] 서버 정보를 찾을 수 없음")
            return

        team_processor = BotManager.get_instance().get_team_processor()
        if grant_roles:
            before = team_accounts.account_ids(previous)
            joined = team_accounts.account_ids(updated_team_data) - before
            # 선수 교체로 빠진 선수는 조 역할을 유지. 팀이 통째로 바뀌면 이전 팀, 계정을 바꾸면 이전 계정에서 회수
            left = before if revoke_previous else {
                user_id for name, user_id in previous.member_ids.items()
                if updated_team_data.account(name) not in ("", user_id)
            }
            staying = set().union(*(team_accounts.account_ids(team_data) for _, team_data, _ in group_teams))
            if left:
                # 대타나 스태프로 승인된 사람은 로스터에 없어도 조에 남음
                staying |= {str(user_id) for user_id in role_requests.approved_members(
                    group_letter, except_team=original_team_name if revoke_previous else "",
                )}
            await team_processor.discord_service.change_group_role(guild, group_letter, joined, left, staying)

        await team_processor.discord_service.rename_group_voice_channel(
            guild, group_letter, changed_index, new_team_name
        )

    except Exception as e:
        logger.error(f"[팀수정] 팀 데이터 업데이트 실패: {e}", exc_info=True)


_announcement_locks: Dict[str, asyncio.Lock] = {}


def _group_channel(group_letter: str) -> Optional[discord.TextChannel]:
    guild = _guild()
    if not guild:
        logger.warning("[팀수정] 서버 정보를 찾을 수 없음")
        return None

    channel_id = settings.GROUP_CHANNEL_IDS.get(group_letter)
    if not channel_id:
        logger.warning(f"[팀수정] 조별 채널 ID가 설정되지 않음 - 조: {group_letter}조")
        return None

    channel = guild.get_channel(channel_id)
    if not channel:
        logger.warning(f"[팀수정] 조별 채널을 찾을 수 없음 - 조: {group_letter}조")
    return channel


def _is_team_swap(original: TeamData, new: TeamData) -> bool:
    """팀명만 고친 수정과 구분: 팀명이 바뀌고 남은 선수가 없어야 다른 팀."""
    if original.name == new.name:
        return False
    before = {normalize_nickname_for_comparison(player) for player in original.players}
    return before.isdisjoint(normalize_nickname_for_comparison(player) for player in new.players)


async def _announce_team_swap(group_letter: str, old_name: str, new_name: str) -> None:
    try:
        channel = _group_channel(group_letter)
        if not channel:
            return
        lines = (
            get_group_role_mention(channel.guild, group_letter),
            f"오늘 {inline_code(old_name)} 팀 대타로 {inline_code(new_name)} 팀이 진행합니다.",
        )
        await channel.send(
            view=info_view('\n'.join(line for line in lines if line)),
            allowed_mentions=discord.AllowedMentions(everyone=False, users=False, roles=True),
        )
    except Exception as e:
        logger.error(f"[팀수정] 팀 변경 안내 전송 실패: {e}", exc_info=True)


async def update_group_announcement(group_letter: str, *, alert: bool = True) -> bool:
    try:
        channel = _group_channel(group_letter)
        if not channel:
            return False

        # 같은 조의 갱신이 겹치면 먼저 읽은 로스터로 그린 이미지가 나중에 올라가 최신 공지를 덮음
        async with _announcement_locks.setdefault(group_letter, asyncio.Lock()):
            team_data_manager = BotManager.get_instance().get_team_data_manager()
            updated_group_teams = _get_group_teams(team_data_manager, group_letter)
            if updated_group_teams is None:
                logger.warning(f"[팀수정] 조 데이터를 찾을 수 없음: {group_letter}조")
                return False

            team_processor = BotManager.get_instance().get_team_processor()
            return await team_processor.discord_service.update_single_group_announcement(
                channel, group_letter, list(updated_group_teams), alert=alert,
            )

    except Exception as e:
        logger.error(f"[팀수정] 조별 공지 업데이트 실패: {e}", exc_info=True)
        if alert:
            await alerts.send(BotManager.get_instance().get_client(), warning_view(
                f"{group_letter}조 공지를 고치지 못했습니다.\n로스터 변경을 다시 저장하면 조별 공지도 다시 수정됩니다.",
            ))
        return False


async def apply_roster_warnings(
    interaction: discord.Interaction,
    original_team: TeamData,
    original_players: List[str],
    reason: str,
    *,
    kind: str = REASON_TYPE["대타"],
    granted: Optional[List[str]] = None,
) -> str:
    """반환: 결과 카드에 추가할 제재 부여 결과, 처리 실패면 실패 안내 문구. original_team은 선수가 빠지기 전의 팀이고 granted에는 제재를 받은 선수를 담음."""
    try:
        admin_name = interaction.user.display_name or interaction.user.name
        warning_manager = BotManager.get_instance().get_warning_manager()

        guild = _guild()
        team_accounts.fill(guild, [original_team], replace_left=False)
        undecided = {match.key for match in team_accounts.undecided(guild, original_team)}

        success_count = 0
        fail_names = []
        no_dm_names = []

        for player in original_players:
            if not original_team.account(player) and normalize_nickname_for_comparison(player) in undecided:
                # 이름이 같은 다른 사람이 제재를 받지 않게 운영진이 대상을 고름
                fail_names.append(player)
                continue
            target_id = original_team.account(player)
            discord_member = guild.get_member(int(target_id)) if guild and target_id else None
            target_name = discord_member.display_name if discord_member else player

            success, message, auto_warning, converted_cautions = await warning_manager.add_warning(
                target=target_name,
                target_id=target_id,
                warning_type=kind,
                reason=reason,
                admin_display_name=admin_name,
            )

            if success:
                success_count += 1
                if granted is not None:
                    granted.append(player)
                delivered = bool(discord_member) and await send_sanction_dm(
                    discord_member, kind, reason,
                    auto_warning=auto_warning,
                    converted_cautions=converted_cautions,
                )
                if not delivered:
                    no_dm_names.append(target_name)
            else:
                fail_names.append(target_name)
                logger.error(f"[로스터주의] {kind} 부여 실패 - 대상: {target_name}, 메시지: {message}")

        result_text = f"{success_count}명에게 {kind}를 부여했습니다."
        if fail_names:
            result_text += f"\n부여하지 못한 닉네임: {', '.join(fail_names)}\n제재 부여 메뉴로 따로 부여해주세요."
        if no_dm_names:
            result_text += f"\nDM을 보내지 못했습니다.\n대상자에게 직접 알려주세요: {', '.join(no_dm_names)}"

        logger.info(f"[로스터주의] {original_team.name} - {result_text}, 사유: {reason}")
        return result_text

    except Exception as e:
        logger.error(f"[로스터주의] {kind} 부여 처리 실패: {e}", exc_info=True)
        return f"{kind}를 부여하지 못했습니다.\n제재 부여 메뉴로 따로 부여해주세요."
