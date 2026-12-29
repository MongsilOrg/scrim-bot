"""명단의 이름마다 디스코드 계정을 하나로 정해 팀에 저장.

표시 이름은 누구나 같은 값으로 바꿀 수 있어 팀 수정, 조 역할, 제재, 기록은 저장한 계정으로 판정
"""
from dataclasses import dataclass
from typing import Dict, Iterable, List, Optional, Set, Tuple

import discord

from utils.validators import member_name_keys, normalize_nickname_for_comparison

from . import user_team_cache
from .team_data import TeamData


@dataclass
class NameMatch:
    """명단의 이름과 그 이름에 맞는 계정들. account가 비어 있으면 정하지 못했거나 정한 계정이 서버를 나간 이름"""
    team: str
    name: str
    members: List[discord.Member]
    account: str

    @property
    def key(self) -> str:
        return normalize_nickname_for_comparison(self.name)


def _keys(team: TeamData) -> Dict[str, str]:
    return {normalize_nickname_for_comparison(name): name for name in team.all_members}


def _rank(member: discord.Member, key: str) -> int:
    """0 서버 별명, 1 별명이 없어 보이는 이름, 2 별명에 가려진 표시 이름과 사용자명"""
    if normalize_nickname_for_comparison(member.nick) == key:
        return 0
    return 1 if normalize_nickname_for_comparison(member.display_name) == key else 2


def account_ids(team: TeamData) -> Set[str]:
    return set(team.member_ids.values())


def confirmed_ids(team: TeamData) -> Set[str]:
    """신청하거나 수정할 때 정한 계정. 별명만 같은 사람이 나중에 연결된 계정은 뺌"""
    return {
        user_id for name, user_id in team.member_ids.items()
        if team.late_accounts.get(normalize_nickname_for_comparison(name)) != user_id
    }


def keep_late(new_team: TeamData, previous: TeamData) -> None:
    """별명으로 연결된 사람이 수정하면 스스로 취소 권한을 얻지 못하게 그 사람이 정한 계정도 같게 표시"""
    confirmed = confirmed_ids(previous) | {previous.user_id}
    new_team.late_accounts = {
        normalize_nickname_for_comparison(name): user_id
        for name, user_id in new_team.member_ids.items() if user_id not in confirmed
    }


def carry(new_team: TeamData, previous: Iterable[TeamData]) -> None:
    """명단에 남은 이름은 앞서 저장한 계정을 그대로 씀. 별명을 바꿨어도 같은 사람"""
    for team in previous:
        for key, name in _keys(new_team).items():
            if key not in new_team.accounts and (user_id := team.account(name)):
                new_team.accounts[key] = [user_id]
                if team.late_accounts.get(key) == user_id:
                    new_team.late_accounts[key] = user_id


def changed_names(team: TeamData, previous: Iterable[TeamData]) -> List[str]:
    """새로 들어왔거나 계정이 바뀐 이름"""
    before: Dict[str, str] = {}
    for old in previous:
        for key, name in _keys(old).items():
            before.setdefault(key, old.account(name))
    return [name for key, name in _keys(team).items() if before.get(key) is None or before[key] != team.account(name)]


def _holders(guild: discord.Guild, keys: Set[str]) -> Dict[str, List[discord.Member]]:
    found: Dict[str, List[discord.Member]] = {key: [] for key in keys}
    for member in guild.members:
        if member.bot:
            continue
        for key in member_name_keys(member) & keys:
            found[key].append(member)
    return {key: sorted(members, key=lambda member: _rank(member, key)) for key, members in found.items()}


def _candidates(team: TeamData, key: str, members: List[discord.Member]) -> List[discord.Member]:
    """같은 명단의 다른 이름에 해당하는 계정을 뺌"""
    others = {other: team.account(name) for other, name in _keys(team).items() if other != key}
    taken = set(others.values())

    def elsewhere(member: discord.Member) -> bool:
        # 별명이 명단에 따로 있어도 그 이름이 이미 다른 계정으로 정해졌으면 후보
        shown = normalize_nickname_for_comparison(member.display_name)
        return str(member.id) in taken or others.get(shown) == ''

    return [member for member in members if not elsewhere(member)]


def _choose(team: TeamData, key: str, candidates: List[discord.Member]) -> str:
    """신청자 본인, 같은 신청자의 지난 신청, 서버 별명, 보이는 이름 순서. 하나로 정해지지 않으면 빈 문자열"""
    ids = {str(member.id) for member in candidates}
    if team.user_id in ids:
        return team.user_id
    last = ((user_team_cache.get(team.user_id or '') or {}).get('accounts') or {}).get(key) or []
    if len(last) == 1 and last[0] in ids:
        return last[0]
    for rank in range(3):
        same = [member for member in candidates if _rank(member, key) == rank]
        if same:
            return str(same[0].id) if len(same) == 1 else ''
    return ''


def fill(
    guild: Optional[discord.Guild], teams: Iterable[TeamData], *, replace_left: bool = True,
) -> List[Tuple[TeamData, str]]:
    """계정이 없는 이름을 채우고, replace_left면 저장한 계정이 서버를 나간 이름도 다시 정함. 반환: 이번에 정한 팀과 이름"""
    if guild is None:
        return []
    waiting = []
    for team in teams:
        for key, name in _keys(team).items():
            saved = team.account(name)
            if not saved or (replace_left and guild.get_member(int(saved)) is None):
                waiting.append((team, key, name))
    if not waiting:
        return []

    holders = _holders(guild, {key for _, key, _ in waiting})
    filled = []
    progress = True
    while progress:
        # 한 이름이 정해지면 그 계정이 다른 이름의 후보에서 빠져 다시 확인
        progress = False
        left = []
        for team, key, name in waiting:
            chosen = _choose(team, key, _candidates(team, key, holders[key]))
            if chosen:
                team.accounts[key] = [chosen]
                filled.append((team, name))
                progress = True
            else:
                left.append((team, key, name))
        waiting = left
    return filled


def find_matches(guild: Optional[discord.Guild], team: TeamData, names: Optional[Iterable[str]] = None) -> List[NameMatch]:
    """names가 없으면 명단 전체. 정한 계정이 맨 앞이고 별명을 바꾼 뒤에도 포함"""
    if guild is None:
        return []
    keys = _keys(team)
    if names is not None:
        wanted = set(map(normalize_nickname_for_comparison, names))
        keys = {key: name for key, name in keys.items() if key in wanted}
    holders = _holders(guild, set(keys))
    found = []
    for key, name in keys.items():
        saved = team.account(name)
        members = [member for member in _candidates(team, key, holders[key]) if str(member.id) != saved]
        current = guild.get_member(int(saved)) if saved else None
        found.append(NameMatch(team.name, name, [current, *members] if current else members, saved if current else ''))
    return found


def same_names(guild: Optional[discord.Guild], team: TeamData) -> List[NameMatch]:
    return [match for match in find_matches(guild, team) if len(match.members) > 1]


def undecided(guild: Optional[discord.Guild], team: TeamData) -> List[NameMatch]:
    """맞는 계정이 여럿인데 하나로 정하지 못한 이름"""
    return [match for match in same_names(guild, team) if not match.account]
