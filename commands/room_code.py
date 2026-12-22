import asyncio
import re
from collections import defaultdict
from datetime import datetime, timedelta

import aiohttp
import discord
from discord import ButtonStyle
from discord.ui import ActionRow, Button, Container, DynamicItem, LayoutView, TextDisplay

from config.logging_config import get_logger
from config.settings import settings
from services.holidays_api import get_rest_day_info
from utils import operator_log
from utils.layout_helpers import (
    error_view, is_interaction_expired, permission_error_view, send_response, warning_view,
)
from utils.helpers import (
    get_current_kst_time,
    get_group_letter,
    get_group_role_mention,
    get_start_of_day_utc,
    is_admin,
)

logger = get_logger('room_code')

MAIN_WEATHERS = {1: "모래바람", 2: "비", 3: "쾌청", 4: "흐림"}
SUB_WEATHERS = ["무풍", "강풍", "벼락", "자색 안개"]

assert len(MAIN_WEATHERS) == settings.TOTAL_ROUNDS, (
    "MAIN_WEATHERS 는 라운드당 하나씩 정의되어야 합니다"
)

ROUND_OVERFLOW_TEXT = (
    f"오늘 {settings.TOTAL_ROUNDS}라운드 공지를 모두 게시했습니다.\n"
    "라운드 번호가 틀렸다면 운영진에게 알려주세요."
)


def clean_room_code(room_code: str) -> str:
    return room_code.replace(" ", "").replace("\t", "").replace("\n", "")


def validate_room_code(room_code: str) -> bool:
    cleaned_code = clean_room_code(room_code)
    return bool(re.match(r'^\d{6}$', cleaned_code))


def calculate_round_start_time(current_time: datetime) -> datetime:
    if current_time.hour < settings.SCRIM_START_HOUR:
        round_start = current_time.replace(hour=settings.SCRIM_START_HOUR, minute=0, second=0, microsecond=0)
    else:
        round_start = current_time + timedelta(minutes=5)
    return round_start


# 같은 채널의 몽실봇 라운드 안내는 "-# 2라운드"로 시작해 걸리지 않음
_NOTICE_HEADER = re.compile(r'## \d+라운드')


def _is_scrim_notice_message(message: discord.Message) -> bool:
    try:
        for component in message.components:
            for child in getattr(component, 'children', []):
                content = getattr(child, 'content', '') or ''
                if _NOTICE_HEADER.match(content):
                    return True
    except Exception:
        logger.debug("[명령어] 공지 메시지 컴포넌트 판별 실패", exc_info=True)
    return False


def _chosen_sub_weather(message: discord.Message) -> str | None:
    """공지에 표시된 서브 날씨, 아직 고르지 않았으면 None"""
    for component in getattr(message, 'components', None) or []:
        for child in getattr(component, 'children', None) or []:
            content = getattr(child, 'content', '') or ''
            for name in re.findall(r'`([^`]+)`', content):
                if name in SUB_WEATHERS:
                    return name
    return None


async def _today_notices(channel: discord.TextChannel) -> list:
    start_utc = get_start_of_day_utc()
    return [m async for m in channel.history(after=start_utc, limit=None) if _is_scrim_notice_message(m)]


def used_sub_weathers(notices: list) -> list[str]:
    """남아 있는 공지에서 고른 서브 날씨. 공지를 지우면 그 날씨도 다시 고를 수 있음"""
    return [w for w in map(_chosen_sub_weather, notices) if w]


async def get_round_number(channel: discord.TextChannel) -> int:
    return len(await _today_notices(channel)) + 1


# 라운드와 날씨는 채널 기록에서 구하므로 같은 채널의 공지와 날씨 선택을 한 번에 하나씩 처리
_channel_locks: defaultdict[int, asyncio.Lock] = defaultdict(asyncio.Lock)


class RoomCodeView(LayoutView):
    def __init__(
        self,
        round_number: int,
        cleaned_room_code: str,
        weather_value: str,
        round_start_str: str,
        role_mention: str = "",
        group_letter: str | None = None,
        weather_options: list[str] | None = None,
    ):
        super().__init__(timeout=None)
        self.round_number = round_number
        self.cleaned_room_code = cleaned_room_code
        self.weather_value = weather_value
        self.round_start_str = round_start_str
        self.role_mention = role_mention
        self.group_letter = group_letter

        header = f"## {round_number}라운드"
        if role_mention:
            header += f"\n{role_mention}"

        children: list = [
            TextDisplay(content=header),
            TextDisplay(content=f"# `{cleaned_room_code}`"),
            TextDisplay(content=f"날씨 {weather_value}\n시작 `{round_start_str}`"),
        ]

        self.add_item(Container(*children, accent_colour=discord.Color.blue()))

        if weather_options and group_letter:
            buttons = [
                WeatherButton(group_letter, round_number, cleaned_room_code, round_start_str, SUB_WEATHERS.index(name))
                for name in weather_options
            ]
            self.add_item(ActionRow(*buttons))


