from typing import TYPE_CHECKING, Dict, Optional
import discord
from discord import ButtonStyle, Color, SelectOption
from discord.ui import (
    ActionRow, Button, Container, LayoutView, MediaGallery, Section, Select, TextDisplay,
)

from bot.manager import BotManager
from config.logging_config import get_logger
from config.settings import settings
from utils.layout_helpers import (
    check_cooldown,
    custom_view, error_view, success_view, info_view,
    TimeoutEditView, permission_error_view,
    send_response,
    send_error_message,
    format_kr_date,
    inline_code,
    small,
)
from commands.team_pipeline import recall_failed_input, schedule_mmr_refresh
from models import user_team_cache
from models.team_data_manager import (
    PHASE_ASSIGNED, PHASE_CANCELLED, PHASE_CLOSED, PHASE_OPEN,
)
from models.warning_manager import MASTERS_NOT_DEDUCTED
from services import labs_renames
from utils.helpers import get_current_kst_time, get_team_members, is_admin, resolve_scrim_date, time_tag

from .modals import TeamEditModal, TeamModal

if TYPE_CHECKING:
    from models.team_data import TeamData

logger = get_logger('views')

ASSIGNMENT_CLOSED_CANCEL_MSG = "조편성이 끝나 팀을 취소할 수 없습니다."
ASSIGNMENT_CLOSED_FORCE_CANCEL_MSG = "조편성이 끝나 강제 취소할 수 없습니다."
NO_TEAMS_MSG = "신청된 팀이 없습니다."
NO_OWN_TEAM_MSG = "신청한 팀이 없습니다."
OPEN_INPUT_ERROR_MSG = "입력 창을 여는 중 오류가 발생했습니다.\n잠시 후 다시 시도해주세요."
TEAM_ALREADY_GONE_MSG = "이미 취소된 팀입니다."
MODAL_SERVER_ERROR_MSG = "Discord 서버 오류로 입력 창을 열지 못했습니다.\n잠시 후 다시 시도해주세요."
NO_SANCTIONS_MSG = "받은 제재가 없습니다."
SANCTION_LOOKUP_FAILED_MSG = "제재 기록을 불러오지 못했습니다.\n잠시 후 다시 시도해주세요."


MMR_IMAGE_FILENAME = 'mmr_table.png'

PHASE_COLOR = {PHASE_ASSIGNED: Color.blue(), PHASE_CANCELLED: Color.greyple(), PHASE_CLOSED: Color.greyple()}


def dashboard_status_line(phase: str, team_count: int, deadline: str) -> str:
    if phase == PHASE_ASSIGNED:
        return "### 조편성 완료"
    if phase == PHASE_CANCELLED:
        return "### 팀 부족으로 취소"
    if phase == PHASE_CLOSED:
        return f"### 신청 마감, {team_count}팀"
    line = f"### {deadline} 신청 마감, 현재 {team_count}팀"
    if team_count >= settings.TEAMS_PER_GROUP:
        return line
    return f"{line}\n{settings.TEAMS_PER_GROUP}팀 미만이면 스크림이 취소됩니다."


def my_sanctions_view(summary: dict) -> LayoutView:
    if not summary.get('has_records'):
        return info_view(NO_SANCTIONS_MSG)

    counts = f"주의 {summary['cautions']}회, 누적 경고 {summary['warnings']}회"
    fields = []
    restricted_until = summary.get('restricted_until')
    if restricted_until:
        fields.append((
            "참가 제한",
            f"{format_kr_date(restricted_until)}까지 스크림에 참가할 수 없습니다.\n{MASTERS_NOT_DEDUCTED}",
        ))
    lines = [
        f"{format_kr_date(item['date'])} {item['type']}: {item['reason'] or '사유 없음'}"
        for item in summary.get('history') or []
    ]
    if lines:
        fields.append(("최근 내역", "\n".join(lines)))
    color = Color.red() if restricted_until else Color.blue()
    return custom_view(counts, "", color, fields=fields)


def cancel_denied_msg(applicant_id: Optional[str]) -> str:
    target = f"신청자 <@{applicant_id}>" if applicant_id else "신청자"
    return f"팀 신청은 신청자나 디스코드 계정이 연결된 팀원만 취소할 수 있습니다.\n{target}에게 취소를 요청해주세요."


