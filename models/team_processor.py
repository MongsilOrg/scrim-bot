import asyncio
import heapq
from io import BytesIO
from typing import Dict, List, Optional, Tuple, TYPE_CHECKING

from discord.ext import commands
from config.logging_config import get_logger, log_once
from config.settings import settings
from services.bser_api import BSERAPIClient
from services import labs_ops
from services.image_generator import ImageGenerator, ImageHeader
from utils.helpers import normalize_player_list
from utils.validators import PLAYER_MAX, PLAYER_MIN, normalize_nickname_for_comparison

from .team_data import TeamData
from services.discord_service import DiscordService

if TYPE_CHECKING:
    from .team_data_manager import TeamDataManager

logger = get_logger('team_processor')


class TeamProcessor:

    def __init__(self, client: Optional[commands.Bot], team_data_manager: "TeamDataManager"):
        self.client = client
        self.group_image_cache: Dict[str, bytes] = {}

        self._discord_service = DiscordService(self, team_data_manager)
    
    async def generate_group_image(
        self, group_letter: str, group_teams: dict,
        *, sort_by_mmr: bool = True, refresh: bool = False, marks: Optional[dict] = None,
        header: Optional[ImageHeader] = None,
    ) -> Optional[BytesIO]:
        try:
            cache_key = f"{group_letter}:{'mmr' if sort_by_mmr else 'num'}:{header}"
            if refresh:
                for key in [k for k in self.group_image_cache if k.startswith(f"{group_letter}:")]:
                    del self.group_image_cache[key]

            img_data = self.group_image_cache.get(cache_key)
            if img_data is not None:
                return BytesIO(img_data)

            img_io = await ImageGenerator.generate_mmr_image_async(
                group_teams, sort_by_mmr=sort_by_mmr, marks=marks, header=header,
            )
            if img_io:
                self.group_image_cache[cache_key] = img_io.getvalue()
                img_io.seek(0)
                return img_io

            return None
        except Exception as e:
            logger.error(f"[이미지생성] 조별 이미지 생성 실패 - 조: {group_letter}조: {e}", exc_info=True)
            return None
    
    @staticmethod
    def _test_accounts() -> Dict[str, float]:
        return {normalize_nickname_for_comparison(name): mmr for name, mmr in (labs_ops.tests() or {}).items()}

    def is_test_account(self, nickname: str) -> bool:
        return normalize_nickname_for_comparison(nickname) in self._test_accounts()

    @staticmethod
    def _average_top_three(mmr_list: List[float], expected_count: int) -> float:
        """값을 모르는 인원이 있으면 0.0."""
        if not mmr_list or len(mmr_list) < expected_count:
            return 0.0
        top_3_mmr = heapq.nlargest(3, mmr_list)
        return sum(top_3_mmr) / len(top_3_mmr)
    
    def _extract_players_only(self, team_data: TeamData) -> List[str]:
        """MMR 조회용이라 원본 대소문자 유지."""
        return [player.strip() for player in team_data.players if player and player.strip()]

    def _are_players_matching(self, players1: List[str], players2: List[str]) -> bool:
        norm_players1 = set(normalize_player_list(players1))
        norm_players2 = set(normalize_player_list(players2))
        return norm_players1 == norm_players2 and PLAYER_MIN <= len(norm_players1) <= PLAYER_MAX
    
    def ensure_seeds_marked(self, teams: Dict[str, TeamData]) -> Dict[str, int]:
        """반환 팀명별 우선순위, 1은 시드팀, 2는 비시드팀."""
        seeds = labs_ops.seeds() or []
        team_priorities = {}
        for team_name, team_data in teams.items():
            players = self._extract_players_only(team_data)
            seed = next((s for s in seeds if self._are_players_matching(players, s.get("players", []))), None)
            team_data.is_seed = seed is not None
            team_data.seed_name = (seed.get("team_name") or None) if seed else None
            team_priorities[team_name] = 1 if seed else 2
        return team_priorities

    async def fetch_team_mmr(
        self, team_name: str, team_data: TeamData, api_client: Optional[BSERAPIClient] = None,
    ) -> Tuple[str, TeamData, float]:
        """실패 시 0.0. 여기서 team_data.mmr을 바꾸면 set_team_mmr의 _mmr_dirty 감지 무력화."""
        if api_client is None:
            async with BSERAPIClient() as api_client:
                return await self.fetch_team_mmr(team_name, team_data, api_client)

        players = self._extract_players_only(team_data)
        test_accounts = self._test_accounts()

        def _warn(key: str, message: str) -> None:
            if api_client.quiet:
                logger.debug(message)
            elif log_once(key):
                logger.warning(message)

        async def _fetch_player_mmr(player: str) -> Optional[float]:
            key = normalize_nickname_for_comparison(player)
            if key in test_accounts:
                return test_accounts[key]
            try:
                uid = await api_client.get_user_uid(player)
                if not uid:
                    _warn(f"uid-fail:{player}", f"[MMR조회] 플레이어 UID 조회 실패 - 플레이어: {player}")
                    return None
                mmr = await api_client.get_user_mmr(uid)
                if mmr is None:
                    _warn(f"mmr-fail:{uid}", f"[MMR조회] 플레이어 MMR 조회 실패 - 플레이어: {player}, UID: {uid}")
                return mmr
            except Exception:
                logger.exception(f"[MMR조회] 플레이어 MMR 조회 실패 - 플레이어: {player}")
                return None

        results = await asyncio.gather(*[_fetch_player_mmr(p) for p in players])
        missing = [p for p, m in zip(players, results) if m is None]
        if missing:
            _warn(f"team-mmr:{team_name}:{missing}",
                  f"[MMR조회] 일부 플레이어 MMR 조회 실패로 팀 MMR 미확정 - 팀명: {team_name}, 대상: {missing}")
        return team_name, team_data, self._average_top_three([m for m in results if m is not None], len(players))

    async def build_groups(self, teams: Dict[str, TeamData]) -> Tuple[List[List], List]:
        self.group_image_cache.clear()

        if not labs_ops.seeds():
            logger.warning("[조편성] 시드 데이터 없음")

        team_priorities = self.ensure_seeds_marked(teams)
        team_info = await self._fetch_all_team_mmr(teams)
        groups, unmatched_teams = self._process_team_groups(team_info, team_priorities)
        logger.info(f"[조편성] 조편성 완료 - 조 수: {len(groups)}개, 매칭되지 않은 팀: {len(unmatched_teams)}개")
        return groups, unmatched_teams

    async def _fetch_all_team_mmr(self, teams: Dict[str, TeamData]) -> List[Tuple[str, TeamData, float]]:
        tasks = [
            self.fetch_team_mmr(team_name, team_data)
            for team_name, team_data in teams.items()
        ]

        team_info = []
        for team_name, team_data, mmr in await asyncio.gather(*tasks):
            if mmr <= 0 and team_data.mmr > 0:
                logger.warning(f"[조편성] MMR 조회 실패, 마지막 확정값 사용 - 팀명: {team_name}, MMR: {team_data.mmr:.2f}")
                mmr = team_data.mmr
            team_info.append((team_name, team_data, mmr))

        team_info.sort(key=lambda x: x[2], reverse=True)

        return team_info
    
    def _process_team_groups(self, team_info: List[Tuple[str, TeamData, float]], team_priorities: Dict[str, int]) -> Tuple[List[List], List]:
        all_teams = sorted(team_info, key=lambda x: x[2], reverse=True)
        
        priority_1_count = sum(1 for team in all_teams if team_priorities.get(team[0], 2) == 1)
        priority_2_count = sum(1 for team in all_teams if team_priorities.get(team[0], 2) == 2)
        
        logger.info(f"[조편성] 우선순위 통계 - 시드팀: {priority_1_count}개, 비시드팀: {priority_2_count}개, 전체: {len(all_teams)}개")

        per_group = settings.TEAMS_PER_GROUP
        max_teams = (len(all_teams) // per_group) * per_group
        excluded_teams = []

        if len(all_teams) > max_teams:
            priority_1_teams = [team for team in all_teams if team_priorities.get(team[0], 2) == 1]
            priority_2_teams = [team for team in all_teams if team_priorities.get(team[0], 2) == 2]

            priority_1_teams.sort(key=lambda x: x[2], reverse=True)
            priority_2_teams.sort(key=lambda x: x[2], reverse=True)

            final_teams = []
            priority_2_selected = []

            if len(priority_1_teams) <= max_teams:
                final_teams.extend(priority_1_teams)
                remaining_slots = max_teams - len(priority_1_teams)

                if remaining_slots > 0 and priority_2_teams:
                    priority_2_selected = priority_2_teams[:remaining_slots]
                    final_teams.extend(priority_2_selected)

                excluded_teams.extend(priority_2_teams[len(priority_2_selected):])
            else:
                final_teams = priority_1_teams[:max_teams]
                excluded_teams.extend(priority_1_teams[max_teams:])
                excluded_teams.extend(priority_2_teams)

            final_teams.sort(key=lambda x: x[2], reverse=True)

            if excluded_teams:
                excluded_team_names = [team[0] for team in excluded_teams]
                logger.warning(f"[조편성] 예비팀 - {len(excluded_team_names)}개: {', '.join(excluded_team_names[:10])}{f' 외 {len(excluded_team_names) - 10}개' if len(excluded_team_names) > 10 else ''}")
        else:
            final_teams = all_teams

        groups, unmatched_teams = self._distribute_teams_to_groups(final_teams)

        unmatched_teams.extend(excluded_teams)

        if len(groups) >= 2:
            groups = self._apply_snake_draft(groups)

        return groups, unmatched_teams

    def _distribute_teams_to_groups(self, sorted_teams: List[Tuple[str, TeamData, float]]) -> Tuple[List[List], List[Tuple[str, TeamData, float]]]:
        groups = []
        unmatched_teams = []

        for i in range(0, len(sorted_teams), settings.TEAMS_PER_GROUP):
            group = sorted_teams[i:i + settings.TEAMS_PER_GROUP]
            if len(group) == settings.TEAMS_PER_GROUP:
                groups.append(group)
            else:
                unmatched_teams.extend(group)

        return groups, unmatched_teams

    def _apply_snake_draft(self, groups: List[List[Tuple[str, TeamData, float]]]) -> List[List[Tuple[str, TeamData, float]]]:
        num_groups = len(groups)
        
        if num_groups == 1:
            return groups
        
        all_teams = []
        for group in groups:
            all_teams.extend(group)
        all_teams.sort(key=lambda x: x[2], reverse=True)
        
        new_groups = [[] for _ in range(num_groups)]
        self._apply_grouped_snake_pattern(all_teams, new_groups, num_groups)
        return new_groups
    
    def _apply_grouped_snake_pattern(self, teams: List[Tuple[str, TeamData, float]], groups: List[List], num_groups: int) -> None:
        team_idx = 0
        pair_size = 2 * settings.TEAMS_PER_GROUP

        for group_pair in range(0, num_groups, 2):
            if group_pair + 1 < num_groups:
                pair_teams = teams[team_idx:team_idx + pair_size]
                self._apply_snake_pattern(pair_teams, groups[group_pair:group_pair + 2], 2)
                team_idx += pair_size
            else:
                remaining_teams = teams[team_idx:]
                groups[group_pair] = remaining_teams
    
    def _apply_snake_pattern(self, teams: List[Tuple[str, TeamData, float]], groups: List[List], num_groups: int) -> None:
        for i, team in enumerate(teams):
            if i in [0, 3, 4, 7, 8, 11, 12, 15]:
                groups[0].append(team)
            else:
                groups[1].append(team)

    @property
    def discord_service(self) -> DiscordService:
        return self._discord_service



