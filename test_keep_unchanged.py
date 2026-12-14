"""그룹 쿠폰 유지 판정 및 적용 회차 시험. 외부 API와 저장소는 모두 메모리로 대체한다."""
from copy import deepcopy
from datetime import datetime
from unittest.mock import patch

import coupon_sure
import price_watch as pw
import server


NOW = datetime(2026, 12, 14, 20, tzinfo=pw.KST)
END = "2026-12-15 02:00:00"
LIMIT = "2026-12-15 01:00:00"
passed = failed = 0


def check(name, ok):
    global passed, failed
    if ok:
        passed += 1
        print(f"PASS: {name}")
    else:
        failed += 1
        print(f"FAIL: {name}")


def decisions():
    coupon = dict(name="시험 1병", discount="2000", end_at=END, coupon_id=11)

    def decide(rows, vids=("1",)):
        return server._keep_unchanged_decision(
            {"1": 2000}, {"1": rows}, vids, ["수동"], 300, NOW)[0]

    check("기준보다 1초 더 남음", decide([dict(coupon, end_at="2026-12-15 01:00:01")]))
    check("기준과 같은 시간", not decide([dict(coupon, end_at=LIMIT)]))
    check("누락 옵션", not decide([coupon], ("1", "2")))
    check("할인액 다름", not decide([dict(coupon, discount=2001)]))
    check("쿠폰 없음", not decide([]))
    check("중복 쿠폰", not decide([coupon, coupon]))
    check("만료 시각 누락", not decide([dict(coupon, end_at=None)]))
    for name in ("수동 할인", "증량판", "5천원"):
        check(f"보호 대상 {name}", not decide([dict(coupon, name=name)]))


def response(content):
    return {"success": True, "data": {"data": {"content": content}}}


class FakeAPI:
    def __init__(self):
        self.calls = []
        self.rows = {}
        self.sales = {1: 12000, 3: 36000}
        self.fail_read = False
        self.fail_cancel = None
        self.add(11, 1, 2000)
        self.add(13, 3, 6000)

    def add(self, cid, vid, discount):
        self.rows[cid] = dict(couponId=cid, promotionName=f"시험 {vid}병", discount=discount,
                              endAt=END, vendorItemId=vid)

    def get_coupons(self, status, page, size):
        self.calls.append("list")
        if self.fail_read:
            self.fail_read = False
            return {"success": False}
        return response(list(self.rows.values()))

    def get_coupon_items(self, cid, page):
        return response([self.rows[cid]])

    def get_coupon_status(self, cid):
        return response({"status": "APPLIED" if cid in self.rows else "EXPIRED"})

    def get_inventory(self, vid):
        self.calls.append(f"sale{vid}")
        return {"success": True, "data": {"salePrice": self.sales[vid]}}

    def cancel_coupon(self, cid):
        self.calls.append(f"cancel{cid}")
        if cid == self.fail_cancel:
            return {"success": False}
        del self.rows[cid]
        return {"success": True}

    def create_instant_coupon(self, vendor_item_ids, discount_amount, **kwargs):
        vid, = vendor_item_ids
        self.calls.append(f"issue{vid}")
        self.add(20 + vid, vid, discount_amount)
        return {"success": True, "coupon_id": 20 + vid, "items_added": True}


def cycle(api, enabled=True, hold=False, **settings):
    products = {f"{v}bottle": dict(vendor_item_id=v, max_price=v*12000) for v in (3, 1)}
    group = dict(name="시험", coupon_name="시험", products=products, min_margin_krw=1000, **settings)
    if enabled is not None:
        group["keep_unchanged_coupons"] = enabled
    state = pw.empty_state()
    state["coupons"]["1"] = dict(group="g", coupon_id=11, issued_at="2026-12-14T15:00:00+09:00",
                                 discount=2000, end_at=pw.iso(NOW))
    state["coupons"]["3"] = dict(group="g", coupon_id=99)
    state["coupons"]["9"] = dict(group="g", coupon_id=19)

    def update(fn):
        nonlocal state
        state = fn(deepcopy(state))

    def floor(g, pk, m):
        return {"ok": not (hold and m == 3), "be_floor": 100, "reason": "시험 보류"}

    with patch.multiple(server, load_config=lambda: {"product_groups": {"g": group}},
                        get_kst_now=lambda: NOW, load_coupon_state=lambda: deepcopy(state),
                        update_coupon_state=update, resolve_contract_id=lambda *a: 1,
                        get_competitor_freshness=lambda g: {"ok": True, "price": 11000},
                        get_be_floor_status=floor), \
            patch.object(server.CoupangAPI, "for_group", return_value=api), \
            patch.object(server.time_module, "sleep"), patch.object(server, "save_config"), \
            patch.object(server, "send_jandi_notification"), patch.object(server, "log_action") as log, \
            patch.object(coupon_sure, "attached_map", wraps=coupon_sure.attached_map) as reads, \
            patch.object(server, "_reconcile_safe", wraps=server._reconcile_safe) as reconcile, \
            server.app.test_request_context():
        results = server._apply_group_prices_core("g", silent_jandi=True).get_json()["results"]
        ctx = reconcile.call_args.args[1]
        api.reads = reads.call_count
        api.actions = [call.args[0] for call in log.call_args_list]
        api.products = products
        api.wanted = ctx["wanted"]
        api.entries = state["coupons"]
        return results


