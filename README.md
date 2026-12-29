# scrim-bot

이터널 리턴 스크림 대회를 운영하는 Discord 봇입니다.\
팀 신청, 조 편성, 방 코드 공지, 패널티 관리를 자동으로 처리합니다.

## 기능

- 채널에 올려 둔 대시보드 메시지에서 팀 신청, 수정, 취소.\
  매일 17시에 등록 마감
- MMR 기반 자동 조 편성.\
  8팀 단위로 나누고 스네이크 드래프트로 균형을 맞춤.\
  시드팀 명단은 Labs 운영 화면에서 관리
- `/방코드`: 조별 채널에 방 코드와 라운드별 날씨를 공지.\
  서브 날씨는 관리자가 버튼으로 고름
- 조 편성 뒤 Labs 대회를 만들어 조 채널과 연결.\
  점수 집계와 순위표는 Labs가 맡고, 라운드별 게임 ID는 Labs 기록 화면에 남김
- 제재 부여 컨텍스트 메뉴로 주의와 경고를 관리.\
  주의 2회는 경고 1회로 바뀌고, 경고로 제한된 인원이 있는 팀은 등록이 막힘.\
  기록과 기간 계산은 Labs가 맡음
- 운영진 주간 일정 대시보드.\
  매주 금요일 22시에 다음 주로 넘어감

## 동작 방식

하루 사이클을 백그라운드 태스크로 돌립니다.\
순서는 17시 조 편성, 20시 경기 시작, 22시 다음 날 스크림 전환입니다.\
팀 데이터는 메모리에 두고 재시작할 때 JSON 백업에서 복원합니다.\
팀 MMR은 이터널 리턴 Open API에서 주기적으로 갱신합니다.

## 실행

MMR 표 이미지는 wkhtmltoimage로 그리므로 시스템에 설치되어 있어야 합니다.

```bash
pip install -r requirements.txt
cp .env.example .env
python main.py
```

## 설정

| 키 | 구분 | 설명 |
|---|---|---|
| DISCORD_TOKEN | 필수 | Discord 봇 토큰 |
| GUILD_ID | 필수 | Discord 서버 ID |
| ADMIN_ROLE_IDS | 필수 | 관리자 역할 ID, 쉼표 구분 |
| NOTICE_CHANNEL_ID | 필수 | 스크림 공지 채널 ID |
| LABS_SCRIM_TOKEN | 필수 | Labs 대회와 운영 화면 연동에 쓰는 토큰 |
| GROUP_CHANNEL_IDS | 필수 | 조별 채널 ID, `A:채널ID,B:채널ID` 형식 |
| BSER_API_KEY | 필수 | 이터널 리턴 Open API 키 |
| SCRIM_CHANNEL_ID | 선택 | 스크림 대시보드 채널 ID |
| ALERT_CHANNEL_ID | 선택 | 운영진 알림 채널 ID |
| SCHEDULE_CHANNEL_ID | 선택 | 주간 일정 대시보드 채널 ID |
| ROLE_REQUEST_CHANNEL_ID | 선택 | 권한 신청 버튼을 올릴 채널 ID |
| TICKET_CATEGORY_ID | 선택 | 티켓 채널이 있는 카테고리 ID.<br>오랫동안 대화가 없는 티켓을 자동으로 삭제 |
| TEST_ACCOUNT_CONTACT_ID | 선택 | 테스트 계정 문의 안내에 표시할 사용자 ID |
| GROUP_CATEGORY_PATTERN | 선택 | 조별 음성채널 카테고리 이름 패턴.<br>`{letter}` 자리에 조 문자가 들어감 |
| LABS_URL | 선택 | 버튼 링크에 쓰는 Labs 주소.<br>기본값 `https://labs.mongsil.dev` |
| LABS_API_URL | 선택 | 봇이 Labs API에 요청을 보낼 주소.<br>비우면 LABS_URL을 사용 |
| LABS_AUTO_UPLOAD | 선택 | 운영자 PC에서 자동으로 올린 결과 CSV를 대회에 받을지 여부.<br>기본값 `true` |
| LABS_OPERATOR_ROLES | 선택 | Labs 대회 운영자로 등록할 역할 이름, 쉼표 구분.<br>기본값 `Head,Mod,Lead,Staff` |
| GOOGLE_SHEETS_KEYS_SPREADSHEET_ID | 선택 | 토너먼트 키 시트 ID.<br>비우면 키 시트를 연동하지 않음 |
| GOOGLE_SHEETS_CREDENTIALS_PATH | 선택 | 키 시트에 접근할 서비스 계정 인증 파일 경로.<br>기본값 `credentials/google_sheets_credentials.json` |
| ANNOUNCEMENT_MESSAGE | 선택 | 대시보드에 표시할 공지 문구 |
| LOG_LEVEL | 선택 | 로그 레벨.<br>기본값 INFO |
| LOG_FILE | 선택 | 로그 파일 경로.<br>기본값 scrimbot.log |
| TEAM_BACKUP_PATH | 선택 | 팀 데이터 백업 파일 경로.<br>기본값 `data/teams_backup.json` |
| MASTERS_STATE_PATH | 선택 | 마스터즈 진행일 처리 상태 파일 경로.<br>기본값 `data/masters_state.json` |
| ROLE_REQUEST_PATH | 선택 | 권한 신청 기록 파일 경로.<br>기본값 `data/role_requests.json` |
| OPERATOR_LOG_PATH | 선택 | 운영진의 조 진행 기록 파일 경로.<br>기본값 `data/operator_log.jsonl` |
| SCRIM_HISTORY_PATH | 선택 | 날짜별 조 편성 기록 파일 경로.<br>기본값 `data/scrim_history.jsonl` |
| LABS_STATE_PATH | 선택 | 만든 Labs 대회 정보 파일 경로.<br>기본값 `data/labs_scrim.json` |
| LABS_OPS_PATH | 선택 | Labs 운영 화면에서 받은 시드팀, 테스트 계정, 제재, 대회 일정 사본 파일 경로.<br>기본값 `data/labs_ops.json` |
| LABS_LOGS_PATH | 선택 | Labs로 보내기 전인 기록 파일 경로.<br>기본값 `data/labs_logs.json` |
| SENTRY_DSN | 선택 | Sentry 에러 추적 DSN |
| NOTION_TOKEN | 선택 | 서버 상태 조회용 Notion 토큰 |
| NOTION_DATABASE_ID | 선택 | 일정 조회용 Notion 데이터베이스 ID |
