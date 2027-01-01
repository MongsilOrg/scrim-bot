"""신청 명단을 Labs 시드 명단과 비교해 시드권과 다른 선수를 판정"""
from dataclasses import dataclass, field, replace
from typing import Dict, Iterable, List, Optional

import discord

from models.team_data import TeamData
from services import labs_ops, labs_renames
from utils.helpers import normalize_player_list
from utils.validators import PLAYER_MAX, PLAYER_MIN, member_name_keys, normalize_nickname_for_comparison

UNKNOWN = 'unknown'  # 시드 명단을 한 번도 받지 못함
OFF = 'off'          # 등록된 시드팀이 없음
SEED = 'seed'
RENAMED = 'renamed'  # 닉네임 변경만 다름. Labs가 확인하면 시드
DIFFERS = 'differs'  # 시드 명단의 절반 이상이 같음
NONE = 'none'


@dataclass
class SeedCheck:
    status: str
    seed_name: str = ''
    # 시드 명단의 선수. 닉네임을 바꾼 선수는 지금 닉네임
    players: List[str] = field(default_factory=list)
    missing: List[str] = field(default_factory=list)
    as_staff: List[str] = field(default_factory=list)
    extra: List[str] = field(default_factory=list)


def same_players(players1: Iterable[str], players2: Iterable[str]) -> bool:
    keys = set(normalize_player_list(list(players1)))
    return keys == set(normalize_player_list(list(players2))) and PLAYER_MIN <= len(keys) <= PLAYER_MAX


def remember(team: TeamData, seed: dict) -> None:
    """시드 명단과 같은 지금 선수를 저장. 운영진이 나중에 시드 명단을 고쳐도 owners가 시드로 판정"""
    if seed.get('team_name') and same_players(team.players, seed.get('players') or []):
        team.kept_seed = {'team_name': seed['team_name'], 'players': list(team.players)}


def owners(teams: Dict[str, TeamData], seeds: List[dict]) -> Dict[str, dict]:
    """시드권이 있는 팀명과 그 시드. 지금 시드 명단과 같은 팀이 앞서 시드였던 팀보다 우선"""
    found = {}
    for name, team in teams.items():
        seed = next((s for s in seeds if same_players(team.players, s.get('players') or [])), None)
        if seed:
            found[name] = seed
    by_name = {s['team_name']: s for s in seeds if s.get('team_name')}
    taken = {s.get('team_name') for s in found.values()}
    for name, team in sorted(teams.items(), key=lambda item: not item[1].is_seed):
        seed_name = team.kept_seed.get('team_name')
        if name in found or seed_name not in by_name or seed_name in taken:
            continue
        if same_players(team.players, team.kept_seed.get('players') or []):
            found[name] = by_name[seed_name]
            taken.add(seed_name)
    return found


class _Names:
    """시드 명단의 이름을 그 선수의 지금 닉네임으로 바꿈"""

    def __init__(self, team: TeamData, guild: Optional[discord.Guild]):
        self._past = labs_renames.history().names
        self._guild = guild
        self._shown = {
            normalize_nickname_for_comparison(m.display_name) for m in guild.members if not m.bot
        } if guild else set()
        self._members = {normalize_nickname_for_comparison(name): name for name in team.all_members}
        self._accounts = {key: team.account(name) for key, name in self._members.items()}

    def now(self, name: str) -> str:
        key = normalize_nickname_for_comparison(name)
        # 다른 사람이 지금 쓰는 이름이면 이전에 그 이름을 쓴 사람으로 바꾸지 않음
        if key in self._members or key in self._shown:
            return name
        for new_key, user_id in self._accounts.items():
            if key in self._past.get(user_id, {}):
                return self._members[new_key]
        found = [m for user_id, names in self._past.items() if key in names and (m := self._member(user_id))]
        if len(found) != 1:
            return name
        shown = found[0].display_name
        used = self._past[str(found[0].id)]
        # 서버 별명을 게임 닉네임과 다르게 쓰는 사람
        if key in member_name_keys(found[0]) and normalize_nickname_for_comparison(shown) not in used:
            return name
        return shown

    def _member(self, user_id: str) -> Optional[discord.Member]:
        return self._guild.get_member(int(user_id)) if self._guild else None


def check(
    team: TeamData, *, teams: Dict[str, TeamData], guild: Optional[discord.Guild],
    applicant_id: str = '', original_name: str = '',
) -> SeedCheck:
    """team을 저장하면 시드권이 있는지 판정. original_name은 수정하는 팀의 지금 팀명"""
    seeds = labs_ops.seeds()
    if seeds is None:
        return SeedCheck(UNKNOWN)
    if not seeds:
        return SeedCheck(OFF)

    after = {name: other for name, other in teams.items() if name != original_name}
    after[team.name] = team
    seed = owners(after, seeds).get(team.name)
    if seed:
        return SeedCheck(SEED, seed.get('team_name') or '', list(team.players))

    held = owners(teams, seeds).get(original_name) if original_name else None
    names = _Names(team, guild)
    players = {normalize_nickname_for_comparison(name): name for name in team.players}
    staff = {normalize_nickname_for_comparison(name) for name in team.staff}
    applicant = {key for key, name in players.items() if applicant_id and team.account(name) == applicant_id}
    found = []
    for row in seeds:
        wanted = {normalize_nickname_for_comparison(name): name for name in map(names.now, row.get('players') or [])}
        same = len(wanted.keys() & players.keys())
        if not same or same * 2 < len(wanted) or not row.get('team_name'):
            continue
        rank = (-same, len(wanted.keys() ^ players.keys()), row is not held, not applicant & wanted.keys())
        found.append((rank, row, wanted))
    if not found:
        return SeedCheck(NONE)

    _, row, wanted = min(found, key=lambda item: item[0])
    result = SeedCheck(
        DIFFERS, row.get('team_name') or '', list(wanted.values()),
        missing=[name for key, name in wanted.items() if key not in players and key not in staff],
        as_staff=[name for key, name in wanted.items() if key in staff],
        extra=[name for key, name in players.items() if key not in wanted],
    )
    return result if result.missing or result.as_staff or result.extra else replace(result, status=RENAMED)


def with_seed_players(team: TeamData, found: SeedCheck, member: discord.Member) -> TeamData:
    """선수를 시드 명단으로 바꾼 사본"""
    wanted = {normalize_nickname_for_comparison(name) for name in found.players}
    staff = [name for name in team.staff if normalize_nickname_for_comparison(name) not in wanted]
    # 신청자가 명단에서 빠지면 본인이 속한 팀으로 신청할 수 없어 스태프로 옮김
    mine = [name for name in team.players if team.account(name) == str(member.id)] or [
        name for name in team.players if normalize_nickname_for_comparison(name) in member_name_keys(member)
    ]
    staff += [name for name in mine[:1] if normalize_nickname_for_comparison(name) not in wanted]
    kept = wanted | {normalize_nickname_for_comparison(name) for name in staff}
    return replace(
        team, players=list(found.players), staff=staff,
        accounts={key: list(ids) for key, ids in team.accounts.items() if key in kept},
        late_accounts={key: user_id for key, user_id in team.late_accounts.items() if key in kept},
    )
