"""wkhtmltoimage 렌더는 blocking, async 쪽은 *_async 래퍼 사용."""
import asyncio
import os
import platform
import shutil
import subprocess
import tempfile
from io import BytesIO
from pathlib import Path
from typing import NamedTuple, Optional

from services.notion_api import get_server_info

from config.logging_config import get_logger
from config.settings import settings

logger = get_logger('image_generator')

TOURNAMENT_COLOR = '#d9a05b'

# 디스코드 PC는 컴포넌트 메시지의 이미지 한 장을 600x350 안으로 줄이고, 컨테이너 여백을 빼면 폭은 약 564.
# 폭 1440으로 그린 이미지는 높이 890까지 글자가 더 작아지지 않음
IMAGE_WIDTH = 1440
# 24팀까지 높이 약 890에 맞는 행 높이
LIST_ROW_HEIGHT = 36
LONG_LIST_ROW_HEIGHT = 30
LONG_LIST_TEAMS = 24

if platform.system() == 'Windows':
    _WKHTML_FALLBACKS = (r'C:\Program Files\wkhtmltopdf\bin\wkhtmltoimage.exe',)
else:
    _WKHTML_FALLBACKS = ('/usr/local/bin/wkhtmltoimage', '/usr/bin/wkhtmltoimage')

WKHTML_PATH = shutil.which('wkhtmltoimage') or next(
    (p for p in _WKHTML_FALLBACKS if os.path.exists(p)), _WKHTML_FALLBACKS[0]
)

TEMPLATES_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'assets', 'templates')

# 서버 OS 에 한글 폰트가 없어도 같은 글꼴로 그리도록 저장소의 폰트 파일을 직접 지정.
# wkhtmltoimage는 한 이름에 굵기를 나눠 두면 굵은 글자를 고르지 못해 이름을 따로 둠
_FONTS = {
    'Pretendard': 'Pretendard-Medium.otf',
    'PretendardBold': 'Pretendard-Bold.otf',
    'NanumGothic': 'NanumGothic.ttf',
}
_ASSETS = Path(__file__).resolve().parent.parent / 'assets'
_FONT_FACE_STYLE = '<style>' + ''.join(
    f"@font-face {{ font-family: '{family}'; src: url('{(_ASSETS / file).as_uri()}'); }}"
    for family, file in _FONTS.items()
) + '</style>'

RENDER_TIMEOUT_SECONDS = 15
RENDER_OPTIONS = (
    '--width', str(IMAGE_WIDTH), '--format', 'png', '--encoding', 'UTF-8', '--enable-local-file-access', '--quiet',
    # wkhtmltoimage의 PNG는 quality가 압축 정도라 화질은 그대로이고, 100이면 압축하지 않음
    '--quality', '75',
)


def _load_template(name: str) -> str:
    path = os.path.join(TEMPLATES_DIR, name)
    with open(path, 'r', encoding='utf-8') as f:
        return f.read()

def _render_html_to_image(html_str: str) -> Optional[BytesIO]:
    try:
        if not os.path.exists(WKHTML_PATH):
            logger.error("[이미지생성] wkhtmltoimage를 찾을 수 없음", extra={"wkhtml_path": WKHTML_PATH})
            return None

        html_str = html_str.replace('<head>', '<head>' + _FONT_FACE_STYLE, 1)
        # 표준입력으로 넘기면 wkhtmltoimage가 /tmp/wktemp-*.html을 남기고 지우지 않음
        with tempfile.NamedTemporaryFile('w', suffix='.html', encoding='utf-8', delete=False) as f:
            f.write('<meta charset="UTF-8">' + html_str)
        try:
            # 시간이 지나면 프로세스까지 종료해야 멈춘 렌더가 스레드 풀을 차지하지 않음
            img_bytes = subprocess.run(
                [WKHTML_PATH, *RENDER_OPTIONS, f.name, '-'],
                capture_output=True, check=True, timeout=RENDER_TIMEOUT_SECONDS,
            ).stdout
        finally:
            os.unlink(f.name)
        img_io = BytesIO(img_bytes)
        img_io.seek(0)
        return img_io
    except Exception as e:
        logger.error(f"[이미지생성] HTML 이미지 변환 실패: {e}", exc_info=True)
        return None


class ImageHeader(NamedTuple):
    title: str
    info: str = ''
    weather: str = ''


def _esc(s: str) -> str:
    return s.replace('&', '&amp;').replace('<', '&lt;').replace('>', '&gt;')


def mmr_label(team, unverified: bool) -> str:
    return '점검' if unverified else f'{team.mmr:.0f}' if team.mmr > 0 else '미확인'


