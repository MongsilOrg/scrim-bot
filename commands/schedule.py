import asyncio
from datetime import timedelta

from bot.client import ScrimBot
from bot.manager import BotManager
import discord

from commands.operator_pick import refresh_count_since, start_close_task
from commands.ui.schedule_views import (
    ScheduleView, delete_old_reminders, refresh_dashboard, reminder_view, schedule_members,
)
from config.logging_config import get_logger
from config.settings import settings
from models.schedule_manager import OPEN_WEEKDAY, REMINDER_HOUR, REMINDER_WEEKDAY
from utils.helpers import get_current_kst_time

logger = get_logger('schedule')

_weekly_reset_task: asyncio.Task | None = None
_reminder_task: asyncio.Task | None = None


def _should_auto_reset(schedule_mgr) -> bool:
    if not schedule_mgr.week_start:
        return False
    now = get_current_kst_time()
    deadline = schedule_mgr.week_start + timedelta(days=OPEN_WEEKDAY, hours=settings.NEXT_SCRIM_OPEN_HOUR)
    return now >= deadline


# 긴 sleep은 호스트 절전 뒤 밀려 짧게 나눠 다시 확인
MAX_WAIT_SECONDS = 3600
RETRY_SECONDS = 300


def _next_open(now):
    target = now.replace(
        hour=settings.NEXT_SCRIM_OPEN_HOUR, minute=0, second=0, microsecond=0
    ) + timedelta(days=(OPEN_WEEKDAY - now.weekday()) % 7)
    return target if target > now else target + timedelta(days=7)


def _wait_seconds(target, now) -> float:
    return min((target - now).total_seconds(), MAX_WAIT_SECONDS)


async def _open_week(client: ScrimBot) -> bool:
    """주차가 지났으면 다음 주로 넘기고 「주간 일정」을 갱신. 채널을 찾지 못하면 False"""
    schedule_mgr = BotManager.get_instance().get_schedule_manager()
    opened = not schedule_mgr.week_label or _should_auto_reset(schedule_mgr)
    if opened:
        schedule_mgr.initialize_week()
        logger.info(f"[일정] 주차 전환 - 주차: {schedule_mgr.week_label}")
    guild = client.get_guild(settings.GUILD_ID)
    channel = guild.get_channel(settings.SCHEDULE_CHANNEL_ID) if guild else None
    if not channel:
        logger.warning(f"[일정] 대시보드 채널을 찾을 수 없음 - 채널 ID: {settings.SCHEDULE_CHANNEL_ID}")
        return False
    if opened:
        await delete_old_reminders(channel, schedule_mgr)
    await refresh_dashboard(guild, channel=channel, schedule_mgr=schedule_mgr)
    return True


async def _weekly_reset_loop(client: ScrimBot, stale: bool = False) -> None:
    """stale이면 앞선 갱신이 실패한 상태라 주차가 그대로여도 다시 갱신"""
    await client.wait_until_ready()
    while not client.is_closed():
        now = get_current_kst_time()
        await asyncio.sleep(RETRY_SECONDS if stale else _wait_seconds(_next_open(now), now))
        if not stale and not _should_auto_reset(BotManager.get_instance().get_schedule_manager()):
            continue
        try:
            stale = not await _open_week(client)
        except Exception as e:
            # 연속 실패는 첫 번째만 ERROR
            log = logger.warning if stale else logger.error
            log(f"[일정] 자동 주차 전환 실패: {e}", exc_info=True)
            stale = True


def _next_reminder(now):
    days = (REMINDER_WEEKDAY - now.weekday()) % 7
    target = now.replace(hour=REMINDER_HOUR, minute=0, second=0, microsecond=0) + timedelta(days=days)
    return target if target > now else target + timedelta(days=7)


def _reminder_due(schedule_mgr, now) -> bool:
    """22시에 꺼져 있었거나 전송에 실패했으면 그날 안에 다시 보냄"""
    return bool(
        now.weekday() == REMINDER_WEEKDAY and now.hour >= REMINDER_HOUR and schedule_mgr.week_start
        and schedule_mgr.reminded_week != schedule_mgr.week_start.date().isoformat()
    )


async def send_schedule_reminder(client: ScrimBot) -> int:
    """다음 주 일정에 응답하지 않은 운영진을 일정 채널에서 멘션. 보낸 인원 수"""
    schedule_mgr = BotManager.get_instance().get_schedule_manager()
    # 다음 주 일정이 아직 열리지 않았으면 보내지 않음
    if not schedule_mgr.week_start or schedule_mgr.week_start <= get_current_kst_time():
        return 0
    week = schedule_mgr.week_start.date().isoformat()
    if schedule_mgr.all_rest:
        schedule_mgr.reminded_week = week
        schedule_mgr.save_backup()
        return 0
    guild = client.get_guild(settings.GUILD_ID)
    channel = guild.get_channel(settings.SCHEDULE_CHANNEL_ID) if guild else None
    if not channel:
        logger.error(f"[일정] 알림 채널을 찾을 수 없음 - 채널 ID: {settings.SCHEDULE_CHANNEL_ID}")
        return 0
    responded = schedule_mgr.get_responded_user_ids()
    missing = [m for m in schedule_members(guild) if str(m.id) not in responded]
    if not missing:
        schedule_mgr.reminded_week = week
        schedule_mgr.save_backup()
        return 0
    missing_ids = [str(m.id) for m in missing]
    message = await channel.send(
        view=reminder_view(missing_ids),
        allowed_mentions=discord.AllowedMentions(users=True),
    )
    schedule_mgr.reminder_message_ids.append(message.id)
    schedule_mgr.reminder_shown = missing_ids
    schedule_mgr.reminded_week = week
    schedule_mgr.save_backup()
    logger.info(f"[일정] 미응답 알림 - {len(missing)}명: {', '.join(m.display_name for m in missing)}")
    return len(missing)


async def _reminder_loop(client: ScrimBot) -> None:
    await client.wait_until_ready()
    while not client.is_closed():
        schedule_mgr = BotManager.get_instance().get_schedule_manager()
        now = get_current_kst_time()
        if not _reminder_due(schedule_mgr, now):
            await asyncio.sleep(_wait_seconds(_next_reminder(now), now))
            continue
        try:
            await send_schedule_reminder(client)
        except Exception as e:
            logger.error(f"[일정] 미응답 알림 실패: {e}", exc_info=True)
        if _reminder_due(schedule_mgr, get_current_kst_time()):
            await asyncio.sleep(RETRY_SECONDS)


async def setup_schedule_dashboard(client: ScrimBot) -> None:
    global _weekly_reset_task, _reminder_task

    # 갱신이 실패해도 이미 올라간 메시지의 버튼은 동작
    client.add_view(ScheduleView(" "))
    schedule_mgr = BotManager.get_instance().get_schedule_manager()
    schedule_mgr.status_channel_id = settings.SCHEDULE_CHANNEL_ID
    try:
        await refresh_count_since(schedule_mgr)
    except Exception as e:
        logger.warning(f"[일정] 시즌 시작일 조회 실패: {e}")
    try:
        stale = not await _open_week(client)
    except Exception as e:
        logger.error(f"[일정] 대시보드 갱신 실패: {e}", exc_info=True)
        stale = True
    start_close_task(client)

    if _weekly_reset_task is not None:
        _weekly_reset_task.cancel()
    _weekly_reset_task = asyncio.create_task(_weekly_reset_loop(client, stale))
    if _reminder_task is not None:
        _reminder_task.cancel()
    _reminder_task = asyncio.create_task(_reminder_loop(client))
