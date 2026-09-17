#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""쿠폰 발급 후 검증(_verify_coupon_application) 계정·페이지 단위 테스트 (2026-09-17)

결함: NOVA 계정 목록 1페이지만 보고 TERA/ARTA 그룹까지 판정 →
  헛실패(→30분 뒤 재발행 ×2, 발급마다 할인 공백) / 헛통과(NOVA 동명 쿠폰에 매칭).
라이브 쿠팡 API 호출 없음 — server.CoupangAPI 를 계정별 목록을 돌려주는 가짜로 교체.
실행: PYTHONUTF8=1 python test_verify_coupon_accounts.py
"""
import sys
sys.stdout.reconfigure(encoding="utf-8")

import server

PASS = 0
FAIL = 0


def check(name, cond):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  PASS: {name}")
    else:
        FAIL += 1
        print(f"  FAIL: {name}")


def cp(cid, name):
    return {"couponId": cid, "promotionName": name, "status": "APPLIED", "discount": 1000.0}


def make_fake_api(coupons_by_account, fail_accounts=(), fail_pages=None, ignore_page=False):
    """계정(None=NOVA)별 APPLIED 목록을 페이지로 잘라 돌려주는 가짜 CoupangAPI 클래스."""
    fail_pages = fail_pages or {}
    calls = []

    class FakeCoupangAPI:
        def __init__(self, config, account=None):
            if account and account not in (config.get('accounts') or {}):
                raise ValueError(f"미등록 계정 '{account}'")
            self.account = account

        @staticmethod
        def for_group(config, group):
            return FakeCoupangAPI(config, account=group.get('account'))

        def get_coupons(self, status="APPLIED", page=1, size=50):
            acct = self.account or None
            calls.append((acct, page))
            if acct in fail_accounts or page in fail_pages.get(acct, ()):
                return {"success": False, "error": "HTTP 500"}
            allc = coupons_by_account.get(acct, [])
            p = 1 if ignore_page else page
            chunk = allc[(p - 1) * size:p * size]
            return {"success": True, "data": {"code": 200, "data": {"success": True, "content": chunk}}}

    return FakeCoupangAPI, calls


def run_verify(config, all_results, fake_cls):
    orig = server.CoupangAPI
    server.CoupangAPI = fake_cls
    try:
        return server._verify_coupon_application(all_results, config)
    finally:
        server.CoupangAPI = orig


def results_for(config):
    return {gk: {"name": g["name"], "auto_mode": True, "applied": True}
            for gk, g in config["product_groups"].items()}


def prods(*mults):
    return {f"{m}bottle": {"name": f"{m}개입", "vendor_item_id": 1000 + m} for m in mults}


# 운영 config(2026-09-17) 축소판 — 그룹명·쿠폰명·계정은 실물 그대로
CONFIG = {
    "accounts": {"tera": {}, "arta": {}},
    "product_groups": {
        "prime_nmn": {"name": "PRIME NMN 60정", "coupon_name": "프라임 NMN 60정", "products": prods(1, 2, 3, 4, 6)},
        "프라임_베르베린": {"name": "프라임 베르베린", "coupon_name": "프라임 베르베린", "products": prods(1, 2, 3, 6)},
        "prime_nmn_tera": {"name": "프라임NMN(테라)", "coupon_name": "프라임 NMN", "account": "tera", "products": prods(1, 2, 3, 4, 5, 6)},
        "prime_berberine_tera": {"name": "프라임 베르베린(테라)", "coupon_name": "프라임 베르베린", "account": "tera", "products": prods(1)},
        "prime_fisetin_tera": {"name": "프라임 피세틴(테라)", "coupon_name": "프라임 피세틴", "account": "tera", "products": prods(1)},
        "prime_magnesium_tera": {"name": "프라임 마그네슘(테라)", "coupon_name": "프라임 마그네슘", "account": "tera", "products": prods(1)},
        "meladouble_arta": {"name": "멜라더블 60캡슐 (ARTA)", "coupon_name": "멜라더블", "account": "arta", "products": prods(1, 2, 3, 4, 5, 6)},
    },
}

NOVA = [cp(94798911, "프라임 NMN 20정 1병 쿠폰"), cp(93567706, "프라임 마그네슘 3병 쿠폰")] + \
    [cp(1100 + m, f"프라임 NMN 60정 {m}병 1,000원") for m in (1, 2, 3, 4, 6)] + \
    [cp(1200 + m, f"프라임 베르베린 {m}병 1,000원") for m in (1, 2, 3, 6)]
TERA = [cp(2100 + m, f"프라임 NMN {m}병 1,000원") for m in (1, 2, 3, 4, 5, 6)] + \
    [cp(2201, "프라임 베르베린 1병 1,000원"), cp(2301, "프라임 피세틴 1병 1,000원"), cp(2401, "프라임 마그네슘 1병 1,000원")]
ARTA = [cp(3100 + m, f"멜라더블 {m}병 1,000원") for m in (1, 2, 3, 4, 5, 6)]


print("[1] 계정별 목록 — 전 계정 쿠폰 정상 발급 시 헛실패 없음")
fake, calls = make_fake_api({None: NOVA, "tera": TERA, "arta": ARTA})
res = run_verify(CONFIG, results_for(CONFIG), fake)
for gk in CONFIG["product_groups"]:
    check(f"{gk} verify_ok=True (실제 {res[gk].get('verify_status')})", res[gk].get("verify_ok") is True)

print("[2] TERA 그룹은 TERA 쿠폰 ID로 확인 (NOVA 동명 쿠폰 매칭 금지)")
tera_ids = {str(c["couponId"]) for c in TERA}
nmn_details = res["prime_nmn_tera"].get("verify_details", [])
check("prime_nmn_tera 상세 6건 모두 TERA 쿠폰 ID",
      len(nmn_details) == 6 and all(any(f"ID:{i})" in d for i in tera_ids) for d in nmn_details))

print("[3] 헛통과 차단 — TERA에 베르베린 쿠폰이 없고 NOVA에만 동명 쿠폰이 있으면 실패여야")
fake, calls = make_fake_api({None: NOVA, "tera": [c for c in TERA if "베르베린" not in c["promotionName"]], "arta": ARTA})
res = run_verify(CONFIG, results_for(CONFIG), fake)
check(f"prime_berberine_tera verify_ok=False (실제 {res['prime_berberine_tera'].get('verify_status')})",
      res["prime_berberine_tera"].get("verify_ok") is False)
check("NOVA 프라임_베르베린은 영향 없음(True)", res["프라임_베르베린"].get("verify_ok") is True)

print("[4] 계정별 1회만 조회(캐시) — TERA 그룹 4개여도 TERA 조회 1회")
fake, calls = make_fake_api({None: NOVA, "tera": TERA, "arta": ARTA})
run_verify(CONFIG, results_for(CONFIG), fake)
check(f"tera 조회 1회 (실제 {sum(1 for a, _ in calls if a == 'tera')})", sum(1 for a, _ in calls if a == "tera") == 1)
check(f"nova 조회 1회 (실제 {sum(1 for a, _ in calls if a is None)})", sum(1 for a, _ in calls if a is None) == 1)
check(f"arta 조회 1회 (실제 {sum(1 for a, _ in calls if a == 'arta')})", sum(1 for a, _ in calls if a == "arta") == 1)

print("[5] 페이지네이션 — 51번째 이후 쿠폰도 찾는다")
filler = [cp(9000 + i, f"기타 쿠폰 {i}") for i in range(110)]
fake, calls = make_fake_api({None: NOVA, "tera": filler + TERA, "arta": ARTA})
res = run_verify(CONFIG, results_for(CONFIG), fake)
check(f"prime_nmn_tera verify_ok=True (실제 {res['prime_nmn_tera'].get('verify_status')})",
      res["prime_nmn_tera"].get("verify_ok") is True)
check(f"tera 3페이지 읽고 종료 (실제 {[p for a, p in calls if a == 'tera']})",
      [p for a, p in calls if a == "tera"] == [1, 2, 3])

print("[6] 페이지 파라미터를 무시하는 응답에도 무한루프 없음")
fake, calls = make_fake_api({None: NOVA, "tera": filler[:50], "arta": ARTA}, ignore_page=True)
run_verify(CONFIG, results_for(CONFIG), fake)
check(f"tera 조회 ≤ 2회 (실제 {sum(1 for a, _ in calls if a == 'tera')})", sum(1 for a, _ in calls if a == "tera") <= 2)

print("[7] 계정 조회 실패 → 해당 계정 그룹만 '검증 불가'(verify_ok=None, 재발행 대상 아님)")
fake, calls = make_fake_api({None: NOVA, "tera": TERA, "arta": ARTA}, fail_accounts=("tera",))
res = run_verify(CONFIG, results_for(CONFIG), fake)
for gk in ("prime_nmn_tera", "prime_fisetin_tera"):
    check(f"{gk} verify_ok=None (실제 {res[gk].get('verify_ok')!r} / {res[gk].get('verify_status')})",
          res[gk].get("verify_ok") is None and "검증 불가" in (res[gk].get("verify_status") or ""))
check("NOVA·ARTA 그룹은 정상 판정", res["prime_nmn"].get("verify_ok") is True and res["meladouble_arta"].get("verify_ok") is True)
failed = [gk for gk, gr in res.items() if gr.get("verify_ok") is False and gr.get("auto_mode")]
check(f"재발행 대상 0 (실제 {failed})", failed == [])

print("[8] 중간 페이지 실패 → 부분 목록으로 판정하지 않음(검증 불가)")
fake, calls = make_fake_api({None: NOVA, "tera": filler + TERA, "arta": ARTA}, fail_pages={"tera": (2,)})
res = run_verify(CONFIG, results_for(CONFIG), fake)
check(f"prime_nmn_tera verify_ok=None (실제 {res['prime_nmn_tera'].get('verify_ok')!r})",
      res["prime_nmn_tera"].get("verify_ok") is None)

print("[9] 미등록 계정 그룹 → 예외 없이 검증 불가")
cfg9 = {"accounts": {}, "product_groups": {"x_beta": {"name": "베타", "coupon_name": "베타", "account": "beta", "products": prods(1)},
                                           "prime_nmn": CONFIG["product_groups"]["prime_nmn"]}}
fake, calls = make_fake_api({None: NOVA})
try:
    res = run_verify(cfg9, results_for(cfg9), fake)
    check(f"x_beta verify_ok=None (실제 {res['x_beta'].get('verify_ok')!r})", res["x_beta"].get("verify_ok") is None)
    check("prime_nmn 정상 True", res["prime_nmn"].get("verify_ok") is True)
except Exception as e:
    check(f"예외 없음 (실제 {type(e).__name__}: {e})", False)

print("[10] 발행 안 한 그룹은 조회도 안 함 / 상태 '발행 안 함' 유지")
fake, calls = make_fake_api({None: NOVA, "tera": TERA, "arta": ARTA})
ar = results_for(CONFIG)
ar["meladouble_arta"]["applied"] = False
res = run_verify(CONFIG, ar, fake)
check("meladouble_arta '발행 안 함'", res["meladouble_arta"].get("verify_status") == "발행 안 함" and res["meladouble_arta"].get("verify_ok") is None)
check(f"arta 조회 0회 (실제 {sum(1 for a, _ in calls if a == 'arta')})", sum(1 for a, _ in calls if a == "arta") == 0)

print("[11] discount 가 명시적 None 이어도 크래시 없음")
tera_none = [dict(c, discount=None) for c in TERA]
fake, calls = make_fake_api({None: NOVA, "tera": tera_none, "arta": ARTA})
try:
    res = run_verify(CONFIG, results_for(CONFIG), fake)
    check("prime_fisetin_tera True", res["prime_fisetin_tera"].get("verify_ok") is True)
except Exception as e:
    check(f"예외 없음 (실제 {type(e).__name__}: {e})", False)

print(f"\n=== 결과: {PASS} passed, {FAIL} failed ===")
sys.exit(1 if FAIL else 0)
