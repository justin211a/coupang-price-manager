# -*- coding: utf-8 -*-
"""가격 사고 차단 장치 — 「판매가 − 우리 쿠폰」 5분 감시 (2026-12-10, 대표 「앞으로 이런 사고가 발생하지 않아야해」)

왜 있나 (12/7 실사고):
  칼슘젤리 1개입(ARTA vid 96042473849) 판매가 18,900 + 4시간 고정액 쿠폰 9,000 = 9,900 목표였다.
  쿠폰이 걸린 사이에 쿠팡 「자동가격조정」(AP)이 판매가를 12,390 으로 내렸고 쿠폰 9,000 은 그대로라
  3,390원에 238건이 팔렸다. 엔진은 판매가를 「4시간에 한 번, 쿠폰을 낼 때만」 읽어서 아무도 몰랐다.
  11/30 에도 같은 일(18,900 → 12,390, 쿠폰 8,000 → 4,390원 4건)이 있었다.

무엇을 하나:
  5분마다 켜진 그룹의 모든 옵션에서 판매가를 읽어 「판매가 − 지금 붙어 있는 우리 쿠폰」을 계산한다.
  목표가(config current_price)보다 3% 넘게 낮으면 10초 뒤 다시 읽어 확정하고,
  그 옵션 쿠폰만 끊은 뒤 새 판매가 기준으로 같은 목표가 쿠폰을 다시 낸다(실패하면 쿠폰 없이 둔다).
  목표가·판매가·하한 값은 절대 바꾸지 않는다 — 할 수 있는 일은 「쿠폰 끊고 같은 목표가로 다시 내기」와 「알림」뿐.

쿠폰 → 옵션 역조회 API 가 없어서(tds-portal py/coupon_gap_guard 머리말) 엔진이 쿠폰을 낼 때
GCS coupon_state.json 에 vid·쿠폰 번호·할인액·낼 때의 판매가·끝나는 시각을 적어 둔다.

이 파일은 판정·조치 순수 로직만 담는다(쿠팡·GCS·슬랙은 deps 로 주입 — 시험이 각본으로 바꾼다).
"""
from datetime import datetime, timedelta, timezone

import coupon_sure

KST = timezone(timedelta(hours=9))

DEVIATION_RATIO = 0.03          # 목표가보다 3% 넘게 낮으면 이탈
CONFIRM_DELAY_SEC = 10          # 이탈 후보는 10초 뒤 다시 읽어 확정
MAX_ACTIONS_PER_RUN = 3         # 한 회차에 이보다 많이 걸리면 조치하지 않고 알림만(조회 오류 의심)
ACTION_WINDOW_MIN = 30          # 같은 옵션 조치는 30분에
ACTION_LIMIT = 2                #   2번까지
UNREAD_ALERT_MIN = 30           # 판매가를 30분 넘게 못 읽으면 알림
BUSY_STALE_MIN = 15             # 그룹 「발행 중」 표시가 이보다 오래되면 죽은 표시로 본다

SPIKE_MIN_ORDERS = 10           # 판매 급증: 최근 1시간 10건 이상이면서
SPIKE_RATIO = 10                #   최근 14일 시간당 평균의 10배 이상
SPIKE_BASELINE_DAYS = 14
LOW_PAID_ORDERS = 2             # 잠금 하한 아래로 낸 주문이 이만큼이면 바로 확인·조치
SALES_ALERT_DEDUP_MIN = 60


# ──────────────────────────── 작은 도구 ────────────────────────────

def iso(dt):
    return dt.astimezone(KST).isoformat(timespec='seconds')


def parse_iso(s):
    if not s:
        return None
    try:
        d = datetime.fromisoformat(str(s))
        if d.tzinfo is None:
            d = d.replace(tzinfo=KST)
        return d
    except Exception:
        return None


def multiplier_of(pk, product):
    if isinstance(product, dict) and product.get('multiplier'):
        return int(product['multiplier'])
    import re
    m = re.search(r'(\d+)', str(pk))
    return int(m.group(1)) if m else 1


def parse_sale_price(inventory):
    """get_inventory 응답 → 판매가(int) 또는 None. server._apply_group_prices_core 와 같은 파싱."""
    if not isinstance(inventory, dict) or not inventory.get('success'):
        return None
    d = inventory.get('data', {})
    if not isinstance(d, dict):
        return None
    v = d.get('salePrice')
    if not v:
        items = d.get('data', [])
        if isinstance(items, list) and items:
            v = items[0].get('salePrice') if isinstance(items[0], dict) else None
        elif isinstance(items, dict):
            v = items.get('salePrice')
    try:
        v = int(v)
    except (TypeError, ValueError):
        return None
    return v if v > 0 else None


