"""Labs 점수 계산 대회 연동. LABS_SCRIM_TOKEN이 없으면 모두 건너뜀."""
import asyncio
from datetime import date, timedelta
from typing import Dict, List, Optional, Tuple

import aiohttp
import discord

from config.logging_config import get_logger
from config.settings import settings
from utils.helpers import get_current_kst_time, load_json, save_json_atomic
from utils.layout_helpers import format_kr_date

logger = get_logger('labs_api')

# 공식 점수에 금지 실험체만 3-PICK-BAN
SCRIM_RULES = {
    'preset': 'masters',
    'tiebreak': 'killScore',
    'deathPenalty': True,
    'subWeather': True,
    'bans': 'basic',
}

MODES = {'points': '포인트제', 'checkpoint': '체크포인트', 'double': '더블 체크포인트'}

REQUEST_TIMEOUT = aiohttp.ClientTimeout(total=10)
# 마지막 CSV를 몽실봇이 Labs에 넣을 시간을 두고 다시 확인. 라운드 간격보다 긴 마지막 확인은 치른 라운드까지 보냄
BACKUP_CHECK_DELAYS = (20, 60, 180, 600, 3600)
# 감시 창으로 올라온 결과는 디스코드 메시지가 없어 주기적으로 확인함
BACKUP_POLL_SECONDS = 600

_backup_tasks: Dict[str, asyncio.Task] = {}
_poll_task: Optional[asyncio.Task] = None
_poll_day: Optional[str] = None


def enabled() -> bool:
    return bool(settings.LABS_SCRIM_TOKEN)


def load_state() -> dict:
    return load_json(settings.LABS_STATE_PATH, dict) or {}


def save_state(state: dict) -> None:
    save_json_atomic(settings.LABS_STATE_PATH, state)


def linked_today(group_letter: str, today: Optional[date] = None) -> bool:
    """오늘 Labs 대회에 연결된 조"""
    if not enabled():
        return False
    state = load_state()
    today = today or get_current_kst_time().date()
    return state.get('date') == today.isoformat() and group_letter.upper() in state.get('groups', [])


def operator_ids(guild: discord.Guild) -> List[str]:
    names = settings.LABS_OPERATOR_ROLES
    return sorted({str(m.id) for role in guild.roles if role.name in names for m in role.members if not m.bot})


async def request(method: str, path: str, body: Optional[dict] = None, *, accept: Tuple[int, ...] = (200,)) -> Optional[dict]:
    headers = {'x-bot-token': settings.LABS_SCRIM_TOKEN, 'User-Agent': 'agent-local'}
    url = f"{settings.LABS_API_URL.rstrip('/')}{path}"
    try:
        async with aiohttp.ClientSession(timeout=REQUEST_TIMEOUT, headers=headers) as session:
            async with session.request(method, url, json=body) as resp:
                data = await resp.json(content_type=None) if resp.content_length != 0 else None
                if resp.status not in accept:
                    logger.warning(f"[Labs] {method} {path} 응답 {resp.status} {data.get('status') if isinstance(data, dict) else ''}")
                    return None
                return data if isinstance(data, dict) else None
    except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as e:
        logger.warning(f"[Labs] {method} {path} 실패: {type(e).__name__}")
        return None


def group_rosters(groups: list) -> Dict[str, List[str]]:
    """조별 게임 닉네임. Labs가 감시 창으로 온 결과의 조를 고를 때만 씀"""
    rosters: Dict[str, List[str]] = {}
    for i, group in enumerate(groups):
        names: List[str] = []
        for entry in group:
            team = entry[1] if isinstance(entry, (tuple, list)) and len(entry) > 1 else entry
            names.extend(str(n).strip() for n in (getattr(team, 'players', None) or []) + (getattr(team, 'staff', None) or []) if str(n).strip())
        rosters[chr(ord('A') + i)] = list(dict.fromkeys(names))
    return rosters


async def create_scrim(guild: discord.Guild, letters: List[str], today: Optional[date] = None,
                       rosters: Optional[Dict[str, List[str]]] = None) -> Optional[dict]:
    """같은 날 다시 불러도 Labs가 같은 대회를 돌려줌. 실패하면 None"""
    today = today or get_current_kst_time().date()
    links = []
    for letter in letters:
        channel = guild.get_channel(settings.GROUP_CHANNEL_IDS[letter])
        links.append({
            'group': letter,
            'channelId': str(settings.GROUP_CHANNEL_IDS[letter]),
            'guild': guild.name,
            'channel': channel.name if channel else f"{letter}조",
            'roster': (rosters or {}).get(letter, []),
        })
    owner = guild.owner
    body = {
        'owner': str(guild.owner_id),
        # Labs 로그인과 같은 이름. cleanup이 지운 개최자 행을 다시 만들 때 씀
        'ownerName': (owner.global_name or owner.name) if owner else None,
        'operators': operator_ids(guild),
        'name': f"{format_kr_date(today)} 스크림",
        'preset': SCRIM_RULES['preset'],
        'plannedRounds': settings.TOTAL_ROUNDS,
        'rules': SCRIM_RULES,
        'links': links,
        'autoUpload': settings.LABS_AUTO_UPLOAD,
    }
    result = await request('POST', '/api/bot/t', body)
    if not result or result.get('status') != 'ok' or not isinstance(result.get('code'), str):
        return None
    state = load_state()
    posted = state.get('posted', []) if state.get('code') == result['code'] else []
    kept = {k: state.get(k, {}) if state.get('code') == result['code'] else {} for k in ('facts', 'noticed')}
    save_state({'date': today.isoformat(), 'code': result['code'], 'groups': letters, 'posted': posted, **kept})
    return result


