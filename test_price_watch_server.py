# -*- coding: utf-8 -*-
"""server.py 의 가격 감시 연결 시험 (2026-12-10) — 쿠팡·GCS 호출 없음.
  1) 쿠폰 낸 직후 판매가가 바뀌면 끊고 새 판매가로 다시 낸다 / 다시 못 내면 쿠폰 없이
  2) 발행 중 표시·쿠폰 기록 교체·판매가 변경 알림(우리 변경은 뺌)
실행: PYTHONUTF8=1 python test_price_watch_server.py"""
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import server
import price_watch as pw

server.HAS_GCS = False
server._COUPON_STATE_LOCAL = os.path.join(tempfile.mkdtemp(), 'coupon_state.json')

passed = failed = 0


def check(name, ok, detail=None):
    global passed, failed
    if ok:
        passed += 1
        print(f"  PASS: {name}")
    else:
        failed += 1
        print(f"  FAIL: {name} {detail if detail is not None else ''}")


class FakeAPI:
    def __init__(self, sales, create_ok=True):
        self.sales = list(sales)
        self.cancelled, self.created = [], []
        self.create_ok = create_ok

    def get_inventory(self, vid):
        v = self.sales.pop(0) if len(self.sales) > 1 else self.sales[0]
        return {"success": True, "data": {"data": {"salePrice": v}}}

    def cancel_coupon(self, cid):
        self.cancelled.append(cid)
        return {"success": True}

    def create_instant_coupon(self, **kw):
        self.created.append(kw)
        if not self.create_ok:
            return {"success": False, "error": "x"}
        return {"success": True, "coupon_id": 777, "items_added": True}


G = {"name": "칼슘젤리", "account": "arta", "discount_hours": 4}
ARGS = dict(group_key="calciumjelly_arta", group=G, product_key="1bottle", vendor_item_id=96042473849,
            coupon_id=555, sale_before=18900, target_price=9900, effective_floor=8997, contract_id=1,
            discount_hours=4, coupon_name="칼슘젤리", multiplier=1, protected_patterns=[])

print("\n[1] 쿠폰 낸 직후 판매가 그대로 → 손대지 않음")
api = FakeAPI([18900])
r = server._recheck_after_issue(api, **ARGS)
check("바뀜 없음", not r["changed"] and api.cancelled == [] and api.created == [], r)

print("\n[2] 쿠폰 낸 직후 판매가 18,900 → 12,390 (12-07) → 끊고 2,490 으로 다시")
api = FakeAPI([12390])
r = server._recheck_after_issue(api, **ARGS)
check("555 끊음", api.cancelled == [555], api.cancelled)
check("2,490 다시 냄", len(api.created) == 1 and api.created[0]["discount_amount"] == 2490, api.created)
check("새 기록 = 777·판매가 12,390", r["entry"]["coupon_id"] == 777 and r["entry"]["sale_at_issue"] == 12390, r)

print("\n[3] 다시 내기 실패 → 쿠폰 없이")
api = FakeAPI([12390], create_ok=False)
r = server._recheck_after_issue(api, **ARGS)
check("끊고 기록 없음", api.cancelled == [555] and r["entry"] is None and r["coupon_id"] is None, r)

print("\n[4] 판매가가 목표 아래로 → 끊기만(할인 0 이하)")
api = FakeAPI([9500])
r = server._recheck_after_issue(api, **ARGS)
check("끊고 다시 안 냄", api.cancelled == [555] and api.created == [] and r["entry"] is None, r)

print("\n[5] 판매가 못 읽음 → 손대지 않음")


class NoneAPI(FakeAPI):
    def get_inventory(self, vid):
        return {"success": False, "error": "HTTP 500"}


api = NoneAPI([0])
r = server._recheck_after_issue(api, **ARGS)
check("못 읽으면 그대로", not r["changed"] and api.cancelled == [], r)