async def _send_cancel_dm(client: discord.Client, team_name: str, applicant_id: str, user: discord.abc.User) -> None:
    try:
        applicant = client.get_user(int(applicant_id)) or await client.fetch_user(int(applicant_id))
        await applicant.send(
            view=info_view(f"{user.mention} {inline_code(user.display_name)}님이 **{team_name}** 팀 신청을 취소했습니다."),
            allowed_mentions=discord.AllowedMentions.none(),
        )
        logger.info(f"[취소DM] 발송 - {team_name}")
    except discord.Forbidden:
        logger.warning(f"[취소DM] 발송 실패, DM 차단 - {team_name}")
    except Exception as e:
        logger.error(f"[취소DM] 발송 실패 - {team_name}: {e}", exc_info=True)


class TeamInputView(LayoutView):

    def __init__(
        self,
        *,
        scrim_day: int,
        scrim_month: int,
        scrim_weekday: str,
        is_rest_day: bool = False,
        phase: str = PHASE_OPEN,
        team_count: int = 0,
        operate: str = '',
        mmr_status: str = '',
        mmr_text: str = '',
    ):
        """mmr_status가 있으면 팀 MMR을 버튼 아래에 표시. mmr_text는 이미지를 만들지 못했을 때 대신 쓰는 목록"""
        super().__init__(timeout=None)

        scrim_label = "자율 스크림" if is_rest_day else "스크림"
        # 휴대폰에서 관리 버튼 옆 제목이 한 줄에 들어가도록 짧은 날짜 형식을 씀
        title = f"{scrim_month}/{scrim_day} ({scrim_weekday[:1]}) {scrim_label}"
        scrim_date = resolve_scrim_date(scrim_month, scrim_day, get_current_kst_time().date())
        deadline = time_tag(scrim_date, settings.TEAM_REGISTRATION_DEADLINE_HOUR)
        steps = []
        if phase == PHASE_OPEN:
            steps.append(f"{deadline} 조편성")
        if phase != PHASE_CANCELLED:
            if is_rest_day:
                steps.append(f"{time_tag(scrim_date, 19, 55)} 지정된 팀 방 설정 완료")
            steps.append(f"{time_tag(scrim_date, settings.SCRIM_START_HOUR)} 스크림 시작")

        notes = [f"{settings.TOTAL_ROUNDS}라운드", operate] if phase != PHASE_CANCELLED else []
        notes.append(settings.ANNOUNCEMENT_MESSAGE)
        if is_rest_day:
            notes.append(settings.CUSTOM_GAME_GUIDE_LINK)
        schedule_lines = [
            ", ".join(steps),
            "" if phase == PHASE_OPEN else f"{time_tag(scrim_date, settings.NEXT_SCRIM_OPEN_HOUR)} 다음 스크림 신청 시작",
            small(", ".join(note for note in notes if note)),
        ]
        schedule = "\n".join(line for line in schedule_lines if line)

        # 운영진만 쓰는 버튼이라 참가자 버튼 줄과 떼어 휴대폰에서도 3개가 한 줄에 남게 함
        self.manage_button = Button(label="관리", style=ButtonStyle.secondary, custom_id="scrim_dashboard_manage")
        self.manage_button.callback = self.manage_callback
        children = [
            Section(
                TextDisplay(content=f"## {title}\n{dashboard_status_line(phase, team_count, deadline)}"),
                accessory=self.manage_button,
            ),
            TextDisplay(content=schedule),
        ]

        # 고정 custom_id가 아니면 갱신마다 라우팅 키가 바뀌어 편집 직전 클릭이 실패
        registration_open = phase == PHASE_OPEN
        self.add_team_button = Button(
            label="신청 및 수정", style=ButtonStyle.primary,
            custom_id="scrim_dashboard_apply", disabled=not registration_open,
        )
        self.add_team_button.callback = self.add_team_callback
        self.cancel_team_button = Button(
            label="취소", style=ButtonStyle.secondary,
            custom_id="scrim_dashboard_cancel", disabled=not registration_open,
        )
        self.cancel_team_button.callback = self.cancel_team_callback
        self.my_sanctions_button = Button(
            label="내 제재", style=ButtonStyle.secondary, custom_id="scrim_dashboard_my_sanctions",
        )
        self.my_sanctions_button.callback = self.my_sanctions_callback
        # 팀이 많아도 버튼을 찾으려고 내리지 않게 표보다 먼저 둠
        children.append(ActionRow(self.add_team_button, self.cancel_team_button, self.my_sanctions_button))
        if mmr_status:
            children += [
                TextDisplay(content=small(mmr_status)),
                TextDisplay(content=mmr_text) if mmr_text
                else MediaGallery(discord.MediaGalleryItem(media=f"attachment://{MMR_IMAGE_FILENAME}")),
            ]
        self.add_item(Container(*children, accent_colour=PHASE_COLOR.get(phase, Color.green())))

    async def add_team_callback(self, interaction: discord.Interaction) -> None:
        if await check_cooldown(interaction):
            return
        try:
            team_data_manager = BotManager.get_instance().get_team_data_manager()

            # 입력을 다 쓴 뒤 마감 안내를 받지 않도록 창을 열기 전에 확인
            is_open, closed_reason = team_data_manager.check_team_time_rules(get_current_kst_time())
            if not is_open:
                await send_error_message(interaction, closed_reason)
                return

            user_team = team_data_manager.find_user_team(
                str(interaction.user.id), interaction.user
            )

            if user_team:
                await self._show_team_edit_modal(interaction, user_team, team_data_manager)
            else:
                # 방금 실패한 입력이 지난 신청 기록보다 우선
                prefill = recall_failed_input(str(interaction.user.id))
                if prefill is None:
                    prefill = labs_renames.refresh(
                        str(interaction.user.id), user_team_cache.get(str(interaction.user.id)) or {},
                    )
                modal = TeamModal(
                    default_team_name=prefill.get("team_name", ""),
                    default_players="\n".join(prefill.get("players", [])),
                    default_staff="\n".join(prefill.get("staff", [])),
                )
                if not interaction.response.is_done():
                    await interaction.response.send_modal(modal)
                else:
                    await send_error_message(interaction, OPEN_INPUT_ERROR_MSG)

        except discord.NotFound:
            logger.warning("[뷰] 팀 추가 interaction 만료")
        except discord.DiscordServerError as e:
            logger.warning(f"[뷰] 팀 추가 모달 표시 실패 - Discord 서버 오류 {e.status}")
            await send_error_message(interaction, MODAL_SERVER_ERROR_MSG)
        except Exception as e:
            logger.error(f"[뷰] 팀 추가 콜백 처리 실패: {e}", exc_info=True)
            await send_error_message(interaction, OPEN_INPUT_ERROR_MSG)
    
    async def cancel_team_callback(self, interaction: discord.Interaction) -> None:
        if await check_cooldown(interaction):
            return
        try:
            team_data_manager = BotManager.get_instance().get_team_data_manager()

            user_team = team_data_manager.find_team_to_cancel(interaction.user)

            if not user_team:
                logger.info(f"[팀취소시도] 팀 없음 | 요청자: {interaction.user}")
                await send_error_message(interaction, NO_OWN_TEAM_MSG)
                return

            logger.info(f"[팀취소시도] {user_team} | 요청자: {interaction.user}")

            team_data = team_data_manager.get_team_data(user_team)
            if team_data and not team_data_manager.can_cancel(team_data, str(interaction.user.id)):
                logger.info(f"[팀취소거부] {user_team} | 사유: 팀 계정 아님 | 요청자: {interaction.user}")
                await send_error_message(interaction, cancel_denied_msg(team_data.user_id))
                return

            confirm_view = ConfirmView(
                body=f"**{user_team}** 팀 신청을 취소하시겠습니까?",
                confirm_label="신청 취소",
                accent_colour=Color.orange(),
                error_text="팀 취소 중 오류가 발생했습니다.\n잠시 후 다시 시도해주세요.",
                on_confirm=lambda i: self._process_team_cancellation(i, user_team),
            )
            if not interaction.response.is_done():
                await interaction.response.send_message(view=confirm_view, ephemeral=True)
                confirm_view.message = await interaction.original_response()
            else:
                msg = await interaction.followup.send(view=confirm_view, ephemeral=True, wait=True)
                confirm_view.message = msg

        except discord.NotFound:
            logger.warning("[뷰] 팀 취소 interaction 만료")
        except Exception as e:
            logger.error(f"[뷰] 팀 취소 콜백 처리 실패: {e}", exc_info=True)
            await send_error_message(interaction, "팀 취소 중 오류가 발생했습니다.\n잠시 후 다시 시도해주세요.")
    
    
    async def _show_team_edit_modal(self, interaction: discord.Interaction, team_name: str, team_data_manager) -> None:
        try:
            team_data = team_data_manager.get_team_data(team_name)
            if not team_data:
                await send_error_message(interaction, "팀 정보를 찾을 수 없습니다.\n신청 및 수정을 다시 시도해주세요.")
                return

            team_mmr = team_data_manager.get_team_mmr(team_name) or 0.0

            team_info = (team_name, team_data, team_mmr)

            if interaction.response.is_done():
                logger.warning("[뷰] 이미 응답된 interaction - 팀 수정 모달 표시 불가")
                return
            draft = recall_failed_input(str(interaction.user.id), original_team_name=team_name)
            await interaction.response.send_modal(
                TeamEditModal(self, team_info, is_roster_change=False, draft=draft)
            )

        except discord.NotFound:
            logger.warning("[뷰] 팀 수정 모달 interaction 만료")
        except discord.DiscordServerError as e:
            logger.warning(f"[뷰] 팀 수정 모달 표시 실패 - Discord 서버 오류 {e.status}")
            await send_error_message(interaction, MODAL_SERVER_ERROR_MSG)
        except Exception as e:
            logger.error(f"[뷰] 팀 수정 모달 표시 실패: {e}", exc_info=True)
            await send_error_message(interaction, OPEN_INPUT_ERROR_MSG)
    
    async def _process_team_cancellation(self, interaction: discord.Interaction, team_name: str) -> LayoutView:
        try:
            team_data_manager = BotManager.get_instance().get_team_data_manager()

            if team_data_manager.is_team_assignment_started:
                logger.info(f"[팀취소거부] {team_name} | 사유: 조편성 완료")
                return error_view(ASSIGNMENT_CLOSED_CANCEL_MSG)

            team_info = team_data_manager.get_team_data(team_name)
            if team_info is None:
                logger.info(f"[팀취소거부] {team_name} | 사유: 팀 없음")
                return error_view(TEAM_ALREADY_GONE_MSG)
            # 확인 카드가 표시된 사이 팀이 바뀔 수 있음
            if not team_data_manager.can_cancel(team_info, str(interaction.user.id)):
                logger.info(f"[팀취소거부] {team_name} | 사유: 팀 계정 아님 | 요청자: {interaction.user}")
                return error_view(cancel_denied_msg(team_info.user_id))
            applicant_id = team_info.user_id if team_info.user_id != str(interaction.user.id) else None
            players, staff = get_team_members(team_info)

            success, failure_reason = await team_data_manager.remove_team(team_name)
            if not success:
                logger.warning(f"[팀취소거부] {team_name} | 사유: {failure_reason}")
                return error_view(failure_reason)

            players_str = ', '.join(players) if players else '없음'
            staff_str = ', '.join(staff) if staff else '없음'
            team_data_manager.log_action(
                "취소", interaction.user, team_name, players=players, staff=staff, ids=team_info.member_ids,
                applicant_id=applicant_id,
            )
            if applicant_id:
                team_data_manager.spawn_task(
                    _send_cancel_dm(interaction.client, team_name, applicant_id, interaction.user), keep=True,
                )
            logger.info(f"[팀취소] {team_name} | 요청자: {interaction.user} | 선수: [{players_str}] | 스태프: [{staff_str}]")

            schedule_mmr_refresh(team_data_manager)
            return success_view(f"**{team_name}** 팀 신청을 취소했습니다.")

        except Exception as e:
            logger.error(f"[뷰] 팀 취소 실패: {e}", exc_info=True)
            return error_view("팀 취소 중 오류가 발생했습니다.\n잠시 후 다시 시도해주세요.")

    async def my_sanctions_callback(self, interaction: discord.Interaction) -> None:
        if await check_cooldown(interaction):
            return
        try:
            await interaction.response.defer(ephemeral=True, thinking=True)
            warning_manager = BotManager.get_instance().get_warning_manager()
            summary = await warning_manager.get_member_sanctions(str(interaction.user.id))
            if summary is None:
                await send_error_message(interaction, SANCTION_LOOKUP_FAILED_MSG)
                return
            await send_response(interaction, my_sanctions_view(summary))
        except discord.NotFound:
            logger.warning("[뷰] 내 제재 interaction 만료")
        except Exception as e:
            logger.error(f"[뷰] 내 제재 조회 실패: {e}", exc_info=True)
            await send_error_message(interaction, SANCTION_LOOKUP_FAILED_MSG)

    async def manage_callback(self, interaction: discord.Interaction) -> None:
        if await check_cooldown(interaction):
            return
        try:
            if not is_admin(interaction.user):
                await send_response(interaction, permission_error_view())
                return

            team_data_manager = BotManager.get_instance().get_team_data_manager()
            # 조편성이 실패했거나 도중에 멈춘 날의 복구 수단
            if team_data_manager.assignment_needs_rerun():
                view = ConfirmView(
                    body="오늘 조편성이 끝나지 않았습니다.\n남은 단계부터 다시 실행합니다.",
                    confirm_label="다시 실행",
                    accent_colour=Color.orange(),
                    error_text="조편성을 다시 실행하지 못했습니다.\n잠시 후 다시 시도해주세요.",
                    on_confirm=self._rerun_assignment,
                )
                view.message = await send_response(interaction, view)
                return
            if team_data_manager.is_team_assignment_started:
                await send_error_message(interaction, ASSIGNMENT_CLOSED_FORCE_CANCEL_MSG)
                return

            teams = team_data_manager.get_all_teams()
            if not teams:
                await send_response(interaction, info_view(NO_TEAMS_MSG))
                return

            view = ForceCancelSelectView(self, teams)
            view.message = await send_response(interaction, view)

        except discord.NotFound:
            logger.warning("[뷰] 관리 interaction 만료")
        except Exception as e:
            logger.error(f"[뷰] 관리 콜백 처리 실패: {e}", exc_info=True)
            await send_error_message(interaction, "관리 화면을 여는 중 오류가 발생했습니다.\n잠시 후 다시 시도해주세요.")

    async def _rerun_assignment(self, interaction: discord.Interaction) -> LayoutView:
        if not is_admin(interaction.user):
            return permission_error_view()
        ok, message = BotManager.get_instance().get_team_data_manager().rerun_team_assignment()
        logger.info(f"[조편성] 다시 실행 요청 - {interaction.user} | {message}")
        return info_view(message) if ok else error_view(message)

    async def _execute_force_cancel(self, interaction: discord.Interaction, team_name: str) -> LayoutView:
        try:
            team_data_manager = BotManager.get_instance().get_team_data_manager()

            # 확인 대기 중 권한과 조편성 상태 변화 가능
            if not is_admin(interaction.user):
                return permission_error_view()
            if team_data_manager.is_team_assignment_started:
                return error_view(ASSIGNMENT_CLOSED_FORCE_CANCEL_MSG)

            team_info = team_data_manager.get_team_data(team_name)
            if team_info is None:
                logger.info(f"[강제취소거부] {team_name} | 사유: 팀 없음")
                return error_view(TEAM_ALREADY_GONE_MSG)

            players, staff = get_team_members(team_info)
            applicant_id = team_info.user_id

            success, failure_reason = await team_data_manager.remove_team(team_name)
            if not success:
                logger.warning(f"[강제취소거부] {team_name} | 사유: {failure_reason}")
                return error_view(failure_reason)

            players_str = ', '.join(players) if players else '없음'
            team_data_manager.log_action(
                "강제취소", interaction.user, team_name, players=players, staff=staff,
                ids=team_info.member_ids, applicant_id=applicant_id,
            )
            logger.info(f"[강제취소] {team_name} | 운영진: {interaction.user} | 선수: [{players_str}]")

            schedule_mmr_refresh(team_data_manager)
            return success_view(f"**{team_name}** 팀을 강제 취소했습니다.")

        except Exception as e:
            logger.error(f"[뷰] 강제취소 실행 실패: {e}", exc_info=True)
            return error_view("강제 취소 중 오류가 발생했습니다.\n잠시 후 다시 시도해주세요.")