def read_sale(api, vid):
    try:
        return parse_sale_price(api.get_inventory(vid))
    except Exception:
        return None


def coupon_title(group, multiplier, discount):
    name = group.get('coupon_name', f"{group.get('name', '')} 할인쿠폰")
    return f"{name} {multiplier}병 {int(discount):,}원"


def empty_state():
    return {"coupons": {}, "busy": {}, "unread": {}, "actions": {}, "sale_seen": {},
            "own_price_change": {}, "alerts": {}}


def norm_state(s):
    base = empty_state()
    if isinstance(s, dict):
        for k in base:
            if isinstance(s.get(k), dict):
                base[k] = s[k]
    return base


def active_coupon(state, vid, now):
    """vid 에 지금 붙어 있는 우리 쿠폰 기록(만료 전) 또는 None."""
    c = state["coupons"].get(str(vid))
    if not isinstance(c, dict):
        return None
    end = parse_iso(c.get('end_at'))
    if end and end <= now:
        return None
    return c


def group_busy(state, group_key, now, mem_busy=None):
    if mem_busy and group_key in mem_busy:
        return True
    t = parse_iso(state["busy"].get(group_key))
    return bool(t and (now - t) < timedelta(minutes=BUSY_STALE_MIN))


def recent_actions(state, vid, now):
    out = []
    for t in state["actions"].get(str(vid), []) or []:
        d = parse_iso(t)
        if d and (now - d) < timedelta(minutes=ACTION_WINDOW_MIN):
            out.append(t)
    return out


def won(v):
    try:
        return f"{int(v):,}"
    except Exception:
        return str(v)


# ──────────────────────────── 판정 ────────────────────────────

def judge(sale, coupon, target, floor):
    """한 옵션 판정 → (verdict, effective).
    verdict: 'ok' | 'deviation'(쿠폰 이중 할인) | 'below_floor_no_coupon'(쿠폰 없이 하한 아래) | 'unread' | 'no_target'"""
    if not sale:
        return 'unread', None
    if not target:
        return 'no_target', None
    disc = int(coupon.get('discount') or 0) if coupon else 0
    eff = sale - disc
    if disc > 0 and eff < target * (1 - DEVIATION_RATIO):
        return 'deviation', eff
    if disc <= 0 and floor and sale < floor:
        return 'below_floor_no_coupon', eff
    return 'ok', eff


def iter_options(config, only_vids=None):
    for gk, g in (config.get('product_groups') or {}).items():
        if not isinstance(g, dict) or not g.get('enabled', True):
            continue
        for pk, p in (g.get('products') or {}).items():
            if not isinstance(p, dict) or not p.get('vendor_item_id'):
                continue
            if only_vids is not None and str(p['vendor_item_id']) not in only_vids:
                continue
            yield gk, g, pk, p


# ──────────────────────────── 5분 감시 ────────────────────────────

