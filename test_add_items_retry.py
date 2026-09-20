#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""쿠폰 상품 연결(add_coupon_items) 전송 실패 재시도 테스트 (2026-09-20)

결함: 쿠폰은 생성됐는데 `POST /coupons/{id}/items` 가 네트워크 타임아웃
  (`<urlopen error timed out>`)으로 끝나면 재시도 없이 items_added=False 로 넘어갔다.
  그 옵션은 다음 사이클(최대 4시간)까지 기준가로 팔린다.
  2026-09-20 20:01 피세틴 TERA 1개입(40,900→70,000원) · 20:04 멜라더블 ARTA 4개(41,900→80,000원).
  검증(_verify_coupon_application)은 쿠폰명·APPLIED 만 봐서 이걸 ✅ 로 통과시킨다.
라이브 쿠팡 API 호출 없음 — CoupangAPI._request 를 경로별 각본으로 교체.
실행: PYTHONUTF8=1 python test_add_items_retry.py
"""
import sys
sys.stdout.reconfigure(encoding="utf-8")

import time
import server

time.sleep = lambda s: None   # 폴링·백오프 대기 제거

PASS = 0
FAIL = 0
COUPON_ID = 111
VID = 96015246497
TIMEOUT = {"success": False, "error": "<urlopen error timed out>"}


def check(name, cond):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  PASS: {name}")
    else:
        FAIL += 1
        print(f"  FAIL: {name}")


def ok(content):
    return {"success": True, "data": {"code": 200, "data": {"success": True, "content": content}}}


def make_api(add_script, item_status=None):
    """add_script: POST /items 호출마다 차례로 돌려줄 응답 목록(마지막 것은 반복).
    item_status: 상품 연결 요청상태 조회 응답(content). 기본 DONE."""
    api = server.CoupangAPI.__new__(server.CoupangAPI)
    api.account = "tera"
    api.vendor_id = "A00000000"
    calls = {"add": 0, "cancel": []}
    item_status = item_status or {"status": "DONE", "succeeded": 1, "failed": 0, "failedVendorItems": []}

    def fake_request(method, path, query="", data=None):
        if method == "POST" and path.endswith("/coupon"):
            return ok({"requestedId": "R-CREATE", "success": True})
        if method == "GET" and path.endswith("/requested/R-CREATE"):
            return ok({"couponId": COUPON_ID, "status": "DONE", "type": "COUPON_PUBLISH"})
        if method == "POST" and path.endswith(f"/coupons/{COUPON_ID}/items"):
            i = min(calls["add"], len(add_script) - 1)
            calls["add"] += 1
            return add_script[i]
        if method == "GET" and path.endswith("/requested/R-ADD"):
            return ok(dict(item_status, couponId=COUPON_ID))
        raise AssertionError(f"예상 못 한 호출: {method} {path}")

    api._request = fake_request
    api.cancel_coupon = lambda cid: calls["cancel"].append(cid) or {"success": True}
    api._is_protected_coupon = lambda cid, pats: False
    api._is_fixed_coupon = lambda cid: False
    return api, calls


def issue(api):
    return api.create_instant_coupon([VID], 29100, "142661", hours=4, title="프라임 피세틴 1병 29,100원")


ADD_OK = ok({"requestedId": "R-ADD", "success": True})

print("T1 타임아웃 1회 뒤 성공 → 연결 성공으로 끝나야 한다")
server.CoupangAPI._add_items_fail_streak = 0
api, calls = make_api([TIMEOUT, ADD_OK])
r = issue(api)
check("items_added=True", r.get("items_added") is True)
check("연결 호출 2회", calls["add"] == 2)
check("시도 횟수 기록", r.get("add_items_attempts") == 2)

print("T2 계속 타임아웃 → 상한까지만 재시도하고 실패로 남긴다")
server.CoupangAPI._add_items_fail_streak = 0
api, calls = make_api([TIMEOUT])
r = issue(api)
check("items_added=False", r.get("items_added") is False)
check("연결 호출 = 상한", calls["add"] == server.ADD_ITEMS_MAX_ATTEMPTS)
check("실패 사유 보존", "timed out" in str(r.get("items_add_error")))

print("T3 HTTP 4xx → 다시 보내도 같다. 재시도하지 않는다")
server.CoupangAPI._add_items_fail_streak = 0
api, calls = make_api([{"success": False, "error": "HTTP 400", "body": "bad request"}])
r = issue(api)
check("items_added=False", r.get("items_added") is False)
check("연결 호출 1회", calls["add"] == 1)

print("T4 첫 요청이 사실은 들어갔다 → 재시도가 「이미 이 쿠폰에 연결됨」으로 실패해도 성공이고, 제 쿠폰을 파기하지 않는다")
server.CoupangAPI._add_items_fail_streak = 0
self_conflict = {"status": "FAILED", "succeeded": 0, "failed": 1, "failedVendorItems": [
    {"vendorItemId": VID, "reason": f"[CIR08] The vendor item is already attached to another coupon ({COUPON_ID})."}]}
api, calls = make_api([TIMEOUT, ADD_OK], item_status=self_conflict)
r = issue(api)
check("items_added=True", r.get("items_added") is True)
check("자기 쿠폰 파기 호출 없음", calls["cancel"] == [])

print("T5 한 번에 성공(평소) → 동작 불변")
server.CoupangAPI._add_items_fail_streak = 0
api, calls = make_api([ADD_OK])
r = issue(api)
check("items_added=True", r.get("items_added") is True)
check("연결 호출 1회", calls["add"] == 1)

print("T6 쿠팡 API 가 통째로 죽은 상황 → 연속 실패가 쌓이면 재시도를 멈춰 사이클이 늘어지지 않게 한다")
server.CoupangAPI._add_items_fail_streak = 0
total = 0
for _ in range(server.ADD_ITEMS_BREAKER_STREAK + 2):
    api, calls = make_api([TIMEOUT])
    issue(api)
    total = calls["add"]
check("차단기 작동 후에는 옵션당 1회만 호출", total == 1)
api, calls = make_api([ADD_OK])
issue(api)
check("성공하면 연속 실패 카운터 초기화", server.CoupangAPI._add_items_fail_streak == 0)

print(f"\n결과: PASS {PASS} / FAIL {FAIL}")
sys.exit(1 if FAIL else 0)