class ConfirmView(TimeoutEditView):
    def __init__(
        self,
        *,
        body: str,
        confirm_label: str,
        accent_colour: Color,
        error_text: str,
        on_confirm,
    ):
        super().__init__()
        self._on_confirm = on_confirm
        self._error_text = error_text

        self.confirm_button = Button(label=confirm_label, style=ButtonStyle.danger)
        self.confirm_button.callback = self.confirm_callback
        self.add_item(Container(TextDisplay(content=body), ActionRow(self.confirm_button), accent_colour=accent_colour))

    async def confirm_callback(self, interaction: discord.Interaction) -> None:
        """on_confirm이 LayoutView를 돌려주면 확인 카드를 그 결과로 바꿈."""
        # 멈추지 않으면 on_timeout이 결과 카드를 시간 초과로 덮어씀
        self.stop()
        self.confirm_button.disabled = True
        try:
            await interaction.response.edit_message(view=self)
            result = await self._on_confirm(interaction)
        except discord.NotFound:
            logger.warning(f"[뷰] 확인 interaction 만료 - {self.confirm_button.label}")
            return
        except Exception as e:
            logger.error(f"[뷰] 확인 콜백 실패: {e}", exc_info=True)
            result = error_view(self._error_text)
        if isinstance(result, LayoutView):
            try:
                await interaction.edit_original_response(view=result)
            except Exception as e:
                logger.warning(f"[뷰] 확인 결과 표시 실패 - {self.confirm_button.label}: {e}")

    async def on_timeout(self) -> None:
        logger.info(f"[뷰] 확인 시간 만료 - {self.confirm_button.label}")
        await super().on_timeout()