def run_price_watch(deps, dry=False, only_vids=None, reason='5분 감시'):
    """한 회차. deps 는 load_config/api_for/load_state/update_state/notify/now/sleep/lock_floor/
    reissue_guard/contract_for/mem_busy 를 가진다. 판정표 dict 를 돌려준다."""
    now = deps.now()
    config = deps.load_config() or {}
    state = norm_state(deps.load_state())
    mem_busy = getattr(deps, 'mem_busy', None) or set()
    only = {str(v) for v in only_vids} if only_vids else None

    rows, apis = [], {}
    unread_seen, read_ok = {}, set()

    def api_of(g):
        k = g.get('account') or 'nova'
        if k not in apis:
            apis[k] = deps.api_for(g)
        return apis[k]

    for gk, g, pk, p in iter_options(config, only):
        vid = str(p['vendor_item_id'])
        row = {"group": gk, "product": pk, "vid": vid, "name": p.get('name') or f"{g.get('name', gk)} {pk}",
               "target": p.get('current_price'), "floor": deps.lock_floor(gk, pk, p)}
        if group_busy(state, gk, now, mem_busy):
            row.update(verdict='skip_busy')
            rows.append(row)
            continue
        try:
            api = api_of(g)
        except Exception as e:
            row.update(verdict='unread', error=f"계정 오류: {e}")
            rows.append(row)
            continue
        sale = read_sale(api, vid)
        coupon = active_coupon(state, vid, now)
        verdict, eff = judge(sale, coupon, row["target"], row["floor"])
        row.update(sale=sale, coupon=(coupon or {}).get('discount', 0) if coupon else 0,
                   coupon_id=(coupon or {}).get('coupon_id'), effective=eff, verdict=verdict,
                   has_state=bool(coupon))
        if verdict == 'unread':
            unread_seen[vid] = row
        else:
            read_ok.add(vid)
        rows.append(row)

    # 10초 뒤 다시 읽어 확정
    cands = [r for r in rows if r['verdict'] in ('deviation', 'below_floor_no_coupon')]
    if cands:
        deps.sleep(CONFIRM_DELAY_SEC)
        for r in cands:
            g = config['product_groups'][r['group']]
            sale2 = read_sale(api_of(g), r['vid'])
            coupon = active_coupon(state, r['vid'], now)
            v2, eff2 = judge(sale2, coupon, r['target'], r['floor'])
            r['sale2'] = sale2
            if v2 != r['verdict']:
                r['verdict'] = 'ok_on_recheck' if v2 in ('ok',) else ('unread' if v2 == 'unread' else v2)
            else:
                r['sale'], r['effective'] = sale2, eff2
    devs = [r for r in rows if r['verdict'] == 'deviation']
    lows = [r for r in rows if r['verdict'] == 'below_floor_no_coupon']

    alerts, actions_done = [], []
    too_many = len(devs) > MAX_ACTIONS_PER_RUN

    if devs and too_many:
        for r in devs:
            r['action'] = 'alert_only_too_many'
        alerts.append((f"🚨 쿠팡 가격 이탈 {len(devs)}건 — 조회 오류 의심, 쿠폰은 안 끊었습니다",
                       "\n".join(f"{r['name']}: 판매가 {won(r['sale'])} − 쿠폰 {won(r['coupon'])} = "
                                 f"{won(r['effective'])}원 (목표 {won(r['target'])})" for r in devs[:6])
                       + "\n한 회차 3개 초과라 자동 조치를 멈췄습니다. WING 가격관리를 직접 확인해 주세요."))
    elif devs:
        for r in devs:
            if len(recent_actions(state, r['vid'], now)) >= ACTION_LIMIT:
                r['action'] = 'rate_limited'
                alerts.append((f"🚨 {r['name']} 가격 이탈 반복 — 30분에 2번 넘어 자동 조치 멈춤",
                               f"판매가 {won(r['sale'])} − 쿠폰 {won(r['coupon'])} = {won(r['effective'])}원 (목표 {won(r['target'])})\n"
                               f"쿠폰이 계속 다시 깨집니다. 자동가격조정·판매가를 직접 확인해 주세요."))
                continue
            if dry:
                r['action'] = 'dry'
                continue
            res = fix_option(deps, config, r, state, now)
            actions_done.append((r, res))
            alerts.append(res['alert'])

    for r in lows:
        r['action'] = 'alert_only'
        if dry:
            continue
        key = f"low:{r['vid']}"
        last = parse_iso(state['alerts'].get(key))
        if last and (now - last) < timedelta(minutes=SALES_ALERT_DEDUP_MIN):
            continue
        state['alerts'][key] = iso(now)
        alerts.append((f"⚠️ {r['name']} 판매가가 잠금 하한 아래",
                       f"쿠폰 없이 판매가 {won(r['sale'])}원 < 하한 {won(r['floor'])}원. 판매가는 바꾸지 않았습니다 — 직접 확인해 주세요."))

    # 판매가를 30분 넘게 못 읽은 옵션
    unread_alerts = []
    for vid, r in unread_seen.items():
        first = parse_iso((state['unread'].get(vid) or {}).get('since')) or now
        alerted = (state['unread'].get(vid) or {}).get('alerted')
        if (now - first) >= timedelta(minutes=UNREAD_ALERT_MIN) and not alerted:
            unread_alerts.append(r)
            r['unread_alert'] = True
    if unread_alerts and not dry:
        alerts.append((f"⚠️ 쿠팡 판매가를 30분 넘게 못 읽는 옵션 {len(unread_alerts)}개",
                       "\n".join(f"{r['name']} (vid {r['vid']})" for r in unread_alerts[:6])
                       + "\n이 옵션은 가격 감시가 멈춰 있습니다."))

    if not dry:
        def _mut(s):
            s = norm_state(s)
            for vid, r in unread_seen.items():
                cur = s['unread'].get(vid) or {}
                s['unread'][vid] = {"since": cur.get('since') or iso(now),
                                    "alerted": bool(cur.get('alerted') or r.get('unread_alert'))}
            for vid in read_ok:
                s['unread'].pop(vid, None)
            for r, res in actions_done:
                s['actions'][r['vid']] = recent_actions(s, r['vid'], now) + [iso(now)]
                if res.get('new_entry'):
                    s['coupons'][r['vid']] = res['new_entry']
                elif res.get('cancelled'):
                    s['coupons'].pop(r['vid'], None)
            for k, v in state['alerts'].items():
                s['alerts'][k] = v
            # 오래된 알림 표시 정리
            for k in list(s['alerts']):
                d = parse_iso(s['alerts'][k])
                if not d or (now - d) > timedelta(days=2):
                    s['alerts'].pop(k, None)
            return s
        deps.update_state(_mut)
        for title, body in alerts:
            deps.notify(title, body)

    summary = {
        "checked_at": iso(now), "reason": reason, "dry": bool(dry),
        "options": len(rows),
        "read": sum(1 for r in rows if r.get('sale')),
        "with_coupon_state": sum(1 for r in rows if r.get('has_state')),
        "deviation": len(devs), "below_floor_no_coupon": len(lows),
        "unread": sum(1 for r in rows if r['verdict'] == 'unread'),
        "skip_busy": sum(1 for r in rows if r['verdict'] == 'skip_busy'),
        "ok_on_recheck": sum(1 for r in rows if r['verdict'] == 'ok_on_recheck'),
        "too_many": too_many,
        "actions": [{"vid": r['vid'], "name": r['name'], **{k: v for k, v in res.items() if k != 'alert'}}
                    for r, res in actions_done],
        "alerts": [t for t, _ in alerts] if not dry else [],
    }
    return {"summary": summary, "rows": rows}


