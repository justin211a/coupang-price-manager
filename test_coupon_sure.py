# -*- coding: utf-8 -*-
"""쿠폰 끊기·연결을 조회로 확인하는지 시험 (2026-12-10 16:52 prime_spermidine_tera 빈틈, 요청 #1210-9010b1)
쿠팡·GCS·슬랙 호출 없음 — CoupangAPI._request 를 가짜 쿠팡(쿠폰 상태·붙은 옵션·시간초과 각본)으로 바꾼다.
실행: PYTHONUTF8=1 python test_coupon_sure.py"""
import os
import sys
import re
import copy
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import server
import price_watch as pw
import coupon_sure as cs

server.HAS_GCS = False
server._COUPON_STATE_LOCAL = os.path.join(tempfile.mkdtemp(), 'coupon_state.json')
SLEPT = []
time.sleep = lambda s: SLEPT.append(s)      # 기다림은 기록만

passed = failed = 0


def check(name, ok, detail=None):
    global passed, failed
    if ok:
        passed += 1
        print(f"  PASS: {name}")
    else:
        failed += 1
        print(f"  FAIL: {name} {detail if detail is not None else ''}")


TIMEOUT = {"success": False, "error": "<urlopen error timed out>"}


def ok(content):
    return {"success": True, "data": {"code": 200, "data": content}}


class FakeCoupang:
    """쿠팡 쿠폰 세계: cid → {status, items, discount, name}."""

    def __init__(self):
        self.coupons = {}
        self.reqs = {}
        self.next_cid = 5000
        self.next_rid = 1
        self.cancel_script = {}     # cid → ['timeout', 'ok', ...] (없으면 ok)
        self.add_mode = 'DONE'      # 'DONE' | 'REQUESTED'(끝까지 처리 중)
        self.cancels = []
        self.created = []
        self.list_fail = 0         # 활성 쿠폰 목록이 앞으로 N번 실패
        self.items_fail = set()    # 옵션 목록 조회가 실패하는 쿠폰
        self.ghost = set()         # 끊겼는데 목록엔 아직 APPLIED 로 보이는 쿠폰

    def add(self, cid, name, discount, vids, status='APPLIED'):
        self.coupons[cid] = {"status": status, "items": {str(v) for v in vids}, "discount": discount, "name": name}

    def holder(self, vid):
        return [c for c, x in self.coupons.items() if x["status"] == 'APPLIED' and str(vid) in x["items"]]

    def route(self, method, path, query="", data=None):
        q = dict(kv.split('=', 1) for kv in query.split('&') if '=' in kv) if query else {}
        m = re.search(r'/requested/(\w+)$', path)
        if method == 'GET' and m:
            kind = self.reqs[m.group(1)]
            if kind[0] == 'create':
                return ok({"content": {"status": "DONE", "couponId": kind[1]}})
            cid, vids = kind[1], kind[2]
            if self.add_mode == 'REQUESTED':
                return ok({"content": {"status": "REQUESTED", "succeeded": 0, "failedVendorItems": []}})
            failed_items = []
            for v in vids:
                other = [c for c in self.holder(v) if c != cid]
                if other:
                    failed_items.append({"vendorItemId": v, "reason": f"[CIR08] already in another coupon ({other[0]})."})
                else:
                    self.coupons[cid]["items"].add(str(v))
            if failed_items:
                return ok({"content": {"status": "FAIL", "succeeded": 0, "failedVendorItems": failed_items}})
            return ok({"content": {"status": "DONE", "succeeded": len(vids), "failedVendorItems": []}})
        if method == 'POST' and path.endswith('/coupon'):
            cid = self.next_cid
            self.next_cid += 1
            self.add(cid, data["name"], data["discount"], [])
            self.created.append({"cid": cid, "vids": data["vendorItemIds"], "discount": data["discount"]})
            rid = f"r{self.next_rid}"
            self.next_rid += 1
            self.reqs[rid] = ('create', cid)
            return ok({"content": {"requestedId": rid}})
        m = re.search(r'/coupons/(\d+)/items$', path)
        if m and method == 'POST':
            rid = f"r{self.next_rid}"
            self.next_rid += 1
            self.reqs[rid] = ('add', int(m.group(1)), data["vendorItems"])
            return ok({"content": {"requestedId": rid}})
        if m and method == 'GET':
            if int(m.group(1)) in self.items_fail:
                return {"success": False, "error": "HTTP 400 쿠폰 없음"}
            c = self.coupons.get(int(m.group(1)))
            items = sorted(c["items"]) if c and c["status"] == 'APPLIED' else []
            return ok({"content": [{"vendorItemId": int(v), "status": "APPLIED"} for v in items],
                       "pagination": {"currentPage": 0, "totalPages": 1}})
        m = re.search(r'/coupons/(\d+)$', path)
        if m and method == 'PUT':
            cid = int(m.group(1))
            self.cancels.append(cid)
            step = (self.cancel_script.get(cid) or ['ok']).pop(0) if self.cancel_script.get(cid) else 'ok'
            if step == 'timeout':
                return dict(TIMEOUT)
            if cid in self.coupons:
                self.coupons[cid]["status"] = 'EXPIRED'
            return ok({"content": {"requestedId": "x"}})
        if method == 'GET' and path.endswith('/coupon'):
            c = self.coupons.get(int(q.get('couponId', 0)))
            return ok({"content": {"couponId": int(q['couponId']), "status": c["status"] if c else "EXPIRED"}})
        if method == 'GET' and path.endswith('/coupons'):
            if q.get('page') == '0':
                return {"success": False, "error": "HTTP 400"}
            if self.list_fail > 0:
                self.list_fail -= 1
                return {"success": False, "error": "<urlopen error timed out>"}
            rows = [{"couponId": c, "promotionName": x["name"], "status": x["status"], "discount": float(x["discount"]),
                     "endAt": "2026-12-10 22:00:00"} for c, x in self.coupons.items() if x["status"] == 'APPLIED' or c in self.ghost]
            return ok({"content": rows, "pagination": {"currentPage": 1, "totalPages": 1}})
        raise AssertionError(f"모르는 호출 {method} {path} {query}")