print("\n[6] 발행 앞뒤 처리: 발행 중 표시 → 쿠폰 기록 교체 → 판매가 변경 알림")
VID = "96042473849"
st = pw.empty_state()
st["coupons"][VID] = {"group": "calciumjelly_arta", "coupon_id": 1, "discount": 9000, "sale_at_issue": 18900,
                      "end_at": pw.iso(server.get_kst_now() + server.timedelta(hours=2)),
                      "issued_at": pw.iso(server.get_kst_now() - server.timedelta(hours=2))}
st["coupons"]["999"] = {"group": "other_group", "coupon_id": 2,
                        "end_at": pw.iso(server.get_kst_now() + server.timedelta(hours=2))}
server.update_coupon_state(lambda s: st)
seen = {}
notes = []
orig_inner, orig_notify, orig_cfg = server._apply_group_prices_core_inner, server.send_jandi_notification, server.load_config


def fake_inner(gk, silent, ctx):
    seen["busy_mem"] = gk in server._GROUP_BUSY_MEM
    seen["busy_state"] = gk in server.load_coupon_state()["busy"]
    ctx["cleaned"] = True
    prev = pw.previous_sale(ctx["prev_state"], VID)
    ctx["alerts"].append(pw.sale_change_line("칼슘젤리 1팩", prev, 12390))
    ctx["sale_seen"][VID] = 12390
    ctx["entries"][VID] = server._issue_entry(gk, G, "1bottle", 42, 2490, 12390, 9900, 4)
    return {"ok": True}


server._apply_group_prices_core_inner = fake_inner
server.send_jandi_notification = lambda t, b, c="blue", force=False: notes.append((t, b, c, force))
server.load_config = lambda: {"product_groups": {"calciumjelly_arta": {"name": "칼슘젤리"}}}
try:
    out = server._apply_group_prices_core("calciumjelly_arta")
finally:
    server._apply_group_prices_core_inner = orig_inner
    server.send_jandi_notification = orig_notify
s = server.load_coupon_state()
check("도는 동안 발행 중(메모리·상태 파일)", seen.get("busy_mem") and seen.get("busy_state"), seen)
check("끝나면 발행 중 풀림", "calciumjelly_arta" not in s["busy"] and "calciumjelly_arta" not in server._GROUP_BUSY_MEM)
check("이 그룹 쿠폰 기록 = 새 쿠폰(42)", s["coupons"][VID]["coupon_id"] == 42, s["coupons"].get(VID))
check("다른 그룹 기록은 그대로", s["coupons"].get("999", {}).get("coupon_id") == 2)
check("본 판매가 기록", s["sale_seen"][VID]["price"] == 12390)
check("판매가 변경 빨간 알림 1건", len(notes) == 1 and "18,900 → 12,390" in notes[0][1] and notes[0][3] is True, notes)

print("\n[7] 우리가 판매가를 바꾼 것은 알림에서 뺀다")
server._mark_own_price_change(VID)
st2 = server.load_coupon_state()
since = pw.iso(server.get_kst_now() - server.timedelta(minutes=5))
check("우리 변경 표시됨", pw.own_change_since(st2, VID, since))
check("표시 전 쿠폰 이후엔 빼고, 다른 옵션은 안 뺌", not pw.own_change_since(st2, "123", since))

print("\n[8] 감시 의존성: 정기 회차가 도는 중이면 전 그룹 건너뜀")
server._auto_check_running_since = 1.0
d = server._WatchDeps()
check("전 그룹 발행 중으로 봄", "calciumjelly_arta" in d.mem_busy, d.mem_busy)
server._auto_check_running_since = None
check("잠금 하한 = PRICE_LOCKS", d.lock_floor("calciumjelly_arta", "1bottle", {"min_price": 12890}) == 8997)
check("잠금 없는 그룹 = 최저가", d.lock_floor("x", "1bottle", {"min_price": 5000}) == 5000)
check("결제 하한(잠금 없음) = 최저가 80%", d.paid_floor("x", "1bottle", {"min_price": 5000}) == 4000)
server.load_config = orig_cfg

print(f"\n결과: {passed} 통과 / {failed} 실패")
sys.exit(1 if failed else 0)
