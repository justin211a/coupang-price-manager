# -*- coding: utf-8 -*-
"""쿠폰 끊기·연결을 「조회로 확인」하는 도구 (2026-12-10, 요청 #1210-9010b1)

왜 있나 (12-10 16:52 prime_spermidine_tera 실측):
  ① 옛 쿠폰 끊기 3건이 시간초과(urlopen timed out)였는데 회차가 그대로 새 쿠폰을 냈다.
  ② 새 쿠폰 2건의 상품 연결이 5번 내내 REQUESTED 였는데 「연결 성공」으로 적었다(실제 연결 0).
  ③ 실제로 붙어 있던 건 옛 쿠폰인데 coupon_state.json 엔 새 번호가 18분 동안 남았다
     → 5분 감시가 이탈을 잡으면 엉뚱한 쿠폰을 끊을 뻔했다.

그래서:
  · 끊기 = 실패·시간초과면 다시 보내고, 쿠폰 상태가 APPLIED 가 아님을 조회로 본 뒤에만 「끊김」.
  · 연결 = DONE 이거나 쿠폰의 옵션 목록에 그 옵션이 보일 때만 「연결됨」. REQUESTED 는 성공이 아니다.
  · 옵션에 실제로 붙은 쿠폰 = 활성 쿠폰 목록(이름으로 후보) → 후보마다 옵션 목록 조회.

쿠팡 조회 API (12-10 실측):
  · 쿠폰의 옵션 목록  GET /v1/vendors/{v}/coupons/{id}/items?status=APPLIED&page=0..  — 쪽 번호 0 부터
  · 쿠폰 상태         GET /v2/vendors/{v}/coupon?couponId=  — content 가 dict
  · 활성 쿠폰 목록     GET /v2/vendors/{v}/coupons?status=APPLIED&page=1..  — 쪽 번호 1 부터(page=0 은 HTTP 400)
  · 옵션 → 쿠폰 역조회 /v1/vendors/{v}/coupons/items/{vid} 는 404(없는 주소)

api 는 cancel_coupon / get_coupon_status / get_coupon_items / get_coupons 를 가진 객체(시험은 가짜).
조회 수단이 없는 가짜(get_coupon_status 없음)는 끊기 응답을 믿는다 — 옛 시험 호환.
"""
import re
import time

CANCEL_TRIES = 3            # 끊기 요청은 최대 3번(실패·시간초과면 다시)
CANCEL_RETRY_WAIT = 4       # 다시 보내기 전 4초, 8초
DEAD_POLLS = 6              # 끊긴 걸 조회로 확인: 2초 간격 6번(12초)
DEAD_WAIT = 2
LINK_POLLS = 4              # 연결 확인: 3초 간격 4번(12초)
LINK_WAIT = 3
LIST_MAX_PAGES = 10
LAST_ERROR = ""             # 마지막 조회 실패 이유(로그용 — 12-10 18:31 칼슘젤리 대조가 이유 없이 건너뜀)


def _note(what, r):
    global LAST_ERROR
    if isinstance(r, Exception):
        why = f"{type(r).__name__}: {r}"
    elif isinstance(r, dict):
        why = str(r.get('error') or r.get('data') or r)
    else:
        why = repr(r)
    LAST_ERROR = f"{what}: {why[:200]}"


def _inner(r):
    if not isinstance(r, dict) or not r.get('success'):
        return None
    d = r.get('data')
    if isinstance(d, dict) and isinstance(d.get('data'), dict):
        return d['data']
    return None


def coupon_status(api, cid):
    """쿠폰 상태 문자열(APPLIED·EXPIRED…). 못 읽으면 None."""
    fn = getattr(api, 'get_coupon_status', None)
    if not fn or not cid:
        return None
    try:
        inner = _inner(fn(cid))
    except Exception:
        return None
    c = inner.get('content') if inner else None
    if isinstance(c, list):
        c = c[0] if c else None
    return c.get('status') if isinstance(c, dict) else None


def coupon_items(api, cid):
    """쿠폰에 지금 붙은 옵션 vid(문자열) 집합. 못 읽으면 None."""
    fn = getattr(api, 'get_coupon_items', None)
    if not fn or not cid:
        return None
    vids, page = set(), 0
    while page < LIST_MAX_PAGES:
        try:
            r = fn(cid, page)
        except Exception as e:
            _note(f"쿠폰 {cid} 옵션 목록", e)
            return None
        inner = _inner(r)
        if inner is None:
            _note(f"쿠폰 {cid} 옵션 목록", r)
            return None
        for it in inner.get('content') or []:
            if isinstance(it, dict) and it.get('vendorItemId') and (it.get('status') or 'APPLIED') == 'APPLIED':
                vids.add(str(it['vendorItemId']))
        pg = inner.get('pagination') or {}
        page += 1
        if page >= int(pg.get('totalPages') or 1):
            break
    return vids


def applied_coupons(api, name_part=None, exclude=None):
    """활성 쿠폰 목록 [{coupon_id, name, discount, end_at}] (이름에 name_part 가 든 것, exclude(name) 참이면 뺌).
    못 읽으면 None."""
    out, page = [], 1
    while page <= LIST_MAX_PAGES:
        try:
            r = api.get_coupons("APPLIED", page=page, size=50)
        except Exception as e:
            _note(f"활성 쿠폰 목록 {page}쪽", e)
            return None
        inner = _inner(r)
        if inner is None:
            _note(f"활성 쿠폰 목록 {page}쪽", r)
            return None
        for c in inner.get('content') or []:
            if not isinstance(c, dict) or not c.get('couponId'):
                continue
            if (c.get('status') or 'APPLIED') != 'APPLIED':
                continue
            name = c.get('promotionName') or ''
            if name_part and name_part not in name:
                continue
            if exclude and exclude(name):
                continue
            out.append({"coupon_id": int(c['couponId']), "name": name,
                        "discount": int(float(c.get('discount') or 0)), "end_at": c.get('endAt')})
        pg = inner.get('pagination') or {}
        if page >= int(pg.get('totalPages') or 1):
            break
        page += 1
    return out


