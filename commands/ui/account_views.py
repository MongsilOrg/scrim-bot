"""같은 이름을 쓰는 계정이 여럿일 때 팀원의 계정을 고르는 화면"""
from typing import Awaitable, Callable, Dict, List

import discord
from discord import ButtonStyle, Color, SelectOption
from discord.ui import ActionRow, Button, Container, LayoutView, Select, TextDisplay

from config.logging_config import get_logger
from models.team_accounts import NameMatch
from utils.layout_helpers import DISCORD_ERRORS, inline_code, processing_view, status_card, timeout_view
from utils.validators import normalize_nickname_for_comparison

logger = get_logger('account_views')

# 상호작용 토큰이 15분 뒤 만료되어 그 전에 닫아야 안내를 표시할 수 있음
TIMEOUT_SECONDS = 600
# 메시지 하나에 구성 요소 40개까지. 이름마다 3개를 쓰고 나머지 이름은 다시 실행할 때 물음
MAX_NAMES = 12
MAX_OPTIONS = 25
MAX_LINES = 40

NO_MENTIONS = discord.AllowedMentions.none()

SubmitAccounts = Callable[[discord.Interaction, Dict[str, List[str]], discord.Message], Awaitable[None]]


def _account_line(member: discord.Member) -> str:
    return f"{member.mention} {inline_code(member.name)}"


def account_note(match: NameMatch) -> str:
    return f"{inline_code(match.name)} {_account_line(match.members[0])}"


def _other_names(member: discord.Member, key: str) -> str:
    names = (("별명", member.nick), ("표시 이름", member.global_name))
    return ', '.join(f"{label} {name}" for label, name in names if name and normalize_nickname_for_comparison(name) != key)


class AccountSelectView(LayoutView):
    def __init__(self, matches: List[NameMatch], *, label: str, closed_text: str, on_submit: SubmitAccounts):
        super().__init__(timeout=TIMEOUT_SECONDS)
        matches = matches[:MAX_NAMES]
        self._closed_text = closed_text
        self._on_submit = on_submit
        self._edit = None
        self.chosen: Dict[str, List[str]] = {match.key: [match.account] if match.account else [] for match in matches}

        card = Container(
            TextDisplay("## 팀원 계정 선택\n같은 이름을 쓰는 계정이 여럿입니다."), accent_colour=Color.blue(),
        )
        self.selects: List[Select] = []
        for match in matches:
            members = match.members[:MAX_OPTIONS]
            shown = MAX_LINES // len(matches)
            lines = [inline_code(match.name), *map(_account_line, members[:shown])]
            if len(members) > shown:
                lines.append(f"외 {len(members) - shown}개")
            card.add_item(TextDisplay('\n'.join(lines)))
            select = Select(placeholder="계정 선택", options=[
                SelectOption(
                    label=member.name, value=str(member.id), description=_other_names(member, match.key) or None,
                    default=str(member.id) == match.account,
                ) for member in members
            ])
            select.callback = self._select_callback(match.key, select)
            self.selects.append(select)
            card.add_item(ActionRow(select))
        self.add_item(card)

        self.submit_button = Button(label=label, style=ButtonStyle.primary, disabled=not all(self.chosen.values()))
        self.submit_button.callback = self.submit_callback
        self.add_item(ActionRow(self.submit_button))

    async def show(self, edit: Callable[..., Awaitable]) -> None:
        """edit은 지금 메시지를 이 화면으로 바꾸는 함수"""
        self._edit = edit
        await edit(view=self, allowed_mentions=NO_MENTIONS)

    def _select_callback(self, key: str, select: Select):
        async def callback(interaction: discord.Interaction) -> None:
            self.chosen[key] = list(select.values)
            for option in select.options:
                option.default = option.value in select.values
            self.submit_button.disabled = not all(self.chosen.values())
            await interaction.response.edit_message(view=self, allowed_mentions=NO_MENTIONS)
            self._edit = interaction.edit_original_response
        return callback

    async def submit_callback(self, interaction: discord.Interaction) -> None:
        # 멈추지 않으면 on_timeout이 결과 카드를 시간 초과로 덮어씀
        self.stop()
        try:
            await interaction.response.edit_message(view=processing_view("팀 정보를 확인하고 있습니다."))
            message = await interaction.original_response()
        except DISCORD_ERRORS as e:
            logger.warning(f"[계정선택] 처리 중 표시 실패: {e}")
            return
        await self._on_submit(interaction, self.chosen, message)

    async def on_timeout(self) -> None:
        try:
            await self._edit(view=timeout_view(self._closed_text, title="시간 초과"))
        except DISCORD_ERRORS as e:
            logger.warning(f"[계정선택] 시간 초과 안내 실패: {e}")


class AccountResultView(LayoutView):
    """결과 카드. 자동으로 정한 계정이 틀렸을 때 바꿀 수 있음"""

    def __init__(self, text: str, color: Color, *, message: discord.Message, on_change: Callable[[discord.Interaction], Awaitable[None]]):
        super().__init__(timeout=TIMEOUT_SECONDS)
        self._message = message
        self._on_change = on_change
        self.add_item(status_card(text, color))
        self.change_button = Button(label="계정 바꾸기", style=ButtonStyle.secondary)
        self.change_button.callback = self.change_callback
        self._row = ActionRow(self.change_button)
        self.add_item(self._row)

    async def change_callback(self, interaction: discord.Interaction) -> None:
        self.stop()
        await self._on_change(interaction)

    async def on_timeout(self) -> None:
        self.remove_item(self._row)
        try:
            await self._message.edit(view=self, allowed_mentions=NO_MENTIONS)
        except DISCORD_ERRORS as e:
            logger.debug(f"[계정선택] 버튼 제거 실패: {e}")
