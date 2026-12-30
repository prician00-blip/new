# 📈 주식 신호 트래커 — Android APK

국내 중소형주 자동 스캔(T1 반등 · T2 트렌드 · T3 신고가)과 가상매매 추적을 휴대폰에서 바로 보는 Android 앱입니다.
기존 Flask 미니앱(`index.html` + `app.py`)을 그대로 감싸 **오프라인에서도 예수금 수정·가상매매 기록이 저장**되는 네이티브 WebView 앱으로 만들고, GitHub Actions 에서 APK 를 자동 빌드·배포합니다.

## 📥 APK 다운로드 · 설치

- Releases 탭의 최신 릴리스에서 **`stock-signal-tracker-v1.0.0.apk`** 를 다운로드합니다.
  - 직접 링크: `https://github.com/prician00-blip/stock-tracker-android/releases/latest`
- 휴대폰에서 파일을 열면 "출처를 알 수 없는 앱 설치"를 허용한 뒤 설치합니다. (debug 서명 빌드 — Play 스토어 불필요)
- 요구 사항: Android 7.0 (API 24) 이상. Galaxy Z Fold 4 의 접은 화면·펼친 화면 모두에 맞춰 레이아웃이 바뀝니다.

매 push(또는 Actions 탭의 **Run workflow**)마다 자동으로:
1. `gradle assembleDebug` 로 APK 빌드
2. Actions artifact `stock-signal-tracker-apk` 업로드
3. Release `v1.0.0` 에 APK 첨부(없으면 생성, 있으면 파일 교체)

## 📱 앱에서 되는 것

| 기능 | 오프라인 모드(기본) | 백엔드 서버 연결 시 |
|---|---|---|
| 4개 탭(요약·가상추적·종목 시세·매매 규칙) | ✅ | ✅ |
| 내장 스냅샷 시세(2026-12-30 15:18 기준 17종목) | ✅ 첫 실행 시 자동 채움 | 서버 값 |
| **예수금 수정** (요약 카드의 `수정` 버튼 / 종목 시세 탭)과 **남은 현금·투자 원금** 표시 | ✅ 기기에 저장, 매수 가능 종목·수량 즉시 재계산 | 서버 DB에 저장 |
| **익절·손절 임박** 알림(진행중 +8% 이상 / -5% 이하) — 누르면 해당 종목으로 이동 | ✅ | ✅ |
| 가상매매 추가·상태/메모 수정·삭제, 진행중 종목 **`익절 청산` / `손절 청산`** 원탭 버튼 | ✅ 기기에 저장 | 서버 DB에 저장 |
| **⚙ 기록 백업 (JSON) / 기록 복원** | ✅ 기기의 예수금·가상매매 기록을 JSON 파일로 저장·복원 | — |
| 시세 새로고침(네이버 금융 실시간 스캔) | ⚠️ 스냅샷 안내만 표시 | ✅ |

- 오프라인 데이터는 WebView `localStorage`(`stw-local-state-v1`)에 저장되어 앱을 껐다 켜도 유지됩니다.
- 최초 실행 데이터는 `app/src/main/assets/seed.json` (2026-12-30 15:18 KST 미니앱 `api/load` 응답: 진행 중 11건·청산 10건·예수금 300,000원·남은 현금 7,870원·투자 292,130원, 11개 보유 종목 포함).
- 기록 백업은 ⚙ 설정의 `기록 백업 (JSON)` → 안드로이드 '파일 저장' 화면에서 위치를 골라 저장(`stock-tracker-backup-YYYY-MM-DD.json`). 복원은 `기록 복원` → 파일 선택 → 확인 후 `복원 실행`.

## ⚙️ 실시간 시세를 쓰려면 (선택)

`backend/` 에 기존 Flask 백엔드(`app.py` 원본 + CORS 헤더 추가)가 들어 있습니다.

### 방법 A — Python 직접 실행
```bash
cd backend
pip install -r requirements.txt
python app.py            # 0.0.0.0:5000 에서 대기 (DATA_DIR 환경변수로 DB 위치 지정)
```

### 방법 B — Docker
```bash
cd backend
docker build -t stock-tracker-backend .
docker run -d -p 5000:5000 -v stock-tracker-data:/data stock-tracker-backend
```

### 앱 연결
1. 서버를 외부에서 접근 가능한 주소로 띄웁니다(HTTPS 권장, 같은 네트워크의 `http://내PC-IP:5000` 도 가능).
2. 앱 오른쪽 위 **⚙️** 버튼 → 서버 URL 입력(예: `https://my-stock-server.example.com`) → **저장하고 새로고침**.
3. 이제 앱의 모든 `api/...` 요청이 그 서버로 전달됩니다. **오프라인으로 전환**을 누르면 기기 저장 모드로 돌아갑니다.

> 서버는 임의의 주소에서 호출할 수 있게 CORS(`Access-Control-Allow-Origin: *`)를 허용합니다. 공개 서버로 운영할 때는 인증을 추가하세요.

## 🛠 프로젝트 구조
```
app/
  build.gradle                    Android 설정 (compileSdk 34, minSdk 24, targetSdk 34)
  src/main/
    AndroidManifest.xml
    java/com/prician/stocktracker/MainActivity.java   WebView + WebViewAssetLoader
    assets/
      index.html                  미니앱 화면 (예수금 [수정] 버튼 포함 + ⚙ 서버 설정 추가)
      local-api.js                오프라인 localStorage API + 백엔드 URL 프록시
      seed.json                   최초 실행용 스냅샷 데이터
    res/                          테마·앱 이름·벡터 런처 아이콘
backend/
  app.py                          Flask + SQLite 백엔드 (CORS 추가)
  requirements.txt
  Dockerfile
tests/
  test_local_api.py               local-api.js 로직 검증 (QuickJS)
.github/workflows/build-apk.yml   APK 빌드 → artifact + Release 자동 배포
```

## 🧪 테스트
```bash
pip install quickjs
python3 tests/test_local_api.py
```
`api/load` 스냅샷 일치, 예수금 수정·재계산, 가상매매 추가/수정/삭제(명시적 exit_price 포함), 오프라인 새로고침 안내, localStorage 유지, 백엔드 URL 프록시, 백업/복원 상태 검증(`StockLocalConfig.getState`·`inspectState`·`importState`)을 검증합니다.

## ⚠️ 안내
- 모든 기록은 실제 주문이 아닌 **가상매매 시뮬레이션**이며 신호는 참고용입니다.
- 이 APK 는 **debug 서명** 빌드입니다. 개인 설치용이며 스토어 배포용이 아닙니다.
- 토큰·비밀번호 등 민감 정보는 저장소에 포함되지 않습니다.
