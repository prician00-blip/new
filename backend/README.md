# 주식 신호 트래커 백엔드 (Flask + SQLite)

Android 앱(`stock-signal-tracker-v1.0.0.apk`)의 `api/...` 요청을 받아 주는 서버입니다.
시세는 **토스증권 Open API**(설정 시)로 받고, 키가 없거나 호출이 실패하면 **네이버 금융**으로 자동 폴백합니다.
지표(5·20·60일선, RSI, 신호)는 계속 네이버 일봉으로 계산하고, 토스 현재가는 `close`·`change_pct`·`date`만 덮어씁니다.

## 1. 환경변수

| 이름 | 필수 | 설명 |
|---|---|---|
| `TOSS_CLIENT_ID` | 토스 사용 시 | 토스증권 Open API `client_id` |
| `TOSS_CLIENT_SECRET` | 토스 사용 시 | 토스증권 Open API `client_secret` (절대 공개 금지) |
| `TOSS_BASE_URL` | 선택 | 기본값 `https://openapi.tossinvest.com` |
| `PORT` | 선택 | 기본값 `5000` |
| `DATA_DIR` | 선택 | SQLite 파일(`stock_tracker.db`) 위치, 기본 `.` |

- 두 키가 **둘 다** 있을 때만 토스증권 API를 사용합니다. 없으면 자동으로 네이버 금융만 씁니다.
- `backend/.env.example` 을 복사해 `backend/.env` 에 값을 채우고, 실행 전 환경변수로 불러오세요.
  ```bash
  cp .env.example .env && nano .env
  set -a; source .env; set +a
  ```
- `.env` 와 실제 키는 저장소에 커밋하지 않습니다(`.gitignore` 에 등록됨).

## 2. 토스증권 API 키 발급 (PC)

1. PC에서 토스증권 **WTS(웹 트레이딩 시스템)** 에 로그인합니다.
2. **설정 > Open API** (또는 개발자/API 메뉴)에서 `client_id` · `client_secret` 을 발급·확인합니다.
3. 같은 화면의 **허용 IP** 목록에 서버의 **고정 공인 IP** 를 등록합니다. (필수 — 등록하지 않으면 키가 맞아도 `403`)
4. 발급한 값을 서버 환경변수 `TOSS_CLIENT_ID`, `TOSS_CLIENT_SECRET` 에 넣고 서버를 재시작합니다.

### 서버 공인 IP 확인
```bash
curl https://ifconfig.me
# 또는 백엔드가 떠 있으면
curl http://서버주소:5000/api/ip
```
- 토스증권 Open API는 **허용 IP 등록이 필수**입니다. 서버의 공인 IP가 바뀌면(재부팅·재배포로 유동 IP가 되면) 다시 등록해야 합니다.
- `403` 이 나면 서버 응답의 `toss_error` 에 허용 IP 등록 안내가 함께 표시됩니다.

## 3. 실행 방법

### Python 직접 실행
```bash
cd backend
pip install -r requirements.txt
set -a; source .env; set +a      # 토스 키를 쓸 때
python app.py                     # 0.0.0.0:5000
```

### Docker
```bash
cd backend
docker build -t stock-tracker-backend .
docker run -d --name stock-backend -p 5000:5000 \
  -e TOSS_CLIENT_ID=... -e TOSS_CLIENT_SECRET=... \
  -v stock-tracker-data:/data stock-tracker-backend
```

## 4. 배포 옵션 (고정 공인 IP 필요)

토스증권은 **허용 IP 등록제**라서 서버의 공인 IP가 고정이어야 합니다. 아래 순서로 추천합니다.

| 옵션 | 고정 IP | 특징 |
|---|---|---|
| **Oracle Cloud Always Free** (VM.Standard.E2.1.Micro 등) | ✅ 예약 IP 무료 | 완전 무료, 가입 시 카드 인증 필요. 예약 공인 IP(Reserved Public IP)를 붙여 고정 IP로 사용 |
| **Lightsail / Vultr / Cafe24 등 저가 VPS** | ✅ 고정 IP 제공 | 월 3~7천원대, 설정이 가장 간단. 방화벽에서 5000 포트(또는 HTTPS 443) 허용 |
| **집 PC + Cloudflare Tunnel** | ⚠️ 유동 IP | Cloudflare Tunnel은 집 인터넷의 유동 IP로 나가므로 토스 허용 IP 등록에 부적합합니다. 이 구성이면 토스 대신 **네이버 금융 폴백**으로 동작합니다. 집 인터넷이 고정 IP이고 공유기 포트포워딩이 가능하면 직접 노출도 가능 |

- 외부에 열 때는 HTTPS(예: Caddy/Nginx + Let's Encrypt, 또는 VPS 기본 도메인)를 권장합니다. HTTPS면 앱에서 `https://...` 주소를 그대로 넣습니다.
- Docker 이미지에는 `app.py` 와 `toss_api.py` 가 함께 들어갑니다.

## 5. Android 앱 연결

1. 앱 오른쪽 위 **⚙️** 버튼 → **백엔드 서버 설정** 을 엽니다.
2. 서버 URL 입력 (예: `https://my-stock-server.example.com` 또는 `http://VPS-IP:5000`) → **저장하고 새로고침**.
3. 이제 앱의 `api/load`, `api/refresh-quotes`, `api/settings`, `api/paper-trade` 요청이 서버로 전달됩니다.
4. ⚙️ 설정 창의 상태 줄과 **종목 시세 > 시세 갱신** 영역에서 현재 시세 소스(`토스증권 API` / `네이버 금융`)를 확인할 수 있습니다.
5. **시세 새로고침**을 누르면 토스 키가 설정된 경우 토스 현재가로 갱신되고, 실패하면 네이버 값으로 폴백되며 토스트에 소스가 표시됩니다.

## 6. API 요약

| 메서드 · 경로 | 설명 |
|---|---|
| `GET /api/health` | `ok`, `quote_source`(`"toss"`/`"naver"`), `toss_configured`, `toss_error` |
| `GET /api/load` | 대시보드 전체 데이터 + 위 세 필드 |
| `POST /api/refresh-quotes` | 중소형주 스캔·일봉 갱신 → (토스 키 있으면) 토스 현재가 오버레이 → `refresh` 에 `quote_source`·`toss_configured`·`toss_error`·`toss_updated` 포함 |
| `GET /api/ip` | 서버 공인 IP 확인(토스 허용 IP 등록용) |
| `POST /api/settings` | 예수금 저장 (기존 APK 호환) |
| `POST /api/paper-trade` | 가상매매 추가/상태·메모 수정 (기존 APK 호환) |
| `DELETE /api/paper-trade/<id>` | 가상매매 삭제 (기존 APK 호환) |

- CORS 는 모든 출처 허용(`Access-Control-Allow-Origin: *`)입니다. 공개 서버로 운영할 때는 인증 추가를 권장합니다.
- 토스 시세는 마지막 새로고침 결과를 SQLite `meta` 에 저장해 두고 `/api/load` 응답에 반영합니다. `/api/load` 자체가 토스 API를 호출하지는 않습니다.

## 7. 테스트

```bash
cd backend
python3 -m unittest discover -s ../tests -p "test_toss_backend.py" -v
```
네트워크 없이(mock HTTP) 토큰 캐싱, 가격 파싱·배치, 403/401/429 오류 메시지, `/api/health`·`/api/load`·`/api/refresh-quotes` 의 토스/네이버 폴백을 검증합니다.
