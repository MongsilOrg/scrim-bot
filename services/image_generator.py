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

TOURNAMENT_COLOR = '#FB9206'
SCHEDULE_NAME_WIDTH = 13

# 디스코드 PC는 컴포넌트 메시지의 이미지 한 장을 600x350 안으로 줄이고, 컨테이너 여백을 빼면 폭은 약 564.
# 폭 1440으로 그린 이미지는 높이 890까지 글자가 더 작아지지 않음
IMAGE_WIDTH = 1440
IMAGE_HEIGHT = 890
SIDE = 40

# 팀 표의 글자 크기. TEAM_FONT만 px이고 나머지는 mmr_table.html의 em 값과 같음
TEAM_FONT = 34
PEOPLE_EM = 0.95
SUB_EM = 0.76
LINE_EM = 1.12
RANK_EM = 1.7
MMR_EM = 2.8
COLUMN_GAP_EM = 1.3
ROW_PADDING_EM = 0.6
CARD_PADDING_EM = 0.32
NAME_WIDTH = 390
STAFF_LABEL = '스태프 '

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
    'PretendardExtraBold': 'Pretendard-ExtraBold.otf',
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


def _width(text: str) -> float:
    """글자 폭. 한글은 영문과 숫자의 1.6배"""
    return sum(1.6 if ord(c) > 0x2E7F else 1 for c in text)


# Pretendard-Medium.otf에서 잰 영문과 기호의 폭. 표에 없는 글자는 0.6
_LATIN_WIDTHS = {c: width for width, chars in {
    0.25: "' !,.:;Iijl", 0.33: '|()/[]\\frt{}', 0.45: '"-1^_`*?Jsxz', 0.55: 'FLacehknouvy',
    0.66: '+4<=>AKVXY~', 0.7: 'CDGHNUOQ', 0.8: 'w', 0.9: 'Mm%@W',
}.items() for c in chars}


def _em(text: str) -> float:
    """프리텐다드로 쓴 글자 폭을 글자 크기의 배수로 어림"""
    return sum(
        0.87 if '가' <= c <= '힣' else 1 if ord(c) > 0x2E7F else _LATIN_WIDTHS.get(c, 0.6)
        for c in text
    )


def _lines(widths: list, limit: float) -> int:
    """나누지 않는 조각을 순서대로 놓을 때 필요한 줄 수"""
    count, used = 1, 0.0
    for width in widths:
        # 줄 끝에 오는 쉼표 뒤 공백은 폭에 들지 않음
        if used and used + width - 0.2 > limit:
            count, used = count + 1, 0.0
        used += width
    return count


def mmr_label(team, unverified: bool) -> str:
    return '점검' if unverified else f'{team.mmr:.0f}' if team.mmr > 0 else '미확인'


def _digits(text: str) -> str:
    """wkhtmltoimage가 tabular-nums를 지원하지 않아 숫자마다 같은 폭을 지정"""
    return ''.join(f'<span class="digit">{c}</span>' for c in text)


class _TeamText(NamedTuple):
    """표의 한 팀. people과 staff는 (이름, 대타 여부)"""
    rank: int
    name: str
    seed: str
    people: list
    staff: list
    mmr: str


def _name_width(teams: list, scale: float) -> float:
    """팀 열의 폭. 팀 이름이 짧은 날에는 줄여 선수 열에 남김"""
    widest = max((max(_em(t.name), _em(t.seed) * SUB_EM) for t in teams), default=0)
    return min(max(widest * 1.06 + 0.9, 6), 13) * TEAM_FONT * scale


def _chunks(names: list, size: float, label: str = '') -> list:
    """줄을 나누지 않는 이름별 폭. 마지막 이름에는 쉼표가 없음"""
    texts = [name + ', ' for name, _ in names[:-1]] + [name for name, _ in names[-1:]]
    return [_em((label if i == 0 else '') + text) * size for i, text in enumerate(texts)]


def _card_lines(team: _TeamText, width: float) -> tuple:
    """팀 이름과 선수가 각각 차지하는 줄 수. width는 팀 글자 크기의 배수"""
    top = _lines([_em(team.name) * 1.05 + 0.6, _em(team.seed) * SUB_EM], width - RANK_EM - MMR_EM)
    people = _chunks(team.people, PEOPLE_EM)
    staff = _chunks(team.staff, SUB_EM, STAFF_LABEL)
    if staff and people:
        people[-1] += 0.6
    return top, _lines(people + staff, width - RANK_EM)


def _card_heights(teams: list, columns: int, scale: float) -> list:
    """팀마다 차지하는 높이. 팀 글자 크기의 배수"""
    width = ((IMAGE_WIDTH - 2 * SIDE) / (TEAM_FONT * scale) - COLUMN_GAP_EM * (columns - 1)) / columns
    lines = (_card_lines(t, width) for t in teams)
    return [LINE_EM * (top + people * PEOPLE_EM) + CARD_PADDING_EM for top, people in lines]


def _split(heights: list, columns: int) -> list:
    """순위를 유지하며 가장 긴 단이 가장 짧아지게 나눈 (시작, 끝)"""
    best = {(0, 0): (0.0, [])}
    for column in range(1, columns + 1):
        for end in range(len(heights) + 1):
            best[column, end] = min(
                (max(best[column - 1, start][0], sum(heights[start:end])), best[column - 1, start][1] + [(start, end)])
                for start in range(end + 1) if (column - 1, start) in best
            )
    return best[columns, len(heights)][1]


