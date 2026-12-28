import asyncio
import time
from datetime import date
from typing import List, Optional, Set, Tuple, TYPE_CHECKING

import discord
from discord.ui import Container, LayoutView, MediaGallery, TextDisplay

from commands.ui.roster_views import GroupRosterView, build_rest_day_guide_view
from utils.layout_helpers import DISCORD_ERRORS, error_view, format_kr_date, inline_code, warning_view
from config.logging_config import get_logger
from config.settings import settings
from models import role_requests, team_accounts
from services import alerts, labs_api
from services.image_generator import ImageHeader
from services.notion_api import get_server_info
from utils.helpers import (
    KST, get_current_kst_time, get_group_letter,
    get_group_role_mention,
)

if TYPE_CHECKING:
    from models.team_data_manager import TeamDataManager
    from models.team_processor import TeamProcessor
    from models.team_data import TeamData

logger = get_logger('discord_service')

GROUP_IMAGE_FILENAME = 'group_mmr_table.png'
# 봇 권한이 사라지면 전원이 실패해 메시지 글자 수 한도를 넘음
MAX_FAILED_MEMBERS = 20
MAX_SAME_NAMES = 5


class DiscordService:
    def __init__(self, processor: "TeamProcessor", team_data_manager: "TeamDataManager"):
        self._processor = processor
        self._team_data_manager = team_data_manager

    async def send_global_announcement(self, guild: discord.Guild, groups: List[List], unmatched_teams: List[Tuple[str, "TeamData", float]] = None) -> bool:
        try:
            notice_channel = guild.get_channel(settings.NOTICE_CHANNEL_ID)
            if not notice_channel:
                logger.error("[Discord] 전체 공지 채널을 찾을 수 없음")
                return False

            date_str = format_kr_date(get_current_kst_time())

            view = LayoutView()
            view.add_item(Container(
                TextDisplay(content=f"## {date_str} 조편성"),
                accent_colour=discord.Color.green(),
            ))

            files = []
            for group_index, group in enumerate(groups):
                if not group:
                    continue

                group_letter = chr(65 + group_index)
                group_teams = {team_name: team_data for team_name, team_data, _ in group}

                img_io = await self._processor.generate_group_image(group_letter, group_teams, header=ImageHeader(f"{group_letter}조"))
                filename = f"{group_letter}조_mmr_table.png"

                children = [TextDisplay(content=f"### {group_letter}조")]
                if img_io:
                    children = [MediaGallery(discord.MediaGalleryItem(media=f"attachment://{filename}"))]
                    files.append(discord.File(img_io, filename=filename))
                else:
                    logger.warning(f"[Discord] 전체 공지 이미지 생성 실패 - {group_letter}조")

                view.add_item(Container(*children, accent_colour=discord.Color.blue()))

            if unmatched_teams:
                spare_teams_dict = {team_name: team_data for team_name, team_data, _ in unmatched_teams}

                img_io = await self._processor.generate_group_image("예비", spare_teams_dict, header=ImageHeader("예비팀"))
                filename = "예비팀_mmr_table.png"

                children = [TextDisplay(content="### 예비팀")]
                if img_io:
                    children = [MediaGallery(discord.MediaGalleryItem(media=f"attachment://{filename}"))]
                    files.append(discord.File(img_io, filename=filename))
                else:
                    logger.warning("[Discord] 전체 공지 예비팀 이미지 생성 실패")

                view.add_item(Container(*children, accent_colour=discord.Color.orange()))

            await notice_channel.send(view=view, files=files if files else None)
            return True

        except Exception as e:
            logger.error(f"[Discord] 전체 공지 전송 실패: {e}", exc_info=True)
            return False

    @staticmethod
    def _group_header(group_letter: str, day: date) -> Tuple[ImageHeader, str]:
        """조별 이미지 머리글과 순위표 주소. Labs 대회를 만들기 전이면 제목만 있음"""
        facts = labs_api.notice_facts(group_letter, day)
        title = f"{format_kr_date(day)} 스크림 {group_letter}조"
        return ImageHeader(title, facts.get('info', ''), facts.get('weather', '')), facts.get('url', '')

    def _build_group_notice(self, guild: discord.Guild, group_letter: str, group: List[Tuple[str, "TeamData", float]], operate: str, header: ImageHeader, *, has_image: bool, board_url: str = ''):
        role_mention = get_group_role_mention(guild, group_letter)
        if not role_mention:
            logger.error(f"[Discord] 조별 역할을 찾을 수 없음 - 역할: {group_letter}조")
        lines = [role_mention, operate]
        if not has_image:
            lines = [f"## {header.title}", *lines, header.info, header.weather]

        return GroupRosterView(
            group_letter, group, message_text="\n".join(line for line in lines if line), has_image=has_image, board_url=board_url,
        )

    async def send_group_announcement_with_image(self, channel: discord.TextChannel, operate: str, group: List[Tuple[str, "TeamData", float]], is_rest_day: bool = False, is_preseason: bool = False) -> None:
        try:
            group_letter = get_group_letter(channel.id)
            if not group_letter:
                logger.error(f"[Discord] 채널에 해당하는 조를 찾을 수 없음 - 채널 ID: {channel.id}")
                group_letter = "A"

            group_teams = {team_name: team_data for team_name, team_data, _ in group}
            header, board_url = self._group_header(group_letter, get_current_kst_time().date())
            img_io = await self._processor.generate_group_image(group_letter, group_teams, header=header)

            roster_view = self._build_group_notice(
                channel.guild, group_letter, group, operate, header, has_image=bool(img_io), board_url=board_url,
            )

            if img_io:
                sent_message = await channel.send(
                    view=roster_view,
                    file=discord.File(img_io, filename=GROUP_IMAGE_FILENAME),
                    allowed_mentions=discord.AllowedMentions(roles=True),
                )
            else:
                sent_message = await channel.send(
                    view=roster_view,
                    allowed_mentions=discord.AllowedMentions(roles=True),
                )
                logger.warning(f"[Discord] 이미지 생성 실패 - 채널: {channel.name}, 메시지만 전송")

            team_data_manager = self._team_data_manager
            team_data_manager.group_message_ids[group_letter] = sent_message.id
            team_data_manager.save_backup()

            if is_rest_day and group:
                try:
                    top_team_name, top_team_data, _ = group[0]
                    top_user_id = top_team_data.user_id

                    guide_view = build_rest_day_guide_view(top_team_name, top_user_id, preseason=is_preseason)
                    await channel.send(
                        view=guide_view,
                        allowed_mentions=discord.AllowedMentions(users=True),
                    )
                except Exception as e:
                    logger.error(f"[Discord] 자율 진행 안내 전송 실패 - 조: {group_letter}조: {e}", exc_info=True)

        except Exception as e:
            logger.error(f"[Discord] 조별 공지 전송 실패 - 채널: {channel.name}: {e}", exc_info=True)
            try:
                await channel.send(view=error_view(f"조별 공지를 보내지 못했습니다.\n운영진이 확인하고 있습니다.\n{operate}"))
            except Exception as e2:
                logger.error(f"[Discord] 에러 메시지 전송 실패 - 채널: {channel.name}: {e2}", exc_info=True)

    async def update_single_group_announcement(self, channel: discord.TextChannel, group_letter: str, group_teams: List[Tuple[str, "TeamData", float]], *, alert: bool = True) -> bool:
        try:
            team_data_manager = self._team_data_manager
            message_id = team_data_manager.group_message_ids.get(group_letter)
            target_message = None
            if message_id:
                try:
                    target_message = await channel.fetch_message(message_id)
                except discord.NotFound:
                    logger.warning(f"[Discord] 저장된 공지 메시지를 찾을 수 없음 - 메시지 ID: {message_id}")

            if not target_message:
                logger.warning(f"[Discord] 조별 공지 메시지를 찾을 수 없음 - 조: {group_letter}조")
                return False

            info = await asyncio.to_thread(get_server_info)
            # 자정이 지나 고쳐도 공지를 올린 날의 제목과 대회를 씀
            header, board_url = self._group_header(group_letter, target_message.created_at.astimezone(KST).date())
            # dict 삽입 순서가 곧 팀 번호 순서
            teams_by_name = {team_name: team_data for team_name, team_data, _ in group_teams}
            img_io = await self._processor.generate_group_image(
                group_letter, teams_by_name, sort_by_mmr=False, refresh=True,
                marks=role_requests.roster_marks(group_letter), header=header,
            )

            roster_view = self._build_group_notice(
                channel.guild, group_letter, group_teams, info['operate'], header, has_image=bool(img_io), board_url=board_url,
            )

            if img_io:
                await target_message.edit(
                    view=roster_view,
                    content=None,
                    embed=None,
                    attachments=[discord.File(img_io, filename=GROUP_IMAGE_FILENAME)],
                )
            else:
                await target_message.edit(
                    view=roster_view,
                    content=None,
                    embed=None,
                )

            logger.debug(f"[Discord] 조별 공지 업데이트 완료 - 조: {group_letter}조")
            return True

        except Exception as e:
            logger.error(f"[Discord] 기존 조별 공지 메시지 수정 실패: {e}", exc_info=True)
            if alert:
                await self._alert(
                    f"{group_letter}조 공지를 고치지 못했습니다.\n로스터 변경을 다시 저장하면 조별 공지도 다시 수정됩니다.",
                )
            return False

    async def _retry_discord(self, coro_factory, *, error_message: str, retries: int = 3, base_delay: float = 0.2) -> bool:
        for retry in range(retries):
            try:
                await coro_factory()
                return True
            except DISCORD_ERRORS as e:
                if retry == retries - 1:
                    logger.error(f"{error_message}: {e}", exc_info=True)
                else:
                    await asyncio.sleep(base_delay)
        return False

    async def _update_member_roles_with_retry(self, member, roles_to_remove, roles_to_add) -> bool:
        try:
            done = True
            if roles_to_remove:
                done = await self._retry_discord(
                    lambda: member.remove_roles(*roles_to_remove),
                    error_message=f"[Discord] 역할 제거 실패 - 멤버: {member.display_name}",
                )

            if roles_to_add:
                done = await self._retry_discord(
                    lambda: member.add_roles(*roles_to_add),
                    error_message=f"[Discord] 역할 추가 실패 - 멤버: {member.display_name}",
                ) and done
            return done

        except Exception as e:
            logger.error(f"[Discord] 멤버 역할 업데이트 실패 - 멤버: {member.display_name}: {e}", exc_info=True)
            return False

    async def _edit_member_roles_with_retry(self, member, roles_to_remove, roles_to_add) -> bool:
        def edit():
            # 보내는 시점의 역할 목록에서 계산해 다른 경로로 바뀐 역할을 덮어쓰지 않음
            roles = [r for r in member.roles if not r.is_default() and r not in roles_to_remove]
            roles += [r for r in roles_to_add if r not in roles]
            return member.edit(roles=roles)

        try:
            return await self._retry_discord(edit, error_message=f"[Discord] 역할 변경 실패 - 멤버: {member.display_name}")
        except Exception as e:
            logger.error(f"[Discord] 멤버 역할 업데이트 실패 - 멤버: {member.display_name}: {e}", exc_info=True)
            return False

    @staticmethod
    def _build_role_updates(guild: discord.Guild, group_roles: dict, participants_by_letter: dict) -> list:
        role_values = set(group_roles.values())
        role_updates = []
        for member in guild.members:
            current_group_roles = set(role for role in member.roles if role in role_values)
            roles_to_add = set()

            for group_letter, participants in participants_by_letter.items():
                role = group_roles.get(group_letter)
                if not role:
                    continue
                if str(member.id) in participants:
                    roles_to_add.add(role)

            roles_to_remove = current_group_roles - roles_to_add
            roles_to_add = roles_to_add - current_group_roles

            if roles_to_remove or roles_to_add:
                role_updates.append((member, roles_to_remove, roles_to_add))
        return role_updates

    async def _apply_role_updates(self, role_updates: list) -> list:
        """반환은 실패한 변경"""
        # 역할 추가와 제거는 서버당 10초 10건 한도를 같이 쓰고 멤버 수정은 한도가 따로라 두 줄로 나눠 동시에 보냄
        edits, singles = [], []
        edit_calls = single_calls = 0
        for update in sorted(role_updates, key=lambda u: len(u[1]) + len(u[2]), reverse=True):
            calls = len(update[1]) + len(update[2])
            if calls > 1 or edit_calls < single_calls:
                edits.append(update)
                edit_calls += 1
            else:
                singles.append(update)
                single_calls += calls

        failed = []

        async def run(updates, apply):
            for update in updates:
                if not await apply(*update):
                    failed.append(update)

        await asyncio.gather(
            run(edits, self._edit_member_roles_with_retry),
            run(singles, self._update_member_roles_with_retry),
        )
        return failed

    async def _alert(self, text: str) -> None:
        try:
            await alerts.send(self._processor.client, warning_view(text))
        except Exception as e:
            logger.error(f"[Discord] 운영진 알림 전송 실패: {e}", exc_info=True)

    async def _alert_failed_roles(self, failed: list) -> None:
        if not failed:
            return
        lines = ["아래 선수의 조 역할을 바꾸지 못했습니다.", "디스코드에서 조 역할을 직접 바꿔주세요."]
        for member, roles_to_remove, roles_to_add in failed[:MAX_FAILED_MEMBERS]:
            changes = [f"{role.name} 추가" for role in roles_to_add] + [f"{role.name} 제거" for role in roles_to_remove]
            lines.append(f"<@{member.id}> {', '.join(changes)}")
        if len(failed) > MAX_FAILED_MEMBERS:
            lines.append(f"외 {len(failed) - MAX_FAILED_MEMBERS}명")
        await self._alert('\n'.join(lines))

    async def _alert_undecided(self, undecided: List[team_accounts.NameMatch]) -> None:
        if not undecided:
            return
        lines = ["계정이 정해지지 않아 조 역할을 주지 않았습니다."]
        for match in undecided[:MAX_FAILED_MEMBERS]:
            mentions = [f"<@{member.id}>" for member in match.members[:MAX_SAME_NAMES]]
            if len(match.members) > MAX_SAME_NAMES:
                mentions.append(f"외 {len(match.members) - MAX_SAME_NAMES}개")
            lines.append(f"{inline_code(match.team)} {inline_code(match.name)} {' '.join(mentions)}")
        if len(undecided) > MAX_FAILED_MEMBERS:
            lines.append(f"외 {len(undecided) - MAX_FAILED_MEMBERS}명")
        lines.append("로스터 변경에서 계정을 선택해주세요.")
        await self._alert('\n'.join(lines))

    async def handle_discord_roles(self, guild: discord.Guild, groups: List[List]) -> None:
        try:
            started = time.monotonic()
            group_roles = {}
            for group_letter in settings.GROUP_CHANNEL_IDS:
                role_name = f"{group_letter}조"
                role = discord.utils.get(guild.roles, name=role_name)
                if role:
                    group_roles[group_letter] = role
                else:
                    logger.error(f"[Discord] 역할을 찾을 수 없음, 이 조는 역할 갱신 생략 - 역할: {role_name}")

            undecided = []
            today_participants = {letter: set() for letter in group_roles.keys()}
            for group_idx, group in enumerate(groups):
                if not group:
                    continue
                group_letter = chr(65 + group_idx)
                if group_letter not in today_participants:
                    continue
                teams = [team_data for _, team_data, _ in group]
                team_accounts.fill(guild, teams)
                today_participants[group_letter].update(*map(team_accounts.account_ids, teams))
                undecided += [match for team in teams for match in team_accounts.undecided(guild, team)]

            role_updates = self._build_role_updates(guild, group_roles, today_participants)
            applying = time.monotonic()
            failed = await self._apply_role_updates(role_updates)
            changes = sum(len(remove) + len(add) for _, remove, add in role_updates)
            logger.info(f"[Discord] 조 역할 갱신 - 멤버 {len(role_updates)}명, 변경 {changes}건, 전체 {time.monotonic() - started:.1f}초, 적용 {time.monotonic() - applying:.1f}초")
            await self._alert_failed_roles(failed)
            await self._alert_undecided(undecided)

        except Exception as e:
            logger.error(f"[Discord] 역할 처리 실패: {e}", exc_info=True)
            await self._alert("조 역할을 바꾸지 못했습니다.\n참가자의 조 역할을 직접 확인해주세요.")

    async def change_group_role(
        self, guild: discord.Guild, group_letter: str, joined: Set[str],
        left: Set[str] = frozenset(), staying: Set[str] = frozenset(),
    ) -> None:
        """joined에게 부여하고, left 가운데 조에 남는 staying이 아닌 사람에게서 회수.

        조 전체를 로스터에 맞추면 운영진이 손으로 바꾼 역할과 대타로 빠진 선수의 역할이 회수됨
        """
        try:
            role_name = f"{group_letter}조"
            group_role = discord.utils.get(guild.roles, name=role_name)
            if not group_role:
                logger.error(f"[Discord] 역할을 찾을 수 없음 - 역할: {role_name}")
                return

            role_updates = []
            for member in guild.members:
                user_id = str(member.id)
                if user_id in joined:
                    if group_role not in member.roles:
                        role_updates.append((member, set(), {group_role}))
                elif user_id in left and user_id not in staying and group_role in member.roles:
                    role_updates.append((member, {group_role}, set()))
            failed = await self._apply_role_updates(role_updates)

            logger.info(f"[Discord] 조 역할 변경 완료 - 조: {group_letter}조, 변경된 멤버: {len(role_updates)}명")
            await self._alert_failed_roles(failed)

        except Exception as e:
            logger.error(f"[Discord] 조 역할 변경 실패: {e}", exc_info=True)
            await self._alert(f"로스터 변경 뒤 {group_letter}조 역할을 바꾸지 못했습니다.\n바뀐 선수의 조 역할을 직접 확인해주세요.")

    @staticmethod
    def _sorted_group_voice_channels(guild: discord.Guild, group_letter: str) -> Optional[List[discord.VoiceChannel]]:
        category_name = settings.GROUP_CATEGORY_PATTERN.format(letter=group_letter)
        if not category_name:
            logger.error(f"[Discord] 카테고리 패턴이 설정되지 않음 - 조: {group_letter}조")
            return None

        category = discord.utils.get(guild.categories, name=category_name)
        if not category:
            logger.error(f"[Discord] 카테고리를 찾을 수 없음 - 카테고리: {category_name}")
            return None

        voice_channels = [ch for ch in category.voice_channels if isinstance(ch, discord.VoiceChannel)]
        voice_channels.sort(key=lambda x: x.position)
        return voice_channels

    @staticmethod
    async def _safe_rename(voice_channel: discord.VoiceChannel, new_name: str, context: str) -> Optional[bool]:
        """변경 True, 실패 False, 변경 불필요 None."""
        if voice_channel.name == new_name:
            return None
        try:
            await voice_channel.edit(name=new_name)
            return True
        except discord.Forbidden:
            logger.error(f"[Discord] 음성채널 이름 변경 권한 없음 - {context}, 채널: {voice_channel.name}")
            return False
        except DISCORD_ERRORS as e:
            logger.error(f"[Discord] 음성채널 이름 변경 실패 - {context}, 채널: {voice_channel.name}: {e}", exc_info=True)
            return False

    async def rename_group_voice_channel(self, guild: discord.Guild, group_letter: str, team_index: int, team_name: str) -> None:
        voice_channels = self._sorted_group_voice_channels(guild, group_letter)
        if voice_channels is None:
            return
        if team_index < len(voice_channels):
            await self._safe_rename(voice_channels[team_index], f"{team_index + 1}. {team_name}", f"조: {group_letter}조")

    async def rename_voice_channels(self, guild: discord.Guild, groups: List[List]) -> None:
        try:
            for group_letter in settings.GROUP_CHANNEL_IDS:
                group_index = ord(group_letter) - ord('A')

                voice_channels = self._sorted_group_voice_channels(guild, group_letter)
                if voice_channels is None:
                    continue

                if len(voice_channels) < settings.TEAMS_PER_GROUP:
                    category_name = settings.GROUP_CATEGORY_PATTERN.format(letter=group_letter)
                    logger.warning(f"[Discord] 카테고리 음성채널 부족 - 카테고리: {category_name}, 채널 수: {len(voice_channels)}개")

                group = groups[group_index] if group_index < len(groups) else None
                targets = []
                team_count = 0
                if group:
                    team_count = len(group)
                    for i, (team_name, team_data, mmr) in enumerate(group):
                        if i < len(voice_channels):
                            targets.append((voice_channels[i], f"{i+1}. {team_name}"))
                        else:
                            logger.warning(f"[Discord] 음성채널 부족 - 조: {group_letter}조, 팀: {i+1}팀, 총 채널: {len(voice_channels)}개")
                for voice_channel in voice_channels[team_count:]:
                    targets.append((voice_channel, "TBD"))

                changed_count = 0
                error_count = 0
                for voice_channel, new_name in targets:
                    renamed = await self._safe_rename(voice_channel, new_name, f"조: {group_letter}조")
                    if renamed is True:
                        changed_count += 1
                    elif renamed is False:
                        error_count += 1

                if changed_count > 0 or error_count > 0:
                    logger.info(f"[Discord] 음성채널 이름 변경 완료 - 조: {group_letter}조, 변경: {changed_count}개, 오류: {error_count}개")

        except Exception as e:
            logger.error(f"[Discord] 음성채널 이름 변경 실패: {e}", exc_info=True)

    async def clear_channel_messages(self, channel: discord.TextChannel) -> None:
        try:
            if not isinstance(channel, discord.TextChannel):
                return

            max_batches = 5
            batch_size = 200
            total_deleted = 0

            for _ in range(max_batches):
                deleted = await channel.purge(limit=batch_size, oldest_first=False, reason="Scrim auto-clean")
                batch_deleted = len(deleted)
                total_deleted += batch_deleted

                if batch_deleted == 0:
                    break

                await asyncio.sleep(0.7)

            if total_deleted > 0:
                logger.info(f"[Discord] 채널 메시지 삭제 완료 - 채널: {channel.name}, 삭제된 메시지: {total_deleted}개")

        except Exception as e:
            logger.error(f"[Discord] 채널 메시지 삭제 실패 - 채널: {channel.name}: {e}", exc_info=True)

