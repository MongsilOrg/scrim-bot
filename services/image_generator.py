"""wkhtmltoimage 렌더는 blocking, async 쪽은 *_async 래퍼 사용."""
import asyncio
import os
import platform
import shutil
import tempfile
from io import BytesIO
from pathlib import Path
from typing import List, NamedTuple, Optional

from services.notion_api import get_server_info

import imgkit

from config.logging_config import get_logger
from config.settings import settings

logger = get_logger('image_generator')

TOURNAMENT_COLOR = '#FB9206'
PLAYERS_LINE_WIDTH = 45
SCHEDULE_NAME_WIDTH = 13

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

def _load_template(name: str) -> str:
    path = os.path.join(TEMPLATES_DIR, name)
    with open(path, 'r', encoding='utf-8') as f:
        return f.read()

def _render_html_to_image(html_str: str) -> Optional[BytesIO]:
    try:
        if not os.path.exists(WKHTML_PATH):
            logger.error("[이미지생성] wkhtmltoimage를 찾을 수 없음", extra={"wkhtml_path": WKHTML_PATH})
            return None

        config = imgkit.config(wkhtmltoimage=WKHTML_PATH)

        options = {
            # 디스코드 PC는 이미지를 550x350 안으로 줄여, 폭 1440에서 높이 916까지는 폭이 줄지 않음
            'width': 1440,
            # wkhtmltoimage의 PNG는 quality가 압축 정도라 화질은 그대로이고, 100이면 압축하지 않음
            'quality': 75,
            'format': 'png',
            'encoding': 'UTF-8',
            'enable-local-file-access': '',
            'quiet': '',
        }

        html_str = html_str.replace('<head>', '<head>' + _FONT_FACE_STYLE, 1)
        # 표준입력으로 넘기면 wkhtmltoimage가 /tmp/wktemp-*.html을 남기고 지우지 않음
        with tempfile.NamedTemporaryFile('w', suffix='.html', encoding='utf-8', delete=False) as f:
            f.write('<meta charset="UTF-8">' + html_str)
        try:
            img_bytes = imgkit.from_file(f.name, False, config=config, options=options)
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


def _is_long(names: list) -> bool:
    """본문 크기로는 선수 칸 한 줄에 들어가지 않는 명단"""
    return _width(', '.join(names)) > PLAYERS_LINE_WIDTH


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
    async def generate_mmr_images_async(teams_data: dict, *, unverified_teams: set = None,
                                        server_info: dict = None) -> List[BytesIO]:
        """한 장에 조 하나만큼 담아 MMR 순으로 나눔. 한 장이라도 그리지 못하면 빈 목록."""
        unverified = unverified_teams or set()
        ordered = ImageGenerator._sort_teams(teams_data, unverified)
        size = settings.TEAMS_PER_GROUP
        images = []
        for start in range(0, len(ordered) or 1, size):
            img_io = await ImageGenerator.generate_mmr_image_async(
                dict(ordered[start:start + size]), sort_by_mmr=False, unverified_teams=unverified,
                server_info=server_info, first_rank=start + 1,
            )
            if not img_io:
                return []
            images.append(img_io)
        return images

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
                           marks: dict = None, first_rank: int = 1,
                           header: Optional[ImageHeader] = None) -> Optional[BytesIO]:
        try:
            if unverified_teams is None:
                unverified_teams = set()

            if sort_by_mmr:
                ordered_teams = ImageGenerator._sort_teams(teams_data, unverified_teams)
            else:
                ordered_teams = list(teams_data.items())

            html_str = ImageGenerator._create_mmr_html_template(
                ordered_teams, unverified_teams, server_info=server_info, marks=marks, first_rank=first_rank,
                header=header,
            )
            return _render_html_to_image(html_str)

        except Exception as e:
            logger.error(f"[이미지생성] MMR 이미지 생성 실패: {e}", exc_info=True)
            return None

    @staticmethod
    def _create_mmr_html_template(sorted_teams: list, unverified_teams: set = None,
                                  server_info: dict = None, marks: dict = None, first_rank: int = 1,
                                  header: Optional[ImageHeader] = None) -> str:
        if server_info is None:
            server_info = get_server_info()
        is_tournament = server_info['is_tournament']
        num_teams = len(sorted_teams)

        accent_color = TOURNAMENT_COLOR if is_tournament else '#5aaeff'

        if unverified_teams is None:
            unverified_teams = set()

        rows_html = []
        for idx, (team_name, team_data) in enumerate(sorted_teams):
            is_unverified = team_name in unverified_teams
            rows_html.append(ImageGenerator._build_team_row_html(
                first_rank + idx, team_name, team_data, is_unverified=is_unverified, marks=(marks or {}).get(team_name),
            ))

        verified_count = sum(1 for name, _ in sorted_teams if name not in unverified_teams)

        body_html = ''
        for i, row_html in enumerate(rows_html):
            if i == verified_count and verified_count > 0 and verified_count < num_teams:
                body_html += row_html.replace('class="row', 'class="row divider-top', 1)
            elif i and i % settings.TEAMS_PER_GROUP == 0:
                body_html += row_html.replace('class="row', 'class="row divider-top', 1)
            else:
                body_html += row_html

        head_html = ''
        if header:
            head_html = f'<div class="title">{_esc(header.title)}</div>'
            if header.info or header.weather:
                head_html += (f'<table class="info"><tr><td>{_esc(header.info)}</td>'
                              f'<td class="weather">{_esc(header.weather)}</td></tr></table>')

        template = _load_template('mmr_table.html')
        return template.format(
            accent_color=accent_color,
            head_html=head_html,
            body_html=body_html,
        )

    @staticmethod
    def _build_team_row_html(rank: int, team_name: str, team_data, *, is_unverified: bool = False,
                             marks: dict = None) -> str:
        """marks는 role_requests.roster_marks의 한 팀 값. 대타로 빠진 선수는 남기고 들어온 사람만 색을 바꿈."""
        mmr = team_data.mmr
        players = list(team_data.players)
        staff = list(team_data.staff)
        is_seed = getattr(team_data, 'is_seed', False)
        seed_name = getattr(team_data, 'seed_name', None)

        team_main = f'<div class="team">{_esc(team_name)}</div>'
        if is_seed:
            seed_label = f'시드 {_esc(seed_name)}' if seed_name else '시드'
            team_sub = f'<div class="seed">{seed_label}</div>'
        else:
            team_sub = ''

        def _names(names: list, css: str = 'player') -> list:
            return [f'<span class="{css}">{_esc(name)}</span>' for name in names]

        marks = marks or {}
        subs = set(marks.get('sub', ()))
        out = [name for name in marks.get('out', ()) if name not in players]
        new_staff = [name for name in marks.get('staff', ()) if name not in staff]

        sep = '<span class="separator">,</span> '
        player_cells = _names([p for p in players if p not in subs] + out)
        player_cells += _names([p for p in players if p in subs], 'joined')
        long_class = ' long' if _is_long(players + out) else ''
        players_text = sep.join(player_cells) if player_cells else '-'
        members_sub = ''
        if staff or new_staff:
            staff_text = ', '.join(_names(staff) + _names(new_staff, 'joined'))
            members_sub = f'<div class="staff">{staff_text}</div>'

        mmr_display = '<td class="mmr mmr-unverified">점검</td>' if is_unverified else f'<td class="mmr mmr-value">{mmr:.2f}</td>'

        return f"""<tr class="row">
    <td class="rank">{rank}</td>
    <td class="name">{team_main}{team_sub}</td>
    <td><div class="players{long_class}">{players_text}</div>{members_sub}</td>
    {mmr_display}
</tr>
"""
