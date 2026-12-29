from typing import Dict, Optional

from config.logging_config import get_logger
from utils.helpers import load_json, save_json_atomic

from .team_data import TeamData

logger = get_logger('user_team_cache')

CACHE_PATH = "data/user_team_cache.json"
_cache: Optional[Dict[str, dict]] = None


def _load() -> Dict[str, dict]:
    global _cache
    if _cache is None:
        _cache = load_json(CACHE_PATH, dict) or {}
    return _cache


def get(user_id: str) -> Optional[dict]:
    return _load().get(user_id)


def entries() -> Dict[str, dict]:
    return _load()


def save(user_id: str, team: TeamData) -> None:
    cache = _load()
    cache[user_id] = {
        "team_name": team.name, "players": list(team.players), "staff": list(team.staff),
        # 별명만 보고 연결한 계정을 넘기면 다음 신청에서는 신청자가 정한 계정이 됨
        "accounts": {key: list(ids) for key, ids in team.accounts.items() if ids != [team.late_accounts.get(key)]},
    }
    try:
        save_json_atomic(CACHE_PATH, cache, indent=2)
    except OSError as e:
        logger.error(f"[캐시] 캐시 파일 저장 실패: {e}", exc_info=True)