async def delete_previous(guild: discord.Guild, today: Optional[date] = None) -> None:
    """전날 스크림봇이 만든 대회를 지움. 게임 ID 기록이 Labs에 닿지 않은 조가 있으면 Labs 보관 기간에 맡김"""
    today = today or get_current_kst_time().date()
    state = load_state()
    code = state.get('code')
    if not code or state.get('deleted') or state.get('date') == today.isoformat():
        return
    if any(letter not in state.get('posted', []) for letter in state.get('groups', [])):
        logger.warning(f"[Labs] 게임 ID를 보내지 못한 조가 있어 {code} 대회를 남김")
        return
    from services import labs_logs
    # 다른 기록이 막혀도 이 대회의 게임 ID만 닿았으면 지움
    await labs_logs.flush()
    if labs_logs.pending(f'g:{code}:'):
        logger.warning(f"[Labs] 게임 ID 기록이 Labs에 닿지 않아 {code} 대회를 남김")
        return
    result = await request('DELETE', f"/api/bot/t/{code}", {'owner': str(guild.owner_id)})
    if not result:
        return
    state['deleted'] = True
    save_state(state)
    logger.info(f"[Labs] 전날 대회 {code} 삭제 - {result.get('status')}")


async def fetch_board(code: str, group_letter: str) -> Optional[dict]:
    return await request('GET', f"/api/bot/t/{code}?group={group_letter}")


def notice_facts(group_letter: str, day: date) -> Dict[str, str]:
    """그날 조 공지에 넣을 대회 정보(info, weather, url). 대회가 없으면 빈 dict"""
    state = load_state()
    return state.get('facts', {}).get(group_letter, {}) if enabled() and state.get('date') == day.isoformat() else {}


def _board_facts(board: dict, guild: discord.Guild) -> Dict[str, str]:
    info = [MODES.get(board['mode'], board['mode'])]
    # 체크포인트 방식은 라운드 수가 정해져 있지 않음
    if board['mode'] == 'points':
        info.append(f"{board['plannedRounds']}라운드")
    if host := board.get('host'):
        member = guild.get_member(int(host['id']))
        info.append(f"개최 {member.display_name if member else host['name']}")
    following = board.get('next')
    weather = ''
    if following and not board.get('played'):
        names = ', '.join(w for w in (following.get('main'), following.get('sub')) if w)
        weather = f"{following['roundNo']}라운드 | 날씨 {names}" if names else ''
    return {'info': ' | '.join(info), 'weather': weather, 'url': board['url']}


async def update_notice(guild: discord.Guild, group_letter: str, board: Optional[dict] = None) -> None:
    """대회 정보가 바뀌었으면 조 공지를 다시 씀. 고치지 못한 공지는 다음 확인에서 다시 고침"""
    try:
        code = load_state().get('code')
        board = board or await fetch_board(code, group_letter)
        if not board:
            return
        facts = _board_facts(board, guild)
        # 보드를 읽는 동안 다른 조가 기록했을 수 있어 다시 읽음
        state = load_state()
        if board.get('played'):
            # 경기가 시작되면 보드에는 다음 라운드 날씨만 남음
            facts = state.get('facts', {}).get(group_letter) or facts
        if state.get('code') != code or state.get('noticed', {}).get(group_letter) == facts:
            return
        # 10분마다 다시 고치는 동안 같은 알림을 되풀이하지 않음
        first = state.get('facts', {}).get(group_letter) != facts
        state.setdefault('facts', {})[group_letter] = facts
        save_state(state)
        from commands.team_pipeline import update_group_announcement
        if not await update_group_announcement(group_letter, alert=first):
            return
        state = load_state()
        if state.get('code') == code:
            state.setdefault('noticed', {})[group_letter] = facts
            save_state(state)
    except Exception as e:
        logger.error(f"[Labs] {group_letter}조 공지의 대회 정보 갱신 실패: {e}", exc_info=True)


