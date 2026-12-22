"""명단의 이름에 맞는 디스코드 계정을 신청할 때 정해 팀에 저장.

표시 이름은 누구나 같은 값으로 바꿀 수 있어 팀 수정과 조 역할은 저장한 계정으로 판정
"""
from dataclasses import dataclass, field
from typing import Dict, Iterable, List, Optional, Set

import discord

from utils.validators import member_name_keys, normalize_nickname_for_comparison

from .team_data import TeamData


@dataclass
class Match:
    """이번에 계정을 정한 이름 하나. same_name은 인정한 계정을 포함해 이름이 같은 모든 계정, before는 수정 전 팀에 저장했던 계정"""
    team: str
    name: str
    accepted: List[str]
    same_name: List[str]
    before: List[str] = field(default_factory=list)


def _using(guild: discord.Guild, ids: Iterable[str], key: str) -> List[str]:
    """저장한 계정 가운데 지금도 그 이름을 쓰는 계정. 서버 별명이 같은 계정이 우선"""
    members = [member for member in map(guild.get_member, map(int, ids)) if member]
    nicks = [m for m in members if normalize_nickname_for_comparison(m.display_name) == key]
    return [str(m.id) for m in nicks or members if key in member_name_keys(m)]


def _holders(team: TeamData, name: str, guild: Optional[discord.Guild]) -> List[str]:
    """이름 하나의 계정. 저장한 계정이 여럿이면 지금도 그 이름을 쓰는 계정만. 저장한 값은 바꾸지 않아 별명을 되돌리면 다시 인정"""
    key = normalize_nickname_for_comparison(name)
    ids = team.accounts.get(key, [])
    return (guild and len(ids) > 1 and _using(guild, ids, key)) or ids


def account_ids(team: TeamData, names: Optional[Iterable[str]] = None, guild: Optional[discord.Guild] = None) -> Set[str]:
    """names가 없으면 명단 전체의 계정. guild를 주면 같은 이름으로 저장했다가 이름을 바꾼 계정을 뺌"""
    return {user_id for name in (team.all_members if names is None else names) for user_id in _holders(team, name, guild)}


def editor_ids(team: TeamData, guild: Optional[discord.Guild]) -> Set[str]:
    """팀을 고칠 수 있는 계정. 이름이 같은 계정이 여럿이면 누구 것인지 모르므로 뺌"""
    return {ids[0] for ids in (_holders(team, name, guild) for name in team.all_members) if len(ids) == 1}


def carry(new_team: TeamData, previous: Iterable[TeamData], guild: Optional[discord.Guild] = None) -> None:
    """명단에 남은 이름은 앞서 저장한 계정을 그대로 씀. guild를 주면 지금도 그 이름을 쓰는 계정이 있을 때만"""
    for name in new_team.all_members:
        key = normalize_nickname_for_comparison(name)
        if key in new_team.accounts:
            continue
        for team in previous:
            kept = list(team.accounts.get(key, ()))
            if kept and (guild is None or _using(guild, kept, key)):
                new_team.accounts[key] = kept
                break


def fill(guild: Optional[discord.Guild], teams: Iterable[TeamData], applicant_id: str = '') -> List[Match]:
    """계정이 없는 이름만 채움. 서버에 없는 이름은 비워 두고 다음에 다시 찾음"""
    teams = list(teams)
    missing: Dict[str, List[tuple]] = {}
    for team in teams:
        for name in team.all_members:
            key = normalize_nickname_for_comparison(name)
            if key not in team.accounts:
                missing.setdefault(key, []).append((team, name))
    if not missing or guild is None:
        return []

    same_name: Dict[str, List[discord.Member]] = {}
    for member in guild.members:
        for key in member_name_keys(member) & missing.keys():
            same_name.setdefault(key, []).append(member)

    listed: Dict[str, Set[str]] = {}
    for team in teams:
        for name in team.all_members:
            key = normalize_nickname_for_comparison(name)
            listed.setdefault(key, set()).update(team.accounts.get(key, ()))

    def elsewhere(member: discord.Member) -> bool:
        ids = listed.get(normalize_nickname_for_comparison(member.display_name))
        return ids is not None and (not ids or str(member.id) in ids)

    matches = []
    for key, members in same_name.items():
        # 신청자 본인의 이름이면 신청자, 아니면 표시 이름과 사용자명보다 서버 별명이 같은 계정이 우선.
        # 별명이 명단에 따로 있는 계정은 전역 이름이 같아도 다른 팀원의 이름으로 보지 않음. 그 별명이 이미 다른 계정으로 정해졌으면 예외
        nicks = [m for m in members if normalize_nickname_for_comparison(m.display_name) == key]
        candidates = nicks + [m for m in members if m not in nicks and not elsewhere(m)]
        if not candidates:
            continue
        own = [m for m in candidates if str(m.id) == applicant_id]
        accepted = [str(m.id) for m in own or nicks or candidates]
        for team, name in missing[key]:
            team.accounts[key] = accepted
            matches.append(Match(team.name, name, accepted, [str(m.id) for m in members]))
    return matches