def integration():
    api = FakeAPI()
    results = cycle(api)
    check("유지 시 조회와 대조만", api.calls == ["list", "sale1", "sale3", "list"]
          and "COUPON_KEEP" in api.actions)
    check("전 옵션 유지 성공", [r.get("coupon_id") for r in results] == [11, 13]
          and all(r.get("success") and r.get("kept") for r in results))
    check("실제 만료 시각으로 교체", set(api.entries) == {"1", "3"} and all(
        e["end_at"] == "2026-12-15T02:00:00+09:00" and e["by"] == "kept_unchanged"
        for e in api.entries.values()))
    check("같은 번호는 복사, 다른 번호는 새 기록", api.entries["1"]["issued_at"] == "2026-12-14T15:00:00+09:00"
          and api.entries["3"]["coupon_id"] == 13 and api.entries["3"]["sale_at_issue"] == 36000)
    check("대조용 계획과 목표가 저장", api.wanted == {
        str(v): dict(product=f"{v}bottle", discount=2000*v, sale=12000*v, target=10000*v, multiplier=v)
        for v in (1, 3)} and all(api.products[f"{v}bottle"]["current_price"] == 10000*v for v in (1, 3)))

    original = ["list", "cancel11", "cancel13", "sale1", "issue1", "sale1", "sale3", "issue3", "sale3", "list"]
    for enabled in (False, None):
        api = FakeAPI()
        cycle(api, enabled)
        check(f"옵션 {enabled} 사전 조회 없이 기존 순서", api.reads == 1 and api.calls == original)
    api = FakeAPI()
    api.fail_read = True
    cycle(api)
    check("조회 실패 후 기존 순서", api.calls == ["list"] + original)

    for case in ("값 변경", "만료 임박", "만료 오류", "쿠폰 누락", "쿠폰 두 장"):
        api = FakeAPI()
        if case == "값 변경":
            api.rows[13]["discount"] = 5000
        elif case == "만료 임박":
            api.rows[13]["endAt"] = LIMIT
        elif case == "만료 오류":
            api.rows[13]["endAt"] = "invalid"
        elif case == "쿠폰 누락":
            del api.rows[13]
        else:
            api.add(14, 3, 6000)
        cancels = [f"cancel{cid}" for cid in api.rows]
        results = cycle(api)
        check(f"{case} 전체 재발행", api.calls == ["list", "sale1", "sale3", "list"] + cancels
              + ["issue1", "sale1", "issue3", "sale3", "list"]
              and [r.get("discount_amount") for r in results] == [2000, 6000]
              and all(r["success"] and not r.get("kept") for r in results))

    api = FakeAPI()
    api.rows[13]["endAt"] = LIMIT
    check("그룹 기준 적용", all(r.get("kept") for r in cycle(api, keep_min_remaining_minutes=299)))
    api = FakeAPI()
    results = cycle(api, hold=True)
    check("가드 보류분 제외하고 재발행", any(r.get("hold") for r in results)
          and "cancel13" in api.calls and "issue1" in api.calls and "issue3" not in api.calls)
    api = FakeAPI()
    api.sales[3] = 30000
    cycle(api)
    check("쿠폰 불필요 옵션 제외", "cancel13" in api.calls and "issue1" in api.calls and "issue3" not in api.calls)
    api = FakeAPI()
    api.fail_cancel = 11
    api.rows[13]["discount"] = 5000
    cycle(api)
    check("지연 정리 실패분 유지", api.entries["1"]["by"] == "kept"
          and "issue1" not in api.calls and "issue3" in api.calls)


if __name__ == "__main__":
    decisions()
    integration()
    print(f"결과: PASS {passed} / FAIL {failed}")
    raise SystemExit(1 if failed else 0)