def _digits(text: str, places: int) -> str:
    """wkhtmltoimage가 tabular-nums를 지원하지 않아 숫자마다 같은 폭을 지정. 모자란 자리는 앞을 비움"""
    return ''.join(f'<span class="digit">{c}</span>' for c in text.rjust(places))


class _TeamText(NamedTuple):
    """표의 한 팀. people과 staff는 이름과 대타 여부의 쌍, seed는 시드팀이 아니면 None"""
    rank: int
    name: str
    seed: Optional[str]
    people: list
    staff: list
    mmr: str


def _names_html(names: list, label: str = '') -> str:
    """label은 첫 이름과 다른 줄로 나뉘지 않게 한 조각으로 묶음"""
    chunks = []
    for i, (name, joined) in enumerate(names):
        chunk = f'<span class="{"joined" if joined else "player"}">{_esc(name)}</span>'
        if i < len(names) - 1:
            chunk += '<span class="separator">,</span>'
        chunks.append(f'<span class="chunk">{label if i == 0 else ""}{chunk}</span>')
    return ' '.join(chunks)


def _staff_html(staff: list) -> str:
    return f'<div class="staff">{_names_html(staff, "스태프 ")}</div>' if staff else ''


def _places(teams: list) -> int:
    return max((len(t.mmr) for t in teams if t.mmr.isdigit()), default=0)


def _mmr_html(mmr: str, places: int) -> str:
    return _digits(mmr, places) if mmr.isdigit() else f'<span class="unknown">{mmr}</span>'


def _rows_html(teams: list) -> str:
    """조 하나의 표. 시드와 스태프는 이름 아래 줄"""
    rows, places = [], _places(teams)
    for t in teams:
        seed = f'<div class="seed">시드 {_esc(t.seed)}</div>' if t.seed is not None else ''
        rows.append(
            f'<tr class="row"><td class="rank">{t.rank}</td>'
            f'<td><div class="team">{_esc(t.name)}</div>{seed}</td>'
            f'<td class="mmr">{_mmr_html(t.mmr, places)}</td>'
            f'<td><div class="people">{_names_html(t.people) or "-"}</div>{_staff_html(t.staff)}</td></tr>'
        )
    return ('<table class="group"><tr class="columns"><th class="rank"></th><th class="name">팀</th>'
            '<th class="mmr">MMR</th><th>선수</th></tr>' + ''.join(rows) + '</table>')


def _list_html(teams: list) -> str:
    """신청한 팀 전체의 표. 한 팀이 한 줄이고 조 하나의 팀 수마다 선을 넣음"""
    rows, places = [], _places(teams)
    for t in teams:
        if t.rank > 1 and t.rank % settings.TEAMS_PER_GROUP == 1:
            rows.append('<tr class="cut"><td colspan="6"></td></tr>')
        seed = '' if t.seed is None else _esc(t.seed) or '시드'
        rows.append(
            f'<tr class="row"><td class="rank">{t.rank}</td><td class="team">{_esc(t.name)}</td>'
            f'<td class="seed">{seed}</td><td class="mmr">{_mmr_html(t.mmr, places)}</td>'
            f'<td class="people">{_names_html(t.people) or "-"}</td><td class="staff">{_names_html(t.staff)}</td></tr>'
        )
    return ('<table class="list"><tr class="columns"><th class="rank"></th><th class="name">팀</th>'
            '<th class="seeds">시드</th><th class="mmr">MMR</th><th>선수</th><th class="staffs">스태프</th></tr>'
            + ''.join(rows) + '</table>')