_SELECT_OPTION_LIMIT = 25  # Discord Select 옵션 상한


class ForceCancelSelectView(TimeoutEditView):
    def __init__(self, parent_view: Optional['TeamInputView'], teams: Dict[str, 'TeamData']):
        super().__init__()
        self.parent_view = parent_view

        card = Container(TextDisplay(content="## 팀 강제 취소"), accent_colour=Color.orange())
        sorted_names = sorted(teams.keys())
        for start in range(0, len(sorted_names), _SELECT_OPTION_LIMIT):
            chunk = sorted_names[start:start + _SELECT_OPTION_LIMIT]
            options = [
                SelectOption(
                    label=f"{name} MMR {getattr(teams[name], 'mmr', 0.0):.0f}"[:100],
                    value=name,
                    description=(', '.join(getattr(teams[name], 'players', [])[:3]) or '선수 없음')[:100],
                )
                for name in chunk
            ]
            select = Select(placeholder="팀 선택", options=options)
            select.callback = self.team_select_callback
            card.add_item(ActionRow(select))
        self.add_item(card)

    async def team_select_callback(self, interaction: discord.Interaction) -> None:
        try:
            # 다중 Select 중 발화한 쪽은 raw payload로만 구분 가능
            values = (interaction.data or {}).get("values") or []
            selected = values[0] if values else None
            if not selected:
                await send_response(interaction, error_view("선택된 팀을 확인할 수 없습니다.\n팀을 다시 선택해주세요."))
                return

            parent_view = self.parent_view

            async def _confirm_force_cancel(inter: discord.Interaction, team_name: str = selected) -> Optional[LayoutView]:
                if parent_view is None:
                    return None
                return await parent_view._execute_force_cancel(inter, team_name)

            confirm_view = ConfirmView(
                body=f"**{selected}** 팀을 강제 취소하시겠습니까?",
                confirm_label="강제 취소",
                accent_colour=Color.red(),
                error_text="강제 취소 중 오류가 발생했습니다.\n잠시 후 다시 시도해주세요.",
                on_confirm=_confirm_force_cancel,
            )
            self.stop()  # 멈추지 않으면 on_timeout이 확인 뷰를 덮어씀
            await interaction.response.edit_message(view=confirm_view)
            confirm_view.message = await interaction.original_response()
        except discord.InteractionResponded:
            pass
        except discord.NotFound:
            logger.warning("[뷰] 강제취소 팀 선택 interaction 만료")
        except Exception as e:
            logger.error(f"[뷰] 강제취소 팀 선택 실패: {e}", exc_info=True)
            await send_response(interaction, error_view("팀 선택 중 오류가 발생했습니다.\n잠시 후 다시 시도해주세요."))