def attached_map(api, name_part, exclude=None):
    """{vid: [쿠폰 dict…]} — 이름이 맞는 활성 쿠폰마다 옵션 목록을 조회해 뒤집는다. 못 읽으면 None."""
    cands = applied_coupons(api, name_part, exclude)
    if cands is None:
        return None
    m = {}
    for c in cands:
        items = coupon_items(api, c['coupon_id'])
        if items is None:
            # 방금 끊은 쿠폰은 목록엔 잠깐 남고 옵션 조회는 안 될 수 있다 — 끊긴 게 확인되면 빼고 계속
            st = coupon_status(api, c['coupon_id'])
            if st and st != 'APPLIED':
                continue
            return None
        for vid in items:
            m.setdefault(vid, []).append(c)
    return m


def attached_for(api, vid, name_part, exclude=None):
    """이 옵션에 실제로 붙은 우리 쿠폰 목록. 못 읽으면 None."""
    m = attached_map(api, name_part, exclude)
    return None if m is None else m.get(str(vid), [])


def _can_query(api):
    return getattr(api, 'get_coupon_status', None) is not None


def wait_dead(api, cids, sleep=None, polls=DEAD_POLLS, wait=DEAD_WAIT):
    """상태가 APPLIED 가 아니게 될 때까지 본다. 아직 살아 있는(또는 못 읽은) 번호 목록을 돌려준다."""
    sleep = sleep or time.sleep
    left = [c for c in cids if c]
    if not _can_query(api):
        return []
    for i in range(polls):
        left = [c for c in left if coupon_status(api, c) in (None, 'APPLIED')]
        if not left:
            return []
        if i < polls - 1:
            sleep(wait)
    return left


def cancel_sure(api, cid, sleep=None, tries=CANCEL_TRIES):
    """끊고 끊긴 걸 조회로 확인한다. 실패·시간초과면 다시 보낸다(이미 끊긴 게 보이면 그만). 반환 (ok, err)."""
    sleep = sleep or time.sleep
    if not cid:
        return False, "쿠폰 번호 없음"
    err = ""
    for i in range(tries):
        try:
            r = api.cancel_coupon(cid)
        except Exception as e:
            r = {"success": False, "error": str(e)}
        if r.get('success'):
            if not wait_dead(api, [cid], sleep):
                return True, ""
            err = "끊기 요청은 들어갔는데 쿠폰이 아직 APPLIED"
        else:
            err = str(r.get('error') or r.get('body') or '끊기 실패')
            st = coupon_status(api, cid)
            if st is not None and st != 'APPLIED':     # 시간초과였지만 실제로는 끊긴 경우
                return True, ""
        if i < tries - 1:
            sleep(CANCEL_RETRY_WAIT * (i + 1))
    return False, err


def cancel_many_sure(api, cids, sleep=None, gap=1.0):
    """여러 쿠폰을 끊는다(요청 사이 gap 초 — 같은 쿠폰 API 에 몰아치지 않게) → 한꺼번에 끊김 확인 →
    안 끊긴 것만 cancel_sure 로 다시. 반환 {cid: (ok, err)}."""
    sleep = sleep or time.sleep
    res, sent = {}, []
    for n, cid in enumerate(cids):
        if n:
            sleep(gap)
        try:
            r = api.cancel_coupon(cid)
        except Exception as e:
            r = {"success": False, "error": str(e)}
        if r.get('success'):
            sent.append(cid)
        else:
            res[cid] = (False, str(r.get('error') or '끊기 실패'))
    alive = set(wait_dead(api, sent, sleep)) if sent else set()
    for cid in sent:
        if cid not in alive:
            res[cid] = (True, "")
    for cid in list(cids):
        if cid in res and res[cid][0]:
            continue
        res[cid] = cancel_sure(api, cid, sleep, tries=CANCEL_TRIES - 1)
    return res


def linked(api, cid, vids, sleep=None, polls=LINK_POLLS, wait=LINK_WAIT):
    """옵션들이 쿠폰에 실제로 붙었나 — 옵션 목록 조회로 확인. True / False / None(조회 수단 없음·끝까지 못 읽음)."""
    if getattr(api, 'get_coupon_items', None) is None:
        return None
    sleep = sleep or time.sleep
    want = {str(v) for v in vids}
    got_any = False
    for i in range(polls):
        items = coupon_items(api, cid)
        if items is not None:
            got_any = True
            if want <= items:
                return True
        if i < polls - 1:
            sleep(wait)
    return False if got_any else None


def multiplier_in(name):
    m = re.search(r'(\d+)\s*병', name or '')
    return int(m.group(1)) if m else None


FIXED_KEYWORDS = ('2천원', '3천원', '5천원', '1만원')
PROTECTED_KEYWORDS = ('증량판', '증량')


def untouchable(name, patterns=None):
    """끊으면 안 되는 쿠폰(증량판·수동관리 특가 패턴·고정 범용 쿠폰) — cleanup_group_coupons 와 같은 기준."""
    name = name or ''
    if any(k in name for k in PROTECTED_KEYWORDS) or any(k in name for k in FIXED_KEYWORDS):
        return True
    return any(p and p in name for p in (patterns or []))