def fix_option(deps, config, r, state, now):
    """이탈 확정 옵션 조치: 그 옵션 쿠폰만 끊고 → 새 판매가 기준 같은 목표가로 다시 낸다.
    다시 내기가 안 되면 쿠폰 없이 둔다(비싼 쪽이 안전). 목표가·판매가는 건드리지 않는다."""
    g = config['product_groups'][r['group']]
    p = g['products'][r['product']]
    api = deps.api_for(g)
    vid, target, sale = r['vid'], int(r['target']), int(r['sale'])
    old = state['coupons'].get(vid) or {}
    out = {"cancelled": False, "reissued": False, "new_entry": None}
    lost = f"{won(r['effective'])}원에 팔릴 뻔"

    # 기록한 번호가 아니라 지금 이 옵션에 「실제로 붙은」 쿠폰을 끊는다(12-10 16:52: 기록 ≠ 실제였다).
    # 조회가 안 되면(가짜 api·쿠팡 오류) 기록한 번호로.
    patterns = g.get('protected_coupon_patterns') or []
    act = coupon_sure.attached_for(api, vid, g.get('coupon_name') or f"{g.get('name', '')} 할인쿠폰")
    if act is None:
        targets = [old.get('coupon_id')] if old.get('coupon_id') else []
    else:
        targets = [c['coupon_id'] for c in act if not coupon_sure.untouchable(c['name'], patterns)]
        if old.get('coupon_id') and targets != [old.get('coupon_id')]:
            out['record_mismatch'] = {"recorded": old.get('coupon_id'), "actual": targets}
    if act is None and not targets:
        targets = [None]
    for cid in targets:
        ok_, err = coupon_sure.cancel_sure(api, cid, sleep=deps.sleep)
        if not ok_:
            out['error'] = f"쿠폰 끊기 실패: {err}"
            out['alert'] = (f"🚨 {r['name']} {lost} — 쿠폰 끊기 실패, 직접 확인 필요",
                            f"판매가 {won(sale)} − 쿠폰 {won(r['coupon'])} = {won(r['effective'])}원 (목표 {won(target)})\n"
                            f"쿠폰 {cid} 를 끊지 못했습니다(다시 보내고 조회까지 함): {str(err)[:120]}")
            return out
    out['cancelled'] = True

    discount = sale - target
    ok, why = (False, "판매가가 목표가 이하 — 쿠폰 불필요") if discount <= 0 else deps.reissue_guard(r['group'], r['product'], p, target, sale)
    if ok:
        mult = multiplier_of(r['product'], p)
        hours = g.get('discount_hours', 4)
        try:
            res = api.create_instant_coupon(
                vendor_item_ids=[int(vid)], discount_amount=discount,
                contract_id=deps.contract_for(g), hours=hours,
                title=coupon_title(g, mult, discount),
                protected_patterns=g.get('protected_coupon_patterns') or [])
        except Exception as e:
            res = {"success": False, "error": str(e)}
        if res.get('success') and res.get('items_added') and res.get('coupon_id'):
            out['reissued'] = True
            out['new_entry'] = {
                "group": r['group'], "product": r['product'], "account": g.get('account') or 'nova',
                "coupon_id": res['coupon_id'], "discount": int(discount), "sale_at_issue": sale,
                "target": target, "issued_at": iso(now),
                "end_at": iso(now + timedelta(minutes=1, hours=float(hours))), "by": "price_watch"}
        else:
            # 상품 연결만 실패한 쿠폰이 남아 있으면 끊어 둔다(남은 쿠폰이 나중에 붙어 이중 할인되지 않게).
            if res.get('coupon_id'):
                try:
                    coupon_sure.cancel_sure(api, res['coupon_id'], sleep=deps.sleep)
                except Exception:
                    pass
            why = f"다시 내기 실패: {str(res.get('error') or res.get('items_add_error') or '상품 연결 실패')[:100]}"
    if out['reissued']:
        how = f"쿠폰을 끊고 {won(discount)}원으로 다시 내 {won(target)}원으로 맞췄습니다"
    else:
        how = f"쿠폰을 끊었습니다 — 지금 {won(sale)}원(쿠폰 없음)으로 팔립니다 ({why}). 다음 정기 회차가 다시 냅니다"
    out['reason'] = why if not out['reissued'] else ''
    out['alert'] = (f"🚨 쿠팡 가격 이탈 차단 — {r['name']}",
                    f"{lost}: 판매가 {won(sale)} − 쿠폰 {won(r['coupon'])} (목표 {won(target)})\n{how}.")
    return out


