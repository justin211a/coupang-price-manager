#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""가격 사고 차단 장치(price_watch) 시험 — 12/7 칼슘젤리 3,390원 사고 재연 + 안전장치 (2026-12-10)

라이브 쿠팡·GCS·슬랙 호출 없음 — FakeAPI 각본 + 메모리 상태.
실행: PYTHONUTF8=1 python test_price_watch.py
"""
import sys
import copy
from datetime import datetime, timedelta
sys.stdout.reconfigure(encoding="utf-8")

import price_watch as pw

PASS = 0
FAIL = 0


def check(name, cond, got=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  PASS: {name}")
    else:
        FAIL += 1
        print(f"  FAIL: {name} {got}")


NOW = datetime(2026, 12, 7, 15, 0, tzinfo=pw.KST)
VID = "96042473849"


class FakeAPI:
    def __init__(self, sales, create_ok=True):
        self.sales = dict(sales)          # vid -> 판매가 또는 None(못 읽음) 또는 [첫 읽기, 두번째…]
        self.cancelled = []
        self.created = []
        self.create_ok = create_ok
        self.reads = {}

    def get_inventory(self, vid):
        v = self.sales.get(str(vid))
        n = self.reads.get(str(vid), 0)
        self.reads[str(vid)] = n + 1
        if isinstance(v, list):
            v = v[min(n, len(v) - 1)]
        if v is None:
            return {"success": False, "error": "HTTP 500"}
        return {"success": True, "data": {"code": 200, "data": {"salePrice": v}}}

    def cancel_coupon(self, cid):
        self.cancelled.append(cid)
        return {"success": True}

    def create_instant_coupon(self, vendor_item_ids, discount_amount, contract_id, hours=None, title=None,
                              protected_patterns=None, **kw):
        self.created.append({"vids": vendor_item_ids, "discount": discount_amount, "title": title})
        if not self.create_ok:
            return {"success": False, "error": "HTTP 500"}
        return {"success": True, "coupon_id": 900 + len(self.created), "items_added": True}


def make_config(n_opts=1, target=9900):
    prods = {}
    for i in range(n_opts):
        prods[f"{i + 1}bottle"] = {"vendor_item_id": int(VID) + i, "current_price": target * (i + 1),
                                   "min_price": target * (i + 1) - 10, "max_price": target * (i + 1), "name": f"칼슘젤리 {i + 1}개입"}
    return {"product_groups": {"calciumjelly_arta": {"name": "칼슘젤리", "account": "arta", "enabled": True,
                                                       "auto_mode": True, "discount_hours": 4,
                                                       "coupon_name": "알타본 칼슘젤리 타임세일", "products": prods}}}


def coupon_entry(vid, cid, disc, sale, target, end_min=180):
    return {"group": "calciumjelly_arta", "coupon_id": cid, "discount": disc, "sale_at_issue": sale,
            "target": target, "issued_at": pw.iso(NOW - timedelta(minutes=60)),
            "end_at": pw.iso(NOW + timedelta(minutes=end_min))}


class Deps:
    def __init__(self, config, api, state=None, guard_ok=True, floor=None):
        self.config = config
        self.api = api
        self.state = pw.norm_state(copy.deepcopy(state)) if state is not None else None
        self.notes = []
        self.slept = 0
        self.guard_ok = guard_ok
        self.floor = floor or {}
        self.mem_busy = set()

    def now(self): return NOW
    def load_config(self): return self.config
    def api_for(self, g): return self.api
    def load_state(self): return copy.deepcopy(self.state)
    def update_state(self, fn): self.state = fn(copy.deepcopy(self.state))
    def notify(self, t, b): self.notes.append((t, b))
    def sleep(self, s): self.slept += s
    def lock_floor(self, gk, pk, p): return self.floor.get(pk)
    def reissue_guard(self, gk, pk, p, target, sale): return (self.guard_ok, "" if self.guard_ok else "바닥선 위반")
    def contract_for(self, g): return 123


def state_with(entries):
    s = pw.empty_state()
    s["coupons"] = entries
    return s


print("\n[1] 12/7 재연: 판매가 18,900·쿠폰 9,000·목표 9,900 → 판매가 12,390")
api = FakeAPI({VID: 12390})
d = Deps(make_config(), api, state_with({VID: coupon_entry(VID, 555, 9000, 18900, 9900)}), floor={"1bottle": 8997})
out = pw.run_price_watch(d)
row = out["rows"][0]
check("이탈 판정(12,390 − 9,000 = 3,390)", row["verdict"] == "deviation" and row["effective"] == 3390, row)
check("10초 뒤 다시 읽어 확정", d.slept == 10 and api.reads[VID] == 2)
check("그 옵션 쿠폰(555)만 끊음", api.cancelled == [555], api.cancelled)
check("2,490원으로 다시 냄", len(api.created) == 1 and api.created[0]["discount"] == 2490, api.created)
check("상태 파일이 새 쿠폰으로 바뀜", d.state["coupons"][VID]["coupon_id"] == 901 and d.state["coupons"][VID]["sale_at_issue"] == 12390)
check("빨간 알림 1건(3줄 이내·얼마로 팔릴 뻔)", len(d.notes) == 1 and "3,390원에 팔릴 뻔" in d.notes[0][1]
      and len(d.notes[0][1].split("\n")) <= 3, d.notes)
check("조치 기록 1회", len(d.state["actions"][VID]) == 1)

print("\n[2] 정상 옵션은 안 건드린다")
api = FakeAPI({VID: 18900})
d = Deps(make_config(), api, state_with({VID: coupon_entry(VID, 555, 9000, 18900, 9900)}))
out = pw.run_price_watch(d)
check("정상 판정·조치 0·알림 0·대기 0", out["rows"][0]["verdict"] == "ok" and not api.cancelled and not d.notes and d.slept == 0)

print("\n[3] 3% 이내 흔들림은 안 건드린다")
api = FakeAPI({VID: 18900 - 290})   # 9,610 = 목표 −2.9%
d = Deps(make_config(), api, state_with({VID: coupon_entry(VID, 555, 9000, 18900, 9900)}))
out = pw.run_price_watch(d)
check("−2.9% → 정상", out["rows"][0]["verdict"] == "ok" and not api.cancelled)
api = FakeAPI({VID: 18900 - 400})   # 9,500 = −4.0%
d = Deps(make_config(), api, state_with({VID: coupon_entry(VID, 555, 9000, 18900, 9900)}))
out = pw.run_price_watch(d)
check("−4.0% → 조치", api.cancelled == [555])

print("\n[4] 판매가를 못 읽음(None)")
api = FakeAPI({VID: None})
d = Deps(make_config(), api, state_with({VID: coupon_entry(VID, 555, 9000, 18900, 9900)}))
out = pw.run_price_watch(d)
check("건너뜀·조치 0·알림 0", out["rows"][0]["verdict"] == "unread" and not api.cancelled and not d.notes)
check("못 읽기 시작 기록", d.state["unread"][VID]["since"] == pw.iso(NOW))
st = copy.deepcopy(d.state)
st["unread"][VID]["since"] = pw.iso(NOW - timedelta(minutes=31))
d2 = Deps(make_config(), FakeAPI({VID: None}), st)
pw.run_price_watch(d2)
check("30분 넘게 못 읽으면 알림 1건", len(d2.notes) == 1 and "30분" in d2.notes[0][0], d2.notes)
d3 = Deps(make_config(), FakeAPI({VID: None}), d2.state)
pw.run_price_watch(d3)
check("같은 줄기는 다시 알리지 않음", not d3.notes)
d4 = Deps(make_config(), FakeAPI({VID: 18900}), d3.state)
pw.run_price_watch(d4)
check("다시 읽히면 기록 지움", VID not in d4.state["unread"])

print("\n[5] 쿠폰 상태 파일 없음")
api = FakeAPI({VID: 12390})
d = Deps(make_config(), api, None, floor={"1bottle": 8997})
out = pw.run_price_watch(d)
check("쿠폰 모름 → 조치 0(판매가 12,390 ≥ 하한)", out["rows"][0]["verdict"] == "ok" and not api.cancelled and not d.notes, out["rows"][0])
api = FakeAPI({VID: 8000})
d = Deps(make_config(), api, None, floor={"1bottle": 8997})
out = pw.run_price_watch(d)
check("쿠폰 없이 하한 아래 → 알림만·쿠폰/판매가 손대지 않음",
      out["rows"][0]["verdict"] == "below_floor_no_coupon" and not api.cancelled and not api.created and len(d.notes) == 1)

print("\n[6] 4개가 한꺼번에 걸림 → 알림만")
cfg = make_config(4)
ents = {str(int(VID) + i): coupon_entry(str(int(VID) + i), 600 + i, 9000 * (i + 1), 18900 * (i + 1), 9900 * (i + 1)) for i in range(4)}
api = FakeAPI({str(int(VID) + i): 12390 * (i + 1) for i in range(4)})
d = Deps(cfg, api, state_with(ents))
out = pw.run_price_watch(d)
check("이탈 4건 판정", out["summary"]["deviation"] == 4)
check("아무것도 끊지 않음", not api.cancelled and not api.created)
check("알림 1건(조회 오류 의심)", len(d.notes) == 1 and "조회 오류" in d.notes[0][0], d.notes)
api = FakeAPI({str(int(VID) + i): (12390 * (i + 1) if i < 3 else 18900 * 4) for i in range(4)})
d = Deps(cfg, api, state_with(ents))
out = pw.run_price_watch(d)
check("3개는 조치한다(3개 초과만 멈춤)", len(api.cancelled) == 3)

print("\n[7] 정기 회차 도는 중 → 건너뜀")
api = FakeAPI({VID: 12390})
st = state_with({VID: coupon_entry(VID, 555, 9000, 18900, 9900)})
st["busy"]["calciumjelly_arta"] = pw.iso(NOW - timedelta(minutes=2))
d = Deps(make_config(), api, st)
out = pw.run_price_watch(d)
check("발행 중 그룹은 읽지도 않음", out["rows"][0]["verdict"] == "skip_busy" and not api.reads and not api.cancelled)
st["busy"]["calciumjelly_arta"] = pw.iso(NOW - timedelta(minutes=40))
d = Deps(make_config(), FakeAPI({VID: 12390}), st)
out = pw.run_price_watch(d)
check("40분 묵은 발행 중 표시는 죽은 표시 → 감시", out["rows"][0]["verdict"] == "deviation")
d = Deps(make_config(), FakeAPI({VID: 12390}), state_with({VID: coupon_entry(VID, 555, 9000, 18900, 9900)}))
d.mem_busy = {"calciumjelly_arta"}
out = pw.run_price_watch(d)
check("같은 서버 안 수동 적용 중(메모리 표시) → 건너뜀", out["rows"][0]["verdict"] == "skip_busy")

print("\n[8] 다시 내기 실패 → 쿠폰 없이 둠")
api = FakeAPI({VID: 12390}, create_ok=False)
d = Deps(make_config(), api, state_with({VID: coupon_entry(VID, 555, 9000, 18900, 9900)}))
out = pw.run_price_watch(d)
check("쿠폰은 끊음", api.cancelled == [555])
check("상태에서 쿠폰 지움(쿠폰 없음)", VID not in d.state["coupons"])
check("알림에 쿠폰 없이 팔린다고 적음", "쿠폰 없음" in d.notes[0][1], d.notes)
api = FakeAPI({VID: 12390})
d = Deps(make_config(), api, state_with({VID: coupon_entry(VID, 555, 9000, 18900, 9900)}), guard_ok=False)
pw.run_price_watch(d)
check("바닥선 가드가 막으면 다시 내지 않음", api.cancelled == [555] and not api.created)

print("\n[9] 같은 옵션 조치는 30분에 2번까지")
st = state_with({VID: coupon_entry(VID, 555, 9000, 18900, 9900)})
st["actions"][VID] = [pw.iso(NOW - timedelta(minutes=10)), pw.iso(NOW - timedelta(minutes=5))]
api = FakeAPI({VID: 12390})
d = Deps(make_config(), api, st)
out = pw.run_price_watch(d)
check("3번째는 끊지 않고 알림", not api.cancelled and len(d.notes) == 1 and "30분에 2번" in d.notes[0][0])

print("\n[10] 10초 뒤 다시 읽으니 정상 → 조치 없음")
api = FakeAPI({VID: [12390, 18900]})
d = Deps(make_config(), api, state_with({VID: coupon_entry(VID, 555, 9000, 18900, 9900)}))
out = pw.run_price_watch(d)
check("ok_on_recheck·조치 0", out["rows"][0]["verdict"] == "ok_on_recheck" and not api.cancelled)

print("\n[11] dry=1 은 판정표만")
api = FakeAPI({VID: 12390})
d = Deps(make_config(), api, state_with({VID: coupon_entry(VID, 555, 9000, 18900, 9900)}))
out = pw.run_price_watch(d, dry=True)
check("판정은 이탈, 조치·알림·상태 변경 0", out["rows"][0]["verdict"] == "deviation" and not api.cancelled
      and not d.notes and not d.state["actions"])

print("\n[12] 만료된 쿠폰 기록은 0원으로 본다")
api = FakeAPI({VID: 12390})
d = Deps(make_config(), api, state_with({VID: coupon_entry(VID, 555, 9000, 18900, 9900, end_min=-1)}))
out = pw.run_price_watch(d)
check("만료 → 쿠폰 0 → 정상", out["rows"][0]["verdict"] == "ok" and not api.cancelled)

print("\n[13] 판매 급증 감시")
cfg = make_config()
recent = [(VID, NOW - timedelta(minutes=m), 1, 3390.0) for m in range(12)]
api = FakeAPI({VID: 12390})
d = Deps(cfg, api, state_with({VID: coupon_entry(VID, 555, 9000, 18900, 9900)}), floor={"1bottle": 8997})
res = pw.run_sales_watch(d, recent, {"hours": 336, "counts": {VID: 100}})
f = res["flagged"][0]
check("1시간 12건·평소 0.3건 → 급증", f["spike"] and f["orders_1h"] == 12, res["flagged"])
check("하한 아래 결제 12건 집계", f["low_paid"] == 12)
check("1번 조건도 걸려 쿠폰 끊고 다시 냄", api.cancelled == [555] and api.created[0]["discount"] == 2490)
check("급증 알림 + 차단 알림", any("판매 급증" in t for t, _ in d.notes) and any("차단" in t for t, _ in d.notes), d.notes)
res2 = pw.run_sales_watch(Deps(cfg, FakeAPI({VID: 18900}), d.state), recent, {"hours": 336, "counts": {VID: 100}})
check("1시간 안 같은 옵션 급증 알림은 한 번", res2["flagged"][0].get("deduped"))
busy = [(VID, NOW, 1, None)] * 12
res3 = pw.run_sales_watch(Deps(cfg, FakeAPI({VID: 18900}), None), busy, {"hours": 336, "counts": {VID: 336 * 2}})
check("평소 시간당 2건이면 12건은 급증 아님", not res3["flagged"], res3["flagged"])
two_low = [(VID, NOW, 1, 3390.0), (VID, NOW, 1, 3390.0)]
res4 = pw.run_sales_watch(Deps(cfg, FakeAPI({VID: 18900}), None, floor={"1bottle": 8997}), two_low, {"hours": 336, "counts": {VID: 336 * 2}})
check("하한 아래 결제 2건 → 바로 확인", res4["flagged"] and res4["flagged"][0]["low_paid"] == 2 and res4["price_check"])

print("\n[14] 주문 줄 파싱")
sheet = {"orderedAt": "2026-12-07T14:30:00", "orderItems": [{"vendorItemId": int(VID), "shippingCount": 2, "orderPrice": 37800, "discountPrice": 18000}]}
ln = pw.order_lines(sheet, "sheet")
check("ordersheets: 개당 낸 돈 = (37,800−18,000)/2", ln and ln[0][3] == 9900 and ln[0][1].hour == 14, ln)
rg = {"paidAt": 1765085400000, "orderItems": [{"vendorItemId": int(VID), "salesQuantity": 1}]}
ln = pw.order_lines(rg, "rg")
check("로켓그로스: 시각 읽고 금액 없으면 None", ln and ln[0][3] is None and ln[0][1] is not None, ln)

print(f"\n결과: {PASS} 통과 / {FAIL} 실패")
sys.exit(1 if FAIL else 0)
