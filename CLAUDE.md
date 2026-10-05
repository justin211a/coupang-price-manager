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
- 라이브 API 없이 도는 단위 테스트: `test_add_items_retry.py` · `test_verify_coupon_accounts.py` · `test_protected_coupons.py` · `test_status.py` · `test_price_lock.py`

## 🔒 가격 잠금 (PRICE_LOCKS, 대표 2026-10-05)
- 칼슘젤리(`calciumjelly_arta`)는 재고 소진 때문에 **판매량 우선·손해 금지**. `save_config` 가 사람 편집의 최고가 인상·손익분기 아래 설정을 409 로 거부한다.
- 같은 표가 tds-portal `py/coupang_commerce/kr3_price_target.py` `PRICE_LOCKS` 에도 있다 — **두 곳을 같이 고친다.** 쿠팡 물류 할인이 끝나 손익분기가 오르면 `loss_floor` 를 두 곳 모두 갱신한다.
- 실행: `PYTHONUTF8=1 python <파일>` — `requirements.txt` 가 설치된 환경 필요(flask 등). 전역에 없으면 임시 venv 를 만든다.

## 배포
1. 코드 수정 & 테스트(위 4종 전부 통과)
2. git commit & push → **자동 배포 시작**. push 전에 「지금 전 그룹 재발행이 한 번 돌아도 되는 시각인가」를 본다(정각 사이클 00·04·08·12·16·20시 직전 5분은 피한다).
3. 배포 확인: `gh run list --repo justin211a/coupang-price-manager --limit 1` 성공 → `GET /api/logs` 에 새 APPLY_PRICES 가 전 옵션 성공인지 확인.
4. 되돌리기: `git revert` 후 push(같은 경로로 재배포).