async def post_backup(client: discord.Client, group_letter: str, finished_only: bool = True, last: bool = False) -> bool:
    """그 조의 게임 ID를 Labs 기록에 한 번만 남김. finished_only면 계획한 라운드를 다 치른 뒤에만"""
    state = load_state()
    code = state.get('code')
    if not code or group_letter not in state.get('groups', []) or group_letter in state.get('posted', []):
        return False
    board = await fetch_board(code, group_letter)
    replays = [r for r in (board or {}).get('replays') or [] if isinstance(r, dict) and r.get('gameId')]
    if not board:
        return False
    if finished_only:
        await update_notice(client.get_guild(settings.GUILD_ID), group_letter, board)
    if not replays:
        if last:
            # 다음 대회를 만들기 직전까지 치른 판이 없어 보낼 게임 ID가 없음
            _mark_posted(code, group_letter)
        return False
    if finished_only and not board.get('ended') and board.get('played', 0) < board.get('plannedRounds', settings.TOTAL_ROUNDS):
        return False
    # 보드를 읽는 동안 다른 조가 기록했을 수 있어 다시 읽음
    state = load_state()
    if state.get('code') != code or group_letter in state.get('posted', []):
        return False
    from services import labs_logs
    labs_logs.record_games(code, state['date'], group_letter, replays)
    state.setdefault('posted', []).append(group_letter)
    save_state(state)
    logger.info(f"[Labs] {group_letter}조 게임 ID {len(replays)}개 기록")
    try:
        from commands.operator_pick import confirm_group
        await confirm_group(client, state['date'], group_letter)
    except Exception as e:
        logger.error(f"[투입] {group_letter}조 확정 실패: {e}", exc_info=True)
    return True


def _mark_posted(code: str, group_letter: str) -> None:
    state = load_state()
    if state.get('code') == code and group_letter not in state.get('posted', []):
        state.setdefault('posted', []).append(group_letter)
        save_state(state)


def schedule_backup(client: discord.Client, group_letter: str, unfinished: bool = True) -> None:
    """결과 CSV가 올라온 뒤 Labs에 반영되면 확인. 확인 중에 새 CSV가 오면 처음부터 다시 기다림. unfinished면 마지막 확인에서 치른 라운드까지만 보냄"""
    task = _backup_tasks.get(group_letter)
    if task and not task.done():
        task.cancel()

    async def run() -> None:
        for i, delay in enumerate(BACKUP_CHECK_DELAYS):
            await asyncio.sleep(delay)
            try:
                if await post_backup(client, group_letter, finished_only=not unfinished or i < len(BACKUP_CHECK_DELAYS) - 1):
                    return
            except Exception as e:
                logger.error(f"[Labs] {group_letter}조 게임 ID 백업 실패: {e}", exc_info=True)

    _backup_tasks[group_letter] = asyncio.create_task(run())


def start_backup_poll(client: discord.Client) -> None:
    """오늘 대회의 조가 계획한 라운드를 다 치르면 게임 ID를 보냄. 다음 날이 지나거나, 새 대회가 생기거나, 모든 조를 보내면 끝남"""
    global _poll_task, _poll_day
    day = get_current_kst_time().date().isoformat()
    # 같은 날 재연결로 다시 불리면 전송 중인 작업을 끊지 않음. 전날 작업은 전송 도중 끊기면 보냄으로만 기록되므로 취소하지 않고, 새 대회를 보면 스스로 끝남
    if _poll_task and not _poll_task.done() and _poll_day == day:
        return

    async def run() -> None:
        while True:
            await asyncio.sleep(BACKUP_POLL_SECONDS)
            state = load_state()
            pending = [g for g in state.get('groups', []) if g not in state.get('posted', [])]
            if state.get('date') != day or not pending:
                return
            if get_current_kst_time().date() > date.fromisoformat(day) + timedelta(days=1):
                # 자정 뒤에 끝난 조도 보내고, 다음 날까지 끝나지 않은 조는 다음 대회를 만들기 전 flush_backups가 보냄
                return
            for letter in pending:
                task = _backup_tasks.get(letter)
                if task and not task.done():
                    continue
                try:
                    await post_backup(client, letter)
                except Exception as e:
                    logger.error(f"[Labs] {letter}조 게임 ID 주기 확인 실패: {e}", exc_info=True)

    _poll_day = day
    _poll_task = asyncio.create_task(run())


def resume_backups(client: discord.Client) -> None:
    """재시작으로 사라진 확인 작업을 오늘 보내지 않은 조마다 다시 시작"""
    if not enabled():
        return
    state = load_state()
    if state.get('date') != get_current_kst_time().date().isoformat():
        return
    for letter in state.get('groups', []):
        if letter not in state.get('posted', []):
            # 마지막 CSV가 언제 올라왔는지 몰라 경기 중인 조일 수 있음
            schedule_backup(client, letter, unfinished=False)
    start_backup_poll(client)


async def flush_backups(client: discord.Client) -> None:
    """라운드를 다 치르지 못해 남은 조는 다음 대회를 만들기 전에 치른 라운드까지 보냄"""
    state = load_state()
    # 같은 날 조편성을 이어서 할 때는 오늘 대회라 아직 보내지 않음
    if state.get('date') == get_current_kst_time().date().isoformat():
        return
    for letter in state.get('groups', []):
        try:
            await post_backup(client, letter, finished_only=False, last=True)
        except Exception as e:
            logger.error(f"[Labs] {letter}조 남은 게임 ID 백업 실패: {e}", exc_info=True)
