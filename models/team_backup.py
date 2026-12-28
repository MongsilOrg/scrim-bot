import json
import os
from datetime import datetime, timedelta
from typing import TYPE_CHECKING

from config.logging_config import get_logger
from utils.helpers import get_current_kst_time, quarantine_file, save_json_atomic
from .team_data import TeamData

if TYPE_CHECKING:
    from .team_data_manager import TeamDataManager

logger = get_logger('team_backup')


def _iso(dt):
    return dt.isoformat() if dt else None


def _from_iso(raw):
    return datetime.fromisoformat(raw) if raw else None


def _from_old_time(raw):
    """예전 백업의 last_success_time은 날짜 없는 HH:MM"""
    try:
        saved = datetime.strptime(raw, '%H:%M')
    except (TypeError, ValueError):
        return None
    now = get_current_kst_time()
    when = now.replace(hour=saved.hour, minute=saved.minute, second=0, microsecond=0)
    # 지금보다 늦은 시각이면 자정을 넘기기 전의 값
    return int((when - timedelta(days=1) if when > now else when).timestamp())


# 항목 순서: 저장 키, 매니저 속성, to_json, from_json, 로드 기본값
_META_FIELDS = [
    ('scrim_day', 'scrim_day', None, None, None),
    ('scrim_month', 'scrim_month', None, None, None),
    ('is_team_assignment_started', 'is_team_assignment_started', None, None, False),
    ('last_auto_assignment', 'last_auto_assignment', _iso, _from_iso, None),
    ('is_maintenance', 'is_maintenance', None, None, False),
    ('last_success_at', '_last_success_at', None, None, None),
]
_TOP_FIELDS = [
    ('group_message_ids', 'group_message_ids', None, None, dict),
    ('group_rest', 'group_rest', None, None, dict),
    ('dashboard_message_id', 'dashboard_message_id', None, None, None),
    ('mmr_message_id', 'mmr_message_id', None, None, None),
    ('cancel_message_id', 'cancel_message_id', None, None, None),
    ('unverified_teams', 'unverified_teams', list, set, set),
    ('assignment_progress', 'assignment_progress', None, None, dict),
]


class TeamBackup:
    def __init__(self, manager: "TeamDataManager"):
        self._manager = manager
        # 조편성 단계 기록, 날짜가 함께 저장돼 초기화 없이도 다음 날 무시됨
        manager.assignment_progress = {}

    @property
    def backup_file(self) -> str:
        return self._manager.BACKUP_FILE

    def save(self) -> None:
        try:
            serialized_groups = None
            if self._manager.groups is not None:
                serialized_groups = []
                for group in self._manager.groups:
                    serialized_group = []
                    for team_name, team_data, mmr in group:
                        serialized_group.append([team_name, team_data.to_dict(), mmr])
                    serialized_groups.append(serialized_group)

            meta = {}
            for key, attr, to_json, _, _ in _META_FIELDS:
                value = getattr(self._manager, attr)
                meta[key] = to_json(value) if to_json else value

            data = {
                '_meta': meta,
                'teams': {
                    name: team.to_dict()
                    for name, team in self._manager.teams.items()
                },
                'groups': serialized_groups,
            }
            for key, attr, to_json, _, _ in _TOP_FIELDS:
                value = getattr(self._manager, attr)
                data[key] = to_json(value) if to_json else value

            save_json_atomic(self.backup_file, data, indent=2)
        except Exception as e:
            logger.error(f"[팀데이터] 백업 저장 실패: {e}", exc_info=True)

    def load(self) -> bool:
        try:
            if not os.path.exists(self.backup_file):
                return False
            with open(self.backup_file, 'r', encoding='utf-8') as f:
                data = json.load(f)
            if not data:
                return False

            mgr = self._manager

            if '_meta' not in data:
                return False

            meta = data['_meta']
            # 일부만 복구된 채 진행하지 않게 모두 읽은 뒤에 매니저에 반영
            values = {}
            for section, fields in ((meta, _META_FIELDS), (data, _TOP_FIELDS)):
                for key, attr, _, from_json, default in fields:
                    raw = section.get(key)
                    if raw is None:
                        value = default() if callable(default) else default
                    else:
                        value = from_json(raw) if from_json else raw
                    values[attr] = value
            if values['_last_success_at'] is None:
                values['_last_success_at'] = _from_old_time(meta.get('last_success_time'))
            teams = {name: TeamData.from_dict(name, row) for name, row in data.get('teams', {}).items()}
            saved_groups = data.get('groups')
            groups = None if saved_groups is None else [
                [(name, TeamData.from_dict(name, row), mmr) for name, row, mmr in group]
                for group in saved_groups
            ]

            for attr, value in values.items():
                setattr(mgr, attr, value)
            mgr.groups = groups
            for name, team in teams.items():
                mgr.teams[name] = team

            logger.info(
                f"[팀데이터] 백업에서 {len(teams)}개 팀 복구 완료, "
                f"스크림 날짜: {mgr.scrim_month}/{mgr.scrim_day}"
            )
            return True
        except Exception as e:
            logger.error(f"[팀데이터] 백업 복구 실패: {e}", exc_info=True)
            self._quarantine()
            return False

    def should_restore(self) -> bool:
        """초기화는 transition_to_next_scrim 담당이라 날짜 미검사."""
        try:
            if not os.path.exists(self.backup_file):
                return False
            with open(self.backup_file, 'r', encoding='utf-8') as f:
                data = json.load(f)
            meta = data.get('_meta')
            if not meta:
                logger.error("[팀데이터] 백업에 _meta가 없음")
                self._quarantine()
                return False
            return True
        except Exception as e:
            logger.error(f"[팀데이터] 백업 유효성 검사 실패: {e}", exc_info=True)
            self._quarantine()
            return False

    def _quarantine(self) -> None:
        if os.path.exists(self.backup_file):
            quarantine_file(self.backup_file)

    def clear(self) -> None:
        try:
            if os.path.exists(self.backup_file):
                os.remove(self.backup_file)
        except Exception as e:
            logger.error(f"[팀데이터] 백업 삭제 실패: {e}", exc_info=True)