class TestAPI(server.CoupangAPI):
    def __init__(self, world):
        self.world = world
        self.account = 'tera'
        self.vendor_id = 'V1'
        self.base_url = ''

    def _request(self, method, path, query="", data=None):
        return self.world.route(method, path, query, data)


A, B = "95985411728", "96066893075"
NAME = "프라임 스페르미딘"

# ────────────────────────────────────────────────────────────────
print("\n[1] 끊기 시간초과 → 재시도 성공")
w = FakeCoupang()
w.add(101, f"{NAME} 1병 45,100원", 45100, [A])
w.cancel_script[101] = ['timeout', 'ok']
api = TestAPI(w)
r = server.cleanup_group_coupons(api, "프라임 스페르미딘(테라)", NAME, ['2천원'], [])
check("두 번째 끊기로 끊김", w.coupons[101]["status"] == 'EXPIRED' and w.cancels.count(101) == 2, w.cancels)
check("끊긴 목록에 들어감·실패 목록 비어 있음",
      [c['coupon_id'] for c in r.get('cancelled', [])] == [101] and not r.get('failed'), r)

# ────────────────────────────────────────────────────────────────
print("\n[2] 끊기 시간초과 끝까지 실패 → 새 쿠폰 안 냄·옛 번호 유지")
w = FakeCoupang()
w.add(101, f"{NAME} 1병 45,100원", 45100, [A])
w.add(102, f"{NAME} 2병 92,100원", 92100, [B])
w.cancel_script[101] = ['timeout'] * 10
api = TestAPI(w)
GROUP = {"name": "프라임 스페르미딘(테라)", "account": "tera", "enabled": True, "coupon_name": NAME,
         "discount_hours": 4, "price_gap": 1000,
         "products": {"1bottle": {"vendor_item_id": int(A), "current_price": 29900, "original_price": 75000,
                                  "min_price": 1000, "max_price": 30000, "name": "1병"},
                      "2bottle": {"vendor_item_id": int(B), "current_price": 57900, "original_price": 150000,
                                  "min_price": 1000, "max_price": 58000, "name": "2병"}}}
CFG = {"product_groups": {"prime_spermidine_tera": GROUP}, "api": {"base_url": ""}}
st = pw.empty_state()
st["coupons"][A] = {"group": "prime_spermidine_tera", "product": "1bottle", "coupon_id": 101, "discount": 45100,
                    "sale_at_issue": 75000, "target": 29900, "issued_at": pw.iso(server.get_kst_now()),
                    "end_at": pw.iso(server.get_kst_now() + server.timedelta(hours=3))}
server.update_coupon_state(lambda s: copy.deepcopy(st))
INV = {A: 75000, B: 150000}


def fake_inventory(vid):
    return {"success": True, "data": {"data": {"salePrice": INV[str(vid)]}}}


api.get_inventory = fake_inventory
patches = {
    "load_config": lambda: copy.deepcopy(CFG),
    "save_config": lambda c, preserve_policy=False: True,
    "log_action": lambda *a, **k: None,
    "send_jandi_notification": lambda *a, **k: None,
    "get_competitor_freshness": lambda g: {"ok": False, "reason": "시험 동결", "price": 0},
    "get_be_floor_status": lambda g, pk, m: {"ok": True, "be_floor": 100, "reason": ""},
    "resolve_contract_id": lambda c, g: 1,
}
orig = {k: getattr(server, k) for k in patches}
orig_for_group = server.CoupangAPI.for_group
for k, v in patches.items():
    setattr(server, k, v)
