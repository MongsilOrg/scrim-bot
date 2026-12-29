"""Labs 운영 화면의 대회와 패치 일정으로 서버, 송출 여부, 마스터즈 진행일 판정"""
from datetime import date, datetime, timedelta
from typing import List, NamedTuple, Optional, Set, Tuple

from config.logging_config import get_logger, log_once
from services import labs_ops
from utils.helpers import effective_scrim_date, get_current_kst_time

logger = get_logger('scrim_calendar')


class Entry(NamedTuple):
    kind: str
    start: date
    end: date
    version: Optional[Tuple[int, ...]]


def _version(value) -> Optional[Tuple[int, ...]]:
    try:
        return tuple(int(part) for part in str(value).split('.'))
    except ValueError:
        return None


def _entries() -> Optional[List[Entry]]:
    """일정을 한 번도 받지 못했으면 None"""
    rows = labs_ops.schedule()
    if rows is None:
        return None
    entries = []
    for row in rows:
        try:
            start = date.fromisoformat(row['start'])
            # 다음 패치가 정해지지 않은 마지막 패치는 끝이 비어 있음
            open_end = date.max if row.get('kind') == 'patch' else start
            end = date.fromisoformat(row['end']) if row.get('end') else open_end
        except (KeyError, TypeError, ValueError):
            continue
        entries.append(Entry(str(row.get('kind')), start, end, _version(row.get('version'))))
    return entries


def _decide(entries: List[Entry], today: date, tomorrow: date) -> Tuple[bool, bool]:
    """토너먼트 서버 여부와 송출 가능 여부"""
    # KEL은 스크림이 쓰는 토너먼트 서버의 버전과 송출에 영향을 주지 않음
    cups = [e for e in entries if e.kind in ('cup', 'masters')]
    broadcast = not any(e.start <= tomorrow <= e.end for e in cups)
    if any(e.start <= today <= e.end for e in entries if e.kind != 'patch'):
        return False, broadcast

    coming = [e for e in cups if e.start > today]
    first = min((e.start for e in coming), default=None)
    server = [e.version for e in coming if e.start == first and e.version]
    live = [e.version for e in entries if e.kind == 'patch' and e.start <= today <= e.end and e.version]
    return bool(server and live and min(server) < max(live)), broadcast


def get_server_info(now: Optional[datetime] = None) -> dict:
    now = now or get_current_kst_time()
    entries = _entries()
    if entries is None and log_once('scrim-calendar-empty', 600):
        logger.warning("[일정] Labs에서 받은 일정이 없어 라이브 서버로 표시")
    is_tournament, broadcast = _decide(entries or [], effective_scrim_date(now), (now + timedelta(days=1)).date())
    server = "토너먼트" if is_tournament else "라이브"
    return {
        'is_tournament': is_tournament,
        'broadcast': broadcast,
        'operate': f"{server} 서버, {'송출 가능' if broadcast else '송출 불가'}",
    }


def get_masters_dates(range_start: date, range_end: date) -> Set[date]:
    """받은 일정이 없으면 빈 집합 대신 예외, 재시도는 호출부 몫"""
    entries = _entries()
    if entries is None:
        raise RuntimeError("Labs에서 받은 일정이 없음")
    days: Set[date] = set()
    for e in entries:
        if e.kind not in ('cup', 'masters'):
            continue
        day = max(e.start, range_start)
        while day <= min(e.end, range_end):
            days.add(day)
            day += timedelta(days=1)
    return days