class WeatherButton(
    DynamicItem[Button],
    template=r"scrim:weather:(?P<group>[A-Z]):(?P<round>\d+):(?P<code>\d{6}):(?P<start>\d{4}):(?P<index>\d)",
):
    def __init__(self, group_letter: str, round_number: int, room_code: str, round_start_str: str, weather_index: int):
        self.group_letter = group_letter
        self.round_number = round_number
        self.room_code = room_code
        self.round_start_str = round_start_str
        self.weather_index = weather_index
        start = round_start_str.replace(":", "")
        super().__init__(Button(
            label=SUB_WEATHERS[weather_index],
            style=ButtonStyle.secondary,
            custom_id=f"scrim:weather:{group_letter}:{round_number}:{room_code}:{start}:{weather_index}",
        ))

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: Button, match) -> "WeatherButton":
        start = match["start"]
        return cls(
            match["group"], int(match["round"]), match["code"],
            f"{start[:2]}:{start[2:]}", int(match["index"]),
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        denied = await _sub_weather_denial(interaction.user, self.group_letter)
        if denied:
            await send_response(interaction, permission_error_view(denied))
            return
        if self.weather_index >= len(SUB_WEATHERS):
            await send_response(interaction, error_view("알 수 없는 날씨입니다."))
            return

        weather_name = SUB_WEATHERS[self.weather_index]
        try:
            # 채널 기록 확인이 3초 응답 제한을 넘길 수 있음
            await interaction.response.defer()
            async with _channel_locks[interaction.channel.id]:
                taken = await _taken_text(interaction, weather_name)
                if taken:
                    await send_response(interaction, error_view(taken))
                    return
                await self._show_choice(interaction, weather_name)
        except Exception as e:
            log = logger.warning if is_interaction_expired(e) else logger.error
            log(f"[날씨] 서브 날씨 선택 실패: {e}", exc_info=not is_interaction_expired(e))
            await send_response(interaction, error_view("서브 날씨를 표시하지 못했습니다.\n다시 선택해주세요."))
            return
        operator_log.record(interaction.user, self.group_letter, self.round_number, 'weather')
        logger.info(f"[날씨] {self.group_letter}조 {self.round_number}R 서브 날씨 선택: {weather_name}, 선택: {interaction.user}")

    async def _show_choice(self, interaction: discord.Interaction, weather_name: str) -> None:
        main_weather = MAIN_WEATHERS.get(self.round_number, "알 수 없음")
        role_mention = get_group_role_mention(interaction.guild, self.group_letter) if interaction.guild else ""

        new_view = RoomCodeView(
            round_number=self.round_number,
            cleaned_room_code=self.room_code,
            weather_value=f"`{main_weather}`, `{weather_name}`",
            round_start_str=self.round_start_str,
            role_mention=role_mention,
            group_letter=self.group_letter,
        )

        await interaction.edit_original_response(view=new_view)


async def _taken_text(interaction: discord.Interaction, weather_name: str) -> str:
    """고를 수 없는 날씨면 그 이유. 버튼을 만든 뒤 다른 라운드에서 같은 날씨를 골랐을 수 있음"""
    notices = await _today_notices(interaction.channel)
    current = [m for m in notices if m.id == interaction.message.id]
    if used_sub_weathers(current):
        return "이 라운드의 서브 날씨는 이미 골랐습니다."
    if weather_name in used_sub_weathers([m for m in notices if m not in current]):
        return "다른 라운드에서 이미 고른 날씨입니다.\n다른 날씨를 선택해주세요."
    return ''


def _can_post_room_code(member: discord.Member, group_letter: str) -> bool:
    if is_admin(member):
        return True
    role_name = f"{group_letter}조"
    return any(role.name == role_name for role in getattr(member, 'roles', []))


REST_DAY_CHECK_TIMEOUT = 2.0


async def _is_rest_day_today() -> bool:
    # 버튼 응답 3초 제한. shield로 조회는 끝까지 실행해 캐시를 채움
    try:
        info = await asyncio.wait_for(asyncio.shield(get_rest_day_info()), REST_DAY_CHECK_TIMEOUT)
    except Exception:
        logger.warning("[날씨] 휴무일 판정 실패 - 평일로 처리", exc_info=True)
        return False
    return bool(info.get("is_rest_day"))


async def _sub_weather_denial(member: discord.Member, group_letter: str) -> str | None:
    """고를 수 있으면 None, 고를 수 없으면 거부 문구."""
    if is_admin(member):
        return None
    if not await _is_rest_day_today():
        return "서브 날씨는 운영진만 고를 수 있습니다."
    if _can_post_room_code(member, group_letter):
        return None
    return f"서브 날씨는 운영진과 {group_letter}조 참가자만 고를 수 있습니다."


NOTICE_MAX_ATTEMPTS = 3
SAME_CODE_WINDOW = timedelta(minutes=1)
NOTICE_RETRYABLE_ERRORS = (aiohttp.ClientError, ConnectionResetError, asyncio.TimeoutError, discord.DiscordServerError)


def _has_room_code(message: discord.Message, room_code: str) -> bool:
    return any(
        f"`{room_code}`" in (getattr(child, 'content', '') or '')
        for component in getattr(message, 'components', None) or []
        for child in getattr(component, 'children', None) or []
    )


async def _notice_already_posted(channel, room_code: str, bot_user, since: datetime) -> bool:
    try:
        async for message in channel.history(after=since, limit=20):
            if bot_user is not None and getattr(message.author, 'id', None) != bot_user.id:
                continue
            if not _is_scrim_notice_message(message):
                continue
            if _has_room_code(message, room_code):
                return True
    except Exception as e:
        logger.warning(f"[명령어] 공지 중복 확인 실패: {e}")
    return False


async def _send_notice_to_channel(channel, send_kwargs: dict) -> bool:
    try:
        await channel.send(**send_kwargs)
        return True
    except Exception as e:
        logger.error(f"[명령어] 채널에 방코드 공지 전송 실패: {e}", exc_info=True)
        return False


async def _post_notice(interaction: discord.Interaction, send_kwargs: dict, room_code: str) -> bool:
    # 응답 유실로 보이는 오류도 서버에는 반영됐을 수 있어 재전송 전에 채널을 확인
    channel = interaction.channel
    bot_user = interaction.client.user
    for attempt in range(1, NOTICE_MAX_ATTEMPTS + 1):
        try:
            await interaction.followup.send(**send_kwargs)
            return True
        except discord.NotFound:
            logger.warning("[명령어] Interaction 만료 - 채널로 직접 전송")
            return await _send_notice_to_channel(channel, send_kwargs)
        except NOTICE_RETRYABLE_ERRORS as e:
            logger.warning(f"[명령어] 방코드 공지 전송 오류 - 시도 {attempt}/{NOTICE_MAX_ATTEMPTS}: {e}")
            if await _notice_already_posted(channel, room_code, bot_user, interaction.created_at):
                logger.info("[명령어] 오류 응답이었지만 공지는 이미 게시됨 - 재전송 생략")
                return True
            if attempt < NOTICE_MAX_ATTEMPTS:
                await asyncio.sleep(attempt)
        except Exception as e:
            logger.error(f"[명령어] 방코드 공지 전송 실패: {e}", exc_info=True)
            return False
    logger.error("[명령어] 방코드 공지 재시도 소진 - 채널로 직접 전송")
    return await _send_notice_to_channel(channel, send_kwargs)


async def _announce_round(interaction: discord.Interaction, group_letter: str, cleaned_room_code: str) -> None:
    now = get_current_kst_time()
    round_start_time = calculate_round_start_time(now)

    try:
        notices = await _today_notices(interaction.channel)
    except Exception as e:
        logger.error(f"[명령어] 채널 기록 조회 실패: {e}", exc_info=True)
        await send_response(interaction, error_view("채널 기록을 읽지 못해 라운드를 확인하지 못했습니다.\n잠시 뒤 다시 입력해주세요."))
        return
    # 두 사람이 같은 코드를 함께 입력하면 두 번째 공지가 다음 라운드로 올라감
    since = interaction.created_at - SAME_CODE_WINDOW
    if any(m.created_at > since and _has_room_code(m, cleaned_room_code) for m in notices):
        await send_response(interaction, warning_view("방금 공지한 방 코드입니다."))
        return

    round_number = len(notices) + 1
    if round_number > settings.TOTAL_ROUNDS:
        logger.info(f"[명령어] 라운드 초과 방코드 거절 - 사용자: {interaction.user}, 조: {group_letter}조, 코드: {cleaned_room_code}")
        await send_response(interaction, warning_view(ROUND_OVERFLOW_TEXT))
        return

    main_weather = MAIN_WEATHERS.get(round_number, "알 수 없음")
    weather_options = None
    weather_warning = None

    selected = used_sub_weathers(notices)
    available = [w for w in SUB_WEATHERS if w not in selected]

    expected_selected = round_number - 1
    if len(selected) < expected_selected:
        missed = expected_selected - len(selected)
        weather_warning = f"이전 라운드 공지 {missed}개에서 서브 날씨를 선택하지 않았습니다.\n이전 공지의 날씨 버튼으로 선택해주세요."

    if len(available) == 1:
        sub_weather = available[0]
        weather_value = f"`{main_weather}`, `{sub_weather}`"
    elif len(available) == 0:
        weather_value = f"`{main_weather}`"
    else:
        weather_value = f"`{main_weather}`, 서브 날씨는 아래 버튼으로 선택해주세요."
        weather_options = available

    role_mention = get_group_role_mention(interaction.guild, group_letter)
    if not role_mention:
        logger.warning(f"[명령어] 조별 역할을 찾을 수 없음 - 역할: {group_letter}조")

    room_code_view = RoomCodeView(
        round_number=round_number,
        cleaned_room_code=cleaned_room_code,
        weather_value=weather_value,
        round_start_str=round_start_time.strftime('%H:%M'),
        role_mention=role_mention,
        group_letter=group_letter,
        weather_options=weather_options,
    )

    send_kwargs = {"view": room_code_view}
    if role_mention:
        send_kwargs["allowed_mentions"] = discord.AllowedMentions(roles=True)

    posted = await _post_notice(interaction, send_kwargs, cleaned_room_code)
    if not posted:
        await send_response(interaction, error_view("방 코드를 공지하지 못했습니다.\n잠시 뒤 다시 입력해주세요."))
        return

    logger.debug(f"[명령어] Round {round_number} 방코드 공지 완료: {cleaned_room_code}")
    operator_log.record(interaction.user, group_letter, round_number, 'room_code')
    if weather_warning:
        try:
            await interaction.followup.send(view=warning_view(weather_warning), ephemeral=True)
        except Exception as e:
            logger.warning(f"[명령어] 날씨 경고 전송 실패: {e}")


async def 방코드(interaction: discord.Interaction, room_code: str) -> None:
    try:
        if not isinstance(interaction.channel, discord.TextChannel):
            try:
                await send_response(interaction, error_view("이 명령어는 텍스트 채널에서만 사용할 수 있습니다."))
            except discord.NotFound:
                logger.warning("[명령어] Interaction 만료됨")
            return

        if not validate_room_code(room_code):
            try:
                await send_response(interaction, error_view("방 코드는 6자리 숫자로 입력해주세요.\n예: `123456`"))
            except discord.NotFound:
                logger.warning("[명령어] Interaction 만료됨")
            return

        group_letter = get_group_letter(interaction.channel.id)
        if not group_letter:
            await send_response(interaction, error_view("방 코드는 조별 채널에서만 공지할 수 있습니다."))
            return
        if not _can_post_room_code(interaction.user, group_letter):
            logger.info(f"[명령어] 방코드 권한 없음 - 사용자: {interaction.user}, 조: {group_letter}조")
            await send_response(interaction, permission_error_view(f"운영진과 {group_letter}조 참가자만 방 코드를 공지할 수 있습니다."))
            return

        # 채널 기록 스캔이 3초 응답 제한을 넘김
        try:
            await interaction.response.defer()
        except discord.NotFound:
            logger.warning("[명령어] Interaction 만료되어 defer 불가 - 채널로 직접 전송")

        async with _channel_locks[interaction.channel.id]:
            await _announce_round(interaction, group_letter, clean_room_code(room_code))

    except Exception as e:
        logger.error(f"[명령어] 방코드 처리 중 예상치 못한 오류: {e}", exc_info=True)
        await send_response(interaction, error_view("방 코드를 공지하지 못했습니다.\n채널에 공지가 없으면 다시 입력해주세요."))
