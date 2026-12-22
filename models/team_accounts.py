"""명단의 이름에 맞는 디스코드 계정을 신청할 때 정해 팀에 저장.

표시 이름은 누구나 같은 값으로 바꿀 수 있어 팀 수정과 조 역할은 저장한 계정으로 판정
"""
from dataclasses import dataclass
from typing import Dict, Iterable, List, Optional, Set

import discord

from utils.validators import member_name_keys, normalize_nickname_for_comparison

from .team_data import TeamData


@dataclass
class Match:
    """이번에 계정을 정한 이름 하나. same_name은 인정한 계정을 포함해 이름이 같은 모든 계정"""
    team: str
    name: str
    accepted: List[str]
    same_name: List[str]


def account_ids(team: TeamData, names: Optional[Iterable[str]] = None) -> Set[str]:
    """names가 없으면 명단 전체의 계정"""
    keys = map(normalize_nickname_for_comparison, team.all_members if names is None else names)
    return {user_id for key in keys for user_id in team.accounts.get(key, ())}


def carry(new_team: TeamData, previous: Iterable[TeamData], guild: Optional[discord.Guild] = None) -> None:
    """명단에 남은 이름은 앞서 저장한 계정을 그대로 씀. guild를 주면 지금도 그 이름을 쓰는 계정만"""
    for name in new_team.all_members:
        key = normalize_nickname_for_comparison(name)
        if key in new_team.accounts:
            continue
        for team in previous:
            kept = list(team.accounts.get(key, ()))
            if guild:
                members = map(guild.get_member, map(int, kept))
                kept = [str(member.id) for member in members if member and key in member_name_keys(member)]
            if kept:
                new_team.accounts[key] = kept
                break


def fill(guild: Optional[discord.Guild], teams: Iterable[TeamData], applicant_id: str = '') -> List[Match]:
    """계정이 없는 이름만 채움. 서버에 없는 이름은 비워 두고 다음에 다시 찾음"""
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

    matches = []
    for key, members in same_name.items():
        # 표시 이름과 사용자명보다 서버 별명이 같은 계정이 우선
        nicks = [m for m in members if normalize_nickname_for_comparison(m.display_name) == key]
        accepted = [str(m.id) for m in members if m in nicks or not nicks or str(m.id) == applicant_id]
        for team, name in missing[key]:
            team.accounts[key] = accepted
            matches.append(Match(team.name, name, accepted, [str(m.id) for m in members]))
    return matches