def _layout_height(teams: list, columns: int, scale: float) -> float:
    font = TEAM_FONT * scale
    if columns == 1:
        people_width = (IMAGE_WIDTH - 2 * SIDE - _name_width(teams, scale)) / font - RANK_EM - MMR_EM - 0.8
        total = 1.7
        for t in teams:
            left = LINE_EM * (1 + SUB_EM * bool(t.seed))
            right = LINE_EM * PEOPLE_EM * _lines(_chunks(t.people, PEOPLE_EM), people_width)
            total += max(left, right + LINE_EM * SUB_EM * bool(t.staff)) + ROW_PADDING_EM
        return total * font + 14
    heights = _card_heights(teams, columns, scale)
    return max(sum(heights[start:end]) for start, end in _split(heights, columns)) * font + 20


def _choose_layout(teams: list) -> tuple:
    """(단 수, 글자 배율). 디스코드에서 줄어든 뒤의 글자가 가장 큰 구성이고, 차이가 작으면 단이 적은 쪽"""
    best = (1, 0.0)
    for columns in (1, 2, 3, 4):
        scale = next((s / 100 for s in range(100, 30, -1)
                      if _layout_height(teams, columns, s / 100) <= IMAGE_HEIGHT), 0.3)
        if scale > best[1] * 1.08:
            best = (columns, scale)
    return best


def _names_html(names: list, label: str = '') -> str:
    """label은 첫 이름과 다른 줄로 나뉘지 않게 한 조각으로 묶음"""
    chunks = []
    for i, (name, joined) in enumerate(names):
        chunk = f'<span class="{"joined" if joined else "player"}">{_esc(name)}</span>'
        if i < len(names) - 1:
            chunk += '<span class="separator">,</span>'
        chunks.append(f'<span class="chunk">{label if i == 0 else ""}{chunk}</span>')
    return ' '.join(chunks)


def _mmr_html(mmr: str) -> str:
    return _digits(mmr) if mmr.isdigit() else f'<span class="unknown">{mmr}</span>'


def _rows_html(teams: list) -> str:
    rows = []
    for t in teams:
        seed = f'<div class="seed">{_esc(t.seed)}</div>' if t.seed else ''
        staff = f'<div class="staff">{_names_html(t.staff, STAFF_LABEL)}</div>' if t.staff else ''
        rows.append(
            f'<tr class="row"><td class="rank">{t.rank}</td>'
            f'<td class="name"><div class="team">{_esc(t.name)}</div>{seed}</td>'
            f'<td class="members"><div class="people">{_names_html(t.people) or "-"}</div>{staff}</td>'
            f'<td class="mmr">{_mmr_html(t.mmr)}</td></tr>'
        )
    return ('<table class="mmr-table"><tr class="columns"><th class="rank"></th><th class="name">팀</th>'
            '<th class="members">선수</th><th class="mmr">MMR</th></tr>' + ''.join(rows) + '</table>')


def _cards_html(teams: list, columns: int, scale: float) -> str:
    def card(t: _TeamText) -> str:
        seed = f' <span class="seed">{_esc(t.seed)}</span>' if t.seed else ''
        staff = f' <span class="staff">{_names_html(t.staff, STAFF_LABEL)}</span>' if t.staff else ''
        return (
            f'<div class="card"><div class="rank">{t.rank}</div><div class="mmr">{_mmr_html(t.mmr)}</div>'
            f'<div class="top"><span class="team">{_esc(t.name)}</span>{seed}</div>'
            f'<div class="people"><span class="players">{_names_html(t.people) or "-"}</span>{staff}</div></div>'
        )

    cells = [
        f'<td>{"".join(card(t) for t in teams[start:end])}</td>'
        for start, end in _split(_card_heights(teams, columns, scale), columns)
    ]
    return f'<table class="cards"><tr>{"<td class=gap></td>".join(cells)}</tr></table>'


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
            long_class = ' class="long"' if _width(name) + (5 if group else 0) > SCHEDULE_NAME_WIDTH else ''
            return f'{label}<span{long_class}>{_esc(name)}</span>'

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
        """header가 없으면 신청한 팀 전체의 목록이라 팀 수에 맞춰 단 수와 글자 크기를 정함"""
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
            seed = f"시드 {team.seed_name or ''}".strip() if getattr(team, 'is_seed', False) else ''
            texts.append(_TeamText(rank, team_name, seed, people, staff, mmr_label(team, team_name in unverified_teams)))
        return texts

    @staticmethod
    def _create_mmr_html_template(ordered_teams: list, unverified_teams: set, *, server_info: dict = None,
                                  marks: dict = None, header: Optional[ImageHeader] = None) -> str:
        teams = ImageGenerator._team_texts(ordered_teams, unverified_teams, marks)
        columns, scale = (1, 1.0) if header else _choose_layout(teams)
        if server_info is None:
            server_info = get_server_info()

        head_html = ''
        if header:
            head_html = f'<div class="title">{_esc(header.title)}</div>'
            if header.info or header.weather:
                head_html += (f'<table class="info"><tr><td>{_esc(header.info)}</td>'
                              f'<td class="weather">{_esc(header.weather)}</td></tr></table>')

        font = TEAM_FONT * scale
        return _load_template('mmr_table.html').format(
            accent_color=TOURNAMENT_COLOR if server_info['is_tournament'] else '#5aaeff',
            font_size=round(font, 1),
            side=SIDE,
            rank_width=round(SIDE + RANK_EM * font),
            mmr_width=round(SIDE + MMR_EM * font),
            cards_width=IMAGE_WIDTH - 2 * SIDE,
            name_width=NAME_WIDTH if header else round(_name_width(teams, scale)),
            head_html=head_html,
            body_html=_rows_html(teams) if columns == 1 else _cards_html(teams, columns, scale),
        )
