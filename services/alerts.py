"""운영진이 봐야 하는 알림을 security 채널에 보냄. 역할 멘션 없이 알림만 남김."""
from typing import Optional

import discord

from config.logging_config import get_logger
from config.settings import settings
from utils.layout_helpers import DISCORD_ERRORS

logger = get_logger('alerts')


async def send(client: Optional[discord.Client], view: discord.ui.LayoutView) -> None:
    channel = client.get_channel(settings.ALERT_CHANNEL_ID) if client else None
    if channel is None:
        logger.error(f"[알림] 알림 채널을 찾지 못해 건너뜀 - 채널 ID: {settings.ALERT_CHANNEL_ID}")
        return
    try:
        await channel.send(view=view, allowed_mentions=discord.AllowedMentions.none())
    except DISCORD_ERRORS as e:
        logger.warning(f"[알림] 알림 채널 게시 실패: {type(e).__name__} {getattr(e, 'status', '')}".rstrip())
