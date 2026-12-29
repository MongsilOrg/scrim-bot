import asyncio
from datetime import datetime
from io import BytesIO

import discord

from bot.client import ScrimBot
from bot.manager import BotManager
from commands.ui.views import MMR_IMAGE_FILENAME, TeamInputView
from config.logging_config import get_logger
from config.settings import settings
from models.scrim_orchestrator import (
    daily_reset_loop,
    is_scrim_expired,
    transition_to_next_scrim,
)
from models.team_data_manager import WEEKDAY_NAMES, set_dashboard_refresh_hook
from services.holidays_api import get_rest_day_info
from services.image_generator import ImageGenerator, mmr_label
from services.notion_api import get_server_info
from utils.helpers import KST, get_current_kst_time, get_next_scrim_date, resolve_scrim_date
from utils.layout_helpers import DISCORD_ERRORS, inline_code, is_temporary, upsert_persistent_message

logger = get_logger('scrim')

SCRIM_CHANNEL_ID = settings.SCRIM_CHANNEL_ID

_daily_reset_task: asyncio.Task | None = None

# 신청이 몰릴 때 이 간격 안의 변경을 편집 한 번으로 묶음
DASHBOARD_REFRESH_DELAY_SECONDS = 5
# 디스코드가 일시적으로 실패했을 때 다시 시도하는 간격
DASHBOARD_RETRY_SECONDS = 60
# 이미지 생성이 끝나지 않아 신청 화면의 갱신이 멈추는 일을 막음
IMAGE_TIMEOUT_SECONDS = 20
IMAGE_RETRY_SECONDS = 300
_dashboard_refresh_task: asyncio.Task | None = None
_dashboard_refresh_at = 0.0
_dashboard_lock = asyncio.Lock()


def request_dashboard_refresh() -> None:
    _schedule_dashboard_refresh(DASHBOARD_REFRESH_DELAY_SECONDS)


def _schedule_dashboard_refresh(delay: float) -> None:
    global _dashboard_refresh_task, _dashboard_refresh_at
    at = asyncio.get_running_loop().time() + delay
    if _dashboard_refresh_task is not None and not _dashboard_refresh_task.done():
        if _dashboard_refresh_at <= at:
            return
        # 재시도를 기다리는 동안 받은 요청은 먼저 처리
        _dashboard_refresh_task.cancel()
    _dashboard_refresh_at = at
    _dashboard_refresh_task = asyncio.create_task(_debounced_dashboard_refresh(delay))


async def _debounced_dashboard_refresh(delay: float) -> None:
    global _dashboard_refresh_task
    await asyncio.sleep(delay)
    # 편집 중에 받은 요청은 다음 편집에서 처리
    _dashboard_refresh_task = None
    if _dashboard_lock.locked():
        # 기다리는 편집이 쌓이지 않게 앞선 편집이 끝난 뒤 한 번만 처리
        request_dashboard_refresh()
        return

    bot_manager = BotManager.get_instance()
    team_data_manager = bot_manager.get_team_data_manager()
    # 22시 전환 중에는 메시지 ID가 잠시 비어 새 대시보드가 생길 수 있음
    if is_scrim_expired(team_data_manager):
        return
    client = bot_manager.get_client()
    channel = client.get_channel(SCRIM_CHANNEL_ID) if client else None
    if channel is None:
        logger.warning(f"[스크림] 대시보드 갱신 건너뜀 - 채널 없음: {SCRIM_CHANNEL_ID}")
        return
    try:
        await _refresh_scrim_dashboard(channel)
    except Exception as e:
        logger.error(f"[스크림] 대시보드 갱신 실패: {e}", exc_info=True)


async def _refresh_scrim_dashboard(channel: discord.TextChannel) -> None:
    async with _dashboard_lock:
        try:
            await _edit_scrim_dashboard(channel)
        except BaseException as e:
            BotManager.get_instance().get_team_data_manager()._mmr_dirty = True
            if not isinstance(e, DISCORD_ERRORS):
                raise
            # 22시 전환 중 실패하면 신청 버튼이 비활성인 전날 화면이 그대로 남음
            if not isinstance(e, discord.HTTPException) or is_temporary(e):
                _schedule_dashboard_refresh(DASHBOARD_RETRY_SECONDS)
            raise


async def _render_team_image(team_data_manager, teams: dict, info: dict) -> bytes | None:
    try:
        BotManager.get_instance().get_team_processor().ensure_seeds_marked(teams)
    except Exception as e:
        logger.warning(f"[스크림] 시드 표시 실패, 갱신은 계속함: {e}")
    try:
        image = await asyncio.wait_for(
            ImageGenerator.generate_mmr_image_async(
                teams, unverified_teams=set(team_data_manager.unverified_teams), server_info=info,
            ),
            IMAGE_TIMEOUT_SECONDS,
        )
    except TimeoutError:
        logger.error(f"[스크림] 팀 MMR 이미지 생성이 {IMAGE_TIMEOUT_SECONDS}초 안에 끝나지 않음")
        return None
    return image.getvalue() if image else None


