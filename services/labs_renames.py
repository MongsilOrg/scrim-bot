"""닉네임을 바꾼 참가자를 찾아 Labs에 확인을 맡기고, 확인된 새 닉네임을 지난 명단에 적용.

같은 디스코드 계정이어도 부계정이거나 계정이 잘못 연결됐을 수 있어 같은 게임 계정인지는 Labs가 경기 기록으로 판정
"""
import json
import os
from dataclasses import dataclass, field
from datetime import datetime
from typing import Dict, Iterator, List, Optional, Set, Tuple

import discord

from bot.manager import BotManager
from config.logging_config import get_logger
from models import user_team_cache
from services import labs_api, labs_ops
from utils import scrim_history
from utils.helpers import KST
from utils.validators import normalize_nickname_for_comparison

logger = get_logger('labs_renames')

# 확인 한 번에 공식 API를 3~5회 부르므로 동기화 한 번에 보내는 수를 제한
PER_SYNC = 5


@dataclass
class History:
    """조편성 기록에서 계정마다 쓴 이름과 마지막으로 신청한 시각(ms), 신청자마다 이름에 연결한 계정"""
    names: Dict[str, Dict[str, Tuple[str, int]]] = field(default_factory=dict)
    linked: Dict[str, Dict[str, str]] = field(default_factory=dict)


_history: Tuple[Optional[tuple], History] = (None, History())
# Labs가 이미 답한 확인. 재시작해 다시 보내도 Labs에 저장된 결과라 안전
_answered: Set[tuple] = set()


def _read(path: str) -> History:
    found = History()
    with open(path, encoding='utf-8') as f:
        for line in f:
            try:
                row = json.loads(line)
                at = datetime.fromisoformat(row['at'])
                at_ms = int((at if at.tzinfo else at.replace(tzinfo=KST)).timestamp() * 1000)
                teams = [team for group in [*row['groups'], row.get('reserve') or []] for team in group]
                people = [
                    (str(team.get('registrant') or ''), str(p['discord_id']), p['name'])
                    for team in teams for p in [*team['players'], *team['staff']] if p.get('discord_id') and not p.get('test')
                ]
            except (ValueError, KeyError, TypeError):
                continue
            for registrant, user_id, name in people:
                key = normalize_nickname_for_comparison(name)
                names = found.names.setdefault(user_id, {})
                if key not in names or names[key][1] <= at_ms:
                    names[key] = (name, at_ms)
                found.linked.setdefault(registrant, {})[key] = user_id
    return found


def history() -> History:
    global _history
    path = scrim_history.HISTORY_FILE
    try:
        stat = os.stat(path)
        mark = (path, stat.st_mtime_ns, stat.st_size)
        if _history[0] != mark:
            _history = (mark, _read(path))
    except OSError:
        return History()
    return _history[1]


def _account(applicant_id: str, entry: dict, name: str) -> str:
    """지난 명단의 이름에 연결된 계정. 계정을 저장하기 전에 남긴 명단은 그 신청자의 조편성 기록에서 찾음"""
    key = normalize_nickname_for_comparison(name)
    ids = (entry.get('accounts') or {}).get(key)
    if ids:
        return ids[0] if len(ids) == 1 else ''
    return history().linked.get(applicant_id, {}).get(key, '')


def refresh(applicant_id: str, entry: dict) -> dict:
    """확인된 새 닉네임을 적용한 지난 명단 사본. 신청 창은 항상 열려야 해서 실패하면 원래 명단"""
    try:
        return _refresh(applicant_id, entry)
    except Exception as e:
        logger.error(f"[닉네임변경] 지난 명단에 적용 실패: {e}", exc_info=True)
        return entry


def _refresh(applicant_id: str, entry: dict) -> dict:
    renamed = {(r['id'], normalize_nickname_for_comparison(r['from'])): r['to'] for r in labs_ops.renames()}
    if not renamed or not entry:
        return entry
    used = history().names

    def returned(user_id: str, old: str, new: str) -> bool:
        # 이전 닉네임으로 되돌아온 사람은 새 닉네임보다 이전 닉네임을 나중에 씀
        names = used.get(user_id, {})
        return names.get(old, ('', 0))[1] > names.get(normalize_nickname_for_comparison(new), ('', 0))[1] > 0

    taken = {normalize_nickname_for_comparison(name) for part in ('players', 'staff') for name in entry.get(part) or []}

    def latest(name: str) -> str:
        user_id, key = _account(applicant_id, entry, name), normalize_nickname_for_comparison(name)
        new = renamed.get((user_id, key))
        if new and returned(user_id, key, new):
            return name
        # 새 닉네임이 이미 명단에 있으면 같은 이름이 두 번 들어감
        return new if new and normalize_nickname_for_comparison(new) not in taken else name

    return {**entry, **{part: [latest(name) for name in entry.get(part) or []] for part in ('players', 'staff')}}


def _wanted() -> Set[Tuple[str, str]]:
    """지난 명단에 남은 계정과 이름"""
    return {
        (user_id, normalize_nickname_for_comparison(name))
        for applicant_id, entry in user_team_cache.entries().items()
        for name in [*(entry.get('players') or []), *(entry.get('staff') or [])]
        if (user_id := _account(applicant_id, entry, name))
    }


def _pending(teams) -> Iterator[Tuple[tuple, dict]]:
    past = history().names
    current: List[Tuple[str, str]] = [
        (user_id, name) for team in teams for name, user_id in team.member_ids.items() if user_id in past
    ]
    if not current:
        return
    seeds = {normalize_nickname_for_comparison(name) for seed in labs_ops.seeds() or [] for name in seed.get('players') or []}
    wanted = None
    for user_id, name in current:
        key = normalize_nickname_for_comparison(name)
        for old_key, (old, at) in past[user_id].items():
            mark = (user_id, old_key, key, at)
            if old_key == key or mark in _answered:
                continue
            if wanted is None:
                wanted = _wanted()
            if old_key in seeds or (user_id, old_key) in wanted:
                yield mark, {'id': user_id, 'name': name, 'old': old, 'at': at}


async def check(_client: Optional[discord.Client] = None) -> bool:
    """신청한 팀에서 이전 닉네임이 시드 명단이나 지난 명단에 남은 사람을 Labs에 보냄. 실패하면 다음 동기화 때 다시 보냄"""
    if not labs_api.enabled():
        return False
    manager = BotManager.get_instance().get_team_data_manager()
    is_test = BotManager.get_instance().get_team_processor().is_test_account
    sent = 0
    for mark, body in list(_pending(list(manager.teams.values()))):
        if is_test(body['name']):
            continue
        if sent == PER_SYNC:
            break
        data = await labs_api.request('POST', '/api/bot/scrim-renames', body, accept=(200, 400))
        if not data or data.get('status') == 'busy':
            return False
        _answered.add(mark)
        sent += 1
    if sent:
        logger.info(f"[닉네임변경] Labs 확인 {sent}건")
    return True