class ImageGenerator:

    @staticmethod
    async def generate_schedule_image_async(week) -> Optional[BytesIO]:
        return await asyncio.to_thread(ImageGenerator.generate_schedule_image, week)

    @staticmethod
    def generate_schedule_image(week) -> Optional[BytesIO]:
        """week는 ScheduleManager.get_week_status의 결과"""
        try:
            return _render_html_to_image(ImageGenerator._create_schedule_html(week))
        except Exception as e:
            logger.error(f"[이미지생성] 주간 일정 이미지 생성 실패: {e}", exc_info=True)
            return None

    @staticmethod
    def _create_schedule_html(week) -> str:
        head = ''.join(
            f'<th><div class="day">{d.weekday}{f" {d.day.month}/{d.day.day}" if d.day else ""}</div>'
            f'<div class="state{"" if d.done or d.rest else " joining"}">{"자율 진행" if d.rest else "진행" if d.done else "참가"}</div></th>'
            for d in week.days
        )

        def cell(d, i: int) -> str:
            if i >= len(d.people):
                return '<span class="none">없음</span>' if i == 0 and not d.rest else ''
            group, name = d.people[i]
            label = f'<span class="group">{group}조</span> ' if group else ''
            return label + _esc(name)

        rows = max([len(d.people) for d in week.days] + [0 if all(d.rest for d in week.days) else 1])
        body = ''.join(
            f'<tr{" class=first" if i == 0 else ""}>' + ''.join(f'<td>{cell(d, i)}</td>' for d in week.days) + '</tr>'
            for i in range(rows)
        )
        notes = [('불참', f'{_esc(name)}: {_esc(reason)}' if reason else _esc(name)) for name, reason in week.absent]
        if week.missing:
            notes.append(('미응답', ', '.join(f'<span class="person">{_esc(name)}</span>' for name in week.missing)))
        notes_html = ''.join(f'<tr><td class="label">{label}</td><td>{text}</td></tr>' for label, text in notes)
        return _load_template('schedule_table.html').format(
            period=_esc(week.period), day_cells=head, body_rows=body,
            notes_html=f'<table class="notes">{notes_html}</table>' if notes else '',
        )

    @staticmethod
    def _sort_teams(teams_data: dict, unverified_teams: set) -> list:
        verified = sorted(
            [(n, d) for n, d in teams_data.items() if n not in unverified_teams],
            key=lambda x: x[1].mmr,
            reverse=True
        )
        return verified + [(n, d) for n, d in teams_data.items() if n in unverified_teams]

    @staticmethod
    async def generate_mmr_image_async(teams_data: dict, **options) -> Optional[BytesIO]:
        return await asyncio.to_thread(ImageGenerator.generate_mmr_image, teams_data, **options)

    @staticmethod
    def generate_mmr_image(teams_data: dict, *, sort_by_mmr: bool = True,
                           unverified_teams: set = None, server_info: dict = None,
                           marks: dict = None,
                           header: Optional[ImageHeader] = None) -> Optional[BytesIO]:
        """header가 없으면 신청한 팀 전체의 목록"""
        try:
            if unverified_teams is None:
                unverified_teams = set()

            if sort_by_mmr:
                ordered_teams = ImageGenerator._sort_teams(teams_data, unverified_teams)
            else:
                ordered_teams = list(teams_data.items())

            html_str = ImageGenerator._create_mmr_html_template(
                ordered_teams, unverified_teams, server_info=server_info, marks=marks, header=header,
            )
            return _render_html_to_image(html_str)

        except Exception as e:
            logger.error(f"[이미지생성] MMR 이미지 생성 실패: {e}", exc_info=True)
            return None

    @staticmethod
    def _team_texts(ordered_teams: list, unverified_teams: set, marks: Optional[dict]) -> list:
        """marks는 role_requests.roster_marks의 값. 대타로 빠진 선수는 남기고 들어온 사람만 색을 바꿈."""
        texts = []
        for rank, (team_name, team) in enumerate(ordered_teams, 1):
            mark = (marks or {}).get(team_name) or {}
            subs = set(mark.get('sub', ()))
            out = [name for name in mark.get('out', ()) if name not in team.players]
            people = [(p, False) for p in [*(p for p in team.players if p not in subs), *out]]
            people += [(p, True) for p in team.players if p in subs]
            staff = [(name, False) for name in team.staff]
            staff += [(name, True) for name in mark.get('staff', ()) if name not in team.staff]
            seed = (team.seed_name or '') if getattr(team, 'is_seed', False) else None
            texts.append(_TeamText(rank, team_name, seed, people, staff, mmr_label(team, team_name in unverified_teams)))
        return texts

    @staticmethod
    def _create_mmr_html_template(ordered_teams: list, unverified_teams: set, *, server_info: dict = None,
                                  marks: dict = None, header: Optional[ImageHeader] = None) -> str:
        teams = ImageGenerator._team_texts(ordered_teams, unverified_teams, marks)
        if server_info is None:
            server_info = get_server_info()

        head_html = ''
        if header:
            head_html = f'<div class="title">{_esc(header.title)}</div>'
            if header.info or header.weather:
                head_html += (f'<table class="info"><tr><td>{_esc(header.info)}</td>'
                              f'<td class="weather">{_esc(header.weather)}</td></tr></table>')

        return _load_template('mmr_table.html').format(
            accent_color=TOURNAMENT_COLOR if server_info['is_tournament'] else '#86b0dc',
            head_html=head_html,
            list_row_height=LIST_ROW_HEIGHT if len(teams) <= LONG_LIST_TEAMS else LONG_LIST_ROW_HEIGHT,
            body_html=_rows_html(teams) if header else _list_html(teams),
        )
