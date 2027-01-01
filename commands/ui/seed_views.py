"""시드 명단과 비슷하게 신청했을 때 시드 명단으로 바꿀지 묻는 화면"""
from typing import Awaitable, Callable

import discord
from discord import ButtonStyle, Color
from discord.ui import ActionRow, Button, Container, LayoutView, TextDisplay
from discord.utils import escape_markdown

from config.logging_config import get_logger
from config.settings import settings
from services import seed_check
from services.seed_check import SeedCheck
from utils.layout_helpers import DISCORD_ERRORS, error_view, processing_view, status_card, timeout_view

from .account_views import NO_MENTIONS, TIMEOUT_SECONDS

logger = get_logger('seed_views')

Press = Callable[[discord.Interaction, discord.Message], Awaitable[None]]


def _bold(names) -> str:
    return ', '.join(f"**{escape_markdown(name)}**" for name in names)


def _question(found: SeedCheck, action: str, *, loses: bool) -> str:
    result = "시드권이 없어집니다." if loses else "시드권을 받지 못합니다."
    lines = [f"이대로 {action}하면 {_bold([found.seed_name])} {result}"]
    for label, names in (
        ("빠진 선수", found.missing), ("스태프로 입력한 선수", found.as_staff), ("시드 명단에 없는 선수", found.extra),
    ):
        if names:
            lines.append(f"{label}: {_bold(names)}")
    return "\n".join(lines)


def result_line(found: SeedCheck) -> str:
    """결과 카드의 시드권 줄. 등록된 시드팀이 없으면 빈 문자열"""
    name = escape_markdown(found.seed_name)
    return {
        seed_check.UNKNOWN: "시드권: 확인하지 못함\n시드권은 조편성 때 다시 확인합니다.",
        seed_check.OFF: "",
        seed_check.SEED: f"시드권: **{name or '있음'}**",
        seed_check.RENAMED: f"시드권: {name} 확인 중\n조편성 전에 닉네임 변경이 확인되면 시드권을 받습니다.",
    }.get(found.status, "시드권: 없음")


class SeedCheckView(LayoutView):
    def __init__(
        self, found: SeedCheck, *, action: str, loses: bool, user_id: int, message: discord.Message,
        on_seed: Press, on_keep: Press, error: str = "", qna: str = "",
    ):
        """action은 신청이나 수정. error는 시드 명단으로 신청하지 못한 이유, qna는 #qna에 글을 남기기 전에 누를 버튼 이름"""
        super().__init__(timeout=TIMEOUT_SECONDS)
        self._action = action
        self._user_id = user_id
        self._message = message
        self.seed_button = Button(label=f"시드 명단으로 {action}", style=ButtonStyle.primary)
        self.keep_button = Button(label=f"그대로 {action}", style=ButtonStyle.secondary)
        self.seed_button.callback = self._press(on_seed)
        self.keep_button.callback = self._press(on_keep)

        if error:
            self.add_item(status_card(error, Color.red()))
        card = Container(TextDisplay(_question(found, action, loses=loses)), accent_colour=Color.orange())
        if qna and settings.QNA_CHANNEL_ID:
            card.add_item(TextDisplay(f"시드 명단이 잘못됐다면 {qna}한 뒤 <#{settings.QNA_CHANNEL_ID}>에 글을 남겨주세요."))
        card.add_item(ActionRow(self.seed_button, self.keep_button))
        self.add_item(card)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id == self._user_id:
            return True
        await interaction.response.send_message(view=error_view("신청자만 선택할 수 있습니다."), ephemeral=True)
        return False

    def _press(self, action: Press):
        async def callback(interaction: discord.Interaction) -> None:
            if self.is_finished():
                # 두 번 누르면 두 번째 신청이 첫 결과를 중복 오류로 덮어씀
                await interaction.response.defer()
                return
            self.stop()
            try:
                await interaction.response.edit_message(view=processing_view("팀 정보를 확인하고 있습니다."))
                message = await interaction.original_response()
            except DISCORD_ERRORS as e:
                logger.warning(f"[시드확인] 처리 중 표시 실패: {e}")
                return
            await action(interaction, message)
        return callback

    async def on_timeout(self) -> None:
        try:
            await self._message.edit(view=timeout_view(
                f"10분 안에 선택하지 않아 팀을 {self._action}하지 못했습니다.\n신청 및 수정을 다시 눌러주세요."
            ))
        except DISCORD_ERRORS as e:
            logger.warning(f"[시드확인] 시간 초과 안내 실패: {e}")