# ──────────────────────────── 쿠폰 내는 순간 ────────────────────────────

def sale_change_line(name, prev, now_sale):
    return (f"{name}: 판매가가 {won(prev)} → {won(now_sale)} 으로 바뀌었습니다 — 자동가격조정을 확인해 주세요")


def previous_sale(state, vid):
    """지난 회차에 본 판매가(쿠폰 낼 때 기록) — 없으면 None."""
    c = state['coupons'].get(str(vid)) or {}
    if c.get('sale_at_issue'):
        return int(c['sale_at_issue'])
    s = state['sale_seen'].get(str(vid)) or {}
    return int(s['price']) if s.get('price') else None


def own_change_since(state, vid, since_iso):
    """우리가(update_price) 판매가를 바꾼 기록이 since 이후에 있나."""
    t = parse_iso(state['own_price_change'].get(str(vid)))
    s = parse_iso(since_iso)
    return bool(t and (not s or t >= s))


# ──────────────────────────── 판매 급증 ────────────────────────────

def _to_dt(v):
    if v is None or v == '':
        return None
    if isinstance(v, (int, float)):
        x = float(v)
        if x > 1e12:
            x /= 1000.0
        return datetime.fromtimestamp(x, tz=KST)
    return parse_iso(str(v).replace('Z', '+00:00').replace(' ', 'T'))


def order_lines(order, source):
    """주문 하나 → [(vid, at, units, paid_unit or None)]. source = 'sheet'(ordersheets) | 'rg'(로켓그로스)."""
    out = []
    if not isinstance(order, dict):
        return out
    at = _to_dt(order.get('orderedAt') or order.get('paidAt') or order.get('orderDate'))
    for it in order.get('orderItems') or []:
        if not isinstance(it, dict) or not it.get('vendorItemId'):
            continue
        units = int(it.get('shippingCount') or it.get('salesQuantity') or 1)
        paid = None
        if source == 'sheet':
            op, dp = it.get('orderPrice'), it.get('discountPrice')
            if op is not None and dp is not None and units:
                try:
                    paid = (int(op) - int(dp)) / units
                except Exception:
                    paid = None
        else:
            for k in ('unitSalesPrice', 'salesPrice', 'paidPrice'):
                if it.get(k) is not None:
                    try:
                        paid = float(it[k])
                        if k == 'salesPrice' and units > 1 and it.get('unitSalesPrice') is None:
                            paid = paid / units
                    except Exception:
                        paid = None
                    break
        iat = _to_dt(it.get('paidAt') or it.get('orderedAt')) or at
        out.append((str(it['vendorItemId']), iat, units, paid))
    return out