server.CoupangAPI.for_group = staticmethod(lambda c, g: api)
try:
    with server.app.test_request_context():
        server._apply_group_prices_core("prime_spermidine_tera")
finally:
    for k, v in orig.items():
        setattr(server, k, v)
    server.CoupangAPI.for_group = orig_for_group
new_for_a = [c for c in w.created if int(A) in c["vids"]]
s = server.load_coupon_state()
check("1병(끊기 실패)에는 새 쿠폰을 안 냄", not new_for_a, w.created)
check("1병 기록 = 옛 번호 101 그대로", (s["coupons"].get(A) or {}).get("coupon_id") == 101, s["coupons"].get(A))
check("2병(끊기 성공)은 새 쿠폰이 붙고 기록도 새 번호",
      w.holder(B) and (s["coupons"].get(B) or {}).get("coupon_id") == w.holder(B)[0], (w.holder(B), s["coupons"].get(B)))

# ────────────────────────────────────────────────────────────────
print("\n[3] 연결 REQUESTED 로 끝남 → 성공으로 안 적음")
w = FakeCoupang()
w.add_mode = 'REQUESTED'
api = TestAPI(w)
r = api.create_instant_coupon([int(A)], 45100, 1, hours=4, title=f"{NAME} 1병 45,100원")
check("items_added 가 참이 아님", not r.get('items_added'), r.get('items_added'))
check("실제로도 안 붙음", w.holder(A) == [], w.holder(A))

print("\n[3b] DONE 이 아니어도 옵션 목록에 보이면 연결로 본다")
w = FakeCoupang()
w.add_mode = 'REQUESTED'
api = TestAPI(w)
orig_add = server.CoupangAPI.add_coupon_items


def add_then_attach(self, cid, vids):
    r = orig_add(self, cid, vids)
    for v in (vids if isinstance(vids, list) else [vids]):
        self.world.coupons[int(cid)]["items"].add(str(v))   # 처리 중이었다가 뒤늦게 붙음
    return r


TestAPI.add_coupon_items = add_then_attach
r = api.create_instant_coupon([int(A)], 45100, 1, hours=4, title=f"{NAME} 1병 45,100원")
del TestAPI.add_coupon_items
check("옵션 목록 조회로 연결 확인", r.get('items_added') is True, r)

# ────────────────────────────────────────────────────────────────
print("\n[4] 기록과 실제 쿠폰이 다를 때 이탈 → 실제 쿠폰을 끊음")
w = FakeCoupang()
w.add(101, f"{NAME} 1병 45,100원", 45100, [A])     # 실제로 붙은 것
w.add(555, f"{NAME} 1병 45,100원", 45100, [])      # 기록에 남은 것(연결 0)
api = TestAPI(w)
cfg4 = {"product_groups": {"prime_spermidine_tera": copy.deepcopy(GROUP)}}


class Deps:
    def __init__(self):
        self.notes, self.slept = [], 0

    def now(self): return server.get_kst_now()
    def api_for(self, g): return api
    def sleep(self, s): self.slept += s
    def reissue_guard(self, gk, pk, p, target, sale): return (True, "")
    def contract_for(self, g): return 1


st4 = pw.empty_state()
st4["coupons"][A] = {"group": "prime_spermidine_tera", "product": "1bottle", "coupon_id": 555, "discount": 45100,
                     "sale_at_issue": 75000, "target": 29900}
row = {"group": "prime_spermidine_tera", "product": "1bottle", "vid": A, "target": 29900, "sale": 60000,
       "effective": 14900, "coupon": 45100, "name": "1병"}
out = pw.fix_option(Deps(), cfg4, row, st4, server.get_kst_now())
check("기록(555)이 아니라 실제 쿠폰 101 을 먼저 끊음", w.cancels[:1] == [101] and 555 not in w.cancels, w.cancels)
check("끊긴 걸 확인한 뒤 새 쿠폰(30,100원)을 냄",
      out.get("reissued") and w.created and w.created[-1]["discount"] == 30100, (out, w.created))
check("새 기록 = 실제로 붙은 새 쿠폰", out.get("new_entry") and w.holder(A) == [out["new_entry"]["coupon_id"]],
      (out.get("new_entry"), w.holder(A)))

print("\n[4b] 실제 쿠폰 끊기가 끝까지 실패 → 새로 안 냄·알림")
w = FakeCoupang()
w.add(101, f"{NAME} 1병 45,100원", 45100, [A])
w.cancel_script[101] = ['timeout'] * 10
api = TestAPI(w)
out = pw.fix_option(Deps(), cfg4, row, st4, server.get_kst_now())
check("새 쿠폰 안 냄", not w.created and not out.get("reissued"), w.created)
check("끊기 실패 알림", out.get("alert") and "끊기 실패" in out["alert"][0], out.get("alert"))