def _mmr_status(team_data_manager) -> str:
    updated = team_data_manager._last_success_at
    parts = ["팀 MMR"]
    if updated:
        same_day = datetime.fromtimestamp(updated, KST).date() == get_current_kst_time().date()
        parts.append(f"마지막 갱신 <t:{updated}:{'t' if same_day else 'f'}>")
    if team_data_manager.is_maintenance:
        parts.append("서버 점검 중")
    elif not updated:
        parts.append("확인 중")
    if team_data_manager.mmr_fail_count and not team_data_manager.is_maintenance:
        parts.append(f"{team_data_manager.mmr_fail_count}개 팀 갱신 실패")
    return ", ".join(parts)


def _mmr_text(teams: dict, unverified_teams: set) -> str:
    return "\n".join(
        f"{rank}. {inline_code(name)} {mmr_label(team, name in unverified_teams)}"
        for rank, (name, team) in enumerate(ImageGenerator._sort_teams(teams, unverified_teams), 1)
    )


async def _delete_old_mmr_message(channel: discord.TextChannel, team_data_manager) -> None:
    if not team_data_manager.mmr_message_id:
        return
    try:
        await channel.get_partial_message(team_data_manager.mmr_message_id).delete()
    except discord.NotFound:
        pass
    except DISCORD_ERRORS as e:
        logger.warning(f"[스크림] 이전 팀 MMR 메시지 삭제 실패, 다음 갱신 때 다시 시도: {e}")
        return
    team_data_manager.mmr_message_id = None
    team_data_manager.save_backup()


async def _edit_scrim_dashboard(channel: discord.TextChannel) -> None:
    team_data_manager = BotManager.get_instance().get_team_data_manager()
    date_info = get_next_scrim_date()

    scrim_day = team_data_manager.scrim_day or date_info['day']
    scrim_month = team_data_manager.scrim_month or date_info['month']

    scrim_date = resolve_scrim_date(scrim_month, scrim_day, get_current_kst_time().date())
    scrim_is_rest_day = bool(scrim_date) and (await get_rest_day_info(scrim_date))["is_rest_day"]

    info = await asyncio.to_thread(get_server_info)
    # 이미지를 그리는 동안 바뀐 팀은 다음 갱신에서 처리하도록 표시를 먼저 지움
    team_data_manager._mmr_dirty = False
    teams = dict(team_data_manager.teams)
    image = await _render_team_image(team_data_manager, teams, info) if teams else None
    if teams and not image:
        _schedule_dashboard_refresh(IMAGE_RETRY_SECONDS)

    view = TeamInputView(
        scrim_day=scrim_day,
        scrim_month=scrim_month,
        scrim_weekday=WEEKDAY_NAMES[scrim_date.weekday()] if scrim_date else date_info['weekday_name'],
        is_rest_day=scrim_is_rest_day,
        phase=team_data_manager.registration_phase(),
        team_count=len(teams),
        operate=info['operate'],
        mmr_status=_mmr_status(team_data_manager) if teams else "",
        mmr_text=_mmr_text(teams, team_data_manager.unverified_teams) if teams and not image else "",
    )

    new_id = await upsert_persistent_message(
        channel, team_data_manager.dashboard_message_id, view,
        lambda: [discord.File(BytesIO(image), filename=MMR_IMAGE_FILENAME)] if image else [],
    )
    if new_id != team_data_manager.dashboard_message_id:
        team_data_manager.dashboard_message_id = new_id
        team_data_manager.save_backup()
    await _delete_old_mmr_message(channel, team_data_manager)


async def _sync_scrim_dashboard(client: ScrimBot) -> None:
    guild = client.get_guild(settings.GUILD_ID)
    if not guild:
        logger.error(f"[스크림] 서버를 찾을 수 없음 - 서버 ID: {settings.GUILD_ID}")
        return

    channel = guild.get_channel(SCRIM_CHANNEL_ID)
    if not channel:
        logger.error(f"[스크림] 대시보드 채널을 찾을 수 없음 - 채널 ID: {SCRIM_CHANNEL_ID}")
        return

    team_data_manager = BotManager.get_instance().get_team_data_manager()

    if is_scrim_expired(team_data_manager):
        await transition_to_next_scrim(channel, _refresh_scrim_dashboard)
        return

    await _refresh_scrim_dashboard(channel)


async def setup_scrim_dashboard(client: ScrimBot) -> None:
    global _daily_reset_task

    set_dashboard_refresh_hook(request_dashboard_refresh)
    # 갱신이 실패해도 이미 올라간 대시보드의 버튼이 동작하도록 먼저 등록
    client.add_view(TeamInputView(scrim_day=1, scrim_month=1, scrim_weekday=WEEKDAY_NAMES[0]))
    try:
        await _sync_scrim_dashboard(client)
    finally:
        # 대시보드 연동이 실패해도 22시 전환 유지
        if _daily_reset_task is not None:
            _daily_reset_task.cancel()
        _daily_reset_task = asyncio.create_task(daily_reset_loop(client, _refresh_scrim_dashboard))

    logger.info("[스크림] 대시보드 연동 완료")
