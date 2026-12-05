#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""가격 잠금(PRICE_LOCKS) 단위 테스트 (2026-10-05, 대표 「칼슘젤리는 락장치를 걸어놔」)

네트워크·GCS 없음 — find_price_lock_violations 순수 로직 + save_config 거부 경로만 검증.
실행: PYTHONUTF8=1 python test_price_lock.py
"""
import sys
import copy
sys.stdout.reconfigure(encoding="utf-8")

import server

PASS = 0
FAIL = 0


def check(label, cond, got=""):
    global PASS, FAIL
    print("[%s] %s %s" % ("  OK  " if cond else " FAIL ", label, got))
    if cond:
        PASS += 1
    else:
        FAIL += 1


def cfg(prods, group="calciumjelly_arta"):
    return {"product_groups": {group: {"products": copy.deepcopy(prods)}}}


CUR = {
    "1bottle": {"current_price": 10900, "min_price": 10890, "max_price": 10900},
    "2bottle": {"current_price": 17900, "min_price": 17890, "max_price": 17900},
    "6bottle": {"current_price": 47900, "min_price": 47890, "max_price": 47900},
    "12bottle": {"current_price": 131900, "min_price": 131890, "max_price": 131900},
}
cur = cfg(CUR)
V = server.find_price_lock_violations

new = cfg(CUR)
check("변경 없음 → 위반 0", V(new, cur) == [], V(new, cur))

new = cfg(CUR); new["product_groups"]["calciumjelly_arta"]["products"]["1bottle"].update(max_price=12400, min_price=12390, current_price=12400)
check("1개 최고가 인상 12,400 → 거부", any("최고가 인상" in x for x in V(new, cur)), V(new, cur))

new = cfg(CUR); new["product_groups"]["calciumjelly_arta"]["products"]["2bottle"].update(max_price=16900, min_price=16890, current_price=16900)
check("2개 인하 16,900(하한 3,998 이상) → 허용", V(new, cur) == [], V(new, cur))

new = cfg(CUR); new["product_groups"]["calciumjelly_arta"]["products"]["6bottle"].update(max_price=8800, min_price=8790)
check("6개 8,800 = 하한 8,879(팔 때 드는 돈) 아래 → 거부", any("손익분기" in x for x in V(new, cur)), V(new, cur))

new = cfg(CUR); new["product_groups"]["calciumjelly_arta"]["products"]["6bottle"].update(max_price=41900, min_price=41890, current_price=41900)
check("6개 41,900(12-05 최저가 목표) → 허용", V(new, cur) == [], V(new, cur))

new = cfg(CUR); new["product_groups"]["calciumjelly_arta"]["products"]["1bottle"]["current_price"] = 10890
check("엔진의 current_price 밴드 이동 → 무관", V(new, cur) == [], V(new, cur))

new = cfg(CUR); new["product_groups"]["calciumjelly_arta"]["products"]["12bottle"]["max_price"] = 140000
check("잠금 표에 없는 12개 옵션 인상 → 손익분기 없음, 인상만 거부", any("12bottle" in x for x in V(new, cur)), V(new, cur))

c0 = cfg(CUR, "meladouble_arta"); n0 = cfg(CUR, "meladouble_arta"); n0["product_groups"]["meladouble_arta"]["products"]["1bottle"]["max_price"] = 20000
check("다른 그룹(멜라) 인상 → 잠금 무관", V(n0, c0) == [], V(n0, c0))

# 손익분기 아래 → 손익분기까지 올리는 건 손해 방지라 허용
low = copy.deepcopy(CUR); low["2bottle"].update(max_price=3500, min_price=3490)
new = cfg(low); new["product_groups"]["calciumjelly_arta"]["products"]["2bottle"].update(max_price=3998, min_price=3998)
check("손익분기 아래였던 값을 손익분기까지 인상 → 허용", V(new, cfg(low)) == [], V(new, cfg(low)))

# save_config 는 위반 시 저장 전에 예외 — GCS·로컬 쓰기 0
orig_has, orig_load, orig_save = server.HAS_GCS, server.load_from_gcs, server.save_to_gcs
writes = []
try:
    server.HAS_GCS = True
    server.load_from_gcs = lambda path: copy.deepcopy(cur)
    server.save_to_gcs = lambda data, path: writes.append(path)
    bad = cfg(CUR); bad["product_groups"]["calciumjelly_arta"]["products"]["1bottle"].update(max_price=12400, min_price=12390)
    raised = False
    try:
        server.save_config(bad)
    except server.PriceLockError as e:
        raised = "잠금" in str(e)
    check("save_config(사람 편집) 인상 → PriceLockError, GCS 쓰기 0", raised and writes == [], writes)

    # 자동 사이클(preserve_policy=True)은 정책 필드가 GCS 값으로 돌아와 걸리지 않는다
    auto = cfg(CUR); auto["product_groups"]["calciumjelly_arta"]["products"]["1bottle"].update(max_price=12400, current_price=10890)
    import tempfile, os
    orig_file = server.CONFIG_FILE
    server.CONFIG_FILE = os.path.join(tempfile.gettempdir(), "_pl_test_config.json")
    try:
        server.save_config(auto, preserve_policy=True)
        ok = auto["product_groups"]["calciumjelly_arta"]["products"]["1bottle"]["max_price"] == 10900
    finally:
        server.CONFIG_FILE = orig_file
    check("save_config(자동, preserve_policy) → 최고가 GCS 값 복원·저장 통과", ok and writes == ["config.json"], writes)
finally:
    server.HAS_GCS, server.load_from_gcs, server.save_to_gcs = orig_has, orig_load, orig_save

print("\n%d OK / %d FAIL" % (PASS, FAIL))
sys.exit(1 if FAIL else 0)