# ────────────────────────────────────────────────────────────────
print("\n[5] 회차 끝 대조에서 어긋남 → 기록을 실제로 고침")
w = FakeCoupang()
w.add(101, f"{NAME} 1병 45,100원", 45100, [A])     # 실제
api = TestAPI(w)
ctx = {"entries": {A: server._issue_entry("prime_spermidine_tera", GROUP, "1bottle", 5999, 45100, 75000, 29900, 4)},
       "wanted": {A: {"product": "1bottle", "discount": 45100, "sale": 75000, "target": 29900, "multiplier": 1}},
       "cleaned": True, "alerts": [], "sale_seen": {}, "link_alerts": []}
rep = server._reconcile_group("prime_spermidine_tera", GROUP, api, ctx, 1)
check("기록이 실제 쿠폰 101 로 바뀜", ctx["entries"][A]["coupon_id"] == 101, ctx["entries"][A])
check("어긋남 1건 보고", rep.get("fixed") == 1, rep)

print("\n[5b] 있어야 할 쿠폰이 안 붙음 → 한 번 더 냄")
w = FakeCoupang()
api = TestAPI(w)
ctx = {"entries": {}, "cleaned": True, "alerts": [], "sale_seen": {}, "link_alerts": [],
       "wanted": {B: {"product": "2bottle", "discount": 92100, "sale": 150000, "target": 57900, "multiplier": 2}}}
rep = server._reconcile_group("prime_spermidine_tera", GROUP, api, ctx, 1)
check("다시 내서 붙음·기록됨", w.holder(B) and ctx["entries"][B]["coupon_id"] == w.holder(B)[0], (w.holder(B), ctx["entries"]))

print("\n[5c] 다시 내기도 실패 → 알림 한 줄")
w = FakeCoupang()
w.add_mode = 'REQUESTED'
api = TestAPI(w)
ctx = {"entries": {}, "cleaned": True, "alerts": [], "sale_seen": {}, "link_alerts": [],
       "wanted": {B: {"product": "2bottle", "discount": 92100, "sale": 150000, "target": 57900, "multiplier": 2}}}
rep = server._reconcile_group("prime_spermidine_tera", GROUP, api, ctx, 1)
check("알림 한 줄·기록 없음", len(ctx["link_alerts"]) == 1 and B not in ctx["entries"], (ctx["link_alerts"], ctx["entries"]))
check("붙지 않은 새 쿠폰은 끊어 둠", all(w.coupons[c["cid"]]["status"] == 'EXPIRED' for c in w.created), w.coupons)

print("\n[6] 조회 도구: 목록 쪽 번호 1 부터·옵션 목록 0 부터")
w = FakeCoupang()
w.add(101, f"{NAME} 1병 45,100원", 45100, [A])
w.add(201, "다른 제품 1병 1,000원", 1000, [B])
api = TestAPI(w)
m = cs.attached_map(api, NAME)
check("이름 맞는 쿠폰만 뒤집음", m == {A: [m[A][0]]} and m[A][0]["coupon_id"] == 101, m)

print("\n[7] 대조 조회가 한 번 실패 → 3초 뒤 다시 해서 대조함")
w = FakeCoupang()
w.add(101, f"{NAME} 1병 45,100원", 45100, [A])
w.list_fail = 1
api = TestAPI(w)
ctx = {"entries": {A: server._issue_entry("prime_spermidine_tera", GROUP, "1bottle", 5999, 45100, 75000, 29900, 4)},
       "wanted": {}, "cleaned": True, "alerts": [], "sale_seen": {}, "link_alerts": []}
rep = server._reconcile_group("prime_spermidine_tera", GROUP, api, ctx, 1)
check("다시 조회해서 기록을 101 로 고침", not rep.get("error") and ctx["entries"][A]["coupon_id"] == 101, rep)
check("실패 이유가 남음", "timed out" in cs.LAST_ERROR, cs.LAST_ERROR)

print("\n[7b] 방금 끊긴 쿠폰이 목록에 남아 옵션 조회가 안 됨 → 빼고 계속")
w = FakeCoupang()
w.add(101, f"{NAME} 1병 45,100원", 45100, [A])
w.add(102, f"{NAME} 2병 92,100원", 92100, [B], status='EXPIRED')
w.ghost.add(102)
w.items_fail.add(102)
api = TestAPI(w)
m = cs.attached_map(api, NAME)
check("끊긴 102 는 빼고 101 만", m is not None and list(m) == [A], m)
w.coupons[102]["status"] = 'APPLIED'
check("살아 있는 쿠폰 조회 실패면 None(모르면 손대지 않음)", cs.attached_map(api, NAME) is None)

print(f"\n결과: {passed} 통과 / {failed} 실패")
sys.exit(1 if failed else 0)