def spike_judge(recent_count, baseline_count, baseline_hours):
    avg = (baseline_count / baseline_hours) if baseline_hours else 0
    return recent_count >= SPIKE_MIN_ORDERS and recent_count >= SPIKE_RATIO * avg, avg


def run_sales_watch(deps, recent_orders, baseline, dry=False):
    """recent_orders: [(vid, at, units, paid)] 최근 1시간 / baseline: {"hours":H, "counts":{vid:n}}.
    급증·하한 아래 결제가 걸린 엔진 옵션은 run_price_watch(only_vids) 로 바로 확인(1번 조건이면 조치)."""
    now = deps.now()
    config = deps.load_config() or {}
    state = norm_state(deps.load_state())
    opt = {str(p['vendor_item_id']): (gk, g, pk, p) for gk, g, pk, p in iter_options(config)}
    cnt, low = {}, {}
    paid_known = 0
    for vid, at, units, paid in recent_orders:
        cnt[vid] = cnt.get(vid, 0) + 1
        if paid is not None:
            paid_known += 1
        if vid in opt and paid is not None:
            gk, g, pk, p = opt[vid]
            fl = (getattr(deps, 'paid_floor', None) or deps.lock_floor)(gk, pk, p)
            if fl and paid < fl:
                low[vid] = low.get(vid, 0) + 1
    hours = baseline.get('hours') or SPIKE_BASELINE_DAYS * 24
    flagged = []
    for vid, n in sorted(cnt.items(), key=lambda x: -x[1]):
        is_spike, avg = spike_judge(n, (baseline.get('counts') or {}).get(vid, 0), hours)
        if is_spike or low.get(vid, 0) >= LOW_PAID_ORDERS:
            flagged.append({"vid": vid, "orders_1h": n, "avg_per_hour": round(avg, 2), "spike": is_spike,
                            "low_paid": low.get(vid, 0), "engine": vid in opt,
                            "name": (opt[vid][3].get('name') if vid in opt else None)})
    check = None
    eng = [f['vid'] for f in flagged if f['engine']]
    if eng:
        check = run_price_watch(deps, dry=dry, only_vids=eng, reason='판매 급증')
    alerts = []
    for f in flagged:
        key = f"sales:{f['vid']}"
        last = parse_iso(state['alerts'].get(key))
        if last and (now - last) < timedelta(minutes=SALES_ALERT_DEDUP_MIN):
            f['deduped'] = True
            continue
        verdict = ''
        if check:
            row = next((r for r in check['rows'] if r['vid'] == f['vid']), None)
            if row:
                verdict = (f" · 판매가 {won(row.get('sale'))} − 쿠폰 {won(row.get('coupon'))} = {won(row.get('effective'))}원"
                           f" (목표 {won(row.get('target'))}) → {row['verdict']}")
        why = []
        if f['spike']:
            why.append(f"최근 1시간 {f['orders_1h']}건(평소 시간당 {f['avg_per_hour']})")
        if f['low_paid'] >= LOW_PAID_ORDERS:
            why.append(f"하한 아래 결제 {f['low_paid']}건")
        alerts.append((key, (f"⚠️ 쿠팡 판매 급증 — {f['name'] or 'vid ' + f['vid']}",
                             " · ".join(why) + (verdict or " · 엔진 밖 옵션이라 가격 확인 못 함"))))
    if not dry and alerts:
        def _mut(s):
            s = norm_state(s)
            for key, _ in alerts:
                s['alerts'][key] = iso(now)
            return s
        deps.update_state(_mut)
        for _, (t, b) in alerts:
            deps.notify(t, b)
    return {"checked_at": iso(now), "orders_1h": len(recent_orders), "paid_price_known": paid_known,
            "flagged": flagged, "price_check": (check or {}).get('summary'), "dry": bool(dry)}
