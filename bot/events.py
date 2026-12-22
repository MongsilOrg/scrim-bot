from typing import TYPE_CHECKING

import discord
from discord import app_commands

from bot.manager import BotManager
from commands.role_request import move_panel, setup_role_request
from commands.room_code import get_round_number
from commands.schedule import setup_schedule_dashboard
from commands.ticket_cleanup import setup_ticket_cleanup
from commands.scrim import setup_scrim_dashboard
from utils.layout_helpers import DISCORD_ERRORS, error_view, send_response, warning_view
from config.logging_config import get_logger
from config.settings import settings
from services import alerts, key_sheet, labs_api, labs_ops
from utils import operator_log
from utils.helpers import (
    damaged_files, get_current_kst_time, get_group_letter, is_admin, is_assignment_window, is_csv_filename,
)

if TYPE_CHECKING:
    from bot.client import ScrimBot

logger = get_logger('events')

# on_ready는 재-IDENTIFY 때 재발화
_bootstrap_done = False


async def bootstrap_on_ready(client: "ScrimBot") -> None:
    global _bootstrap_done
    logger.info(f"[시작] 봇 준비 완료 - {client.user} 온라인")

    if _bootstrap_done:
        logger.info("[시작] 재연결로 인한 on_ready 재발화 - 부트스트랩 건너뜀")
        return
    _bootstrap_done = True

    bot_manager = BotManager.get_instance()
    bot_manager.set_client(client)

    team_data_manager = bot_manager.get_team_data_manager()
    if team_data_manager.should_restore_backup():
        if team_data_manager.load_backup():
            logger.info(
                f"[시작] 백업 복구 완료 - {len(team_data_manager.teams)}개 팀, "
                f"스크림 날짜: {team_data_manager.scrim_month}/{team_data_manager.scrim_day}"
            )
            try:
                await _resume_after_restore(client, team_data_manager)
            except Exception as e:
                logger.error(f"[시작] 백업 복구 뒤 이어하기 실패: {e}", exc_info=True)
                await alerts.send(client, warning_view(
                    "재시작 뒤 조편성을 이어서 처리하지 못했습니다.\n"
                    "스크림 채널 관리 버튼에서 조편성 상태를 확인해주세요.", title="재시작 확인 필요",
                ))
        else:
            logger.error("[시작] 백업 복구 실패")

    labs_ops.start_sync(client)
    key_sheet.start()
    bot_manager.get_warning_manager().start_masters_task()

    try:
        await setup_scrim_dashboard(client)
    except Exception as e:
        logger.error(f"[시작] 스크림 대시보드 연동 실패: {e}", exc_info=True)

    try:
        await setup_schedule_dashboard(client)
    except Exception as e:
        logger.error(f"[시작] 일정 대시보드 연동 실패: {e}", exc_info=True)

    try:
        await setup_role_request(client)
    except Exception as e:
        logger.error(f"[시작] 권한 신청 버튼 연동 실패: {e}", exc_info=True)

    setup_ticket_cleanup(client)
    labs_api.resume_backups(client)

    try:
        synced = await client.tree.sync(guild=discord.Object(id=settings.GUILD_ID))
        logger.info(f"[시작] 명령어 동기화 완료 - {len(synced)}개 명령어 등록됨")
    except Exception as e:
        logger.error(f"[시작] 명령어 동기화 실패: {e}", exc_info=True)

    if damaged_files:
        names = "\n".join(f"`{name}`" for name in damaged_files)
        await alerts.send(client, warning_view(
            f"저장 파일을 읽지 못해 빈 상태로 시작했습니다.\n{names}\n"
            "신청 팀과 일정을 확인하고 봇 관리자에게 알려주세요.", title="저장 파일 손상",
        ))
        damaged_files.clear()


async def _resume_after_restore(client: "ScrimBot", team_data_manager) -> None:
    current_time = get_current_kst_time()
    started = team_data_manager.is_team_assignment_started

    if started and team_data_manager.groups:
        await team_data_manager.restore_group_roster_views(client)

    last = team_data_manager.last_auto_assignment
    done_today = bool(last and last.date() == current_time.date())
    if (team_data_manager.is_scrim_date_today(current_time)
            and is_assignment_window(current_time) and not done_today):
        logger.info("[시작] 조편성 시간 중 재시작 - 남은 조편성 바로 실행")
        team_data_manager.spawn_task(team_data_manager.start_team_assignment())
    elif not started:
        team_data_manager.start_background_tasks()
        logger.info("[시작] 조편성 대기와 MMR 갱신 태스크 시작")
    else:
        team_data_manager.resume_labs_link()
        logger.info("[시작] 조편성 후 복구 완료")


async def on_app_command_error(
    interaction: discord.Interaction,
    error: app_commands.AppCommandError,
) -> None:
    logger.error(f"[명령어] 앱 명령어 오류: {error}", exc_info=True)
    try:
        await send_response(interaction, error_view("명령어 처리 중 오류가 발생했습니다.\n잠시 후 다시 시도해주세요."))
    except Exception:
        pass


async def on_member_update(before: discord.Member, after: discord.Member) -> None:
    # 역할을 잃은 운영진이 다음 주기까지 Labs 운영 화면에 남지 않게 바로 전송
    if before.roles != after.roles and (labs_ops.is_operator(before) or labs_ops.is_operator(after)):
        await labs_ops.sync()


async def on_member_remove(member: discord.Member) -> None:
    if labs_ops.is_operator(member):
        await labs_ops.sync()


async def on_message(message: discord.Message) -> None:
    if message.author.bot:
        return
    if message.channel.id == settings.ROLE_REQUEST_CHANNEL_ID:
        await move_panel(message.channel)
        return
    if not any(is_csv_filename(att.filename) for att in message.attachments):
        return
    group_letter = get_group_letter(message.channel.id)
    if not group_letter:
        return
    # 라운드 번호는 채널 기록을 읽어 구하므로 운영진이 올렸을 때만 계산
    if isinstance(message.author, discord.Member) and is_admin(message.author):
        try:
            played = await get_round_number(message.channel) - 1
        except DISCORD_ERRORS as e:
            logger.warning(f"[이벤트] 라운드 확인 실패, 1라운드로 기록: {e}")
            played = 1
        operator_log.record(message.author, group_letter, max(1, played), 'csv')
    if labs_api.linked_today(group_letter):
        client = BotManager.get_instance().get_client()
        if client:
            labs_api.schedule_backup(client, group_letter.upper())
