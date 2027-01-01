from dataclasses import dataclass, field
from datetime import datetime
from typing import Dict, List, Optional

from utils.helpers import get_current_kst_time
from utils.validators import normalize_nickname_for_comparison


@dataclass
class TeamData:
    name: str
    players: List[str] = field(default_factory=list)
    staff: List[str] = field(default_factory=list)
    user_id: Optional[str] = None
    mmr: float = 0.0
    mmr_updated_at: Optional[datetime] = None
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None
    is_seed: bool = False
    seed_name: Optional[str] = None
    # 정규화한 이름마다 정한 디스코드 계정 ID 하나, 예전 백업과 형식이 같은 목록
    accounts: Dict[str, List[str]] = field(default_factory=dict)
    # 신청한 뒤 서버 별명만 보고 연결한 이름과 계정. 신청자가 확인하지 않아 팀을 취소할 수 없음
    late_accounts: Dict[str, str] = field(default_factory=dict)
    # 시드로 인정된 때의 시드팀명과 선수. 운영진이 시드 명단을 고쳐도 시드권을 유지
    kept_seed: Dict = field(default_factory=dict)
    
    def __post_init__(self):
        if self.created_at is None:
            self.created_at = get_current_kst_time()
        if self.updated_at is None:
            self.updated_at = get_current_kst_time()
    
    @property
    def all_members(self) -> List[str]:
        return self.players + self.staff

    def account(self, name: str) -> str:
        """정해지지 않은 이름은 빈 문자열"""
        ids = self.accounts.get(normalize_nickname_for_comparison(name)) or []
        return ids[0] if len(ids) == 1 else ''

    @property
    def member_ids(self) -> Dict[str, str]:
        """계정이 정해진 이름과 그 디스코드 ID"""
        return {name: user_id for name in self.all_members if (user_id := self.account(name))}

    def to_dict(self) -> Dict:
        result = {
            'players': self.players,
            'staff': self.staff,
            'user_id': self.user_id,
            'mmr': self.mmr,
            'is_seed': self.is_seed,
            'seed_name': self.seed_name,
            'accounts': self.accounts,
            'late_accounts': self.late_accounts,
            'kept_seed': self.kept_seed,
        }
        if self.mmr_updated_at:
            result['mmr_updated_at'] = self.mmr_updated_at.isoformat()
        if self.created_at:
            result['created_at'] = self.created_at.isoformat()
        if self.updated_at:
            result['updated_at'] = self.updated_at.isoformat()
        return result

    @classmethod
    def from_dict(cls, name: str, data: Dict) -> 'TeamData':
        team = cls(
            name=name,
            players=data.get('players', []),
            staff=data.get('staff', []),
            user_id=data.get('user_id')
        )
        team.mmr = data.get('mmr', 0.0)
        team.is_seed = data.get('is_seed', False)
        team.seed_name = data.get('seed_name')
        team.accounts = data.get('accounts') or {}
        team.late_accounts = data.get('late_accounts') or {}
        team.kept_seed = data.get('kept_seed') or {}
        for attr in ('mmr_updated_at', 'created_at', 'updated_at'):
            val = data.get(attr)
            if val:
                setattr(team, attr, datetime.fromisoformat(val))
        return team
    
    def __str__(self) -> str:
        return f"TeamData(name='{self.name}', players={len(self.players)}, staff={len(self.staff)}, mmr={self.mmr:.2f})"
    
    def __repr__(self) -> str:
        return self.__str__()


