# Coupang Price Manager — Claude Code 업무 매뉴얼

## 프로젝트 개요
- Cloud Run 서비스 (Python). 쿠팡 판매가를 실제로 움직이는 유일한 라이브 시스템.
- 🔴 **배포 = `main` 에 push 하는 순간 자동**(`.github/workflows/deploy.yml` → `gcloud run deploy --source .`).
  배포 직후 워크플로가 `/api/scheduled-check` 를 호출해 **전 그룹 쿠폰을 즉시 재발행**한다.
  (2026-09-20 정정: 「대표님이 deploy-update.bat 수동 실행」은 낡은 기록이었다. 08-10 이후 배포 7회 모두 push 트리거.)
- 정본 문서 = tds-portal `wiki/systems/coupang-price-manager.md` · `wiki/systems/coupon-gap-guard.md`

## 핵심 규칙
- 쿠팡 직접 스크래핑 금지 → Scrape.do API (super=true)
- 동시성: timestamp 기반 가드
- .bat 파일: 영문만 (한글 절대 금지)
- API 호출 코드는 실제 테스트 후에만 커밋
- 고정 IP: 34.22.68.152 (Coupang WING 등록)

## 테스트
- 라이브 API 없이 도는 단위 테스트: `test_add_items_retry.py` · `test_verify_coupon_accounts.py` · `test_protected_coupons.py` · `test_status.py` · `test_price_lock.py` · `test_price_watch.py` · `test_price_watch_server.py` · `test_coupon_sure.py`

## 🔒 가격 잠금 (PRICE_LOCKS, 대표 2026-10-05)
- 칼슘젤리(`calciumjelly_arta`)는 재고 소진 때문에 **판매량 우선·손해 금지**. `save_config` 가 사람 편집의 최고가 인상·손익분기 아래 설정을 409 로 거부한다.
- 같은 표가 tds-portal `py/coupang_commerce/kr3_price_target.py` `PRICE_LOCKS` 에도 있다 — **두 곳을 같이 고친다.** 쿠팡 물류 할인이 끝나 손익분기가 오르면 `loss_floor` 를 두 곳 모두 갱신한다.
- 실행: `PYTHONUTF8=1 python <파일>` — `requirements.txt` 가 설치된 환경 필요(flask 등). 전역에 없으면 임시 venv 를 만든다.

## 🚨 가격 사고 차단 장치 (5분 감시, 대표 2026-12-10 · 요청 #1210-ebac04)
- 배경: 12-07 칼슘젤리 1팩이 3,390원에 238개(목표 9,900). 쿠폰이 걸린 사이 쿠팡 자동가격조정이 판매가를 내렸는데 엔진은 4시간마다만 판매가를 읽었다.
- `price_watch.py`(판정·조치, 순수 함수) + `server.py` 끝 블록(저장소·주소). 할 수 있는 일은 **그 옵션 쿠폰 끊고 같은 목표가로 다시 내기 + 알림** 뿐 — 목표가·판매가·하한은 절대 안 바꾼다.
- `/api/price-watch`(5분, 스케줄러 `coupang-price-watch`): 판매가 − 우리 쿠폰(`coupon_state.json`)이 목표보다 3% 넘게 낮으면 10초 뒤 다시 읽어 확정 → 끊고 다시 냄. 한 회차 3개 초과 = 알림만 · 옵션당 30분 2번 · 발행 중 그룹 건너뜀 · 못 읽으면 건너뛰고 30분 뒤 알림 · `?dry=1` 판정표.
- 쿠폰 낼 때: 쿠폰이 붙은 뒤 판매가를 한 번 더 읽어 바뀌었으면 끊고 다시 계산. 판매가가 지난 회차와 다르면 알림(우리 `update_price` 변경은 뺀다).
- `/api/sales-watch`(10분, `coupang-sales-watch`): 세 계정 주문(로켓그로스 포함) 최근 1시간 ≥10건이고 14일 시간당 평균의 10배 → 가격 확인·알림.
- 쿠폰 끊기·연결은 조회로 확인(`coupon_sure.py`, 요청 #1210-9010b1): 끊기 = 1초 간격으로 보내고 시간초과·오류면 4초 뒤 다시(3번), 그래도 안 되면 상태 조회가 APPLIED 가 아닐 때만 성공. 끊기 최종 실패 옵션은 새 쿠폰을 안 내고 옛 번호·금액을 그대로 둔다. 연결 요청이 REQUESTED 로 끝나면 쿠폰 옵션 목록(쪽 0부터)에 보일 때만 성공. 5분 감시는 기록 번호가 아니라 실제로 붙은 쿠폰을 끊는다.
- 회차 끝 대조(`[RECONCILE]` 로그 · `COUPON_RECONCILE` 기록): 기록 ≠ 실제면 기록을 실제로 고치고, 붙어야 할 쿠폰이 없으면 한 번 더 내고 실패하면 잔디 한 줄. 64옵션 약 13초. 쿠폰 목록 API = 쪽 1부터, 옵션별 역조회 API = 404.
- 끄기 = `gcloud scheduler jobs pause coupang-price-watch coupang-sales-watch --location asia-northeast3`. 기록 = `GET /api/price-watch/log?n=12`(`&kind=sales`).

## 배포
1. 코드 수정 & 테스트(위 4종 전부 통과)
2. git commit & push → **자동 배포 시작**. push 전에 「지금 전 그룹 재발행이 한 번 돌아도 되는 시각인가」를 본다(정각 사이클 00·04·08·12·16·20시 직전 5분은 피한다).
3. 배포 확인: `gh run list --repo justin211a/coupang-price-manager --limit 1` 성공 → `GET /api/logs` 에 새 APPLY_PRICES 가 전 옵션 성공인지 확인.
4. 되돌리기: `git revert` 후 push(같은 경로로 재배포).
