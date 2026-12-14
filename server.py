#!/usr/bin/env python3
"""
쿠팡 가격 경쟁 관리 - Cloud Run 배포용

실행 (로컬):
  pip install flask apscheduler google-cloud-bigquery google-auth google-auth-oauthlib requests
  python server.py
  
브라우저에서 http://localhost:8080 접속
"""

import os
import sys
import time as time_module
import hmac
import hashlib
import urllib.request
import ssl
import json
import secrets
import threading
import functools
import re
from datetime import datetime, timedelta, timezone
import price_watch  # 2026-12-10 가격 사고 차단 장치(5분 감시) — 판정·조치 로직
import coupon_sure  # 2026-12-10 쿠폰 끊기·연결을 조회로 확인(#1210-9010b1)
from flask import Flask, jsonify, request, send_from_directory, Response, redirect, session, make_response

# 크롤링
try:
    from bs4 import BeautifulSoup
    import requests as http_requests
    HAS_CRAWLING = True
except ImportError:
    HAS_CRAWLING = False
    print("⚠️ beautifulsoup4/requests 미설치. 경쟁사 자동 크롤링 비활성화")

# Google OAuth
try:
    from google.oauth2 import id_token
    from google.auth.transport import requests as google_requests
    HAS_GOOGLE_AUTH = True
except ImportError:
    HAS_GOOGLE_AUTH = False
    print("⚠️ google-auth 미설치. OAuth 인증 비활성화")

# APScheduler for background tasks
try:
    from apscheduler.schedulers.background import BackgroundScheduler
    HAS_SCHEDULER = True
except ImportError:
    HAS_SCHEDULER = False
    print("⚠️ apscheduler 미설치. 자동 체크 알림 기능 비활성화")

# Google Cloud Storage for config persistence
try:
    from google.cloud import storage
    HAS_GCS = True
except ImportError:
    HAS_GCS = False
    print("⚠️ google-cloud-storage 미설치. 로컬 파일 저장 사용")

# GCS 설정
GCS_BUCKET_NAME = os.environ.get('GCS_BUCKET', 'coupang-price-manager-config')
GCS_CONFIG_PATH = 'config.json'
GCS_HISTORY_PATH = 'price_history.json'

# 버전 정보
APP_VERSION = "33.14"
BUILD_DATE = "2026-12-10"

# 한국 시간대 (UTC+9)
KST = timezone(timedelta(hours=9))

def get_kst_now():
    """한국 시간 기준 현재 시각"""
    return datetime.now(KST)

def format_kst_datetime(dt=None, offset_minutes=0):
    """한국 시간 포맷 (YYYY-MM-DD HH:mm:ss)"""
    if dt is None:
        dt = get_kst_now()
    if offset_minutes:
        dt = dt + timedelta(minutes=offset_minutes)
    return dt.strftime("%Y-%m-%d %H:%M:%S")

# ==================== 동적 원가바닥(BE floor) 게이트 ====================
# producer(be_floor_producer.py, 클로비)가 BQ 원가로 계산해 config 각 그룹에
#   be_floor_map = {"1bottle": N, ...}  (병수 bottle key 별 손익분기 하한, 원)
#   be_floor_updated = ISO8601 ts       (마지막 계산 시각)
# 을 심는다. 서비스(consumer)는 아래 헬퍼로 읽어 하한을 적용한다.
# 핵심: be_floor 없음/오래됨(stale)이면 자동 가격조정을 SKIP(HOLD) — min_price 로 조용히
#       fallback 하지 않는다(그게 원래 사고 원인). 무결성 게이트.
BE_FLOOR_MAX_AGE_HOURS = 48  # be_floor_updated 가 이보다 오래되면 stale → HOLD

def _parse_iso_ts(s):
    """ISO8601 문자열 → aware datetime(KST). 실패 시 None."""
    if not s or not isinstance(s, str):
        return None
    try:
        # 'Z' 접미 대응
        s2 = s.replace('Z', '+00:00')
        dt = datetime.fromisoformat(s2)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=KST)
        return dt
    except Exception:
        return None

def get_be_floor_status(group, product_key, multiplier):
    """
    해당 그룹×상품의 BE floor 상태를 판정한다.
    returns dict:
      { "ok": bool,           # True면 be_floor 유효(적용 가능)
        "be_floor": int|None, # 유효 시 원가바닥(원)
        "reason": str }       # ok=False 사유 (HOLD 로그용)
    무결성 게이트:
      - be_floor_map 없거나 해당 bottle key 값 없음 → ok=False (누락)
      - be_floor_updated 없거나 파싱불가 → ok=False
      - be_floor_updated 가 BE_FLOOR_MAX_AGE_HOURS 초과로 오래됨 → ok=False (stale)
    """
    fmap = group.get('be_floor_map')
    if not isinstance(fmap, dict) or not fmap:
        return {"ok": False, "be_floor": None,
                "reason": "be_floor_map 없음(producer 미주입)"}

    be = fmap.get(product_key)
    if be is None:
        # bottle key 미스매치 시 multiplier 로 재시도 (하위호환: '3bottle' 등)
        be = fmap.get(f"{multiplier}bottle")
    if be is None:
        return {"ok": False, "be_floor": None,
                "reason": f"be_floor_map에 '{product_key}'(x{multiplier}) 값 없음"}

    ts = _parse_iso_ts(group.get('be_floor_updated'))
    if ts is None:
        return {"ok": False, "be_floor": None,
                "reason": "be_floor_updated 없음/파싱불가"}

    age_h = (get_kst_now() - ts).total_seconds() / 3600.0
    if age_h > BE_FLOOR_MAX_AGE_HOURS:
        return {"ok": False, "be_floor": None,
                "reason": f"be_floor stale ({age_h:.1f}h > {BE_FLOOR_MAX_AGE_HOURS}h, updated={group.get('be_floor_updated')})"}

    try:
        be_int = int(be)
    except (TypeError, ValueError):
        return {"ok": False, "be_floor": None,
                "reason": f"be_floor 값 비정상: {be!r}"}

    return {"ok": True, "be_floor": be_int, "reason": ""}


# ==================== 마진 바닥선 하드 가드 (Phase A, 2026-07-18) ====================
# be_floor(손익분기, BQ 원가 파생) 위에 그룹별 최소기여이익(min_margin_krw)을 얹어
# "판매가 - 할인 ≥ 바닥선" 을 병수 구간(1/3/6병)별로 강제한다. 위반 시 해당 구간 발행 차단.
# 원가 절대값은 config/알림에 두지 않는다 — be_floor(파생 바닥) + min_margin(마진 여유)만 사용.

# ★ min_margin_krw 미설정 기본값 (2026-08-20) ★
# 왜 필요한가 — min_margin_krw 는 config 에 '있으면 쓰고 없으면 0' 이었다. 실측 결과 16개 그룹 중
#   키를 가진 건 prime_nmn / prime_nmn_tera 2개뿐, 나머지 14개는 순수 손익분기(기여이익 0)가 바닥선이었다.
#   지금 당장 새고 있진 않았다 — 대부분 행은 min_price 가 be_floor 보다 높아 min_price 가 구속조건이다.
#   문제는 min_price 가 원가와 무연동인 사람 관리값이라는 것. 원가가 올라 be_floor 가 min_price 를
#   추월하는 순간, 아무 경고 없이 기여이익 0원 바닥으로 내려앉는다(조용한 사고).
# 왜 2,000원인가 — GCS 정본 실측 반사실 계산(2026-08-20):
#   · 후보 1,000 / 2,000 / 3,000 중 어느 값을 넣어도 auto_mode ON + 키 미설정 15개 상품행은
#     오늘 target_price 변동 0원(경쟁가 동결 시나리오·크롤러 복구 시나리오 둘 다).
#   · 가장 여유가 얇은 행(prime_fisetin_tera 1병)의 be_floor 여유가 병당 3,420원. 3,000 은 그 88%를
#     먹어 사실상 이미 구속에 가깝다 — 안전망이 아니라 가격정책이 돼버린다. 2,000 은 41%만 쓴다.
#   · 3,000 은 NMN(1병 5~6만원대) 기준으로 잡힌 값이다. 마그네슘·스페르미딘(1병 3만원대)엔 과대.
#   · 수동 발행 그룹까지 포함하면 3,000 은 최대 +12.6%, 2,000 은 최대 +8.4% 로 오늘 가격을 흔든다.
# 명시적으로 min_margin_krw 를 지정한 그룹(NMN 3,000)은 그대로 — 이 기본값은 키가 '없을 때'만 쓴다.
# 롤백 레버: 환경변수로 덮어쓸 수 있다(0 을 넣으면 종전 동작 = 순수 be_floor 바닥).
DEFAULT_MIN_MARGIN_KRW = int(os.environ.get('DEFAULT_MIN_MARGIN_KRW', '2000'))


def resolve_min_margin_krw(group):
    """그룹의 '병당 최소기여이익'과 그 출처를 판정한다. be_floor 게이트와 같은 status-dict 패턴.

    ★ 0 과 미설정은 다르다(글로벌 None 가드 룰) ★
    `group.get('min_margin_krw') or DEFAULT` 로 뭉개면 안 된다 — 사람이 의도적으로 0 을 넣어
    "이 그룹은 순수 손익분기까지 허용" 이라고 선언한 경우까지 기본값이 덮어써 버린다.
    키 자체가 없을 때(None)만 기본값을 쓴다.

    returns {"value": int, "is_default": bool, "reason": str}
    """
    if not isinstance(group, dict):
        return {"value": DEFAULT_MIN_MARGIN_KRW, "is_default": True, "reason": "그룹 데이터 없음"}
    mm = group.get('min_margin_krw')
    if mm is None:
        return {"value": DEFAULT_MIN_MARGIN_KRW, "is_default": True,
                "reason": "config 에 min_margin_krw 키 없음(미설정)"}
    try:
        return {"value": int(mm), "is_default": False, "reason": ""}
    except (TypeError, ValueError):
        # 저장 단계(validate_group_settings)가 막지만, GCS 정본이 손으로 오염될 수 있다.
        # 이 경우 0 으로 떨어뜨리면 조용히 바닥이 내려간다 → 기본값으로 올려 잡고 사유를 남긴다.
        return {"value": DEFAULT_MIN_MARGIN_KRW, "is_default": True,
                "reason": f"min_margin_krw 값 비정상({mm!r}) → 기본값 적용"}


def compute_effective_floor(min_price, be_floor, min_margin_krw, multiplier):
    """
    유효 바닥선(원) = max(min_price, be_floor + min_margin_krw*병수).
      - be_floor: 손익분기 하한(원, 병수 반영된 pack 단위). None이면 min_price로 fallback
        (호출측은 be_floor 무효 시 이미 HOLD로 걸러야 함 — 이 함수는 순수계산만).
      - min_margin_krw: 병당 최소기여이익(원). 호출측이 resolve_min_margin_krw 로 미리 확정해서
        넘긴다(미설정 → DEFAULT_MIN_MARGIN_KRW). 이 함수의 None→0 은 최후 방어일 뿐이다.
    None 가드 명시(글로벌 룰).
    """
    mp = min_price if min_price is not None else 0
    if be_floor is None:
        return mp
    mm = min_margin_krw if min_margin_krw is not None else 0
    mult = multiplier if multiplier is not None else 1
    margin_floor = be_floor + mm * mult
    return max(mp, margin_floor)


def check_floor_guard(final_price, effective_floor):
    """할인 후 최종가가 바닥선 이상인지. (True=통과, False=차단). None 가드."""
    if final_price is None or effective_floor is None:
        return False
    return final_price >= effective_floor


# ==================== 직원 오조작 가드 (2026-08-10, 대표 지시) ====================
# 배경: 이 서비스의 안전망은 be_floor 하나뿐이었다. 경쟁가 오타·할인율 오입력·낡은 경쟁가로
#   목표가가 붕괴해도 막는 코드가 전무했다(급락 가드 grep 0건). 게다가 2026-08-10 NMN 원가바닥을
#   영업원가에서 제품원가로 낮추면서 그 유일한 안전망이 더 내려가 오조작의 파괴력이 커졌다.
#   (예: 경쟁가 60,740을 6,074로 오타 → 6병이 바닥선까지 자동 급락)
#   위키 money-machine §4-3 "1회 변경 ±20~30% 상한" 정책을 여기서 코드화한다.
# 원가 절대값은 어떤 메시지에도 노출하지 않는다(기밀) — 상한가 대비 비율로만 말한다.
COMPETITOR_MAX_AGE_HOURS = int(os.environ.get('COMPETITOR_MAX_AGE_HOURS', '24'))
PRICE_DROP_GUARD_RATIO = 0.75       # 목표가 < max_price×0.75 → 발행 보류(사람 확인)
EXTRA_DISCOUNT_MAX_PCT = 30         # 추가 할인율 상한(%)
PRICE_GAP_MAX = 10000               # 경쟁가 대비 갭 상한(원)
COMPETITOR_JUMP_RATIO = 0.5         # 경쟁가 입력이 직전값 대비 ±50% 밖이면 거부

# ==================== 경쟁가 소스 (2026-08-20: 유료 API → clo-b BQ 수집) ====================
# 배경: Scrape.do(IsActive=false)·ScraperAPI(1000/1000) 크레딧이 둘 다 소진돼 2026-08-13 20:00
#   이후 경쟁가가 갱신되지 않았고, 신선도 가드가 전 그룹을 [APPLY][FREEZE] 로 묶었다.
#   clo-b 의 auto-collector 가 이미 실제 브라우저로 같은 PDP 를 매일 긁어
#   novatra-test.warehouse.competitor_price_daily 에 적재하고 있다(비용 0).
# 바꾸는 것은 "경쟁가를 어디서 가져오는가" 하나뿐이다 — 신선도 가드·FREEZE·price_gap·
#   compute_effective_floor·급락 가드·쿠폰 발행 로직은 손대지 않는다.
# ★★ last_checked 는 반드시 BQ 의 collected_at 이다. now() 로 채우면 수집이 멈춰도 항상
#    신선해 보여, 2026-08-10 사고(경쟁가 28일 고착인데 자동 발행 계속)가 그대로 재발한다. ★★
COMPETITOR_SOURCE = os.environ.get('COMPETITOR_SOURCE', 'bq').strip().lower()   # 'bq' | 'api'
COMPETITOR_BQ_TABLE = os.environ.get(
    'COMPETITOR_BQ_TABLE', 'novatra-test.warehouse.competitor_price_daily')
COMPETITOR_BQ_LOOKBACK_DAYS = int(os.environ.get('COMPETITOR_BQ_LOOKBACK_DAYS', '7'))
COMPETITOR_BQ_CACHE_SEC = int(os.environ.get('COMPETITOR_BQ_CACHE_SEC', '600'))

# 병수별 실측가 위생검사(2026-08-20): 병당 단가가 대표 옵션 병당 단가의 이 배수 밖이면
# 옵션명 오파싱으로 보고 버린다(→ 1병×N 환산 폴백). 오파싱 한 건이 목표가 전체를 무너뜨리는
# 경로를 막는 게 목적이다. 정상적인 다병 할인(보통 -5~-20%)은 이 대역 안에 들어온다.
PACK_UNIT_BAND_LO = 0.40
PACK_UNIT_BAND_HI = 1.60


def get_competitor_freshness(group):
    """그룹 대표 경쟁가의 신선도 판정 — be_floor 게이트와 같은 무결성 패턴.

    낡은 경쟁가로 목표가를 계산하면 시장과 무관한 가격이 자동 발행된다.
    실측(2026-08-10): prime_nmn 경쟁가가 2026-07-13 값에 28일 고착돼 있었는데
    경고 한 줄 없이 그 값으로 매 사이클 가격이 정해지고 있었다.
    returns {"ok": bool, "price": int|None, "reason": str}"""
    comps = group.get('competitors') or []
    if not comps:
        return {"ok": False, "price": None, "reason": "경쟁사 미등록"}
    c0 = comps[0] if isinstance(comps[0], dict) else {}
    price = c0.get('last_price')
    if not price:
        return {"ok": False, "price": None, "reason": "경쟁사 가격 없음"}
    ts = _parse_iso_ts(c0.get('last_checked'))
    if ts is None:
        return {"ok": False, "price": None,
                "reason": f"경쟁가 확인시각 없음/파싱불가 ({c0.get('last_checked')!r})"}
    age_h = (get_kst_now() - ts).total_seconds() / 3600.0
    if age_h > COMPETITOR_MAX_AGE_HOURS:
        return {"ok": False, "price": None,
                "reason": (f"경쟁가 stale ({age_h:.0f}h > {COMPETITOR_MAX_AGE_HOURS}h, "
                           f"마지막 확인 {c0.get('last_checked')}) — 크롤 점검 필요")}
    return {"ok": True, "price": int(price), "reason": ""}


def get_competitor_pack_price(group, multiplier):
    """경쟁사의 '같은 병수' 실측가. 없거나 낡았으면 (None, 사유) → 호출측이 1병×N 환산 폴백.

    왜 필요한가(2026-08-20, 대표 지시): 지금까지 우리 N병 목표가는 '경쟁사 1병가 × N' 이었다.
    경쟁사도 다병 묶음에 할인을 걸기 때문에 이 환산은 병수가 커질수록 우리를 더 비싸게 만든다
    — "경쟁사보다 N원 싸게" 정책이 다병에서 반대로 작동하고 있었다는 뜻이다.
    (실측 2026-08-20 BQ: 로킷아메리카 NMN pid 7830558357 기본옵션 193,440 vs 대표(1병) 60,740)

    pack_prices 는 crawl_competitor_prices_bq 가 수집 성공 시 통째로 교체해 심는다.
    신선도는 대표 옵션과 같은 런에서 나오지만, 여기서도 독립적으로 age 를 확인한다
    (옛 맵이 남아 조용히 쓰이는 경로를 막는다). None 가드 명시(글로벌 룰)."""
    comps = group.get('competitors') or []
    if not comps or not isinstance(comps[0], dict):
        return None, "경쟁사 미등록"
    if multiplier is None:
        return None, "병수 미상"
    pmap = comps[0].get('pack_prices') or {}
    if not isinstance(pmap, dict):
        return None, "병수별 가격 맵 형식 오류"
    ent = pmap.get(str(multiplier))
    if not isinstance(ent, dict):
        return None, f"경쟁사 {multiplier}병 옵션 없음"
    price = ent.get('price')
    if price is None or price <= 0:
        return None, f"경쟁사 {multiplier}병 가격 없음"
    ts = _parse_iso_ts(ent.get('collected_at'))
    if ts is None:
        return None, f"경쟁사 {multiplier}병 수집시각 없음/파싱불가"
    age_h = (get_kst_now() - ts).total_seconds() / 3600.0
    if age_h > COMPETITOR_MAX_AGE_HOURS:
        return None, f"경쟁사 {multiplier}병 stale ({age_h:.0f}h > {COMPETITOR_MAX_AGE_HOURS}h)"
    return int(price), ""


# ==================== 경쟁 추종 배제 (2026-08-21, 대표 판정) ====================
# 배경(실측 2026-08-21): 병수별 경쟁가를 처음 실측하자, 일부 경쟁사가 우리 원가바닥(be_floor)
#   보다 싸게 팔고 있는 게 드러났다. 엔자이메디카 베르베린 2병 44,640 vs 우리 be_floor 53,600.
#   지금 코드는 그 경쟁가로 목표가를 계산하고 → effective_floor 에 막혀 → 조용히 바닥선으로
#   발행한다. 결과 가격은 같지만, "이 옵션은 애초에 경쟁 추종이 불가능하다"는 사실을 아무도 모른다.
# 대표 판정:
#   1) 배제 기준은 be_floor(우리 원가) 하나다. be_floor+마진 이 아니다 — 기준이 우리 원가라
#      임의성이 없다는 게 채택 이유다. 경쟁가 < be_floor 면 그 경쟁사·그 병수를 산정에서 뺀다.
#   2) 배제해도 발행은 멈추지 않는다. 쿠폰은 4시간 만료라 멈추는 순간 판매가가 정가로 튄다
#      (매출 사고). 종전과 같이 바닥선(effective_floor)으로 발행한다.
#   3) 대표에게 알린다. 조용히 넘어가는 것이 이 사고의 본질이었다.
# be_floor 가 없는 옵션은 판정하지 않는다 — 없는 걸 0 으로 보고 전부 배제하면 안 된다(None 가드 룰).

# ★ 채널 하드코딩 ★ 이 알림에는 원가 절대수치가 실린다(직원 채널 금지, 대표 전용).
# 환경변수로 못 바꾸게 상수로 박는다 — 오설정 한 줄로 원가가 직원 채널에 새는 경로를 없앤다.
ARCHON_SLACK_CHANNEL = 'C0BFXEJTZ25'          # #아콘-알림 (대표 ↔ Claude 브리핑)
ARCHON_SLACK_API = 'https://slack.com/api/chat.postMessage'
# 상태파일은 config.json 과 다른 오브젝트다. ★ config 에 쓰면 24초 뒤 되돌림 경합(2026-07-30 사고)
COMP_EXCL_STATE_PATH = 'alert_state/comp_exclusion.json'
COMP_EXCL_ALERT_HOUR_FROM = 9                 # 이 창 밖이면 보내지 않고 '미발송' 으로 남긴다(다음 사이클 재시도)
COMP_EXCL_ALERT_HOUR_TO = 22

# 하루 1회 dedupe 의 메모리 캐시. 인스턴스가 여러 개일 수 있으므로 정본은 GCS 상태파일.
_comp_excl_alert_mem = {"date": None, "keys": set()}


def product_multiplier(product_key, product):
    """product key/값에서 병수(multiplier) 추출. 명시값 우선, 없으면 key 의 숫자."""
    if isinstance(product, dict) and product.get('multiplier') is not None:
        try:
            return int(product['multiplier'])
        except (TypeError, ValueError):
            pass
    m = re.search(r'(\d+)', product_key or '')
    return int(m.group(1)) if m else 1


def select_competitor_pack_price(group, multiplier, be_floor):
    """추종에 쓸 경쟁사 '그 병수' 실측가를 고른다 + 원가 미만 경쟁사 배제 판정.

    등록된 경쟁사 전원(UI 상 최대 3)을 훑어 be_floor 미만인 곳을 빼고, 남은 곳 중 최저가를 쓴다.
    각 경쟁사의 실측가·신선도 판정은 get_competitor_pack_price 를 그대로 재사용한다
    (그 함수는 손대지 않는다 — 단일 경쟁사 dict 를 감싸 호출해 판정 기준을 100% 일치시킨다).

    be_floor=None → 판정하지 않고 종전 동작(대표 경쟁사=comps[0])을 그대로 반환한다.

    returns {
      "price": int|None,     # 쓸 경쟁가. None = 실측 없음(폴백) 또는 전부 배제(추종 불가)
      "reason": str,         # price=None 사유
      "name": str,           # 채택된 경쟁사명
      "excluded": [{"name","price","be_floor","diff"}],
      "all_excluded": bool,  # 실측은 있었으나 전부 원가바닥 미만 → 추종 불가
      "judged": bool,        # 배제 판정을 실제로 수행했는가(be_floor 유무)
    }"""
    empty = {"price": None, "reason": "", "name": "", "excluded": [],
             "all_excluded": False, "judged": False}

    # be_floor 없음 → 판정 금지. 종전 경로 그대로.
    if be_floor is None:
        price, reason = get_competitor_pack_price(group, multiplier)
        out = dict(empty)
        out["price"] = price
        out["reason"] = reason
        comps = (group or {}).get('competitors') or []
        out["name"] = comps[0].get('name', '') if comps and isinstance(comps[0], dict) else ''
        return out

    comps = (group or {}).get('competitors') or []
    cands, reasons = [], []
    for comp in comps:
        if not isinstance(comp, dict):
            continue
        price, reason = get_competitor_pack_price({"competitors": [comp]}, multiplier)
        cname = comp.get('name') or '경쟁사'
        if price is None:
            reasons.append(f"{cname}: {reason}")
            continue
        cands.append({"name": cname, "price": int(price),
                      "collected_at": ((comp.get('pack_prices') or {}).get(str(multiplier)) or {}).get('collected_at')})

    if not cands:
        out = dict(empty)
        out["judged"] = True
        out["reason"] = "; ".join(reasons) if reasons else "경쟁사 미등록"
        return out

    be = int(be_floor)
    kept, excluded = [], []
    for c in cands:
        if c["price"] < be:
            excluded.append({"name": c["name"], "price": c["price"], "be_floor": be,
                             "diff": c["price"] - be, "collected_at": c.get("collected_at")})
        else:
            kept.append(c)

    if not kept:
        return {"price": None, "name": "",
                "reason": f"경쟁사 {len(excluded)}곳 전부 원가바닥({be:,}원) 미만 → 추종 불가",
                "excluded": excluded, "all_excluded": True, "judged": True}

    best = min(kept, key=lambda c: c["price"])
    return {"price": best["price"], "name": best["name"], "reason": "",
            "excluded": excluded, "all_excluded": False, "judged": True}


def scan_competitor_exclusions(group_key, group):
    """읽기 전용 스캔 — 이 그룹에서 '경쟁사가 우리 원가 아래' 라 추종 불가한 옵션 목록.

    왜 별도로 있나: 발행 루프(_apply_group_prices_core)는 auto_mode ON 그룹만 4시간 사이클을 탄다.
    실측 당일(2026-08-21) 유일하게 걸린 프라임_베르베린이 바로 auto_mode OFF 였다 —
    발행 루프에만 알림을 달면 정작 사고가 난 그룹은 영원히 조용하다. auto-check 가 enabled 그룹
    전체를 이걸로 훑는다. 아무 값도 바꾸지 않는다(config·GCS·쿠팡 API 접근 없음)."""
    out = []
    if not isinstance(group, dict):
        return out
    if group.get('price_direction', 'lower') != 'lower':
        return out
    # 낡은 경쟁가로는 판정하지 않는다(FREEZE 와 같은 기준). 여기서 걸러야 stale 값으로 대표를 깨우지 않는다.
    if not get_competitor_freshness(group)["ok"]:
        return out

    min_margin_krw = resolve_min_margin_krw(group)["value"]
    products = group.get('products') or {}
    for product_key, product in products.items():
        if not isinstance(product, dict) or not product.get('vendor_item_id'):
            continue
        multiplier = product_multiplier(product_key, product)
        be_status = get_be_floor_status(group, product_key, multiplier)
        if not be_status["ok"]:
            continue   # be_floor 없음/stale → 판정하지 않는다(None 가드)
        sel = select_competitor_pack_price(group, multiplier, be_status["be_floor"])
        if not sel["all_excluded"]:
            continue
        effective_floor = compute_effective_floor(
            product.get('min_price') or 0, be_status["be_floor"], min_margin_krw, multiplier)
        worst = min(sel["excluded"], key=lambda e: e["price"])
        out.append({
            "product_key": product_key,
            "product_name": product.get('name', product_key),
            "multiplier": multiplier,
            "competitor_name": worst["name"],
            "competitor_price": worst["price"],
            "be_floor": be_status["be_floor"],
            "effective_floor": effective_floor,
            "diff": worst["price"] - be_status["be_floor"],
            "collected_at": worst.get("collected_at"),
        })
    out.sort(key=lambda r: r["multiplier"])
    return out


def _account_label(group):
    """그룹의 쿠팡 계정 표기. account 미지정 = 기본 계정(NOVA)."""
    acct = (group or {}).get('account')
    if not acct:
        return 'NOVA'
    return str(acct).upper()


def build_competitor_exclusion_message(group, items):
    """대표용 알림 본문. '무엇을 판단해야 하는지'가 먼저 보이게 쓴다.
    ★ 원가 절대수치가 들어간다 — #아콘-알림(대표 전용) 외 어디에도 쓰지 않는다."""
    if not items:
        return ""
    gname = (group or {}).get('name') or ''
    comp_names = []
    for it in items:
        n = it.get('competitor_name')
        if n and n not in comp_names:
            comp_names.append(n)

    w_comp = max(len(f"{it['competitor_price']:,}") for it in items)
    w_floor = max(len(f"{it['be_floor']:,}") for it in items)
    rows = []
    for it in items:
        rows.append(
            f"  {it['multiplier']}병  경쟁 {it['competitor_price']:>{w_comp},}  <  "
            f"우리 원가바닥 {it['be_floor']:>{w_floor},}   ({it['diff']:+,})"
        )

    collected = next((it.get('collected_at') for it in items if it.get('collected_at')), None)
    # auto_mode 가 꺼진 그룹에 "발행 중"이라고 쓰면 거짓말이다 — 자동 사이클이 그 그룹을
    # 아예 안 탄다. 대표가 문구를 보고 현재 상태를 오판하면 알림이 없느니만 못하다.
    if (group or {}).get('auto_mode'):
        status = "→ 해당 옵션은 바닥선으로 발행됩니다(손해는 안 봅니다). 가격으로는 못 이깁니다."
    else:
        status = ("→ 이 그룹은 자동모드가 꺼져 있어 지금 쿠폰이 자동 갱신되지 않습니다. "
                  "수동 발행 시 바닥선으로 나갑니다(손해는 안 봅니다). 가격으로는 못 이깁니다.")
    lines = [
        "🔻 경쟁 추종 불가 — 경쟁사가 우리 원가 아래로 팝니다",
        f"{gname}({_account_label(group)})  ·  경쟁사: {', '.join(comp_names) if comp_names else '-'}",
        "```",
        "\n".join(rows),
        "```",
        status,
        "   판단 필요: 그대로 둘지 / 해당 옵션 판매 중단할지 / 구성을 바꿀지.",
    ]
    if collected:
        lines.append(f"   (경쟁가 실측 {collected} · 판정 {format_kst_datetime()})")
    return "\n".join(lines)


def _comp_excl_alert_key(group_key, items):
    """dedupe 키 = 그룹 × 배제된 옵션 조합. 조합이 바뀌면(옵션 추가/해소) 새 알림이 나간다."""
    packs = ",".join(str(m) for m in sorted({it["multiplier"] for it in items}))
    return f"{group_key}|{packs}"


def _comp_excl_state_load(today):
    """dedupe 상태 로드(메모리 → GCS 순 병합). 날짜가 바뀌면 리셋한다.
    GCS 실패는 비차단 — 최악의 경우 알림이 한 번 더 갈 뿐, 판정·발행에는 영향 없다."""
    global _comp_excl_alert_mem
    if _comp_excl_alert_mem.get("date") != today:
        _comp_excl_alert_mem = {"date": today, "keys": set()}
    keys = set(_comp_excl_alert_mem["keys"])
    try:
        if HAS_GCS:
            st = load_from_gcs(COMP_EXCL_STATE_PATH)
            if isinstance(st, dict) and st.get("date") == today:
                for k in (st.get("keys") or []):
                    keys.add(k)
    except Exception as e:
        print(f"[COMP-EXCL][STATE] GCS 상태 로드 실패(비차단): {e}")
    _comp_excl_alert_mem["keys"] = keys
    return keys


def _comp_excl_state_mark(today, key, persist=True):
    """발송 성공분만 기록한다. 실패(토큰 없음 등)를 기록하면 그날 내내 조용해진다."""
    global _comp_excl_alert_mem
    if _comp_excl_alert_mem.get("date") != today:
        _comp_excl_alert_mem = {"date": today, "keys": set()}
    _comp_excl_alert_mem["keys"].add(key)
    if not persist:
        return
    try:
        if HAS_GCS:
            save_to_gcs({"date": today, "keys": sorted(_comp_excl_alert_mem["keys"]),
                         "updated_at": format_kst_datetime()}, COMP_EXCL_STATE_PATH)
    except Exception as e:
        print(f"[COMP-EXCL][STATE] GCS 상태 저장 실패(비차단): {e}")


def _post_archon_slack(text):
    """#아콘-알림에 봇 토큰(chat.postMessage)으로 전송. 웹훅 아님.
    returns (ok: bool, detail: str)"""
    # 사내 관행상 봇 토큰은 머신별로 ARCHON_TOKEN 또는 SLACK_BOT_TOKEN 으로 있다(둘 다 같은 봇).
    # ARCHON_TOKEN 우선 — 대표 지정값. 어느 쪽을 썼는지는 로그에 남긴다.
    token = (os.environ.get('ARCHON_TOKEN') or '').strip()
    src = 'ARCHON_TOKEN'
    if not token:
        token = (os.environ.get('SLACK_BOT_TOKEN') or '').strip()
        src = 'SLACK_BOT_TOKEN'
    if not token:
        return False, "ARCHON_TOKEN/SLACK_BOT_TOKEN 둘 다 없음"
    try:
        data = json.dumps({"channel": ARCHON_SLACK_CHANNEL, "text": text},
                          ensure_ascii=False).encode('utf-8')
        req = urllib.request.Request(
            ARCHON_SLACK_API, data=data,
            headers={"Content-Type": "application/json; charset=utf-8",
                     "Authorization": f"Bearer {token}"})
        with urllib.request.urlopen(req, timeout=10) as resp:
            body = json.loads(resp.read().decode('utf-8'))
        if body.get('ok'):
            return True, f"ok ({src})"
        # not_in_channel = 봇이 #아콘-알림에 초대되지 않음. 토큰 문제와 구분되게 그대로 노출한다.
        return False, f"slack error: {body.get('error')} ({src})"
    except Exception as e:
        return False, f"exception: {e}"


def notify_competitor_exclusion(group_key, group, items):
    """'경쟁 추종 불가' 를 대표에게 보고한다. 하루 1회(그룹×옵션조합).

    이 루프는 4시간마다 돈다 — 같은 내용을 하루 6번 보내면 알림이 소음이 되고, 소음이 되면
    진짜 사고가 묻힌다(2026-04-29 인플루언서 11건 동시발송 교훈). 그래서 dedupe 는 선택이 아니다.
    발송 실패는 기록하지 않는다 → 토큰이 주입되면 다음 사이클에 바로 나간다."""
    if not items:
        return False
    now = get_kst_now()
    today = now.strftime('%Y-%m-%d')
    key = _comp_excl_alert_key(group_key, items)

    if key in _comp_excl_state_load(today):
        print(f"[COMP-EXCL][ALERT] {group_key}: 오늘 이미 발송됨 → 스킵 (key={key})")
        return False

    text = build_competitor_exclusion_message(group, items)

    dryrun = (os.environ.get('ARCHON_DRYRUN') or '').strip().lower() in ('1', 'true', 'yes')
    if dryrun:
        print(f"[COMP-EXCL][ALERT][DRYRUN] 발송 안 함. 채널={ARCHON_SLACK_CHANNEL} key={key}\n{text}")
        _comp_excl_state_mark(today, key, persist=False)   # DRYRUN 은 GCS 에 쓰지 않는다
        return True

    # 대표 알림이라 하루 1건뿐이지만, 새벽에 깨우지는 않는다. 창 밖이면 '미기록' 으로 두고
    # 다음 사이클(주간)에 그대로 나간다 — 조건은 구조적이라 하루 종일 유지된다.
    if not (COMP_EXCL_ALERT_HOUR_FROM <= now.hour < COMP_EXCL_ALERT_HOUR_TO):
        print(f"[COMP-EXCL][ALERT] {group_key}: 야간({now.hour}시) → 발송 보류, "
              f"다음 사이클 재시도 (key={key})")
        return False

    ok, detail = _post_archon_slack(text)
    if ok:
        _comp_excl_state_mark(today, key)
        print(f"[COMP-EXCL][ALERT] {group_key}: #아콘-알림 발송 완료 (key={key})")
        return True

    # ★ 조용히 skip 하지 않는다 ★ 환경변수 미주입은 배포 실수라 눈에 띄어야 한다.
    print("=" * 78)
    print(f"[COMP-EXCL][ALERT] 🔴🔴🔴 대표 알림 발송 실패 ({detail}) — {group_key}")
    print("[COMP-EXCL][ALERT] 🔴 Cloud Run 환경변수 ARCHON_TOKEN(봇 토큰, chat.postMessage) 주입 필요. "
          f"봇이 채널 {ARCHON_SLACK_CHANNEL} 에 초대돼 있어야 합니다.")
    print("[COMP-EXCL][ALERT] 🔴 아래 내용이 대표에게 전달되지 못했습니다:")
    print(text)
    print("=" * 78)
    return False


def drop_guard_anchor(max_price, current_price):
    """급락 판정의 기준가. 상한가와 직전 발행가 중 '낮은 쪽'.

    왜 낮은 쪽인가 — 둘 중 하나만 쓰면 정상 케이스를 오탐한다(실측 대조):
      · 상한가만 쓰면: 상한가가 낡아 실판매가와 벌어진 상품이 걸린다
        (프라임_스페르미딘 1병 = 실판매 28,170 vs 상한 50,000 → 56% 로 오탐)
      · 직전가만 쓰면: 정가에서 첫 쿠폰을 내는 신규 옵션이 전부 걸린다
        (TERA NMN 6개입 420,000 → 299,900 = -29% 는 정상 첫 발행)
    낮은 쪽을 기준 삼으면 두 정상 케이스는 통과하고, 자릿수 오류만 남는다."""
    cands = [p for p in (max_price, current_price) if p and p < 999999]
    return min(cands) if cands else None


def check_drop_guard(target_price, max_price, current_price=None):
    """목표가가 기준가 대비 과도하게 낮은지. (True=통과, False=보류)

    한계(정직 표기): 자릿수 수준의 오류는 잡지만, 임계 미만의 완만한 오입력
    (예: 할인율 3→10)은 통과한다. 그 구간까지 막으려면 정상적인 경쟁 대응도 함께 막힌다."""
    if target_price is None:
        return False
    anchor = drop_guard_anchor(max_price, current_price)
    if anchor is None:
        return True
    return target_price >= anchor * PRICE_DROP_GUARD_RATIO


def validate_product_settings(pv, product_key=''):
    """직원이 저장하려는 상품 설정값 검증. 문제 있으면 사람이 읽을 에러 문자열, 없으면 None.

    저장 단계에서 막는다 — 발행 시점에 막으면 이미 config 가 오염된 뒤다."""
    if not isinstance(pv, dict):
        return None
    label = f"[{product_key}] " if product_key else ""

    ed = pv.get('extra_discount')
    if ed is not None:
        try:
            ed = float(ed)
        except (TypeError, ValueError):
            return f"{label}추가 할인율이 숫자가 아닙니다: {pv.get('extra_discount')!r}"
        if ed < 0 or ed > EXTRA_DISCOUNT_MAX_PCT:
            return (f"{label}추가 할인율 {ed:g}% 는 허용 범위(0~{EXTRA_DISCOUNT_MAX_PCT}%)를 벗어납니다. "
                    f"자릿수를 확인하세요.")

    mn = pv.get('min_price')
    mx = pv.get('max_price')
    if mx is not None and mx == 0:
        return (f"{label}최고가 0 은 '상한 없음'으로 동작해 가격이 무제한이 됩니다. "
                f"실제 상한가를 입력하세요.")
    if mn is not None and mx:
        try:
            if int(mn) >= int(mx):
                return f"{label}최저가({int(mn):,})가 최고가({int(mx):,}) 이상입니다."
        except (TypeError, ValueError):
            return f"{label}최저가/최고가가 숫자가 아닙니다."

    orig = pv.get('original_price')
    if mx and orig:
        try:
            if int(mx) > int(orig):
                return f"{label}최고가({int(mx):,})가 정가({int(orig):,})보다 높습니다."
        except (TypeError, ValueError):
            pass
    return None


def validate_group_settings(data):
    """그룹 레벨 설정값 검증. 문제 있으면 에러 문자열, 없으면 None."""
    if not isinstance(data, dict):
        return None
    gap = data.get('price_gap')
    if gap is not None:
        try:
            gap = int(gap)
        except (TypeError, ValueError):
            return f"가격 갭이 숫자가 아닙니다: {data.get('price_gap')!r}"
        if gap < 0 or gap > PRICE_GAP_MAX:
            return f"가격 갭 {gap:,}원 은 허용 범위(0~{PRICE_GAP_MAX:,}원)를 벗어납니다."
    mm = data.get('min_margin_krw')
    if mm is not None:
        try:
            mm = int(mm)
        except (TypeError, ValueError):
            return f"최소 기여이익이 숫자가 아닙니다: {data.get('min_margin_krw')!r}"
        if mm < 0:
            return "최소 기여이익은 음수일 수 없습니다."
    for pk, pv in (data.get('products') or {}).items():
        err = validate_product_settings(pv, pk)
        if err:
            return err
    return None


# ==================== 보호 쿠폰 가드 (2026-07-18) ====================
# 수동 관리 특가쿠폰(예: 알파CD)이 자동화(cleanup_group_coupons / [CIR08] 자동파기)에
# 의해 파기되지 않도록, 그룹 config의 protected_coupon_patterns(이름 부분일치 리스트)에
# 매칭되는 쿠폰은 파기 스킵. _is_fixed_coupon(고정 쿠폰) 과는 별개 레이어.
def matches_protected_pattern(name, patterns):
    """쿠폰명 name 이 protected 패턴 중 하나라도 부분일치하면 True. None 가드."""
    if not name or not patterns:
        return False
    for p in patterns:
        if p and p in name:
            return True
    return False


# GMT 시간대 설정 (쿠팡 API HMAC용)
os.environ['TZ'] = 'GMT+0'
try:
    time.tzset()
except:
    pass

app = Flask(__name__, static_folder='.')

# 세션 시크릿 키 (환경변수 또는 랜덤 생성)
app.secret_key = os.environ.get('SECRET_KEY', secrets.token_hex(32))

# ==================== Google OAuth 설정 ====================
# GCP Console에서 OAuth 2.0 클라이언트 ID 생성 후 여기에 입력
# https://console.cloud.google.com/apis/credentials

GOOGLE_CLIENT_ID = os.environ.get('GOOGLE_CLIENT_ID', '221865276835-alff74k8g6mcjlmf60mos900no46hqeh.apps.googleusercontent.com')

# 허용된 이메일 목록
ALLOWED_EMAILS = [
    'justin@terabiotech.com',
    'shjung4196@gmail.com',
    'david@terabiotech.com',
    'jun@terabiotech.com',
    'andrew@terabiotech.com',
    'reina@terabiotech.com',
    'mira@terabiotech.com',
]

# 인증 필요 여부 (개발 시 False로 설정 가능)
AUTH_REQUIRED = os.environ.get('AUTH_REQUIRED', 'true').lower() == 'true'

# ==================== 인증 헬퍼 함수 ====================

def is_authenticated():
    """세션에서 인증 상태 확인"""
    if not AUTH_REQUIRED:
        return True
    return session.get('authenticated', False)

def get_current_user():
    """현재 로그인한 사용자 이메일 반환"""
    return session.get('email', None)

def login_required(f):
    """인증 필요 데코레이터"""
    @functools.wraps(f)
    def decorated_function(*args, **kwargs):
        if not is_authenticated():
            # API 요청인 경우
            if request.path.startswith('/api/'):
                return jsonify({'error': 'Unauthorized', 'login_required': True}), 401
            # 페이지 요청인 경우
            return redirect('/login')
        return f(*args, **kwargs)
    return decorated_function


# 설정 파일 경로
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_FILE = os.path.join(BASE_DIR, 'config.json')
PRICE_HISTORY_FILE = os.path.join(BASE_DIR, 'price_history.json')

# 로그 저장 (메모리)
action_logs = []

# 스케줄러
scheduler = None


# ==================== 유틸리티 ====================

def log_action(action_type, message, data=None):
    """액션 로그 저장 (한국 시간 기준)"""
    log_entry = {
        "timestamp": get_kst_now().isoformat(),
        "type": action_type,
        "message": message,
        "data": data
    }
    action_logs.append(log_entry)
    if len(action_logs) > 100:
        action_logs.pop(0)
    print(f"[{log_entry['timestamp']}] {action_type}: {message}")


def load_config():
    """설정 파일 로드 (GCS 우선, 없으면 로컬)"""
    config = None
    
    # 1. GCS에서 먼저 시도
    if HAS_GCS:
        try:
            client = storage.Client()
            bucket = client.bucket(GCS_BUCKET_NAME)
            blob = bucket.blob(GCS_CONFIG_PATH)
            
            if blob.exists():
                content = blob.download_as_text()
                config = json.loads(content)
                print(f"[Config] GCS에서 로드: gs://{GCS_BUCKET_NAME}/{GCS_CONFIG_PATH}")
        except Exception as e:
            print(f"[Config] GCS 로드 실패: {e}")
    
    # 2. GCS에 없으면 로컬 파일
    if config is None and os.path.exists(CONFIG_FILE):
        with open(CONFIG_FILE, 'r', encoding='utf-8') as f:
            config = json.load(f)
            print(f"[Config] 로컬 파일에서 로드: {CONFIG_FILE}")
            
            # 로컬에만 있으면 GCS에 업로드
            if HAS_GCS:
                try:
                    save_to_gcs(config, GCS_CONFIG_PATH)
                    print(f"[Config] GCS에 초기 업로드 완료")
                except Exception as e:
                    print(f"[Config] GCS 초기 업로드 실패: {e}")
    
    return config


# 사람이 정하는 정책 필드 — 자동 사이클은 이 값을 만들지도, 바꾸지도 않는다.
# (auto-check 는 current_price·경쟁가·쿠폰상태만 갱신한다)
# 쿠폰 유지 칸(12-14)·discount_hours 도 사람 소유 — 회차 도중 PUT 한 값을 회차 끝 저장이 되돌리지 않게
POLICY_GROUP_KEYS = ('min_margin_krw', 'price_gap', 'price_direction', 'auto_mode', 'enabled',
                     'discount_hours', 'keep_unchanged_coupons', 'keep_min_remaining_minutes')
POLICY_PRODUCT_KEYS = ('min_price', 'max_price', 'extra_discount', 'original_price')


def overlay_preserved_fields(config, cur, preserve_policy=False):
    """저장 직전, GCS 현재본(cur)의 '남이 소유한 필드'를 config 위에 덮어쓴다(in-place).

    - be_floor_map/be_floor_updated: 항상 보존 (producer 소유, 서비스는 읽기 전용)
    - 정책 필드: preserve_policy=True 일 때만 보존 (사람 소유, 기계는 읽기 전용)
    순수 로직이라 단위 검증 가능. cur 가 dict 아니면 아무것도 안 한다."""
    if not isinstance(cur, dict) or not isinstance(config, dict):
        return config
    cur_groups = cur.get('product_groups') or {}
    for gk, g in (config.get('product_groups') or {}).items():
        if not isinstance(g, dict):
            continue
        cg = cur_groups.get(gk)
        if not isinstance(cg, dict):
            continue
        for key in ('be_floor_map', 'be_floor_updated'):
            if key in cg:
                g[key] = cg[key]
        if not preserve_policy:
            continue
        for pkey in POLICY_GROUP_KEYS:
            if pkey in cg:
                g[pkey] = cg[pkey]
        cur_prods = cg.get('products') or {}
        for prod_key, prod in (g.get('products') or {}).items():
            cur_prod = cur_prods.get(prod_key)
            if isinstance(prod, dict) and isinstance(cur_prod, dict):
                for pkey in POLICY_PRODUCT_KEYS:
                    if pkey in cur_prod:
                        prod[pkey] = cur_prod[pkey]
    return config


# 🔒 가격 잠금 (대표 2026-10-05 「칼슘젤리는 락장치를 걸어놔 — 가격을 바꾸려고 하면 재고 때문에
#    판매량 위주로 반드시 빼야 된다, 안 그러면 다 손실이다」). 같은 규칙이 tds-portal
#    py/coupang_commerce/kr3_price_target.py PRICE_LOCKS 에도 있다 — 두 곳을 같이 고친다.
#  · 사람이 정하는 정책 필드(max_price·min_price)만 본다. 자동 사이클은 preserve_policy=True 로
#    이 필드를 GCS 현재본으로 덮어쓰고 저장하므로 잠금에 걸리지 않는다(current_price 밴드 이동 무관).
#  · 금지: ① 최고가 인상(현재 최고가·손익분기 중 큰 값 초과) ② 최저가·최고가를 손익분기 아래로(손해).
#  · loss_floor = 손익분기(원가 5,455 + 현 쿠팡 물류 할인가, 2026-10-05). 물류 할인 종료 시 복귀는
#    tds-portal rg_fee_watch → kr3_price_target(GCS 직접 쓰기) 경로라 이 잠금을 거치지 않는다.
#  · 해제 = 이 dict 수정(대표 승인 후). 화면에서 우회 불가가 의도다.
PRICE_LOCKS = {
    "calciumjelly_arta": {
        "label": "칼슘젤리(PRCJ)",
        "why": ("유통기한 재고(약 4,500박스)를 판매 마감 전에 소진해야 한다 — 판매량 위주로 반드시 빼야 하고, "
                "안 팔리면 전부 손실이다. 이익은 0이어도 되고 손해만 금지 (대표 2026-10-05)"),
        # 2026-12-09 대표 「쿠팡 네이버의 칼슘젤리 가격을 다시 1달전으로 복구해라」 → 12-05 하한(팔 때 드는 돈 2,777~8,879)을
        #   10-05 손익분기(원가 포함)로 되돌림. tds-portal kr3_price_target.py 와 같은 값.
        "loss_floor": {"1bottle": 8997, "2bottle": 16429, "3bottle": 23861, "4bottle": 31293, "6bottle": 46158},
    },
}


class PriceLockError(Exception):
    pass


@app.errorhandler(PriceLockError)
def _price_lock_handler(e):
    # 잠금 위반은 화면에 사유가 그대로 보이게 409 JSON 으로 돌려준다(이 예외에만 걸린다).
    return jsonify({"error": str(e), "price_lock": True}), 409


def find_price_lock_violations(config, cur):
    """잠긴 그룹의 사람 소유 가격 필드가 잠금을 어기면 위반 문장 목록. 순수 로직(단위 테스트 대상)."""
    out = []
    if not isinstance(config, dict) or not isinstance(cur, dict):
        return out
    for gk, lk in PRICE_LOCKS.items():
        g = (config.get('product_groups') or {}).get(gk)
        cg = (cur.get('product_groups') or {}).get(gk)
        if not isinstance(g, dict) or not isinstance(cg, dict):
            continue
        cprods = cg.get('products') or {}
        for pk, prod in (g.get('products') or {}).items():
            cp = cprods.get(pk)
            if not isinstance(prod, dict) or not isinstance(cp, dict):
                continue
            floor = lk['loss_floor'].get(pk)
            old_max = cp.get('max_price')
            new_max, new_min = prod.get('max_price'), prod.get('min_price')
            if isinstance(new_max, (int, float)) and isinstance(old_max, (int, float)):
                ceiling = max(old_max, floor or 0)
                if new_max > ceiling and new_max != old_max:
                    out.append(f"{lk['label']} {pk} 최고가 인상 {int(old_max):,} → {int(new_max):,} 금지")
            if floor:
                for name, v, ov in (('최고가', new_max, old_max), ('최저가', new_min, cp.get('min_price'))):
                    if isinstance(v, (int, float)) and v < floor and v != ov:
                        out.append(f"{lk['label']} {pk} {name} {int(v):,} = 손익분기 {floor:,} 아래(손해) 금지")
    return out


def save_config(config, preserve_policy=False):
    """설정 파일 저장 (GCS + 로컬 둘 다).

    ★ preserve_policy (2026-08-10) ★
    자동 사이클(auto-check/크롤/발행)은 config 를 시작 시점에 load 한 뒤 수 분간 돌면서
    루프마다 save_config 를 부른다. 그 사이 사람이 UI 에서 최저가·할인율을 바꾸면
    사이클이 '로드 당시의 낡은 값' 으로 통째 되돌려버린다 — 조용한 유실이라 아무도 모른다.
    (2026-07-30 에 be_floor 만 같은 이유로 보존 처리했는데, 정책 필드는 무방비로 남아 있었다.
     2026-08-10 실측: min_price·min_margin_krw 를 넣은 지 2분 만에 사이클이 되돌림.)
    자동 경로는 preserve_policy=True 로 호출해 정책 필드를 GCS 현재본에서 다시 읽어 보존한다.
    사람이 설정을 바꾸는 엔드포인트는 기본값(False) 그대로 — 편집이 정상 반영돼야 하므로.

    ★ be_floor 보존(lost-update 방지, 2026-07-30) ★
    be_floor_map/be_floor_updated 는 클로비 배치(be_floor_producer)가 GCS 에만 심는
    producer-owned 키다. 서비스는 이 값을 읽기만 하고(get_be_floor_status) 절대 계산/수정하지
    않는다. 그런데 auto-check 등은 config 를 시작 시점에 load 한 뒤 수 분간 크롤/발행을 돌리고
    루프마다 save_config(config) 를 부른다 → 그 사이 producer 가 GCS 에 새 be_floor 를 심어도
    서비스가 '로드 당시의 낡은 be_floor' 로 통째로 덮어써 되돌린다(11일간 stale HOLD 재발 원인).
    저장 직전 현재 GCS 의 be_floor 를 다시 읽어 overlay 함으로써 producer 값이 클로버되지
    않게 한다. (be_floor 외 키는 그대로 저장 — 서비스 정상 동작 불변.)"""
    cur = None
    if HAS_GCS:
        try:
            cur = load_from_gcs(GCS_CONFIG_PATH)
            overlay_preserved_fields(config, cur, preserve_policy)
        except Exception as e:
            print(f"[Config] be_floor/정책 보존 병합 스킵(비차단): {e}")
    # 🔒 가격 잠금 — 보존 병합 뒤 판정(자동 사이클은 정책 필드가 GCS 값으로 돌아와 걸리지 않는다)
    violations = find_price_lock_violations(config, cur) if cur else []
    if violations:
        msg = "🔒 가격 잠금으로 저장 거부 — " + " / ".join(violations)
        for lk in PRICE_LOCKS.values():
            msg += f"\n사유: {lk['why']}"
        print(f"[PriceLock] {msg}")
        raise PriceLockError(msg)

    # 1. 로컬 저장 (백업)
    with open(CONFIG_FILE, 'w', encoding='utf-8') as f:
        json.dump(config, f, ensure_ascii=False, indent=2)
    
    # 2. GCS 저장 (메인)
    if HAS_GCS:
        try:
            save_to_gcs(config, GCS_CONFIG_PATH)
            print(f"[Config] GCS 저장 완료: gs://{GCS_BUCKET_NAME}/{GCS_CONFIG_PATH}")
        except Exception as e:
            print(f"[Config] GCS 저장 실패 (로컬은 저장됨): {e}")


def save_to_gcs(data, path):
    """GCS에 JSON 데이터 저장"""
    client = storage.Client()
    bucket = client.bucket(GCS_BUCKET_NAME)
    blob = bucket.blob(path)
    blob.upload_from_string(
        json.dumps(data, ensure_ascii=False, indent=2),
        content_type='application/json'
    )


def load_from_gcs(path):
    """GCS에서 JSON 데이터 로드"""
    try:
        client = storage.Client()
        bucket = client.bucket(GCS_BUCKET_NAME)
        blob = bucket.blob(path)
        if not blob.exists():
            return None
        content = blob.download_as_text()
        return json.loads(content)
    except Exception:
        return None


# ==================== 가격 이력 관리 ====================

def load_price_history():
    """가격 변동 이력 로드"""
    if not os.path.exists(PRICE_HISTORY_FILE):
        return {"history": [], "competitor_history": []}
    with open(PRICE_HISTORY_FILE, 'r', encoding='utf-8') as f:
        return json.load(f)


def save_price_history(history):
    """가격 변동 이력 저장"""
    with open(PRICE_HISTORY_FILE, 'w', encoding='utf-8') as f:
        json.dump(history, f, ensure_ascii=False, indent=2)


def record_price_change(product_key, old_price, new_price, method='manual'):
    """가격 변경 기록 (한국 시간 기준)"""
    history = load_price_history()
    history['history'].append({
        'timestamp': get_kst_now().isoformat(),
        'product_key': product_key,
        'old_price': old_price,
        'new_price': new_price,
        'method': method
    })
    if len(history['history']) > 500:
        history['history'] = history['history'][-500:]
    save_price_history(history)


def record_competitor_price(price):
    """경쟁사 가격 기록 (한국 시간 기준)"""
    history = load_price_history()
    today = get_kst_now().strftime('%Y-%m-%d')
    if history['competitor_history']:
        last = history['competitor_history'][-1]
        if last.get('date') == today and last.get('price') == price:
            return
    
    history['competitor_history'].append({
        'timestamp': get_kst_now().isoformat(),
        'date': today,
        'price': price
    })
    if len(history['competitor_history']) > 365:
        history['competitor_history'] = history['competitor_history'][-365:]
    save_price_history(history)


# ==================== BigQuery 연동 ====================

HAS_BIGQUERY = False
try:
    from google.cloud import bigquery
    HAS_BIGQUERY = True
except ImportError:
    pass


def get_bigquery_client():
    """BigQuery 클라이언트 생성"""
    if not HAS_BIGQUERY:
        return None
    
    config = load_config()
    key_path = config.get('bigquery', {}).get('service_account_key', 'service_account.json')
    
    if os.path.exists(key_path):
        return bigquery.Client.from_service_account_json(key_path)
    
    # Cloud Run: 기본 서비스 계정 사용
    try:
        return bigquery.Client(project='novatra-test')
    except:
        return None


# ==================== 쿠팡 API ====================

# 쿠폰 상품 연결(POST /coupons/{id}/items) 전송 실패 재시도 (2026-09-20)
#   쿠폰은 생성됐는데 연결 호출이 네트워크 타임아웃으로 끝나면 그 옵션은 다음 사이클(최대 4시간)까지
#   기준가로 팔린다(09-20 20:01 피세틴 TERA 1개입 40,900→70,000원). 검증은 쿠폰명·APPLIED 만 봐서 못 잡는다.
ADD_ITEMS_MAX_ATTEMPTS = 3       # 첫 호출 포함. 타임아웃 30초 × 3 = 옵션당 최악 약 100초
ADD_ITEMS_RETRY_WAIT_SECONDS = 3  # n번째 재시도 전 3초 × n
ADD_ITEMS_BREAKER_STREAK = 3     # 옵션 연속 N개가 끝내 실패하면 쿠팡 API 장애로 보고 재시도를 멈춘다(사이클 지연 방지)


class CoupangAPI:
    """쿠팡 Open API 클라이언트"""

    _add_items_fail_streak = 0   # 재시도하고도 연결 못 한 옵션의 연속 수 (프로세스 공유)

    def __init__(self, config, account=None):
        # 멀티 계정 (2026-06-11): account 지정 시 config['accounts'][account] 자격증명 사용.
        # 미지정 시 config['api'](노바트라) — 기존 동작과 100% 동일.
        # 미등록 계정은 즉시 에러 — 노바 자격증명으로 fallback 하면 타계정 상품에
        # 엉뚱한 쿠폰이 발행되므로 절대 금지.
        api_conf = config['api']
        if account:
            acct_conf = config.get('accounts', {}).get(account)
            if not acct_conf:
                raise ValueError(
                    f"미등록 계정 '{account}' — config['accounts']['{account}'] 에 "
                    f"access_key/secret_key/vendor_id 를 추가하세요")
            api_conf = acct_conf
        self.account = account
        self.access_key = api_conf['access_key']
        self.secret_key = api_conf['secret_key']
        self.vendor_id = api_conf['vendor_id']
        self.base_url = api_conf.get('base_url') or config['api']['base_url']
    
    @staticmethod
    def for_group(config, group):
        """그룹의 account 필드(예: 'tera')에 맞는 자격증명으로 생성.
        account 없는 그룹 = 기존 노바트라 — 하위호환."""
        return CoupangAPI(config, account=group.get('account'))

    def _generate_hmac(self, method, path, query=""):
        """HMAC 서명 생성 - GMT 시간 사용"""
        from datetime import datetime, timezone
        now_gmt = datetime.now(timezone.utc)
        datetime_str = now_gmt.strftime('%y%m%d') + 'T' + now_gmt.strftime('%H%M%S') + 'Z'
        message = datetime_str + method + path + query
        
        signature = hmac.new(
            self.secret_key.encode('utf-8'),
            message.encode('utf-8'),
            hashlib.sha256
        ).hexdigest()
        
        authorization = f"CEA algorithm=HmacSHA256, access-key={self.access_key}, signed-date={datetime_str}, signature={signature}"
        return authorization
    
    def _request(self, method, path, query="", data=None):
        """API 요청 실행"""
        authorization = self._generate_hmac(method, path, query)
        
        url = f"{self.base_url}{path}"
        if query:
            url += f"?{query}"
        
        headers = {
            "Content-Type": "application/json;charset=UTF-8",
            "Authorization": authorization
        }
        
        try:
            body = json.dumps(data).encode('utf-8') if data else None
            req = urllib.request.Request(url, headers=headers, method=method, data=body)
            context = ssl.create_default_context()
            
            with urllib.request.urlopen(req, context=context, timeout=30) as response:
                result = response.read().decode('utf-8')
                return {"success": True, "data": json.loads(result) if result else {}}
                
        except urllib.error.HTTPError as e:
            try:
                error_body = e.read().decode('utf-8')
            except:
                error_body = str(e)
            return {"success": False, "error": f"HTTP {e.code}", "body": error_body}
        except Exception as e:
            return {"success": False, "error": str(e)}
    
    def get_inventory(self, vendor_item_id):
        """상품 재고/가격/상태 조회"""
        path = f"/v2/providers/seller_api/apis/api/v1/marketplace/vendor-items/{vendor_item_id}/inventories"
        return self._request("GET", path)
    
    def update_price(self, vendor_item_id, price):
        """판매가 변경"""
        path = f"/v2/providers/seller_api/apis/api/v1/marketplace/vendor-items/{vendor_item_id}/prices/{price}"
        query = "forceSalePriceUpdate=true"
        r = self._request("PUT", path, query)
        if r.get('success'):
            _mark_own_price_change(vendor_item_id)   # 판매가 변경 알림에서 우리 변경은 뺀다(2026-12-10)
        return r
    
    def update_original_price(self, vendor_item_id, price):
        """정가 변경"""
        path = f"/v2/providers/seller_api/apis/api/v1/marketplace/vendor-items/{vendor_item_id}/original-prices/{price}"
        r = self._request("PUT", path)
        if r.get('success'):
            _mark_own_price_change(vendor_item_id)
        return r
    
    # ==================== 계약서 API ====================
    
    def get_contracts(self):
        """계약서 목록 조회 - contractId 확인용"""
        path = f"/v2/providers/fms/apis/api/v2/vendors/{self.vendor_id}/contracts"
        return self._request("GET", path)
    
    def get_contract(self, contract_id):
        """계약서 단건 조회"""
        path = f"/v2/providers/fms/apis/api/v2/vendors/{self.vendor_id}/contract"
        query = f"contractId={contract_id}"
        return self._request("GET", path, query)
    
    def get_budget(self):
        """예산현황 조회"""
        path = f"/v2/providers/fms/apis/api/v2/vendors/{self.vendor_id}/budgets"
        return self._request("GET", path)
    
    # ==================== 즉시할인쿠폰 API ====================
    
    def get_coupons(self, status="APPLIED", page=1, size=50):
        """즉시할인쿠폰 목록 조회 (status별)"""
        path = f"/v2/providers/fms/apis/api/v2/vendors/{self.vendor_id}/coupons"
        query = f"status={status}&page={page}&size={size}&sort=desc"
        return self._request("GET", path, query)
    
    def get_coupon_items(self, coupon_id, page=0, size=50):
        """쿠폰에 붙은 옵션 목록 — 쪽 번호 0 부터(12-10 실측)."""
        path = f"/v2/providers/fms/apis/api/v1/vendors/{self.vendor_id}/coupons/{coupon_id}/items"
        return self._request("GET", path, f"status=APPLIED&page={page}&size={size}&sort=desc")

    def get_coupon_status(self, coupon_id):
        """쿠폰 단건 상태 — data.data.content 가 dict(status: APPLIED·EXPIRED…)."""
        path = f"/v2/providers/fms/apis/api/v2/vendors/{self.vendor_id}/coupon"
        return self._request("GET", path, f"couponId={coupon_id}")

    def get_coupon_by_vendor_item(self, coupon_id, vendor_item_id):
        """특정 상품의 쿠폰 상세 조회"""
        path = f"/v2/providers/fms/apis/api/v1/vendors/{self.vendor_id}/coupons/{coupon_id}/items/{vendor_item_id}"
        query = "type=vendorItemId"
        return self._request("GET", path, query)
    
    def create_instant_coupon(self, vendor_item_ids, discount_amount, contract_id,
                               hours=None, end_date=None, title=None, discount_type="PRICE",
                               protected_patterns=None):
        """
        즉시할인쿠폰 생성 + 상품 연결 (전체 프로세스)
        
        Args:
            vendor_item_ids: 상품 옵션ID 리스트 (예: [92195127705, 92195127720])
            discount_amount: 할인 금액 (정액) 또는 할인율 (정률)
            contract_id: 계약서 ID (필수! WING에서 예산 설정 시 생성됨)
            hours: 쿠폰 유효 시간 (end_date와 택1)
            end_date: 종료일 (YYYY-MM-DD HH:mm:ss 형식)
            title: 쿠폰명
            discount_type: "PRICE" (정액) 또는 "RATE" (정률)
        """
        import time as time_module
        
        # 엔드포인트 주의! /coupon (단수)
        path = f"/v2/providers/fms/apis/api/v2/vendors/{self.vendor_id}/coupon"
        
        # 한국 시간 기준 (KST = UTC+9)
        now = get_kst_now()
        
        # 시작 시간: 현재 + 1분 (API 처리 지연 고려)
        start_dt = now + timedelta(minutes=1)
        start_date = start_dt.strftime("%Y-%m-%d %H:%M:%S")
        
        if end_date:
            end_date_str = end_date
        elif hours:
            # 종료 시간: 시작 시간 + hours
            end_dt = start_dt + timedelta(hours=hours)
            end_date_str = end_dt.strftime("%Y-%m-%d %H:%M:%S")
        else:
            # 기본 5시간
            end_dt = start_dt + timedelta(hours=5)
            end_date_str = end_dt.strftime("%Y-%m-%d %H:%M:%S")
        
        # vendorItemIds를 정수 리스트로 변환 (쿠팡 API 요구사항)
        if isinstance(vendor_item_ids, (int, str)):
            vendor_item_ids_list = [int(vendor_item_ids)]
        else:
            vendor_item_ids_list = [int(vid) for vid in vendor_item_ids]
        
        # 프로모션명 (필수!) - 기본값: "본사이언스 프라임 NMN 할인쿠폰"
        coupon_name = title or "본사이언스 프라임 NMN 할인쿠폰"
        
        # 쿠폰 생성 요청 데이터 - vendorItemIds는 정수 배열!
        data = {
            "contractId": str(contract_id),
            "vendorItemIds": vendor_item_ids_list,  # 정수 배열
            "startAt": start_date,
            "endAt": end_date_str,
            "type": discount_type,  # "PRICE" or "RATE"
            "discount": int(discount_amount),
            "name": coupon_name,  # 필수 필드!
            "maxDiscountPrice": int(discount_amount)  # 정액 할인에서도 필수
        }
        
        print(f"[쿠폰 생성] 요청 데이터: {data}")
        
        # 1단계: 쿠폰 생성 요청
        result = self._request("POST", path, data=data)
        
        if not result.get('success'):
            return result
        
        # 2단계: requestedId 추출 (응답 구조: data.data.content.requestedId)
        response_data = result.get('data', {})
        requested_id = None
        
        if isinstance(response_data, dict):
            inner_data = response_data.get('data', {})
            if isinstance(inner_data, dict):
                # content 안에서 찾기
                content = inner_data.get('content', {})
                if isinstance(content, dict):
                    requested_id = content.get('requestedId')
        
        print(f"[쿠폰 생성] requestedId: {requested_id}")
        
        coupon_id = None
        
        if requested_id:
            print(f"[COUPON] requestedId: {requested_id}, checking status...")
            
            # Wait max 3 seconds (1s x 3 attempts)
            for i in range(3):
                time_module.sleep(1)
                status_result = self.get_coupon_request_status(requested_id)
                
                if status_result.get('success'):
                    status_data = status_result.get('data', {})
                    
                    status = None
                    
                    if isinstance(status_data, dict):
                        inner_data = status_data.get('data', {})
                        if isinstance(inner_data, dict):
                            content = inner_data.get('content', inner_data)
                            if isinstance(content, dict):
                                status = content.get('status')
                                coupon_id = content.get('couponId')
                            else:
                                status = inner_data.get('status')
                                coupon_id = inner_data.get('couponId')
                    
                    print(f"[COUPON] Attempt {i+1}: status={status}, couponId={coupon_id}")
                    
                    if status in ['COMPLETED', 'DONE'] and coupon_id:
                        break
                    elif status in ['FAILED', 'FAIL']:
                        error_msg = ''
                        if isinstance(inner_data, dict):
                            error_msg = inner_data.get('errorMessage', inner_data.get('message', 'Coupon creation failed'))
                        result['coupon_creation_failed'] = True
                        result['error_detail'] = error_msg
                        return result
        
        # 쿠폰 생성 완료 후 상품 연결 (v1 add_coupon_items 필수 - v2 생성만으로는 상품 자동연결 안 됨)
        if coupon_id:
            print(f"[COUPON] Created! couponId: {coupon_id}")
            print(f"[COUPON] Adding items via v1 API: {vendor_item_ids_list}")
            
            add_result = self.add_coupon_items(coupon_id, vendor_item_ids_list)
            print(f"[COUPON] add_result: {add_result}")

            # 전송 계층 실패(타임아웃·연결 끊김·5xx)는 다시 보낸다. 쿠팡이 거절한 것(4xx·failed_items)은
            # 다시 보내도 같으니 재시도하지 않는다.
            def _transport_failed(r):
                return (not r.get('success') and not r.get('failed_items')
                        and not str(r.get('error', '')).startswith('HTTP 4'))

            attempts = 1
            while (_transport_failed(add_result)
                   and attempts < ADD_ITEMS_MAX_ATTEMPTS
                   and CoupangAPI._add_items_fail_streak < ADD_ITEMS_BREAKER_STREAK):
                wait = ADD_ITEMS_RETRY_WAIT_SECONDS * attempts
                print(f"[COUPON] add_items 전송 실패({add_result.get('error')}) → {wait}초 후 재시도 {attempts + 1}/{ADD_ITEMS_MAX_ATTEMPTS}")
                time_module.sleep(wait)
                attempts += 1
                add_result = self.add_coupon_items(coupon_id, vendor_item_ids_list)
                print(f"[COUPON] add_result(retry {attempts}): {add_result}")
            result['add_items_attempts'] = attempts

            # [CIR08] 충돌 감지 → 충돌 쿠폰 파기 후 재시도
            failed_items = add_result.get('failed_items', [])
            if failed_items:
                for fi in failed_items:
                    reason = fi.get('reason', '')
                    if '[CIR08]' in reason:
                        # 충돌 쿠폰 ID 추출: "...another coupon (12345678)."
                        import re
                        match = re.search(r'another coupon \((\d+)\)', reason)
                        if match:
                            conflict_coupon_id = int(match.group(1))
                            conflict_vid = fi.get('vendorItemId')
                            print(f"[COUPON] CIR08 conflict: vendorItem {conflict_vid} blocked by coupon {conflict_coupon_id}")

                            # 충돌 상대가 방금 만든 이 쿠폰이면, 타임아웃 난 첫 요청이 사실은 들어간 것이다.
                            # 이미 연결됐으니 성공이고, 제 쿠폰을 파기하면 안 된다.
                            if conflict_coupon_id == int(coupon_id):
                                print(f"[COUPON] vendorItem {conflict_vid} 는 이미 이 쿠폰({coupon_id})에 연결돼 있다 → 연결 성공으로 처리")
                                result['items_added'] = True
                                continue

                            # 보호 쿠폰(수동관리 특가 등) 이면 자동파기 금지 — _is_fixed 와 별개 레이어
                            if self._is_protected_coupon(conflict_coupon_id, protected_patterns):
                                print(f"[COUPON] Conflict coupon {conflict_coupon_id} is PROTECTED - skip destroy")
                                result['items_added'] = False
                                result['blocked_by_protected'] = {
                                    'coupon_id': conflict_coupon_id,
                                    'vendor_item_id': conflict_vid,
                                    'reason': reason
                                }
                                continue

                            # 충돌 쿠폰이 고정 쿠폰인지 확인
                            is_fixed = self._is_fixed_coupon(conflict_coupon_id)

                            if is_fixed:
                                print(f"[COUPON] Conflict coupon {conflict_coupon_id} is FIXED - cannot auto-resolve")
                                result['items_added'] = False
                                result['blocked_by_fixed'] = {
                                    'coupon_id': conflict_coupon_id,
                                    'vendor_item_id': conflict_vid,
                                    'reason': reason
                                }
                            else:
                                # 자동 쿠폰 → 파기 후 재시도
                                print(f"[COUPON] Cancelling conflict coupon {conflict_coupon_id}...")
                                _ok, _err = coupon_sure.cancel_sure(self, conflict_coupon_id)
                                cancel_r = {"success": _ok, "error": _err}
                                if cancel_r.get('success'):
                                    print(f"[COUPON] Conflict coupon cancelled. Retrying add_items...")
                                    time_module.sleep(2)
                                    retry_result = self.add_coupon_items(coupon_id, vendor_item_ids_list)
                                    print(f"[COUPON] Retry result: {retry_result}")
                                    
                                    retry_failed = retry_result.get('failed_items', [])
                                    if retry_result.get('item_add_confirmed') or (
                                            not retry_failed and retry_result.get('success')
                                            and self._linked_after_request(coupon_id, vendor_item_ids_list)):
                                        result['items_added'] = True
                                        result['conflict_resolved'] = conflict_coupon_id
                                    else:
                                        result['items_added'] = False
                                        result['items_add_error'] = retry_result
                                else:
                                    print(f"[COUPON] Failed to cancel conflict coupon {conflict_coupon_id}")
                                    result['items_added'] = False
                                    result['items_add_error'] = cancel_r
                        else:
                            result['items_added'] = False
                            result['items_add_error'] = add_result
            elif add_result.get('item_add_confirmed'):
                result['items_added'] = True
            elif add_result.get('success', False):
                # 5번 내내 REQUESTED(처리 중) — 성공으로 적지 않는다(12-10 16:52: 실제 연결 0 인데 성공으로 적음).
                # 쿠폰의 옵션 목록에 보이면 연결, 아니면 실패.
                if self._linked_after_request(coupon_id, vendor_item_ids_list):
                    result['items_added'] = True
                else:
                    result['items_added'] = False
                    result['items_add_error'] = {"error": "상품 연결이 REQUESTED 로 끝남 — 옵션 목록에 안 보임",
                                                 "add_result": add_result}
            else:
                result['items_added'] = False
                result['items_add_error'] = add_result

            # 차단기: 재시도까지 하고도 전송 실패로 끝난 옵션이 연달아 나오면 쿠팡 API 장애다.
            # 그때는 재시도를 멈춰 사이클(8그룹 순차)이 수십 분씩 늘어지지 않게 한다. 한 번 연결되면 초기화.
            if result.get('items_added'):
                CoupangAPI._add_items_fail_streak = 0
            elif _transport_failed(add_result):
                CoupangAPI._add_items_fail_streak += 1

            result['coupon_id'] = coupon_id
        else:
            print(f"[COUPON] Warning: coupon created but couponId not confirmed (requestedId: {requested_id})")
            result['items_added'] = False
        
        result['requested_id'] = requested_id
        return result
    
    def _linked_after_request(self, coupon_id, vendor_item_ids):
        """연결 요청이 DONE 을 못 받았을 때 — 쿠폰의 옵션 목록에 실제로 보이나(조회 못 하면 False)."""
        try:
            return coupon_sure.linked(self, coupon_id, vendor_item_ids) is True
        except Exception as e:
            print(f"[COUPON] 연결 확인 조회 실패: {e}")
            return False

    def _is_fixed_coupon(self, coupon_id):
        """고정 쿠폰 여부 확인
        
        고정 쿠폰: "본사이언스 2천원 할인쿠폰" 등 (여러 상품에 범용 적용, 상품명 없음)
        자동 쿠폰: "본사이언스 레스베라트롤 할인쿠폰 14,100원" 등 (특정 상품 전용, 상품명 있음)
        
        판별 기준: 쿠폰명에 상품 관련 키워드가 있으면 자동(파기 가능), 없으면 고정(파기 불가)
        """
        fixed_keywords = ['2천원', '3천원', '5천원', '1만원', '피크하이트']
        product_keywords = ['레스베라트롤', 'NMN', 'nmn', '프라임', 'PRIME', '닥터스', 'DiGU', '디구',
                           '멜라토닌', '피크하이트', '그로우', '증량']
        
        coupons_result = self.get_coupons("APPLIED")
        if not coupons_result.get('success'):
            return False
        
        coupon_data = coupons_result.get('data', {})
        if isinstance(coupon_data, dict):
            inner = coupon_data.get('data', {})
            if isinstance(inner, dict):
                coupon_list = inner.get('content', [])
            else:
                coupon_list = []
        else:
            coupon_list = []
        
        for c in coupon_list:
            if c.get('couponId') == coupon_id:
                name = c.get('promotionName', '')
                
                # 상품 관련 키워드가 있으면 → 특정 상품 전용 쿠폰 → 고정 아님 (파기 가능)
                if any(pk in name for pk in product_keywords):
                    print(f"[FIXED_CHECK] {coupon_id} '{name}' → product keyword found → NOT fixed (can cancel)")
                    return False
                
                # 상품 키워드 없고 고정 키워드 있으면 → 고정 쿠폰 (파기 불가)
                if any(fk in name for fk in fixed_keywords):
                    print(f"[FIXED_CHECK] {coupon_id} '{name}' → fixed keyword found, no product keyword → FIXED")
                    return True
                
                # 어느 쪽에도 안 걸리면 → 안전하게 고정 아님
                print(f"[FIXED_CHECK] {coupon_id} '{name}' → no match → NOT fixed")
                return False
        
        print(f"[FIXED_CHECK] {coupon_id} not found in coupon list → NOT fixed")
        return False

    def _is_protected_coupon(self, coupon_id, patterns):
        """충돌 쿠폰이 protected 패턴에 매칭되는 수동관리 특가쿠폰인지 확인.
        [CIR08] 자동파기 경로에서 파기 전 방어용. 매칭 시 True → 파기 금지."""
        if not patterns:
            return False
        coupons_result = self.get_coupons("APPLIED")
        if not coupons_result.get('success'):
            return False
        coupon_data = coupons_result.get('data', {})
        coupon_list = []
        if isinstance(coupon_data, dict):
            inner = coupon_data.get('data', {})
            if isinstance(inner, dict):
                coupon_list = inner.get('content', [])
        for c in coupon_list:
            if c.get('couponId') == coupon_id:
                name = c.get('promotionName', '')
                if matches_protected_pattern(name, patterns):
                    print(f"[PROTECTED_CHECK] {coupon_id} '{name}' → protected pattern match → PROTECTED (skip destroy)")
                    return True
                return False
        return False

    def add_coupon_items(self, coupon_id, vendor_item_ids):
        """기존 쿠폰에 상품 추가 (v1 API) - 비동기 상태 확인 포함"""
        # v1 엔드포인트: POST /coupons/{couponId}/items
        path = f"/v2/providers/fms/apis/api/v1/vendors/{self.vendor_id}/coupons/{coupon_id}/items"
        
        if isinstance(vendor_item_ids, (int, str)):
            vendor_item_ids = [int(vendor_item_ids)]
        else:
            vendor_item_ids = [int(vid) for vid in vendor_item_ids]
        
        data = {
            "vendorItems": vendor_item_ids
        }
        
        print(f"[ADD_ITEMS] couponId={coupon_id}, vendorItems={vendor_item_ids}")
        result = self._request("POST", path, data=data)
        print(f"[ADD_ITEMS] response: {result}")
        
        # 비동기 상태 확인 - requestedId가 있으면 폴링
        if result.get('success'):
            response_data = result.get('data', {})
            requested_id = None
            
            # requestedId 추출 (다양한 응답 구조 대응)
            if isinstance(response_data, dict):
                inner_data = response_data.get('data', {})
                if isinstance(inner_data, dict):
                    content = inner_data.get('content', inner_data)
                    if isinstance(content, dict):
                        requested_id = content.get('requestedId')
            
            if requested_id:
                result['requested_id'] = requested_id
                print(f"[ADD_ITEMS] requestedId: {requested_id}, polling status...")
                
                # Wait max 10 seconds (2s x 5 attempts)
                for i in range(5):
                    time_module.sleep(2)
                    status_result = self.get_item_add_status(coupon_id, requested_id)
                    
                    if status_result.get('success'):
                        status_data = status_result.get('data', {})
                        status = None
                        failed_items = []
                        succeeded = 0
                        
                        if isinstance(status_data, dict):
                            inner_data = status_data.get('data', {})
                            if isinstance(inner_data, dict):
                                content = inner_data.get('content', inner_data)
                                if isinstance(content, dict):
                                    status = content.get('status')
                                    failed_items = content.get('failedVendorItems', [])
                                    succeeded = content.get('succeeded', 0)
                                else:
                                    status = inner_data.get('status')
                        
                        print(f"[ADD_ITEMS] Poll {i+1}/5: status={status}, succeeded={succeeded}, failed={len(failed_items)}")
                        
                        if status in ['COMPLETED', 'DONE']:
                            result['item_add_confirmed'] = True
                            result['succeeded_count'] = succeeded
                            print(f"[ADD_ITEMS] SUCCESS! {succeeded} items added")
                            break
                        elif status in ['FAILED', 'FAIL']:
                            result['item_add_failed'] = True
                            result['failed_items'] = failed_items
                            print(f"[ADD_ITEMS] FAILED! Failed items: {failed_items}")
                            break
                    else:
                        print(f"[ADD_ITEMS] Poll {i+1}/5: status check failed: {status_result}")
            else:
                print(f"[ADD_ITEMS] No requestedId in response")
        
        return result
    
    def get_item_add_status(self, coupon_id, request_id):
        """상품 추가 요청 상태 확인 - 공통 요청상태 확인 API 사용"""
        # 올바른 경로: /v2/providers/fms/apis/api/v1/vendors/{vendorId}/requested/{requestedId}
        path = f"/v2/providers/fms/apis/api/v1/vendors/{self.vendor_id}/requested/{request_id}"
        result = self._request("GET", path)
        print(f"[ITEM_STATUS] requestedId={request_id}, result: {result}")
        return result
    
    def cancel_coupon(self, coupon_id):
        """즉시할인쿠폰 파기 (v1 API - PUT + action=expire)"""
        # v1 엔드포인트: PUT /coupons/{couponId}?action=expire
        path = f"/v2/providers/fms/apis/api/v1/vendors/{self.vendor_id}/coupons/{coupon_id}"
        query = "action=expire"
        
        result = self._request("PUT", path, query)
        print(f"[쿠폰 파기] couponId={coupon_id}, 결과: {result}")
        return result
    
    def get_coupon_request_status(self, request_id):
        """쿠폰 요청 상태 확인 (비동기 결과) - v1 API"""
        # 올바른 경로: /requested/{requestedId}
        path = f"/v2/providers/fms/apis/api/v1/vendors/{self.vendor_id}/requested/{request_id}"
        result = self._request("GET", path)
        print(f"[요청상태] requestedId={request_id}, 결과: {result}")
        return result
    
    def get_coupon_list(self, status="APPLIED"):
        """활성 쿠폰 목록 (간편 조회)"""
        return self.get_coupons(status)
    
    def get_coupons_by_vendor_item(self, vendor_item_id):
        """특정 상품(vendorItemId)에 연결된 쿠폰 조회"""
        # API: GET /v2/providers/fms/apis/api/v1/vendors/{vendorId}/coupons/items/{vendorItemId}
        path = f"/v2/providers/fms/apis/api/v1/vendors/{self.vendor_id}/coupons/items/{vendor_item_id}"
        result = self._request("GET", path)
        print(f"[ITEM_COUPONS] vendorItemId={vendor_item_id}, result: {result}")
        return result
    
    def cancel_coupons_for_item(self, vendor_item_id, fixed_keywords=None):
        """특정 상품에 연결된 모든 쿠폰 파기 (고정 쿠폰은 파기 불가 알림)
        
        Returns:
            dict: {
                'cancelled': [파기된 coupon_id 리스트],
                'blocked': [{'coupon_id':..., 'name':..., 'reason':...}]  # 고정 쿠폰으로 차단된 목록
            }
        """
        if fixed_keywords is None:
            fixed_keywords = ['2천원', '3천원', '5천원', '1만원', '피크하이트']
        
        cancelled = []
        blocked = []
        result = self.get_coupons_by_vendor_item(vendor_item_id)
        
        if not result.get('success'):
            print(f"[CANCEL_FOR_ITEM] Failed to get coupons for {vendor_item_id}")
            return {'cancelled': cancelled, 'blocked': blocked}
        
        # 응답 구조 파싱
        response_data = result.get('data', {})
        coupon_list = []
        
        if isinstance(response_data, dict):
            inner_data = response_data.get('data', {})
            if isinstance(inner_data, dict):
                content = inner_data.get('content', [])
                if isinstance(content, list):
                    coupon_list = content
                elif isinstance(content, dict):
                    coupon_list = [content]
        
        for coupon in coupon_list:
            coupon_id = coupon.get('couponId')
            promo_name = coupon.get('promotionName', '')
            status = coupon.get('status', '')
            
            if not coupon_id:
                continue
            
            # 이미 파기된 쿠폰은 스킵
            if status in ['EXPIRED', 'CANCELLED']:
                print(f"[CANCEL_FOR_ITEM] Already expired: {coupon_id} ({status})")
                continue
            
            # 고정 쿠폰 → 파기 불가, blocked 목록에 추가
            if any(kw in promo_name for kw in fixed_keywords):
                print(f"[CANCEL_FOR_ITEM] BLOCKED by fixed coupon: {promo_name} (ID: {coupon_id})")
                blocked.append({
                    'coupon_id': coupon_id,
                    'name': promo_name,
                    'reason': f"고정 쿠폰 '{promo_name}'에 묶여있음. WING에서 수동 해제 필요."
                })
                continue
            
            print(f"[CANCEL_FOR_ITEM] Cancelling: {promo_name} (ID: {coupon_id}, status: {status})")
            cancel_result = self.cancel_coupon(coupon_id)
            
            if cancel_result.get('success'):
                cancelled.append(coupon_id)
                print(f"[CANCEL_FOR_ITEM] Cancelled: {coupon_id}")
            else:
                print(f"[CANCEL_FOR_ITEM] Failed to cancel {coupon_id}: {cancel_result}")
        
        return {'cancelled': cancelled, 'blocked': blocked}


# ==================== 슬랙 알림 (잔디에서 전환) ====================

def is_quiet_hours():
    """야간 시간 체크 (한국 시간 23:00 ~ 09:00)"""
    now = get_kst_now()
    hour = now.hour
    return hour >= 23 or hour < 9


def send_jandi_notification(title, body, color="blue", force=False):
    """슬랙 웹훅으로 알림 전송 (함수명은 호환성을 위해 유지)
    
    Quiet hours (KST):
    - 평일 20:00~09:00, 주말: 알림 억제
    - 단, color="red" (에러) 또는 force=True는 항상 발송
    """
    # quiet hours 체크 (에러/강제가 아닌 경우만)
    if not force and color != "red":
        is_quiet, reason = _is_jandi_quiet_hours()
        if is_quiet:
            print(f"[SLACK] quiet hours 억제 ({reason}): {title}")
            return True  # 성공으로 처리 (에러 아님)
    
    config = load_config()
    if not config:
        return False
    
    webhook_url = get_jandi_webhook(config)
    if not webhook_url:
        print("슬랙 웹훅 URL이 설정되지 않음")
        return False
    
    color_map = {
        "green": "#2ECC71",
        "yellow": "#F1C40F",
        "red": "#E74C3C",
        "blue": "#3498DB"
    }
    
    payload = {
        "text": title,
        "attachments": [{
            "color": color_map.get(color, "#3498DB"),
            "title": "상세",
            "text": body
        }]
    }
    
    try:
        data = json.dumps(payload).encode('utf-8')
        req = urllib.request.Request(
            webhook_url,
            data=data,
            headers={"Content-Type": "application/json"}
        )
        with urllib.request.urlopen(req, timeout=10) as response:
            return response.status == 200
    except Exception as e:
        print(f"슬랙 알림 실패: {e}")
        return False


def _convert_4byte_emoji(text):
    """4바이트 유니코드 이모지를 HTML 엔티티로 변환 (HTML body용)"""
    result = []
    for ch in text:
        if ord(ch) > 0xFFFF:
            result.append(f'&#{ord(ch)};')
        else:
            result.append(ch)
    return ''.join(result)


def _replace_4byte_emoji(text):
    """4바이트 이모지를 BMP 대체 문자로 변환 (이메일 제목/본문용)"""
    replacements = {
        '🏷️': '[가격]', '🏷': '[가격]',
        '🤖': '[AUTO]', '📊': '[통계]', '📈': '[상승]', '📉': '[하락]',
        '🔍': '[검색]', '👉': '>>', '💰': '[원]', '📌': '[!]', '🔔': '[알림]',
        '🎯': '[타겟]', '💡': '[TIP]', '⚡': '[번개]', '🚨': '[경고]', '🛒': '[장바구니]',
        '📦': '[상품]', '🎫': '[쿠폰]', '🧹': '[정리]',
    }
    for emoji, replacement in replacements.items():
        text = text.replace(emoji, replacement)
    # 나머지 4바이트 이모지 제거
    return ''.join(ch for ch in text if ord(ch) <= 0xFFFF)


def send_email_notification(subject, body_text, html_body=None):
    """Apps Script 웹 앱을 통한 이메일 알림 발송 — 현재 비활성화 (Slack으로 대체)"""
    return True  # 이메일 비활성화 — Slack 알림으로 충분
    config = load_config()
    if not config:
        return False
    
    webhook_url = config.get('global_settings', {}).get('email_webhook_url', '')
    if not webhook_url:
        print("[EMAIL] email_webhook_url이 설정되지 않음")
        return False
    
    payload = {
        "subject": _replace_4byte_emoji(subject),
        "body": _replace_4byte_emoji(body_text),
    }
    if html_body:
        payload["html_body"] = _convert_4byte_emoji(html_body)
    
    try:
        data = json.dumps(payload, ensure_ascii=False).encode('utf-8')
        req = urllib.request.Request(
            webhook_url,
            data=data,
            headers={"Content-Type": "application/json; charset=utf-8"},
            method="POST"
        )
        # Apps Script는 302 리다이렉트를 하므로 직접 처리
        import urllib.request as url_req
        opener = url_req.build_opener(url_req.HTTPRedirectHandler)
        with opener.open(req, timeout=30) as response:
            result = response.read().decode('utf-8')
            print(f"[EMAIL] 발송 성공: {result[:100]}")
            return True
    except Exception as e:
        print(f"[EMAIL] 발송 실패: {e}")
        return False


def build_auto_check_email(groups_result, checked_at):
    """자동 체크 결과를 이메일 HTML로 변환"""
    subject = f"[가격관리] 자동 체크 결과 ({checked_at})"
    
    rows = ""
    for gk, gr in groups_result.items():
        channel = gr.get('channel', 'C')
        name = f"[{channel}] {gr.get('name', gk)}"
        auto = '🤖 ON' if gr.get('auto_mode') else '⏸️ OFF'
        crawl = gr.get('crawl', '-')
        changed = '📊 변동!' if gr.get('price_changed') else '변동 없음'
        
        if gr.get('applied') and not gr.get('partial_fail'):
            applied = f"✅ {gr.get('apply_detail', '성공')}"
            row_color = '#e8f5e9'
        elif gr.get('applied') and gr.get('partial_fail'):
            applied = f"⚠️ {gr.get('apply_detail', '부분 실패')}"
            row_color = '#fff3e0'
        elif gr.get('auto_mode'):
            applied = f"❌ {gr.get('apply_error', '실패')}"
            row_color = '#ffebee'
        else:
            applied = '— (auto OFF)'
            row_color = '#f5f5f5'
        
        rows += f"""<tr style="background:{row_color}">
            <td style="padding:8px;border:1px solid #ddd;font-weight:bold">{name}</td>
            <td style="padding:8px;border:1px solid #ddd;text-align:center">{auto}</td>
            <td style="padding:8px;border:1px solid #ddd">{crawl}</td>
            <td style="padding:8px;border:1px solid #ddd">{changed}</td>
            <td style="padding:8px;border:1px solid #ddd">{applied}</td>
        </tr>"""
    
    html = f"""
    <div style="font-family:Arial,sans-serif;max-width:600px;margin:0 auto">
        <div style="background:#1a1a2e;color:white;padding:20px;border-radius:10px 10px 0 0">
            <h2 style="margin:0">🏷️ 가격관리 자동 체크 결과</h2>
            <p style="margin:5px 0 0;opacity:0.8">{checked_at}</p>
        </div>
        <div style="padding:20px;background:white;border:1px solid #ddd">
            <table style="width:100%;border-collapse:collapse">
                <tr style="background:#1a1a2e;color:white">
                    <th style="padding:10px;text-align:left">그룹</th>
                    <th style="padding:10px;text-align:center">모드</th>
                    <th style="padding:10px">크롤링</th>
                    <th style="padding:10px">가격변동</th>
                    <th style="padding:10px">쿠폰발행</th>
                </tr>
                {rows}
            </table>
        </div>
        <div style="padding:15px;background:#f8f9fa;border-radius:0 0 10px 10px;border:1px solid #ddd;border-top:0;font-size:12px;color:#666">
            <p>이 메일은 가격관리 시스템에서 자동 발송되었습니다.</p>
            <p><a href="https://coupang-price-manager-221865276835.asia-northeast3.run.app">관리 대시보드 바로가기</a></p>
        </div>
    </div>"""
    
    # 텍스트 버전
    text = f"가격관리 자동 체크 결과 ({checked_at})\n\n"
    for gk, gr in groups_result.items():
        channel = gr.get('channel', 'C')
        name = f"[{channel}] {gr.get('name', gk)}"
        text += f"{name}: 크롤링={gr.get('crawl','-')}, 변동={'있음' if gr.get('price_changed') else '없음'}, "
        text += f"쿠폰={'발행' if gr.get('applied') else 'OFF/실패'}\n"
    
    return subject, text, html


# ==================== 경쟁사 크롤링 ====================

def _extract_price_from_html(html, url):
    """HTML에서 쿠팡 가격 추출 (공통 로직)"""
    price = None
    name = ""
    
    # 방법 1: final-price-amount 클래스 (최우선)
    match = re.search(r'final-price-amount[^>]*>(\d{1,3}(?:,\d{3})+)원', html)
    if match:
        price = int(match.group(1).replace(',', ''))
    
    # 방법 2: prod-sale-price (구 구조)
    if not price:
        match = re.search(r'prod-sale-price[^>]*total-price[^>]*>(\d{1,3}(?:,\d{3})+)', html)
        if match:
            price = int(match.group(1).replace(',', ''))
    
    # 방법 3: 정규식 가격 패턴 (첫 번째 만원 이상 가격)
    if not price:
        all_prices = re.findall(r'(\d{1,3}(?:,\d{3})+)원', html[:50000])
        for p in all_prices:
            val = int(p.replace(',', ''))
            if 5000 < val < 500000:
                price = val
                break
    
    # 상품명 추출
    title_match = re.search(r'<title[^>]*>([^<]+)</title>', html)
    if title_match:
        name = title_match.group(1).strip()
        name = re.sub(r'\s*[-|]\s*쿠팡!?\s*$', '', name)
    
    if price:
        return {"success": True, "price": price, "name": name, "url": url}
    else:
        return {"success": False, "error": "가격을 찾을 수 없습니다", "url": url}


def _crawl_with_scrape_do(clean_url, api_key):
    """Scrape.do로 크롤링 (super=true, 10크레딧)"""
    import requests as http_req
    from urllib.parse import quote
    
    encoded_url = quote(clean_url, safe='')
    response = http_req.get(
        f'https://api.scrape.do?token={api_key}&url={encoded_url}&super=true',
        timeout=90
    )
    
    if response.status_code == 200 and len(response.text) > 5000:
        # 봇 차단 페이지 감지
        if 'akamai' in response.text[:3000].lower() or 'Access denied' in response.text[:3000]:
            return None, "Scrape.do: Akamai 봇 차단"
        return response.text, None
    else:
        return None, f"Scrape.do: status={response.status_code}, len={len(response.text)}"


def _crawl_with_scraperapi(clean_url, api_key, use_premium=False):
    """ScraperAPI로 크롤링"""
    import requests as http_req
    
    params = {
        "api_key": api_key,
        "url": clean_url,
        "country_code": "kr"
    }
    if use_premium:
        params["premium"] = "true"
    
    response = http_req.get(
        "https://api.scraperapi.com",
        params=params,
        timeout=90
    )
    
    if response.status_code == 200 and len(response.text) > 1000:
        return response.text, None
    else:
        return None, f"ScraperAPI: status={response.status_code}, len={len(response.text)}"


def crawl_coupang_price(url, use_premium=False):
    """쿠팡 상품 페이지에서 가격 크롤링
    
    순서: Scrape.do (super) → ScraperAPI → ScraperAPI (premium)
    
    Args:
        url: 쿠팡 상품 URL
        use_premium: True면 ScraperAPI premium 프록시 사용
    
    Returns:
        dict: {success: bool, price: int, name: str, error: str, source: str}
    """
    config = load_config()
    global_settings = config.get('global_settings', {}) if config else {}
    scrape_do_key = global_settings.get('scrape_do_api_key', '')
    scraper_api_key = global_settings.get('scraper_api_key', '')
    
    if not scrape_do_key and not scraper_api_key:
        return {"success": False, "error": "크롤링 API 키가 설정되지 않음 (scrape_do_api_key 또는 scraper_api_key)"}
    
    try:
        from urllib.parse import urlparse, urlunparse, parse_qs, urlencode
        
        # URL 정리: vendorItemId만 유지, 나머지 params 제거
        parsed = urlparse(url)
        params = parse_qs(parsed.query)
        keep_params = {}
        if 'vendorItemId' in params:
            keep_params['vendorItemId'] = params['vendorItemId'][0]
        clean_query = urlencode(keep_params)
        clean_url = urlunparse((parsed.scheme, parsed.netloc, parsed.path, '', clean_query, ''))
        print(f"[CRAWL] URL: {clean_url}")
        
        # 1순위: Scrape.do (super=true)
        if scrape_do_key:
            try:
                print(f"[CRAWL] Scrape.do (super) 시도...")
                html, error = _crawl_with_scrape_do(clean_url, scrape_do_key)
                if html:
                    result = _extract_price_from_html(html, url)
                    result['source'] = 'scrape.do'
                    if result['success']:
                        print(f"[CRAWL] ✅ Scrape.do 성공: {result['price']:,}원")
                        return result
                    else:
                        print(f"[CRAWL] Scrape.do 페이지 OK but 가격 못 찾음")
                else:
                    print(f"[CRAWL] Scrape.do 실패: {error}")
            except Exception as e:
                print(f"[CRAWL] Scrape.do 예외: {e}")
        
        # 2순위: ScraperAPI
        if scraper_api_key:
            try:
                premium_flag = use_premium
                print(f"[CRAWL] ScraperAPI {'(premium)' if premium_flag else '(일반)'} 시도...")
                html, error = _crawl_with_scraperapi(clean_url, scraper_api_key, premium_flag)
                if html:
                    result = _extract_price_from_html(html, url)
                    result['source'] = f"scraperapi{'_premium' if premium_flag else ''}"
                    if result['success']:
                        print(f"[CRAWL] ✅ ScraperAPI 성공: {result['price']:,}원")
                        return result
                    else:
                        print(f"[CRAWL] ScraperAPI 페이지 OK but 가격 못 찾음")
                else:
                    print(f"[CRAWL] ScraperAPI 실패: {error}")
            except Exception as e:
                print(f"[CRAWL] ScraperAPI 예외: {e}")
        
        return {"success": False, "error": "모든 크롤링 서비스 실패", "url": url}
    
    except Exception as e:
        return {"success": False, "error": f"크롤링 오류: {str(e)}", "url": url}


def crawl_competitor_prices_api(product_group, silent_jandi=False):
    """[구 경로 — 유료 프록시] 제품 그룹의 모든 경쟁사 가격 크롤링 (재시도 포함)

    2026-08-20 부로 기본 경로가 아니다. COMPETITOR_SOURCE=api 로 되돌릴 때만 쓴다.
    크레딧이 다시 충전되면 즉시 복귀 가능하도록 삭제하지 않고 남겨둔다.

    Args:
        product_group: 제품 그룹 설정 dict

    Returns:
        list: 각 경쟁사의 크롤링 결과
    """
    MAX_RETRIES = 3
    RETRY_DELAYS = [15, 30, 60]  # 점진적 증가: 15초, 30초, 60초
    
    results = []
    competitors = product_group.get('competitors', [])
    group_name = product_group.get('name', '')
    
    for competitor in competitors:
        url = competitor.get('url')
        if not url:
            continue
        
        result = None
        
        # 최대 3회 재시도 (마지막만 premium 프록시)
        for attempt in range(1, MAX_RETRIES + 1):
            is_last = (attempt == MAX_RETRIES)
            result = crawl_coupang_price(url, use_premium=is_last)
            result['competitor_id'] = competitor.get('id', '')
            result['competitor_name'] = competitor.get('name', '')
            
            if result['success']:
                # 크롤링된 가격이 0이면 실패 처리
                if result.get('price', 0) <= 0:
                    result['success'] = False
                    result['error'] = '크롤링된 가격이 0원 (비정상)'
                else:
                    break  # 성공하면 루프 탈출
            
            if attempt < MAX_RETRIES:
                delay = RETRY_DELAYS[attempt - 1] if attempt - 1 < len(RETRY_DELAYS) else RETRY_DELAYS[-1]
                print(f"[CRAWL] {competitor.get('name')} 재시도 {attempt}/{MAX_RETRIES}... {delay}초 후 ({result.get('error', '')})")
                time_module.sleep(delay)
        
        if result['success']:
            # 가격 업데이트
            competitor['last_price'] = result['price']
            competitor['last_checked'] = format_kst_datetime()
        else:
            # 3회 실패 시 경고
            old_price = competitor.get('last_price', 0)
            print(f"[CRAWL] ⚠️ {competitor.get('name')} 크롤링 {MAX_RETRIES}회 실패. 이전 가격 유지: {old_price:,}원")
            result['old_price_kept'] = old_price
            
            if not silent_jandi:
                send_jandi_notification(
                    f"⚠️ [{group_name}] 경쟁사 크롤링 실패",
                    f"{competitor.get('name')}: {MAX_RETRIES}회 시도 실패\n오류: {result.get('error', '알 수 없음')}\n\n이전 가격 {old_price:,}원으로 유지됩니다.\n수동 확인 필요: {url}",
                    "yellow"
                )
        
        results.append(result)
        
        # 연속 요청 방지 (1초 대기)
        time_module.sleep(1)
    
    return results


# ==================== 경쟁가 = BQ(clo-b 브라우저 수집) 읽기 ====================

_competitor_bq_cache = {"at": 0.0, "snap": None}


def _parse_competitor_url(url):
    """경쟁사 URL → (product_id, vendor_item_id). 없으면 ''."""
    if not url or not isinstance(url, str):
        return '', ''
    m = re.search(r'/vp/products/(\d+)', url)
    pid = m.group(1) if m else ''
    m2 = re.search(r'[?&]vendorItemId=(\d+)', url)
    vid = m2.group(1) if m2 else ''
    return pid, vid


def _pack_from_raw_note(raw_note):
    """collect.js 가 raw_note 에 심은 'pack=N' 파싱. 없으면 None.

    BQ 스키마에 pack_count 컬럼을 만들지 않고 raw_note 에 담는 이유: 스키마 변경(ALTER)은
    적재기·소비자 양쪽 배포가 맞물려야 해서, 컬럼이 생기기 전 배포가 들어가면 insert 가 통째로
    실패한다. raw_note 는 이미 있는 컬럼이라 어느 쪽이 먼저 배포돼도 깨지지 않는다."""
    if not raw_note:
        return None
    m = re.search(r'pack=(\d+)', str(raw_note))
    if not m:
        return None
    try:
        n = int(m.group(1))
    except (TypeError, ValueError):
        return None
    if n < 1 or n > 24:
        return None
    return n


def _competitor_bq_snapshot(force=False):
    """(product_id, vendor_item_id) 별 최신 1행 스냅샷. 사이클당 1회만 BQ 를 친다.

    returns {"exact": {(pid,vid): row}, "by_pid": {pid: [row,...]}} 또는 실패 시 None.
    row = {product_id, vendor_item_id, final_price, collected_at(datetime), collected_at_str,
           pack, option_name, product_name}"""
    now_s = time_module.time()
    cached = _competitor_bq_cache.get("snap")
    if (not force and cached is not None
            and (now_s - (_competitor_bq_cache.get("at") or 0)) < COMPETITOR_BQ_CACHE_SEC):
        return cached

    if not HAS_BIGQUERY:
        print("[COMP-BQ] google-cloud-bigquery 미설치 — 스냅샷 없음")
        return None
    client = get_bigquery_client()
    if client is None:
        print("[COMP-BQ] BigQuery 클라이언트 생성 실패 — 스냅샷 없음")
        return None

    sql = f"""
    SELECT product_id, vendor_item_id, final_price, collected_at, raw_note, product_name
    FROM (
      SELECT product_id,
             IFNULL(vendor_item_id, '') AS vendor_item_id,
             final_price, collected_at, raw_note, product_name,
             ROW_NUMBER() OVER (
               PARTITION BY product_id, IFNULL(vendor_item_id, '')
               ORDER BY collected_at DESC
             ) AS rn
      FROM `{COMPETITOR_BQ_TABLE}`
      WHERE source = 'pdp'
        AND IFNULL(is_ours, FALSE) = FALSE
        AND final_price > 0
        AND collected_date >= DATE_SUB(CURRENT_DATE('Asia/Seoul'), INTERVAL @days DAY)
    )
    WHERE rn = 1
    """
    try:
        job_config = bigquery.QueryJobConfig(query_parameters=[
            bigquery.ScalarQueryParameter("days", "INT64", COMPETITOR_BQ_LOOKBACK_DAYS)
        ])
        rows = list(client.query(sql, job_config=job_config).result())
    except Exception as e:
        print(f"[COMP-BQ] 조회 실패: {e}")
        return None

    exact, by_pid = {}, {}
    for r in rows:
        ts = r.collected_at
        if ts is None:
            continue
        ts_kst = ts.astimezone(KST)
        item = {
            "product_id": str(r.product_id or ''),
            "vendor_item_id": str(r.vendor_item_id or ''),
            "final_price": int(r.final_price or 0),
            "collected_at": ts_kst,
            # ★ 소비측 last_checked 로 그대로 들어가는 값 — now() 아님, BQ collected_at ★
            "collected_at_str": format_kst_datetime(ts_kst),
            "pack": _pack_from_raw_note(r.raw_note),
            "product_name": r.product_name or '',
        }
        exact[(item["product_id"], item["vendor_item_id"])] = item
        by_pid.setdefault(item["product_id"], []).append(item)
    for pid in by_pid:
        by_pid[pid].sort(key=lambda x: x["collected_at"], reverse=True)

    snap = {"exact": exact, "by_pid": by_pid}
    _competitor_bq_cache["snap"] = snap
    _competitor_bq_cache["at"] = now_s
    print(f"[COMP-BQ] 스냅샷 갱신: {len(exact)}개 옵션 / {len(by_pid)}개 상품 "
          f"(최근 {COMPETITOR_BQ_LOOKBACK_DAYS}일)")
    return snap


def build_pack_prices(rows, rep_price, rep_pack):
    """같은 상품(product_id)의 옵션 행들 → {병수: {price, vendor_item_id, collected_at, option_name}}.

    위생검사: 병당 단가가 대표 옵션 병당 단가의 [PACK_UNIT_BAND_LO, HI] 밖이면 버린다.
    옵션명 오파싱(예: 3병 묶음을 1병으로 읽음) 한 건이 그룹 전체 목표가를 무너뜨리는 걸 막는다.
    같은 병수가 여럿이면 낮은 가격을 취한다(고객이 실제로 고르는 쪽)."""
    out = {}
    if not rows:
        return out
    rp = rep_pack if rep_pack else 1
    if rep_price is None or rep_price <= 0 or rp <= 0:
        return out
    rep_unit = rep_price / float(rp)
    if rep_unit <= 0:
        return out
    for r in rows:
        pack = r.get("pack")
        price = r.get("final_price")
        if pack is None or price is None or price <= 0:
            continue
        unit = price / float(pack)
        if not (rep_unit * PACK_UNIT_BAND_LO <= unit <= rep_unit * PACK_UNIT_BAND_HI):
            print(f"[COMP-BQ][SKIP] pid={r.get('product_id')} vid={r.get('vendor_item_id')} "
                  f"{pack}병 {price:,}원 = 병당 {unit:,.0f} (대표 병당 {rep_unit:,.0f} 대비 "
                  f"{unit / rep_unit:.2f}배) — 위생검사 탈락, 옵션명 파싱 확인 필요")
            continue
        key = str(pack)
        prev = out.get(key)
        if prev is not None and prev.get("price") is not None and prev["price"] <= price:
            continue
        out[key] = {
            "price": int(price),
            "vendor_item_id": r.get("vendor_item_id", ''),
            "collected_at": r.get("collected_at_str"),
            "option_name": (r.get("product_name") or '')[:60],
        }
    return out


def crawl_competitor_prices_bq(product_group, silent_jandi=False):
    """[기본 경로] 경쟁가를 BQ(clo-b 브라우저 수집)에서 읽는다. 외부 API 호출 없음·비용 0.

    반환 구조는 구 경로(crawl_competitor_prices_api)와 동일하게 유지한다
    (success / price / competitor_id / competitor_name / error / old_price_kept).
    호출부: /api/product-groups/<key>/crawl-competitors, auto-check-all, index.html crawlComp().

    ★ 지키는 원칙 ★
      1. last_checked 에는 BQ 의 collected_at 을 넣는다. 절대 now() 를 넣지 않는다.
      2. BQ 에 해당 옵션 행이 없으면 값을 지어내지 않는다 — 기존 last_price/last_checked 를
         그대로 두고 실패로 보고한다. 그러면 신선도 가드가 알아서 stale → FREEZE 판정한다.
      3. 매칭 키는 vendorItemId 우선. config URL 에 vendorItemId 가 있으면 그 옵션과 정확히
         일치하는 행만 쓴다 — productId 만으로 아무 행이나 집으면 3병 묶음가를 1병가로 오인해
         그룹 전체 목표가가 튄다(실측: pid 7830558357 기본옵션 193,440 vs 1병 60,740).
    """
    results = []
    competitors = product_group.get('competitors', [])
    group_name = product_group.get('name', '')
    snap = _competitor_bq_snapshot()

    for competitor in competitors:
        url = competitor.get('url')
        if not url:
            continue

        old_price = competitor.get('last_price') or 0
        result = {
            "success": False,
            "url": url,
            "source": "bq",
            "competitor_id": competitor.get('id', ''),
            "competitor_name": competitor.get('name', ''),
            "name": competitor.get('name', ''),
        }

        def _keep_old(reason, warn=True):
            """값을 지어내지 않고 기존 경쟁가를 그대로 둔다 → 신선도 가드가 stale 로 잡는다."""
            result["error"] = reason
            result["old_price_kept"] = old_price
            if warn:
                print(f"[COMP-BQ] ⚠️ {competitor.get('name')}: {reason} "
                      f"→ 기존 경쟁가 유지({old_price:,}원, 갱신 안 함)")
            if warn and not silent_jandi:
                send_jandi_notification(
                    f"⚠️ [{group_name}] 경쟁가 BQ 조회 실패",
                    (f"{competitor.get('name')}: {reason}\n\n"
                     f"기존 경쟁가 {old_price:,}원을 그대로 둡니다(갱신 없음).\n"
                     f"수집기(clo-b auto-collector) 확인 필요: {url}"),
                    "yellow"
                )
            results.append(result)

        if snap is None:
            _keep_old("BigQuery 스냅샷 조회 실패")
            continue

        pid, vid = _parse_competitor_url(url)
        if not pid:
            _keep_old(f"URL 에서 productId 를 못 읽음: {url}")
            continue

        if vid:
            row = snap["exact"].get((pid, vid))
            if row is None:
                _keep_old(f"BQ 에 해당 옵션 행 없음 (productId={pid}, vendorItemId={vid}) "
                          f"— 수집기 옵션 수집 배포 여부 확인")
                continue
        else:
            # config URL 에 vendorItemId 가 없는 경쟁사만 productId 폴백.
            # 기본옵션 행(vendor_item_id 공백) 우선 — 옵션 행을 아무거나 집으면 병수가 어긋난다.
            cands = snap["by_pid"].get(pid) or []
            row = next((c for c in cands if not c["vendor_item_id"]), None)
            if row is None and cands:
                row = cands[0]
            if row is None:
                _keep_old(f"BQ 에 해당 상품 행 없음 (productId={pid})")
                continue

        new_price = int(row["final_price"] or 0)
        if new_price <= 0:
            _keep_old("BQ 행의 final_price 가 0 (비정상)")
            continue

        # 신규 수집이 없으면 갱신하지 않는다(타임스탬프 후퇴 금지).
        prev_ts = _parse_iso_ts(competitor.get('last_checked'))
        if prev_ts is not None and row["collected_at"] <= prev_ts:
            age_h = (get_kst_now() - prev_ts).total_seconds() / 3600.0
            if age_h <= COMPETITOR_MAX_AGE_HOURS:
                # 기존 값이 아직 유효 → 정상. 매 사이클 '실패' 로 시끄럽게 굴지 않는다.
                result["success"] = True
                result["price"] = int(old_price)
                result["unchanged"] = True
                result["last_checked"] = competitor.get('last_checked')
                result["note"] = "BQ 신규 수집 없음 — 기존 경쟁가 유효"
                results.append(result)
                continue
            _keep_old(f"BQ 최신행이 기존 확인시각보다 오래됨 (수집 중단 의심, 기존 {age_h:.0f}h 경과)")
            continue

        # 오타/오파싱 가드 — 수동 입력과 같은 기준(±50%). 전환기에 기본옵션가가 대표 옵션 자리로
        # 잘못 들어오는 사고를 여기서 잡는다. 거부 시 갱신하지 않으므로 결국 stale → FREEZE.
        if old_price:
            lo = int(old_price * (1 - COMPETITOR_JUMP_RATIO))
            hi = int(old_price * (1 + COMPETITOR_JUMP_RATIO))
            if not (lo <= new_price <= hi):
                _keep_old(f"BQ 경쟁가 {new_price:,}원이 직전값 {old_price:,}원 대비 "
                          f"±{int(COMPETITOR_JUMP_RATIO * 100)}% 범위({lo:,}~{hi:,}) 밖 — 갱신 거부. "
                          f"수집 옵션(vendorItemId={row['vendor_item_id']}) 확인 필요")
                continue

        rep_pack = row.get("pack") or 1
        pack_prices = build_pack_prices(snap["by_pid"].get(pid) or [], new_price, rep_pack)

        competitor['last_price'] = new_price
        # ★★★ BQ collected_at 그대로 — now() 금지 ★★★
        # 수집이 멈추면 이 값이 늙어 get_competitor_freshness 가 stale 로 잡고 FREEZE 로 간다.
        competitor['last_checked'] = row["collected_at_str"]
        # 매 수집마다 통째 교체 — 사라진 옵션이 맵에 남아 조용히 쓰이는 걸 막는다.
        competitor['pack_prices'] = pack_prices
        competitor['pack_source'] = 'bq'

        result.update({
            "success": True,
            "price": new_price,
            "last_checked": row["collected_at_str"],
            "vendor_item_id": row["vendor_item_id"],
            "pack_count": rep_pack,
            "pack_prices": pack_prices,
        })
        print(f"[COMP-BQ] ✅ {competitor.get('name')}: {new_price:,}원 "
              f"(vid={row['vendor_item_id'] or '-'}, {rep_pack}병) "
              f"collected_at={row['collected_at_str']} | 병수맵="
              f"{ {k: v['price'] for k, v in sorted(pack_prices.items(), key=lambda x: int(x[0]))} }")
        results.append(result)

    return results


def crawl_competitor_prices(product_group, silent_jandi=False):
    """경쟁가 수집 진입점. 기본 = BQ(clo-b 브라우저 수집, 비용 0).

    되돌리기: 환경변수 COMPETITOR_SOURCE=api → 구 유료 프록시 경로(Scrape.do/ScraperAPI).
    구 경로 코드는 삭제하지 않았다(크레딧 충전 시 즉시 복귀 가능)."""
    if COMPETITOR_SOURCE == 'api':
        return crawl_competitor_prices_api(product_group, silent_jandi=silent_jandi)
    return crawl_competitor_prices_bq(product_group, silent_jandi=silent_jandi)


# ==================== 헬퍼 함수 (새 구조 지원) ====================

def get_active_product_group(config):
    """현재 활성 제품 그룹 반환"""
    active_group_key = config.get('active_group', '')
    product_groups = config.get('product_groups', {})
    
    if active_group_key and active_group_key in product_groups:
        group = product_groups[active_group_key]
        group['_key'] = active_group_key
        return group
    
    # 첫 번째 그룹 반환
    if product_groups:
        first_key = list(product_groups.keys())[0]
        group = product_groups[first_key]
        group['_key'] = first_key
        return group
    
    return None


def get_jandi_webhook(config):
    """슬랙/잔디 웹훅 URL 반환 (환경변수 우선 → config 파일)"""
    # 환경변수 우선
    env_url = os.environ.get('SLACK_WEBHOOK_URL')
    if env_url:
        return env_url
    # config에서 읽기 (새 구조)
    if 'global_settings' in config:
        url = config['global_settings'].get('slack_webhook') or config['global_settings'].get('jandi_webhook')
        if url and not url.startswith('ENV:'):
            return url
    # 구 구조
    if 'settings' in config:
        url = config['settings'].get('slack_webhook') or config['settings'].get('jandi_webhook')
        if url and not url.startswith('ENV:'):
            return url
    return None


def get_contract_id(config):
    """계약서 ID 반환 (새/구 구조 호환)"""
    # 새 구조
    if 'global_settings' in config:
        return config['global_settings'].get('contract_id')
    # 구 구조
    if 'coupon_settings' in config:
        return config['coupon_settings'].get('contract_id')
    return None


def resolve_contract_id(config, group):
    """그룹 계정에 맞는 쿠폰 예산 계약 ID (멀티 계정, 2026-06-11).
    account 그룹인데 그 계정에 contract_id 가 없으면 None(발행 차단) —
    글로벌 contract_id 로 fallback 하면 타계정 계약으로 쿠폰이 발행되므로 금지."""
    account = group.get('account')
    if account:
        return config.get('accounts', {}).get(account, {}).get('contract_id')
    return (config.get('global_settings', {}).get('contract_id')
            or config.get('coupon_settings', {}).get('contract_id'))


# ==================== 인증 라우트 ====================

LOGIN_PAGE_HTML = '''<!DOCTYPE html>
<html lang="ko">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>로그인 - 가격 경쟁 관리</title>
    <script src="https://accounts.google.com/gsi/client" async defer></script>
    <style>
        * { margin: 0; padding: 0; box-sizing: border-box; }
        body {
            font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif;
            background: linear-gradient(135deg, #1a1a2e 0%, #16213e 50%, #0f3460 100%);
            min-height: 100vh;
            display: flex;
            align-items: center;
            justify-content: center;
        }
        .login-container {
            background: rgba(255, 255, 255, 0.95);
            border-radius: 20px;
            padding: 40px 50px;
            box-shadow: 0 20px 60px rgba(0, 0, 0, 0.3);
            text-align: center;
            max-width: 420px;
        }
        .logo { font-size: 48px; margin-bottom: 10px; }
        h1 { 
            color: #1a1a2e; 
            font-size: 24px; 
            margin-bottom: 10px;
        }
        .subtitle {
            color: #666;
            font-size: 14px;
            margin-bottom: 30px;
        }
        .google-btn-container {
            display: flex;
            justify-content: center;
            margin: 30px 0;
        }
        .allowed-emails {
            background: #f8f9fa;
            border-radius: 10px;
            padding: 15px;
            margin-top: 20px;
            text-align: left;
        }
        .allowed-emails h3 {
            color: #333;
            font-size: 12px;
            margin-bottom: 8px;
        }
        .allowed-emails ul {
            list-style: none;
            font-size: 12px;
            color: #666;
        }
        .allowed-emails li {
            padding: 3px 0;
        }
        .error-msg {
            background: #fee;
            color: #c00;
            padding: 10px;
            border-radius: 8px;
            margin-top: 15px;
            font-size: 13px;
            display: none;
        }
        .footer {
            margin-top: 30px;
            font-size: 11px;
            color: #999;
        }
    </style>
</head>
<body>
    <div class="login-container">
        <div class="logo">🛒</div>
        <h1>가격 경쟁 관리</h1>
        <p class="subtitle">BonScience / 테라바이오텍코리아</p>
        
        <div class="google-btn-container">
            <div id="g_id_onload"
                 data-client_id="''' + GOOGLE_CLIENT_ID + '''"
                 data-callback="handleCredentialResponse"
                 data-auto_prompt="false">
            </div>
            <div class="g_id_signin"
                 data-type="standard"
                 data-size="large"
                 data-theme="outline"
                 data-text="sign_in_with"
                 data-shape="rectangular"
                 data-logo_alignment="left">
            </div>
        </div>
        
        <div id="error-msg" class="error-msg"></div>
        
        <div class="allowed-emails">
            <h3>🔐 허용된 계정</h3>
            <ul>
                ''' + ''.join([f'<li>• {email}</li>' for email in ALLOWED_EMAILS]) + '''
            </ul>
        </div>
        
        <div class="footer">
            v26 | © 2026 BonScience
        </div>
    </div>
    
    <script>
        function handleCredentialResponse(response) {
            // Google ID 토큰을 서버로 전송
            fetch('/auth/google/callback', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ credential: response.credential })
            })
            .then(res => res.json())
            .then(data => {
                if (data.success) {
                    window.location.href = '/';
                } else {
                    document.getElementById('error-msg').style.display = 'block';
                    document.getElementById('error-msg').textContent = data.error || '로그인 실패';
                }
            })
            .catch(err => {
                document.getElementById('error-msg').style.display = 'block';
                document.getElementById('error-msg').textContent = '로그인 처리 중 오류가 발생했습니다.';
            });
        }
    </script>
</body>
</html>'''


@app.route('/login')
def login_page():
    """로그인 페이지"""
    if is_authenticated():
        return redirect('/')
    return LOGIN_PAGE_HTML


@app.route('/auth/google/callback', methods=['POST'])
def google_auth_callback():
    """Google OAuth 콜백 - ID 토큰 검증"""
    if not HAS_GOOGLE_AUTH:
        return jsonify({'success': False, 'error': 'Google Auth 라이브러리가 설치되지 않았습니다.'}), 500
    
    data = request.json
    credential = data.get('credential')
    
    if not credential:
        return jsonify({'success': False, 'error': '인증 정보가 없습니다.'}), 400
    
    try:
        # Google ID 토큰 검증
        idinfo = id_token.verify_oauth2_token(
            credential, 
            google_requests.Request(), 
            GOOGLE_CLIENT_ID
        )
        
        email = idinfo.get('email', '').lower()
        name = idinfo.get('name', '')
        
        # 이메일 허용 목록 확인
        if email not in [e.lower() for e in ALLOWED_EMAILS]:
            log_action("AUTH_DENIED", f"접근 거부: {email}")
            return jsonify({
                'success': False, 
                'error': f'접근 권한이 없습니다: {email}'
            }), 403
        
        # 세션에 사용자 정보 저장
        session['authenticated'] = True
        session['email'] = email
        session['name'] = name
        session['login_time'] = get_kst_now().isoformat()
        
        log_action("AUTH_LOGIN", f"로그인 성공: {email} ({name})")
        
        return jsonify({
            'success': True,
            'email': email,
            'name': name
        })
        
    except ValueError as e:
        log_action("AUTH_ERROR", f"토큰 검증 실패: {str(e)}")
        return jsonify({'success': False, 'error': '인증 토큰 검증 실패'}), 401
    except Exception as e:
        log_action("AUTH_ERROR", f"인증 오류: {str(e)}")
        return jsonify({'success': False, 'error': str(e)}), 500


@app.route('/auth/logout', methods=['POST'])
def logout():
    """로그아웃"""
    email = session.get('email', 'unknown')
    session.clear()
    log_action("AUTH_LOGOUT", f"로그아웃: {email}")
    return jsonify({'success': True})


@app.route('/auth/status')
def auth_status():
    """인증 상태 확인"""
    if is_authenticated():
        return jsonify({
            'authenticated': True,
            'email': session.get('email'),
            'name': session.get('name'),
            'login_time': session.get('login_time')
        })
    return jsonify({'authenticated': False})


@app.route('/api/allowed-emails', methods=['GET'])
@login_required
def get_allowed_emails():
    """허용된 이메일 목록 조회"""
    return jsonify({
        'emails': ALLOWED_EMAILS,
        'count': len(ALLOWED_EMAILS)
    })


# ==================== 라우트: 정적 파일 ====================

@app.route('/')
@login_required
def index():
    """메인 대시보드"""
    return send_from_directory('.', 'index.html')


@app.route('/<path:filename>')
@login_required
def static_files(filename):
    """정적 파일 서빙"""
    # 로그인 관련 파일은 인증 없이 접근 허용
    if filename in ['favicon.ico']:
        return send_from_directory('.', filename)
    return send_from_directory('.', filename)


# ==================== API 라우트 ====================

@app.route('/api/config', methods=['GET'])
@login_required
def get_config():
    """설정 조회 (2026-06-11 login_required — WING secret 포함이라 무인증 노출 금지)"""
    config = load_config()
    if not config:
        return jsonify({"error": "Config not found"}), 404
    # 버전 정보 추가
    config['_version'] = APP_VERSION
    config['_build_date'] = BUILD_DATE
    # 병당 최소기여이익의 '실효값과 출처' 를 파생 필드로 실어 보낸다(2026-08-20).
    # `_` 접두 = 응답 전용 파생값, 저장 안 됨(_version 과 같은 규약).
    # 화면이 "미설정 → 기본값" 을 표시할 수 있게 하는 게 목적 — 사일런트로 두지 않는다.
    for _g in (config.get('product_groups') or {}).values():
        if not isinstance(_g, dict):
            continue
        _mm = resolve_min_margin_krw(_g)
        _g['_min_margin_krw_effective'] = _mm["value"]
        _g['_min_margin_krw_is_default'] = _mm["is_default"]
    return jsonify(config)


@app.route('/api/margin-audit', methods=['GET'])
@login_required
def margin_audit():
    """전 그룹의 병당 최소기여이익 설정 현황 감사 (읽기 전용, 2026-08-20).

    왜 만드나 — 이 시스템의 진짜 문제는 min_margin_krw 가 0 인 것보다 '아무도 몰랐다' 는 점이었다.
    16개 그룹 중 14개가 비어 있었는데 로그·화면·응답 어디에도 뜨지 않았다.
    한 번의 GET 으로 '누가 설정돼 있고 누가 기본값으로 돌고 있는지' 를 볼 수 있게 한다.
    원가 절대값은 노출하지 않는다(기밀 룰) — 설정 유무와 마진값만.
    """
    config = load_config()
    if not config:
        return jsonify({"error": "설정 파일이 없습니다"}), 404

    groups = []
    for gk, g in (config.get('product_groups') or {}).items():
        if not isinstance(g, dict):
            continue
        mm = resolve_min_margin_krw(g)
        prods = g.get('products') or {}
        live = [pk for pk, pv in prods.items() if isinstance(pv, dict) and pv.get('vendor_item_id')]
        groups.append({
            "group_key": gk,
            "name": g.get('name', gk),
            "enabled": bool(g.get('enabled', True)),
            "auto_mode": bool(g.get('auto_mode', False)),
            "product_count": len(live),
            "min_margin_krw": mm["value"],
            "is_default": mm["is_default"],
            "reason": mm["reason"],
            # 가격 루프가 실제로 도는 그룹인데 기본값으로 돌고 있으면 = 사람이 봐야 할 항목
            "needs_attention": bool(mm["is_default"] and g.get('enabled', True) and len(live) > 0),
            # enabled + auto ON 인데 상품이 0개 = 방치 그룹(가격 루프 자체가 안 돔)
            "idle_group": bool(g.get('enabled', True) and g.get('auto_mode', False) and len(live) == 0),
        })

    return jsonify({
        "default_min_margin_krw": DEFAULT_MIN_MARGIN_KRW,
        "total_groups": len(groups),
        "using_default": sum(1 for g in groups if g["is_default"]),
        "needs_attention": [g["group_key"] for g in groups if g["needs_attention"]],
        "idle_groups": [g["group_key"] for g in groups if g["idle_group"]],
        "groups": groups,
        "checked_at": format_kst_datetime()
    })


@app.route('/api/version', methods=['GET'])
def get_version():
    """버전 정보 조회"""
    return jsonify({
        "version": APP_VERSION,
        "build_date": BUILD_DATE,
        "gcs_enabled": HAS_GCS,
        "gcs_bucket": GCS_BUCKET_NAME if HAS_GCS else None
    })


@app.route('/api/config/download', methods=['GET'])
@login_required
def download_config():
    """설정 파일 다운로드 (파일로 저장용)
    
    사용법:
    - 브라우저: /api/config/download 접속 → config.json 다운로드
    - curl: curl -o config.json https://서버URL/api/config/download
    """
    config = load_config()
    if not config:
        return jsonify({"error": "설정 파일이 없습니다"}), 404
    
    response = make_response(json.dumps(config, ensure_ascii=False, indent=2))
    response.headers['Content-Type'] = 'application/json'
    response.headers['Content-Disposition'] = 'attachment; filename=config.json'
    return response


@app.route('/api/config/upload', methods=['POST'])
@login_required
def upload_config():
    """설정 파일 업로드 (전체 덮어쓰기)
    
    ⚠️ 주의: 기존 설정이 완전히 덮어씌워집니다!
    사용 전 /api/config/download로 백업하세요.
    """
    try:
        # JSON 직접 전송 또는 파일 업로드 모두 지원
        if request.is_json:
            new_config = request.json
        elif 'file' in request.files:
            file = request.files['file']
            new_config = json.loads(file.read().decode('utf-8'))
        else:
            return jsonify({"error": "JSON 데이터 또는 파일이 필요합니다"}), 400
        
        # 필수 키 검증
        required_keys = ['api', 'settings', 'products']
        missing = [k for k in required_keys if k not in new_config]
        if missing:
            return jsonify({"error": f"필수 키 누락: {missing}"}), 400
        
        # 기존 config 백업 (메모리에)
        old_config = load_config()
        
        # 새 config 저장
        save_config(new_config)
        log_action("CONFIG_UPLOAD", "설정 파일 전체 업로드", {
            "old_settings": old_config.get('settings') if old_config else None,
            "new_settings": new_config.get('settings')
        })
        
        return jsonify({
            "success": True,
            "message": "설정 파일이 업로드되었습니다",
            "uploaded_at": format_kst_datetime()
        })
    except json.JSONDecodeError as e:
        return jsonify({"error": f"JSON 파싱 실패: {str(e)}"}), 400
    except Exception as e:
        return jsonify({"error": f"업로드 실패: {str(e)}"}), 500


@app.route('/api/config/sync-check', methods=['GET'])
def config_sync_check():
    """설정 파일 동기화 체크용 해시값 반환
    
    배포 전 로컬 config와 서버 config가 동일한지 확인할 때 사용
    """
    config = load_config()
    if not config:
        return jsonify({"error": "설정 파일이 없습니다"}), 404
    
    # 설정 내용의 해시값 계산
    config_str = json.dumps(config, sort_keys=True, ensure_ascii=False)
    config_hash = hashlib.md5(config_str.encode()).hexdigest()
    
    return jsonify({
        "hash": config_hash,
        "settings_summary": {
            "price_gap": config['settings'].get('price_gap'),
            "price_direction": config['settings'].get('price_direction'),
            "discount_hours": config['settings'].get('discount_hours'),
            "auto_mode": config['settings'].get('auto_mode'),
            "contract_id": config.get('coupon_settings', {}).get('contract_id')
        },
        "last_check": format_kst_datetime()
    })


@app.route('/api/config', methods=['POST'])
@login_required
def update_config():
    """설정 업데이트 (새 구조 + 구 구조 호환) (2026-06-11 login_required)"""
    config = load_config()
    if not config:
        return jsonify({"error": "설정 파일이 없습니다"}), 404
    
    data = request.json
    
    # 새 구조: global_settings 업데이트
    if 'global_settings' in data:
        if 'global_settings' not in config:
            config['global_settings'] = {}
        config['global_settings'].update(data['global_settings'])
    
    # 새 구조: product_groups 업데이트
    if 'product_groups' in data:
        if 'product_groups' not in config:
            config['product_groups'] = {}
        for key, value in data['product_groups'].items():
            if key in config['product_groups']:
                config['product_groups'][key].update(value)
            else:
                config['product_groups'][key] = value
    
    # 새 구조: active_group 업데이트
    if 'active_group' in data:
        config['active_group'] = data['active_group']
    
    # 구 구조 호환: settings 업데이트
    if 'settings' in data:
        if 'settings' not in config:
            config['settings'] = {}
        config['settings'].update(data['settings'])
    
    # 구 구조 호환: products 업데이트
    if 'products' in data:
        if 'products' not in config:
            config['products'] = {}
        for key, value in data['products'].items():
            if key in config['products']:
                config['products'][key].update(value)
    
    save_config(config)
    log_action("CONFIG_UPDATE", "설정 변경됨", data)
    return jsonify({"success": True})


# ==================== 제품 그룹 관리 API ====================

@app.route('/api/product-groups', methods=['GET'])
def get_product_groups():
    """모든 제품 그룹 목록 조회"""
    config = load_config()
    if not config:
        return jsonify({"error": "설정 파일이 없습니다"}), 404
    
    groups = config.get('product_groups', {})
    active = config.get('active_group', '')
    
    return jsonify({
        "groups": groups,
        "active_group": active
    })


@app.route('/api/product-groups/<group_key>', methods=['GET'])
def get_product_group(group_key):
    """특정 제품 그룹 조회"""
    config = load_config()
    if not config:
        return jsonify({"error": "설정 파일이 없습니다"}), 404
    
    groups = config.get('product_groups', {})
    if group_key not in groups:
        return jsonify({"error": f"제품 그룹을 찾을 수 없습니다: {group_key}"}), 404
    
    return jsonify({
        "key": group_key,
        "group": groups[group_key]
    })


@app.route('/api/product-groups', methods=['POST'])
def create_product_group():
    """새 제품 그룹 생성"""
    config = load_config()
    if not config:
        return jsonify({"error": "설정 파일이 없습니다"}), 404
    
    data = request.json
    group_key = data.get('key')
    group_data = data.get('group')
    
    if not group_key or not group_data:
        return jsonify({"error": "key와 group 데이터가 필요합니다"}), 400
    
    # 키 중복 체크
    if 'product_groups' not in config:
        config['product_groups'] = {}
    
    if group_key in config['product_groups']:
        return jsonify({"error": f"이미 존재하는 제품 그룹입니다: {group_key}"}), 400
    
    # 기본값 설정
    default_group = {
        "name": group_data.get('name', '새 제품'),
        "enabled": True,
        "auto_mode": False,
        "coupon_name": group_data.get('coupon_name', f"본사이언스 {group_data.get('name', '새 제품')} 할인쿠폰"),
        "price_gap": 1000,
        "price_direction": "lower",
        "discount_hours": 4,
        "check_interval_minutes": 240,
        "products": group_data.get('products', {}),
        "competitors": group_data.get('competitors', [])
    }
    
    # 전달된 데이터로 덮어쓰기
    default_group.update(group_data)
    
    config['product_groups'][group_key] = default_group
    save_config(config)
    
    log_action("GROUP_CREATE", f"제품 그룹 생성: {group_key}", default_group)
    
    return jsonify({
        "success": True,
        "key": group_key,
        "group": default_group
    })


@app.route('/api/product-groups/<group_key>', methods=['PUT'])
def update_product_group(group_key):
    """제품 그룹 수정"""
    config = load_config()
    if not config:
        return jsonify({"error": "설정 파일이 없습니다"}), 404
    
    groups = config.get('product_groups', {})
    if group_key not in groups:
        return jsonify({"error": f"제품 그룹을 찾을 수 없습니다: {group_key}"}), 404
    
    data = request.json

    # 입력값 검증 — 오조작은 저장 전에 막는다(발행 시점에 막으면 config 가 이미 오염됨)
    err = validate_group_settings(data)
    if err:
        return jsonify({"error": err}), 400

    # Deep merge: products 안의 개별 필드만 업데이트 (기존 vendor_item_id 등 보존)
    existing = groups[group_key]
    for key, value in data.items():
        if key == 'products' and isinstance(value, dict):
            if 'products' not in existing:
                existing['products'] = {}
            for pk, pv in value.items():
                if isinstance(pv, dict) and pk in existing['products']:
                    existing['products'][pk].update(pv)
                else:
                    existing['products'][pk] = pv
        elif key == 'competitors' and isinstance(value, list):
            # competitors는 리스트이므로 그대로 교체
            existing[key] = value
        else:
            existing[key] = value
    
    save_config(config)
    
    log_action("GROUP_UPDATE", f"제품 그룹 수정: {group_key}", data)
    
    return jsonify({
        "success": True,
        "key": group_key,
        "group": groups[group_key]
    })


@app.route('/api/product-groups/<group_key>/products', methods=['POST'])
def add_product_to_group(group_key):
    """그룹에 상품 옵션 추가 (예: 2bottle)"""
    config = load_config()
    if not config:
        return jsonify({"error": "설정 파일이 없습니다"}), 404
    
    groups = config.get('product_groups', {})
    if group_key not in groups:
        return jsonify({"error": f"제품 그룹을 찾을 수 없습니다: {group_key}"}), 404
    
    data = request.json
    multiplier = data.get('multiplier', 1)
    product_key = f"{multiplier}bottle"
    
    if 'products' not in groups[group_key]:
        groups[group_key]['products'] = {}
    
    if product_key in groups[group_key]['products']:
        return jsonify({"error": f"이미 존재하는 상품: {product_key}"}), 400
    
    new_product = {
        "name": data.get('name', f"{multiplier}개입"),
        "vendor_item_id": data.get('vendor_item_id', 0),
        "original_price": data.get('original_price', 0),
        "current_price": 0,
        "min_price": data.get('min_price', 0),
        "max_price": data.get('max_price', 0),
        "multiplier": multiplier,
        "extra_discount": data.get('extra_discount', 0)
    }
    err = validate_product_settings(new_product, product_key)
    if err:
        return jsonify({"error": err}), 400

    groups[group_key]['products'][product_key] = new_product

    save_config(config)
    log_action("PRODUCT_ADD", f"상품 추가: {group_key}/{product_key}", data)

    # 신규 옵션은 be_floor 가 아직 없다(producer 는 하루 1회 11:30). 그 상태로 발행을 누르면
    # "보류" 만 뜨고 직원은 이유를 모른다 → 무엇을 해야 하는지 응답에 실어 보낸다.
    needs_floor = not isinstance(groups[group_key].get('be_floor_map'), dict) or \
        groups[group_key]['be_floor_map'].get(product_key) is None
    return jsonify({
        "success": True,
        "product_key": product_key,
        "group": groups[group_key],
        "warning": ("이 옵션은 원가바닥이 아직 산출되지 않아 다음 산출(매일 11:30) 전까지 "
                    "쿠폰 발행이 보류됩니다. 즉시 반영하려면 원가바닥 산출을 1회 실행하세요.")
                   if needs_floor else None
    })


@app.route('/api/product-groups/<group_key>/products/<product_key>', methods=['DELETE'])
def remove_product_from_group(group_key, product_key):
    """그룹에서 상품 옵션 삭제"""
    config = load_config()
    if not config:
        return jsonify({"error": "설정 파일이 없습니다"}), 404
    
    groups = config.get('product_groups', {})
    if group_key not in groups:
        return jsonify({"error": f"제품 그룹을 찾을 수 없습니다: {group_key}"}), 404
    
    products = groups[group_key].get('products', {})
    if product_key not in products:
        return jsonify({"error": f"존재하지 않는 상품: {product_key}"}), 404
    
    removed = products.pop(product_key)
    save_config(config)
    log_action("PRODUCT_REMOVE", f"상품 삭제: {group_key}/{product_key}", removed)
    
    return jsonify({
        "success": True,
        "removed": product_key,
        "group": groups[group_key]
    })


@app.route('/api/product-groups/<group_key>', methods=['DELETE'])
def delete_product_group(group_key):
    """제품 그룹 삭제"""
    config = load_config()
    if not config:
        return jsonify({"error": "설정 파일이 없습니다"}), 404
    
    groups = config.get('product_groups', {})
    if group_key not in groups:
        return jsonify({"error": f"제품 그룹을 찾을 수 없습니다: {group_key}"}), 404
    
    deleted = groups.pop(group_key)
    
    # 활성 그룹이 삭제되면 다른 그룹으로 변경
    if config.get('active_group') == group_key:
        if groups:
            config['active_group'] = list(groups.keys())[0]
        else:
            config['active_group'] = ''
    
    save_config(config)
    
    log_action("GROUP_DELETE", f"제품 그룹 삭제: {group_key}", deleted)
    
    return jsonify({
        "success": True,
        "deleted_key": group_key,
        "active_group": config.get('active_group', '')
    })


@app.route('/api/product-groups/<group_key>/activate', methods=['POST'])
def activate_product_group(group_key):
    """제품 그룹 활성화 (현재 작업 대상으로 설정)"""
    config = load_config()
    if not config:
        return jsonify({"error": "설정 파일이 없습니다"}), 404
    
    groups = config.get('product_groups', {})
    if group_key not in groups:
        return jsonify({"error": f"제품 그룹을 찾을 수 없습니다: {group_key}"}), 404
    
    config['active_group'] = group_key
    save_config(config)
    
    log_action("GROUP_ACTIVATE", f"활성 그룹 변경: {group_key}")
    
    return jsonify({
        "success": True,
        "active_group": group_key
    })


# ==================== 경쟁사 관리 API ====================

@app.route('/api/product-groups/<group_key>/competitors', methods=['GET'])
def get_competitors(group_key):
    """제품 그룹의 경쟁사 목록 조회"""
    config = load_config()
    if not config:
        return jsonify({"error": "설정 파일이 없습니다"}), 404
    
    groups = config.get('product_groups', {})
    if group_key not in groups:
        return jsonify({"error": f"제품 그룹을 찾을 수 없습니다: {group_key}"}), 404
    
    competitors = groups[group_key].get('competitors', [])
    return jsonify({"competitors": competitors})


@app.route('/api/product-groups/<group_key>/competitors', methods=['POST'])
def add_competitor(group_key):
    """경쟁사 추가 (최대 3개)"""
    config = load_config()
    if not config:
        return jsonify({"error": "설정 파일이 없습니다"}), 404
    
    groups = config.get('product_groups', {})
    if group_key not in groups:
        return jsonify({"error": f"제품 그룹을 찾을 수 없습니다: {group_key}"}), 404
    
    data = request.json
    url = data.get('url')
    name = data.get('name', '')
    
    if not url:
        return jsonify({"error": "URL이 필요합니다"}), 400
    
    competitors = groups[group_key].get('competitors', [])
    
    if len(competitors) >= 3:
        return jsonify({"error": "경쟁사는 최대 3개까지만 추가할 수 있습니다"}), 400
    
    # URL에서 vendorItemId 추출 시도
    vendor_item_id = ""
    vid_match = re.search(r'vendorItemId=(\d+)', url)
    if vid_match:
        vendor_item_id = vid_match.group(1)
    
    # 고유 ID 생성
    comp_id = f"comp_{len(competitors) + 1}_{int(time_module.time())}"
    
    new_competitor = {
        "id": comp_id,
        "name": name,
        "url": url,
        "vendor_item_id": vendor_item_id,
        "last_price": 0,
        "last_checked": ""
    }
    
    competitors.append(new_competitor)
    groups[group_key]['competitors'] = competitors
    save_config(config)
    
    log_action("COMPETITOR_ADD", f"경쟁사 추가: {name} ({group_key})")
    
    return jsonify({
        "success": True,
        "competitor": new_competitor
    })


@app.route('/api/product-groups/<group_key>/competitors/<comp_id>', methods=['DELETE'])
def delete_competitor(group_key, comp_id):
    """경쟁사 삭제"""
    config = load_config()
    if not config:
        return jsonify({"error": "설정 파일이 없습니다"}), 404
    
    groups = config.get('product_groups', {})
    if group_key not in groups:
        return jsonify({"error": f"제품 그룹을 찾을 수 없습니다: {group_key}"}), 404
    
    competitors = groups[group_key].get('competitors', [])
    new_competitors = [c for c in competitors if c.get('id') != comp_id]
    
    if len(new_competitors) == len(competitors):
        return jsonify({"error": f"경쟁사를 찾을 수 없습니다: {comp_id}"}), 404
    
    groups[group_key]['competitors'] = new_competitors
    save_config(config)
    
    log_action("COMPETITOR_DELETE", f"경쟁사 삭제: {comp_id} ({group_key})")
    
    return jsonify({"success": True})


@app.route('/api/product-groups/<group_key>/competitors/bulk', methods=['POST'])
def save_competitors_bulk(group_key):
    """경쟁사 일괄 저장 (전체 교체)"""
    config = load_config()
    if not config:
        return jsonify({"error": "Config not found"}), 404
    
    groups = config.get('product_groups', {})
    if group_key not in groups:
        return jsonify({"error": f"Group not found: {group_key}"}), 404
    
    data = request.get_json() or {}
    competitors_data = data.get('competitors', [])
    
    print(f"[BULK SAVE] group={group_key}, input={competitors_data}")
    
    # 새 경쟁사 목록 생성
    new_competitors = []
    for i, comp in enumerate(competitors_data[:3]):  # 최대 3개
        url = comp.get('url', '').strip()
        price = comp.get('last_price')
        name = comp.get('name', '').strip()
        
        # URL이나 가격 중 하나라도 있으면 저장
        if not url and not price:
            continue
            
        comp_id = f"comp_{i + 1}_{int(time_module.time())}"
        new_comp = {
            "id": comp_id,
            "order": comp.get('order', i + 1),
            "name": name or f"Competitor {i + 1}",
            "url": url,
            "last_price": price,
            "last_checked": format_kst_datetime() if price else ""
        }
        new_competitors.append(new_comp)
    
    # 순서대로 정렬
    new_competitors.sort(key=lambda x: x.get('order', 0))
    
    groups[group_key]['competitors'] = new_competitors
    save_config(config)
    
    print(f"[BULK SAVE] saved={new_competitors}")
    log_action("COMPETITOR_BULK_SAVE", f"Competitors saved: {len(new_competitors)} ({group_key})")
    
    return jsonify({
        "success": True,
        "count": len(new_competitors),
        "competitors": new_competitors
    })


@app.route('/api/product-groups/<group_key>/crawl-competitors', methods=['POST'])
def crawl_competitors(group_key):
    """경쟁사 가격 크롤링"""
    config = load_config()
    if not config:
        return jsonify({"error": "설정 파일이 없습니다"}), 404
    
    groups = config.get('product_groups', {})
    if group_key not in groups:
        return jsonify({"error": f"제품 그룹을 찾을 수 없습니다: {group_key}"}), 404
    
    group = groups[group_key]
    
    # 크롤링 전 기존 가격 저장
    old_prices = {}
    for comp in group.get('competitors', []):
        old_prices[comp.get('id', '')] = comp.get('last_price', 0)
    
    results = crawl_competitor_prices(group)
    
    # config에 업데이트된 가격 저장
    save_config(config, preserve_policy=True)  # 기계 경로 — 사람이 정한 정책값 되돌리기 금지
    
    success_count = sum(1 for r in results if r['success'])
    
    # 가격 변동 감지
    price_changes = []
    for r in results:
        if r['success']:
            comp_id = r.get('competitor_id', '')
            old_price = old_prices.get(comp_id, 0)
            new_price = r.get('price', 0)
            if old_price > 0 and new_price != old_price:
                change_pct = round((new_price - old_price) / old_price * 100, 1)
                price_changes.append({
                    'name': r.get('competitor_name', ''),
                    'old': old_price,
                    'new': new_price,
                    'change': change_pct
                })
    
    # 가격 변동 시 잔디 알림
    if price_changes:
        group_name = group.get('name', group_key)
        body = "\n".join([
            f"{'📈' if c['change'] > 0 else '📉'} {c['name']}: {c['old']:,}원 → {c['new']:,}원 ({c['change']:+.1f}%)"
            for c in price_changes
        ])
        
        if group.get('auto_mode'):
            body += "\n\n🤖 auto_mode ON → 자동 가격 재조정 진행합니다."
        
        send_jandi_notification(
            f"🔍 [{group_name}] 경쟁사 가격 변동 감지!",
            body,
            "yellow"
        )
    
    log_action("CRAWL", f"경쟁사 크롤링: {success_count}/{len(results)}개 성공 ({group_key})" + 
               (f", 가격 변동: {len(price_changes)}건" if price_changes else ""))
    
    return jsonify({
        "success": True,
        "results": results,
        "price_changes": price_changes,
        "crawled_at": format_kst_datetime()
    })


@app.route('/api/product-groups/<group_key>/competitors/<comp_id>/price', methods=['POST'])
def update_competitor_price(group_key, comp_id):
    """경쟁사 가격 수동 입력"""
    config = load_config()
    if not config:
        return jsonify({"error": "설정 파일이 없습니다"}), 404
    
    groups = config.get('product_groups', {})
    if group_key not in groups:
        return jsonify({"error": f"제품 그룹을 찾을 수 없습니다: {group_key}"}), 404
    
    data = request.json
    price = data.get('price')
    
    if not price:
        return jsonify({"error": "price가 필요합니다"}), 400
    
    competitors = groups[group_key].get('competitors', [])
    updated = False

    for comp in competitors:
        if comp.get('id') == comp_id:
            # 오타 가드: 직전값 대비 ±50% 밖이면 거부. 경쟁가는 그룹 전체 목표가의 입력이라
            # 자릿수 하나 틀리면 모든 옵션 가격이 한꺼번에 무너진다.
            prev = comp.get('last_price')
            try:
                new_price = int(price)
            except (TypeError, ValueError):
                return jsonify({"error": f"경쟁사 가격이 숫자가 아닙니다: {price!r}"}), 400
            if new_price <= 0:
                return jsonify({"error": "경쟁사 가격은 0보다 커야 합니다."}), 400
            if prev:
                lo = int(prev * (1 - COMPETITOR_JUMP_RATIO))
                hi = int(prev * (1 + COMPETITOR_JUMP_RATIO))
                if not (lo <= new_price <= hi):
                    return jsonify({
                        "error": (f"경쟁사 가격 {new_price:,}원 이 직전값 {prev:,}원 대비 "
                                  f"±{int(COMPETITOR_JUMP_RATIO*100)}% 범위({lo:,}~{hi:,})를 "
                                  f"벗어납니다. 자릿수를 확인하세요.")
                    }), 400
            comp['last_price'] = new_price
            comp['last_checked'] = format_kst_datetime()
            updated = True
            break
    
    if not updated:
        return jsonify({"error": f"경쟁사를 찾을 수 없습니다: {comp_id}"}), 404
    
    save_config(config)
    
    log_action("COMPETITOR_PRICE", f"경쟁사 가격 수동 입력: {price}원 ({comp_id})")
    
    return jsonify({
        "success": True,
        "price": int(price),
        "updated_at": format_kst_datetime()
    })


@app.route('/api/product-groups/<group_key>/sync-prices', methods=['POST'])
def sync_group_prices(group_key):
    """제품 그룹의 쿠팡 가격 동기화"""
    config = load_config()
    if not config:
        return jsonify({"error": "설정 파일이 없습니다"}), 404
    
    groups = config.get('product_groups', {})
    if group_key not in groups:
        return jsonify({"error": f"제품 그룹을 찾을 수 없습니다: {group_key}"}), 404
    
    group = groups[group_key]
    products = group.get('products', {})
    api = CoupangAPI.for_group(config, group)
    results = []
    
    for product_key, product in products.items():
        vendor_item_id = product.get('vendor_item_id')
        if not vendor_item_id:
            continue
        
        price_result = api.get_inventory(vendor_item_id)
        
        if price_result.get('success'):
            data = price_result.get('data', {})
            
            original_price = None
            sale_price = None
            
            if isinstance(data, dict):
                inner_data = data.get('data', data)
                if isinstance(inner_data, dict):
                    sale_price = inner_data.get('salePrice')
            
            # salePrice = 쿠팡에 설정된 실제 판매가 (쿠폰 적용 전 가격)
            if sale_price:
                products[product_key]['original_price'] = int(sale_price)
                products[product_key]['current_price'] = int(sale_price)
            
            results.append({
                "product": product.get('name', product_key),
                "vendor_item_id": vendor_item_id,
                "original_price": sale_price,
                "current_price": sale_price,
                "success": True
            })
        else:
            results.append({
                "product": product.get('name', product_key),
                "vendor_item_id": vendor_item_id,
                "error": price_result.get('error'),
                "success": False
            })
    
    save_config(config, preserve_policy=True)  # 기계 경로 — 사람이 정한 정책값 되돌리기 금지
    log_action("SYNC_PRICES", f"가격 동기화: {group_key}", results)
    
    return jsonify({
        "success": True,
        "results": results,
        "synced_at": format_kst_datetime()
    })


# ==================== 쿠폰 정리 ====================

def cleanup_group_coupons(api, group_name, coupon_name, fixed_keywords=None, protected_patterns=None):
    """해당 그룹의 기존 쿠폰을 전부 파기 (고정 쿠폰 + 보호 쿠폰 제외)

    쿠폰 이름에 coupon_name이 포함된 것만 찾아서 파기.
    고정 쿠폰(여러 상품 범용)과 보호 대상(증량판 등)은 파기하지 않음.
    protected_patterns: 그룹 config의 수동관리 특가쿠폰 이름 패턴. 매칭 시 파기 스킵.
    """
    if fixed_keywords is None:
        fixed_keywords = ['2천원', '3천원', '5천원', '1만원']

    # 보호 키워드 - 이것이 포함되면 절대 파기하지 않음
    protected_keywords = ['증량판', '증량']

    cancelled = []
    blocked = []
    protected = []
    failed = []
    to_cancel = []

    # 활성 쿠폰 목록은 쪽 번호 1 부터 — 50개 넘으면 다음 쪽까지 본다(12-10)
    coupon_list = []
    for _page in range(1, 11):
        coupons_result = api.get_coupons("APPLIED", page=_page, size=50)
        if not coupons_result.get('success'):
            if _page == 1:
                return {'cancelled': cancelled, 'blocked': blocked, 'failed': failed}
            break
        coupon_data = coupons_result.get('data', {})
        inner = coupon_data.get('data', {}) if isinstance(coupon_data, dict) else {}
        if not isinstance(inner, dict):
            break
        coupon_list.extend(inner.get('content', []) or [])
        if _page >= int((inner.get('pagination') or {}).get('totalPages') or 1):
            break

    for coupon in coupon_list:
        coupon_id = coupon.get('couponId')
        promo_name = coupon.get('promotionName', '')
        status = coupon.get('status', '')
        
        if not coupon_id or status in ['EXPIRED', 'CANCELLED']:
            continue
        
        # 보호 대상 쿠폰은 절대 건드리지 않음 (증량판 등)
        if any(pk in promo_name for pk in protected_keywords):
            print(f"[CLEANUP] PROTECTED (증량판 등): {promo_name} (ID: {coupon_id})")
            continue

        # 그룹 config protected_coupon_patterns 매칭 = 수동관리 특가쿠폰 → 파기 스킵
        if matches_protected_pattern(promo_name, protected_patterns):
            print(f"[CLEANUP] PROTECTED (특가패턴): {promo_name} (ID: {coupon_id})")
            protected.append({'coupon_id': coupon_id, 'name': promo_name})
            continue

        # 이 그룹의 쿠폰인지 확인: coupon_name 전체가 promo_name에 포함되어야 매칭
        is_group_coupon = False
        if coupon_name and coupon_name in promo_name:
            is_group_coupon = True
        
        if not is_group_coupon:
            continue
        
        # 고정 쿠폰 판별: 고정 키워드만 있고 coupon_name이 없으면 → 고정 (파기 불가)
        has_fixed_kw = any(fk in promo_name for fk in fixed_keywords)
        if has_fixed_kw:
            print(f"[CLEANUP] BLOCKED (fixed): {promo_name} (ID: {coupon_id})")
            blocked.append({'coupon_id': coupon_id, 'name': promo_name})
            continue
        
        print(f"[CLEANUP] Cancelling: {promo_name} (ID: {coupon_id})")
        to_cancel.append({'coupon_id': coupon_id, 'name': promo_name,
                          'discount': int(float(coupon.get('discount') or 0)), 'end_at': coupon.get('endAt')})

    # 파기 — 실패·시간초과면 다시 보내고, 끊긴 걸 상태 조회로 확인한 것만 「끊김」(12-10 16:52 빈틈)
    if to_cancel:
        res = coupon_sure.cancel_many_sure(api, [c['coupon_id'] for c in to_cancel])
        for c in to_cancel:
            ok, err = res.get(c['coupon_id'], (False, '결과 없음'))
            if ok:
                cancelled.append({'coupon_id': c['coupon_id'], 'name': c['name']})
            else:
                print(f"[CLEANUP] Failed to cancel {c['coupon_id']}: {err}")
                failed.append(dict(c, error=err))

    return {'cancelled': cancelled, 'blocked': blocked, 'protected': protected, 'failed': failed}


@app.route('/api/product-groups/<group_key>/cleanup-coupons', methods=['POST'])
def cleanup_coupons_api(group_key):
    """특정 그룹의 기존 쿠폰 전부 정리 (수동 호출용)"""
    config = load_config()
    if not config:
        return jsonify({"error": "설정 파일이 없습니다"}), 404
    
    groups = config.get('product_groups', {})
    if group_key not in groups:
        return jsonify({"error": f"제품 그룹을 찾을 수 없습니다: {group_key}"}), 404
    
    group = groups[group_key]
    group_name = group.get('name', '')
    coupon_name = group.get('coupon_name', f"{group_name} 할인쿠폰")
    fixed_keywords = ['2천원', '3천원', '5천원', '1만원']
    protected_patterns = group.get('protected_coupon_patterns') or []

    api = CoupangAPI.for_group(config, group)
    result = cleanup_group_coupons(api, group_name, coupon_name, fixed_keywords, protected_patterns)
    
    cancelled = result.get('cancelled', [])
    blocked = result.get('blocked', [])
    
    log_action("CLEANUP_COUPONS", f"쿠폰 정리: {group_key} ({len(cancelled)}개 파기, {len(blocked)}개 차단)", result)
    
    if cancelled:
        body = "\n".join([f"🗑️ {c['name']} (ID: {c['coupon_id']})" for c in cancelled])
        if blocked:
            body += f"\n\n🔒 파기 불가 (고정 쿠폰): {len(blocked)}개"
        send_jandi_notification(f"🧹 {group_name} 쿠폰 정리 완료", body, "blue")
    
    return jsonify({
        "success": True,
        "cancelled": cancelled,
        "blocked": blocked,
        "cancelled_count": len(cancelled),
        "blocked_count": len(blocked)
    })


@app.route('/api/product-groups/<group_key>/apply-prices', methods=['POST'])
def apply_group_prices(group_key):
    """API 엔드포인트 (UI에서 호출 시 잔디 알림 포함)"""
    return _apply_group_prices_core(group_key, silent_jandi=False)


_GROUP_BUSY_MEM = set()  # 지금 쿠폰을 끊고 새로 내는 중인 그룹(5분 감시가 건너뜀)


def _kst_iso_from_coupang(s, fallback_hours=4):
    """쿠팡 「2026-12-10 22:00:00」(KST) → iso. 못 읽으면 지금 + fallback_hours."""
    try:
        dt = datetime.strptime(str(s)[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=price_watch.KST)
    except Exception:
        dt = get_kst_now() + timedelta(hours=float(fallback_hours or 4))
    return price_watch.iso(dt)


def _keep_failed_cancels(api, group_key, group, failed, ctx):
    """옛 쿠폰 끊기가 끝까지 실패한 옵션: 새 쿠폰을 내지 않고(이중 쿠폰·엉뚱한 기록 방지) 옛 번호·금액을 기록에 둔다.
    반환 {vid: 옛 쿠폰 번호}."""
    skip = {}
    prods = {str(p['vendor_item_id']): (pk, p) for pk, p in (group.get('products') or {}).items()
             if isinstance(p, dict) and p.get('vendor_item_id')}
    for c in failed:
        cid = c['coupon_id']
        vids = coupon_sure.coupon_items(api, cid)
        if vids is None:     # 옵션 목록을 못 읽으면 이름의 「N병」으로 옵션을 찾는다
            mult = coupon_sure.multiplier_in(c.get('name'))
            vids = {vid for vid, (pk, p) in prods.items()
                    if mult and price_watch.multiplier_of(pk, p) == mult}
        for vid in vids:
            if vid not in prods:
                continue
            pk = prods[vid][0]
            prev = (ctx["prev_state"]["coupons"].get(vid) or {})
            if prev.get('coupon_id') and int(prev['coupon_id']) == int(cid):
                entry = dict(prev)
            else:
                entry = {"group": group_key, "product": pk, "account": group.get('account') or 'nova',
                         "coupon_id": cid, "discount": int(c.get('discount') or 0),
                         "sale_at_issue": prev.get('sale_at_issue'), "target": prev.get('target'),
                         "issued_at": prev.get('issued_at') or price_watch.iso(get_kst_now()),
                         "end_at": _kst_iso_from_coupang(c.get('end_at'), group.get('discount_hours', 4))}
            entry["by"] = "kept"
            ctx["entries"][vid] = entry
            skip[vid] = cid
            print(f"[APPLY][KEEP] {group_key}/{pk}: 옛 쿠폰 {cid} 끊기 실패({c.get('error')}) → 새 쿠폰 안 냄·옛 기록 유지")
    return skip


def _reconcile_group(group_key, group, api, ctx, contract_id):
    """회차 끝 대조: 쿠폰을 낸 옵션마다 「기록한 쿠폰 = 실제 붙은 쿠폰」인지 본다.
    다르면 기록을 실제로 고치고, 있어야 할 쿠폰이 안 붙었으면 한 번 더 낸다. 그것도 실패하면 알림 한 줄."""
    t0 = time_module.time()
    rep_ = {"checked": 0, "fixed": 0, "reissued": 0, "failed": 0, "mismatch": [], "seconds": 0}
    coupon_name = group.get('coupon_name') or f"{group.get('name', '')} 할인쿠폰"
    patterns = group.get('protected_coupon_patterns') or []
    hours = group.get('discount_hours', 4)
    amap = coupon_sure.attached_map(api, coupon_name)
    if amap is None:
        # 한 번 실패로 건너뛰지 않는다(12-10 18:31 칼슘젤리) — 이유를 남기고 3초 뒤 다시
        print(f"[RECONCILE] {group_key}: 쿠폰 조회 실패, 3초 뒤 다시 — {coupon_sure.LAST_ERROR}")
        time_module.sleep(3)
        amap = coupon_sure.attached_map(api, coupon_name)
    if amap is None:
        rep_["error"] = f"쿠폰 조회 실패 — 대조 건너뜀 ({coupon_sure.LAST_ERROR})"
        print(f"[RECONCILE] {group_key}: {rep_['error']}")
        return rep_
    entries = ctx["entries"]
    wanted = ctx.get("wanted") or {}
    for pk, p in (group.get('products') or {}).items():
        if not isinstance(p, dict) or not p.get('vendor_item_id'):
            continue
        vid = str(p['vendor_item_id'])
        rep_["checked"] += 1
        rec = entries.get(vid)
        rec_cid = int(rec['coupon_id']) if rec and rec.get('coupon_id') else None
        act = amap.get(vid) or []
        if any(coupon_sure.untouchable(a['name'], patterns) for a in act):
            continue     # 증량판·수동 특가 쿠폰이 붙어 있으면 손대지 않는다
        if act:
            a = act[0]
            if len(act) > 1:
                print(f"[RECONCILE] {group_key}/{pk}: 쿠폰 {len(act)}개가 붙어 있음 {[x['coupon_id'] for x in act]}")
            if rec_cid != a['coupon_id']:
                rep_["fixed"] += 1
                rep_["mismatch"].append(f"{pk}:{rec_cid}→{a['coupon_id']}")
                base = dict(rec) if rec else {}
                w = wanted.get(vid) or {}
                entries[vid] = {"group": group_key, "product": pk, "account": group.get('account') or 'nova',
                                "coupon_id": a['coupon_id'], "discount": int(a['discount']),
                                "sale_at_issue": base.get('sale_at_issue') or w.get('sale'),
                                "target": base.get('target') or w.get('target'),
                                "issued_at": base.get('issued_at') or price_watch.iso(get_kst_now()),
                                "end_at": _kst_iso_from_coupang(a.get('end_at'), hours), "by": "reconcile"}
            continue
        if rec_cid:
            rep_["fixed"] += 1
            rep_["mismatch"].append(f"{pk}:{rec_cid}→없음")
            entries.pop(vid, None)
        w = wanted.get(vid)
        if not w or int(w.get('discount') or 0) <= 0:
            continue
        try:
            r = api.create_instant_coupon(
                vendor_item_ids=[int(vid)], discount_amount=int(w['discount']), contract_id=contract_id,
                hours=hours, title=f"{coupon_name} {w['multiplier']}병 {int(w['discount']):,}원",
                protected_patterns=patterns)
        except Exception as e:
            r = {"success": False, "error": str(e)}
        if r.get('success') and r.get('items_added') and r.get('coupon_id'):
            e2 = _issue_entry(group_key, group, pk, r['coupon_id'], w['discount'], w['sale'], w['target'], hours)
            e2["by"] = "reconcile"
            entries[vid] = e2
            rep_["reissued"] += 1
        else:
            if r.get('coupon_id'):
                coupon_sure.cancel_sure(api, r['coupon_id'])
            rep_["failed"] += 1
            ctx.setdefault("link_alerts", []).append(
                f"{p.get('name', pk)}: 쿠폰이 안 붙어 한 번 더 냈는데도 실패 — 지금 {int(w['sale']):,}원(쿠폰 없음)")
    rep_["seconds"] = round(time_module.time() - t0, 1)
    print(f"[RECONCILE] {group_key}: 옵션 {rep_['checked']}개 · 기록 고침 {rep_['fixed']} · 다시 냄 {rep_['reissued']}"
          f" · 실패 {rep_['failed']} · {rep_['seconds']}초 {rep_['mismatch']}")
    return rep_


def _reconcile_safe(group_key, ctx):
    try:
        config = load_config() or {}
        group = (config.get('product_groups') or {}).get(group_key) or {}
        if not group.get('products'):
            return None
        api = CoupangAPI.for_group(config, group)
        rep_ = _reconcile_group(group_key, group, api, ctx, resolve_contract_id(config, group))
        ctx["reconcile"] = rep_
        if rep_.get("fixed") or rep_.get("failed") or rep_.get("error"):
            log_action("COUPON_RECONCILE", f"쿠폰 대조: {group_key} 기록 고침 {rep_.get('fixed', 0)} · "
                       f"다시 냄 {rep_.get('reissued', 0)} · 실패 {rep_.get('failed', 0)} · {rep_.get('seconds')}초", rep_)
        return rep_
    except Exception as e:
        print(f"[RECONCILE] {group_key}: 대조 실패(비차단): {e}")
        return None


def _apply_group_prices_core(group_key, silent_jandi=False):
    """제품 그룹 쿠폰 발행 — 가격 감시(price_watch)용 앞뒤 처리를 감싼다 (2026-12-10).
    · 도는 동안 그룹에 「발행 중」 표시(메모리 + coupon_state.json busy) → 5분 감시가 이 그룹을 건너뛴다
      (기존 쿠폰을 다 끊고 새로 내는 사이라 쿠폰이 잠깐 빈다).
    · 끝나면 이 그룹의 쿠폰 기록을 새로 낸 것으로 바꾼다(끊긴 쿠폰 번호가 남아 헛조치하지 않게).
    · 쿠폰 낼 때 판매가가 지난 회차와 다르면 알림 한 번."""
    ctx = {"entries": {}, "cleaned": False, "alerts": [], "sale_seen": {}, "prev_state": price_watch.empty_state(),
           "wanted": {}, "link_alerts": []}
    _GROUP_BUSY_MEM.add(group_key)
    try:
        ctx["prev_state"] = price_watch.norm_state(load_coupon_state())
        now_iso = price_watch.iso(get_kst_now())

        def _busy(s):
            s = price_watch.norm_state(s)
            s["busy"][group_key] = now_iso
            return s
        update_coupon_state(_busy)
    except Exception as e:
        print(f"[WATCH] {group_key}: 발행 중 표시 실패(비차단): {e}")
    try:
        resp = _apply_group_prices_core_inner(group_key, silent_jandi, ctx)
        if ctx["cleaned"]:
            _reconcile_safe(group_key, ctx)    # 회차 끝 대조(12-10 #1210-9010b1)
        return resp
    finally:
        _GROUP_BUSY_MEM.discard(group_key)
        try:
            seen_at = price_watch.iso(get_kst_now())

            def _done(s):
                s = price_watch.norm_state(s)
                s["busy"].pop(group_key, None)
                if ctx["cleaned"]:
                    for vid in [v for v, c in s["coupons"].items()
                                if isinstance(c, dict) and c.get("group") == group_key]:
                        s["coupons"].pop(vid, None)
                s["coupons"].update(ctx["entries"])
                for vid, price in ctx["sale_seen"].items():
                    s["sale_seen"][vid] = {"price": price, "at": seen_at}
                return s
            update_coupon_state(_done)
        except Exception as e:
            print(f"[WATCH] {group_key}: 쿠폰 기록 저장 실패: {e}")
            log_action("PRICE_WATCH_ERROR", f"쿠폰 기록 저장 실패 ({group_key}): {e}")
        if ctx["alerts"]:
            try:
                send_jandi_notification(
                    f"⚠️ 쿠팡 판매가 변경 감지 — {(load_config() or {}).get('product_groups', {}).get(group_key, {}).get('name', group_key)}",
                    "\n".join(ctx["alerts"][:6]), "red", force=True)
            except Exception as e:
                print(f"[WATCH] 판매가 변경 알림 실패: {e}")
        if ctx.get("link_alerts"):
            try:
                send_jandi_notification(
                    f"⚠️ 쿠팡 쿠폰 연결 실패 — {(load_config() or {}).get('product_groups', {}).get(group_key, {}).get('name', group_key)}",
                    "\n".join(ctx["link_alerts"][:6]), "red", force=True)
            except Exception as e:
                print(f"[WATCH] 쿠폰 연결 실패 알림 실패: {e}")


def _issue_entry(group_key, group, product_key, coupon_id, discount, sale, target, hours):
    now = get_kst_now()
    return {"group": group_key, "product": product_key, "account": group.get('account') or 'nova',
            "coupon_id": coupon_id, "discount": int(discount), "sale_at_issue": int(sale),
            "target": int(target), "issued_at": price_watch.iso(now),
            "end_at": price_watch.iso(now + timedelta(minutes=1, hours=float(hours or 4))), "by": "cycle"}


def _recheck_after_issue(api, group_key, group, product_key, vendor_item_id, coupon_id, sale_before,
                         target_price, effective_floor, contract_id, discount_hours, coupon_name,
                         multiplier, protected_patterns):
    """쿠폰이 붙은 뒤 판매가를 한 번 더 읽는다(12-07: 쿠폰이 걸린 사이 자동가격조정이 판매가를 내림).
    달라졌으면 그 자리에서 끊고 새 판매가로 다시 계산해 한 번 다시 낸다. 다시 못 내면 쿠폰 없이 둔다.
    반환 {"changed", "sale_after", "entry"(새 쿠폰 기록|None), "discount", "coupon_id", "note"}"""
    sale_after = price_watch.read_sale(api, vendor_item_id)
    out = {"changed": False, "sale_after": sale_after, "entry": None, "discount": None,
           "coupon_id": coupon_id, "note": ""}
    if not sale_after or sale_after == sale_before:
        return out
    out["changed"] = True
    _ok, _err = coupon_sure.cancel_sure(api, coupon_id)
    cr = {"success": _ok, "error": _err}
    if not cr.get('success'):
        out["note"] = f"판매가가 {sale_before:,}→{sale_after:,} 로 바뀌었는데 쿠폰 {coupon_id} 끊기 실패"
        out["entry"] = _issue_entry(group_key, group, product_key, coupon_id, sale_before - target_price,
                                    sale_before, target_price, discount_hours)
        return out
    out["coupon_id"] = None
    new_disc = sale_after - target_price
    out["wanted_discount"] = new_disc if new_disc > 0 and check_floor_guard(sale_after - new_disc, effective_floor) else None
    if new_disc <= 0 or not check_floor_guard(sale_after - new_disc, effective_floor):
        out["note"] = (f"판매가가 쿠폰 내는 사이 {sale_before:,}→{sale_after:,} 로 바뀌어 쿠폰을 끊었습니다"
                       f"(다시 낼 필요 없음/불가 — 쿠폰 없이 {sale_after:,}원)")
        return out
    try:
        r2 = api.create_instant_coupon(
            vendor_item_ids=[vendor_item_id], discount_amount=new_disc, contract_id=contract_id,
            hours=discount_hours, title=f"{coupon_name} {multiplier}병 {new_disc:,}원",
            protected_patterns=protected_patterns)
    except Exception as e:
        r2 = {"success": False, "error": str(e)}
    if r2.get('success') and r2.get('items_added') and r2.get('coupon_id'):
        out.update(discount=new_disc, coupon_id=r2['coupon_id'],
                   entry=_issue_entry(group_key, group, product_key, r2['coupon_id'], new_disc,
                                      sale_after, target_price, discount_hours),
                   note=f"판매가가 쿠폰 내는 사이 {sale_before:,}→{sale_after:,} 로 바뀌어 쿠폰을 {new_disc:,}원으로 다시 냈습니다")
    else:
        if r2.get('coupon_id'):
            try:
                coupon_sure.cancel_sure(api, r2['coupon_id'])
            except Exception:
                pass
        out["note"] = (f"판매가가 쿠폰 내는 사이{sale_before:,}→{sale_after:,} 로 바뀌어 쿠폰을 끊었고 "
                       f"다시 내기 실패 — 쿠폰 없이 {sale_after:,}원")
    return out


def _keep_unchanged_decision(planned, attached, all_vids, protected_patterns, min_remaining_min, now):
    """그룹 전체의 유지 여부와 최초 탈락 사유 또는 최소 잔여 시간을 반환한다."""
    if attached is None:
        return False, "쿠폰 조회 실패"
    vids = list(all_vids)
    if not vids or len(vids) != len(planned) or set(vids) != set(planned):
        return False, "발행 계획에서 빠지거나 중복된 옵션 있음"
    try:
        threshold = timedelta(minutes=float(min_remaining_min))
    except (TypeError, ValueError, OverflowError):
        return False, "최소 잔여 시간 설정 오류"
    shortest = timedelta.max
    for vid in vids:
        coupons = attached.get(vid) or []
        if not coupons:
            return False, f"쿠폰 없음 {vid}"
        if len(coupons) != 1:
            return False, f"쿠폰 {len(coupons)}장 {vid}"
        coupon = coupons[0]
        if coupon_sure.untouchable(coupon.get('name'), protected_patterns):
            return False, f"보호 쿠폰 {vid}"
        if int(coupon['discount']) != int(planned[vid]):
            return False, f"값 다름 {vid} {coupon['discount']}→{planned[vid]}"
        try:
            # 유지 판정에는 _kst_iso_from_coupang 의 추정 만료 시각을 쓰지 않는다.
            end = datetime.strptime(str(coupon.get('end_at') or '')[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=price_watch.KST)
        except (TypeError, ValueError):
            return False, f"만료 시각 확인 불가 {vid}"
        remaining = end - now
        if remaining <= max(threshold, timedelta(0)):
            return False, f"만료 임박 {vid}"
        shortest = min(shortest, remaining)
    return True, f"최소 남은 {shortest // timedelta(minutes=1)}분"


def _apply_group_prices_core_inner(group_key, silent_jandi=False, _watch_ctx=None):
    """제품 그룹의 1+3+6병 전체 쿠폰 발행 (기존 쿠폰 파기 포함)"""
    if _watch_ctx is None:
        _watch_ctx = {"entries": {}, "cleaned": False, "alerts": [], "sale_seen": {},
                      "prev_state": price_watch.empty_state()}
    config = load_config()
    if not config:
        return jsonify({"error": "설정 파일이 없습니다"}), 404
    
    groups = config.get('product_groups', {})
    if group_key not in groups:
        return jsonify({"error": f"제품 그룹을 찾을 수 없습니다: {group_key}"}), 404
    
    group = groups[group_key]
    products = group.get('products', {})
    competitors = group.get('competitors', [])
    group_name = group.get('name', '')
    
    # ★★★ 경쟁가 무결성 게이트 (2026-08-10) ★★★
    # be_floor 게이트와 같은 원칙: 소스가 낡았으면 판정하지 않는다.
    # 반드시 기존 쿠폰 파기(Step 1) 이전에 둔다 — 파기 후 막으면 가격이 정가로 튄다.
    # 낡은 경쟁가일 때 '발행 자체를 막으면' 안 된다 — 쿠폰은 discount_hours(기본 4h) 후 만료되고
    # 4시간 사이클이 재발행하는 구조라, 막는 순간 쿠폰이 만료돼 판매가가 정가로 튄다(=매출 사고).
    # 그래서 stale 이면 '가격 동결': 낡은 경쟁가로 목표가를 새로 계산하지 않고,
    # 직전에 발행했던 가격(current_price)으로 그대로 재발행한다. 판매는 지키고 판단만 멈춘다.
    comp_status = get_competitor_freshness(group)
    price_frozen = not comp_status["ok"]
    freeze_reason = comp_status["reason"] if price_frozen else ""
    competitor_price = comp_status["price"] or (
        competitors[0].get('last_price', 0) if competitors and isinstance(competitors[0], dict) else 0)
    if price_frozen:
        print(f"[APPLY][FREEZE] {group_key}: 경쟁가 신뢰 불가 → 목표가 재계산 중단, "
              f"직전 발행가로 동결 재발행 ({freeze_reason})")
    elif not competitor_price:
        return jsonify({"error": "경쟁사 가격이 없습니다. 먼저 경쟁사 가격을 입력하세요."}), 400

    price_gap = group.get('price_gap', 1000)
    price_direction = group.get('price_direction', 'lower')
    discount_hours = group.get('discount_hours', 4)
    contract_id = resolve_contract_id(config, group)
    coupon_name = group.get('coupon_name', f"{group_name} 할인쿠폰")

    if not contract_id:
        _acct = group.get('account')
        _msg = (f"'{_acct}' 계정의 contract_id 가 설정되지 않았습니다 (accounts.{_acct}.contract_id)"
                if _acct else "계약서 ID가 설정되지 않았습니다")
        return jsonify({"error": _msg}), 400

    api = CoupangAPI.for_group(config, group)

    # ==================== 고정 쿠폰 키워드 (파기하면 안 되는 것들) ====================
    fixed_coupon_keywords = ['2천원', '3천원', '5천원', '1만원']
    # 그룹별 수동관리 특가쿠폰 보호 패턴 (예: 알파CD)
    protected_patterns = group.get('protected_coupon_patterns') or []

    # ==================== 1단계: 해당 그룹의 기존 쿠폰 전부 파기 ====================
    cancelled_coupons = []
    blocked_coupons = []

    skip_vids = {}
    _watch_ctx.setdefault("wanted", {})
    _watch_ctx.setdefault("link_alerts", [])

    def _do_cleanup():
        nonlocal cancelled_coupons, blocked_coupons, skip_vids
        print(f"[APPLY] Step 1: Cleanup existing coupons for group '{group_name}'")
        cleanup = cleanup_group_coupons(api, group_name, coupon_name, fixed_coupon_keywords, protected_patterns)
        cancelled_coupons = cleanup.get('cancelled', [])
        blocked_coupons = cleanup.get('blocked', [])
        _watch_ctx["cleaned"] = True   # 이 그룹의 지난 쿠폰은 끊겼다 → 끝나면 기록을 새 쿠폰으로 바꾼다
        if cleanup.get('failed'):
            try:
                skip_vids = _keep_failed_cancels(api, group_key, group, cleanup['failed'], _watch_ctx)
            except Exception as e:
                print(f"[APPLY][KEEP] {group_key}: 옛 쿠폰 유지 처리 실패: {e}")
                for c in cleanup['failed']:
                    mult = coupon_sure.multiplier_in(c.get('name'))
                    for _pk, _p in products.items():
                        if isinstance(_p, dict) and _p.get('vendor_item_id') and mult and \
                                price_watch.multiplier_of(_pk, _p) == mult:
                            skip_vids[str(_p['vendor_item_id'])] = c['coupon_id']

        if cancelled_coupons:
            print(f"[APPLY] Cleaned up {len(cancelled_coupons)} old coupons")
            time_module.sleep(2)  # 파기 처리 대기

        if blocked_coupons:
            print(f"[APPLY] {len(blocked_coupons)} coupons blocked by fixed coupons")

    attached = None
    if group.get('keep_unchanged_coupons', False):
        attached = coupon_sure.attached_map(api, coupon_name)
        if attached is None:
            print(f"[APPLY][REISSUE] {group_key}: 쿠폰 조회 실패")
    if attached is None:
        _do_cleanup()

    # ==================== 2단계: 새 쿠폰 발행 ====================
    results = []
    
    # 동적 상품 목록 (multiplier 기준 정렬)
    def _get_multiplier(pk, pv):
        """product key에서 multiplier 추출 (하위호환)"""
        if 'multiplier' in pv:
            return pv['multiplier']
        # key에서 숫자 추출 (예: '3bottle' → 3)
        m = re.search(r'(\d+)', pk)
        return int(m.group(1)) if m else 1
    
    def _get_extra_discount(pk, pv, group):
        """product에서 extra_discount 추출 (하위호환)"""
        if 'extra_discount' in pv:
            return pv['extra_discount']
        # 구버전 호환: 그룹 레벨 pack{N}_extra_discount
        mult = _get_multiplier(pk, pv)
        return group.get(f'pack{mult}_extra_discount', 0)
    
    sorted_products = sorted(products.items(), key=lambda x: _get_multiplier(x[0], x[1]))

    # ★ 병당 최소기여이익 — 그룹 레벨 값이므로 루프 밖에서 1회 확정 + 1회 로깅 ★
    # 미설정을 '조용히 0' 으로 흘려보내던 게 이 시스템의 사각지대였다(16개 중 14개가 비어 있었는데
    # 로그·화면 어디에도 안 떴다). 기본값이 적용되는 순간을 반드시 눈에 보이게 남긴다.
    mm_res = resolve_min_margin_krw(group)
    min_margin_krw = mm_res["value"]
    min_margin_warning = None
    if mm_res["is_default"]:
        min_margin_warning = (
            f"'{group_name or group_key}' 그룹은 최소기여이익(min_margin_krw)이 설정돼 있지 않아 "
            f"코드 기본값 {min_margin_krw:,}원/병이 적용 중입니다 ({mm_res['reason']}). "
            f"이 제품에 맞는 값을 설정하세요."
        )
        print(f"[APPLY][MIN-MARGIN-DEFAULT] {group_key}: min_margin_krw 미설정 → "
              f"기본값 {min_margin_krw:,}원/병 적용 ({mm_res['reason']})")
    else:
        print(f"[APPLY][MIN-MARGIN] {group_key}: min_margin_krw={min_margin_krw:,}원/병 (config 명시값)")

    # 경쟁사가 우리 원가 아래라 추종이 불가능한 옵션들 — 루프 종료 후 대표에게 1건으로 묶어 보고
    comp_excluded_options = []

    def _issue_one(product_key, product, vendor_item_id, multiplier, actual_sale_price, target_price,
                   effective_floor, discount_amount, pack_price, pack_fallback, kept=None):
        # 있어야 할 쿠폰 — 회차 끝 대조가 안 붙었으면 한 번 더 낸다
        _vid_key = str(vendor_item_id)
        _watch_ctx["wanted"][_vid_key] = {"product": product_key, "discount": int(discount_amount),
                                          "sale": int(actual_sale_price), "target": int(target_price),
                                          "multiplier": multiplier}
        if kept is not None:
            coupon_id = kept['coupon_id']
            prev = _watch_ctx["prev_state"]["coupons"].get(_vid_key) or {}
            if str(prev.get("coupon_id")) == str(coupon_id):
                entry = dict(prev)
            else:
                entry = _issue_entry(group_key, group, product_key, coupon_id, discount_amount,
                                     actual_sale_price, target_price, discount_hours)
            entry.update(end_at=_kst_iso_from_coupang(kept['end_at']), by="kept_unchanged")
            _watch_ctx["entries"][_vid_key] = entry
            products[product_key]['current_price'] = target_price
            results.append({
                "product": product.get('name', product_key), "vendor_item_id": vendor_item_id,
                "actual_sale_price": actual_sale_price, "discount_amount": discount_amount,
                "target_price": target_price, "expected_final_price": actual_sale_price - discount_amount,
                "coupon_id": coupon_id, "items_added": True, "success": True, "kept": True,
                "competitor_pack_price": pack_price, "pack_fallback": pack_fallback,
                "recheck": "", "error": ""
            })
            return

        if _vid_key in skip_vids:
            results.append({
                "product": product.get('name', product_key),
                "vendor_item_id": vendor_item_id,
                "success": False,
                "error": f"옛 쿠폰 {skip_vids[_vid_key]} 끊기 실패 — 새 쿠폰 안 냄(옛 쿠폰 유지, 회차 끝 대조가 다시 봄)"
            })
            return

        # 쿠폰 발행
        print(f"[COUPON] Creating: {product_key}, discount={discount_amount}, vendor_item_id={vendor_item_id}")

        try:
            coupon_result = api.create_instant_coupon(
                vendor_item_ids=[vendor_item_id],
                discount_amount=discount_amount,
                contract_id=contract_id,
                hours=discount_hours,
                title=f"{coupon_name} {multiplier}병 {discount_amount:,}원",
                protected_patterns=protected_patterns
            )

            print(f"[COUPON] Result for {product_key}: {coupon_result}")

            if coupon_result.get('success'):
                coupon_id = coupon_result.get('coupon_id')
                items_added = coupon_result.get('items_added', False)
                expected_final = actual_sale_price - discount_amount
                recheck_note = ""
                if coupon_id and not items_added:
                    # 안 붙은 새 쿠폰은 끊어 둔다(처리 중이던 연결이 뒤늦게 붙어 기록과 어긋나지 않게)
                    try:
                        _ok, _err = coupon_sure.cancel_sure(api, coupon_id)
                        print(f"[COUPON] 안 붙은 새 쿠폰 {coupon_id} 끊기: {'됨' if _ok else _err}")
                    except Exception as e:
                        print(f"[COUPON] 안 붙은 새 쿠폰 {coupon_id} 끊기 실패: {e}")
                if items_added and coupon_id:
                    _watch_ctx["entries"][str(vendor_item_id)] = _issue_entry(
                        group_key, group, product_key, coupon_id, discount_amount,
                        actual_sale_price, target_price, discount_hours)
                    # ★ 쿠폰이 붙은 뒤 판매가 한 번 더 (2026-12-10) ★
                    try:
                        rc = _recheck_after_issue(
                            api, group_key, group, product_key, vendor_item_id, coupon_id,
                            int(actual_sale_price), target_price, effective_floor, contract_id,
                            discount_hours, coupon_name, multiplier, protected_patterns)
                    except Exception as e:
                        rc = {"changed": False}
                        print(f"[WATCH] 발행 후 판매가 재확인 실패(비차단): {e}")
                    if rc.get("changed"):
                        recheck_note = rc["note"]
                        print(f"[WATCH][RECHECK] {group_key}/{product_key}: {recheck_note}")
                        _watch_ctx["alerts"].append(f"{product.get('name', product_key)}: {recheck_note}")
                        _watch_ctx["sale_seen"][str(vendor_item_id)] = int(rc["sale_after"])
                        if rc.get("entry"):
                            _watch_ctx["entries"][str(vendor_item_id)] = rc["entry"]
                        else:
                            _watch_ctx["entries"].pop(str(vendor_item_id), None)
                        if rc.get("wanted_discount"):
                            _watch_ctx["wanted"][_vid_key].update(discount=int(rc["wanted_discount"]),
                                                                  sale=int(rc["sale_after"]))
                        elif rc.get("coupon_id") is None and "끊기 실패" not in (rc.get("note") or ""):
                            _watch_ctx["wanted"].pop(_vid_key, None)
                        if rc.get("coupon_id") != coupon_id:
                            coupon_id = rc.get("coupon_id")
                            items_added = bool(coupon_id)
                            actual_sale_price = int(rc["sale_after"])
                            if rc.get("discount"):
                                discount_amount = rc["discount"]
                            expected_final = actual_sale_price - (discount_amount if coupon_id else 0)

                products[product_key]['current_price'] = target_price
                results.append({
                    "product": product.get('name', product_key),
                    "vendor_item_id": vendor_item_id,
                    "actual_sale_price": actual_sale_price,
                    "discount_amount": discount_amount,
                    "target_price": target_price,
                    "expected_final_price": expected_final,
                    "coupon_id": coupon_id,
                    "items_added": items_added,
                    # 병수 매칭 경로 추적 (2026-08-20): 실측 병수가를 썼는지, 1병×N 환산이었는지
                    "competitor_pack_price": pack_price,
                    "pack_fallback": pack_fallback,
                    "success": items_added,  # 상품 연결 실패하면 실패 처리!
                    "recheck": recheck_note,
                    "error": "" if items_added else (recheck_note or f"쿠폰 생성됨(ID:{coupon_id}) but 상품 연결 실패 - 쿠팡에서 할인 미적용")
                })
            else:
                error_msg = coupon_result.get('error', 'Unknown error')
                error_detail = coupon_result.get('error_detail', '')
                results.append({
                    "product": product.get('name', product_key),
                    "success": False,
                    "error": f"{error_msg} {error_detail}".strip()
                })
        except Exception as e:
            print(f"[COUPON] Exception for {product_key}: {str(e)}")
            results.append({
                "product": product.get('name', product_key),
                "success": False,
                "error": f"Exception: {str(e)}"
            })

    plans = []
    for product_key, product in sorted_products:
        if not product.get('vendor_item_id'):
            continue
        
        multiplier = _get_multiplier(product_key, product)
        extra_discount = _get_extra_discount(product_key, product, group)

        vendor_item_id = product['vendor_item_id']
        config_original_price = product.get('original_price', 0)
        min_price = product.get('min_price', 0) or 0
        max_price = product.get('max_price', 0) or 999999  # 0이면 미설정 = 제한 없음

        # ★★★ 동적 원가바닥(BE floor) 무결성 게이트 ★★★
        # producer 가 심은 be_floor 를 하한으로 사용. 없거나 stale 이면 자동조정 SKIP(HOLD).
        # min_price 로 조용히 fallback 금지 — 원가 초과 상승 시 손익분기 밑 판매를 막는 게 목적.
        be_status = get_be_floor_status(group, product_key, multiplier)
        if not be_status["ok"]:
            print(f"[APPLY][HOLD] {group_key}/{product_key}: BE floor 무효 → 자동 가격조정 스킵 ({be_status['reason']})")
            results.append({
                "product": product.get('name', product_key),
                "success": False,
                "hold": True,
                "error": f"보류: 자동 손익바닥 산출 지연 — 운영자 확인 필요 (이 화면의 '추정 원가' 입력과 무관). [{be_status['reason']}]"
            })
            continue
        # 하한 = max(min_price, be_floor + 최소마진). 이후 모든 하한 판정에 effective_floor 사용.
        # min_margin_krw 는 그룹 레벨이라 루프 밖에서 이미 확정됨(미설정 → DEFAULT_MIN_MARGIN_KRW).
        effective_floor = compute_effective_floor(
            min_price, be_status["be_floor"], min_margin_krw, multiplier
        )
        
        # ★★★ 핵심: 쿠팡 WING API로 실제 판매가 조회 ★★★
        inventory = api.get_inventory(vendor_item_id)
        actual_sale_price = 0
        
        if inventory.get('success'):
            inv_data = inventory.get('data', {})
            if isinstance(inv_data, dict):
                actual_sale_price = inv_data.get('salePrice', 0)
                if not actual_sale_price:
                    # 다른 구조 대응
                    items = inv_data.get('data', [])
                    if isinstance(items, list) and items:
                        actual_sale_price = items[0].get('salePrice', 0)
                    elif isinstance(items, dict):
                        actual_sale_price = items.get('salePrice', 0)
        
        if actual_sale_price:
            # ★ 판매가가 지난 회차와 다르면 알림 (2026-12-10, 12-07 자동가격조정 사고) ★
            # 우리 update_price 로 바꾼 것은 뺀다. tds-portal 가격 도구가 바꾼 것은 구별 못 해 그대로 알린다.
            _vid_s = str(vendor_item_id)
            _watch_ctx["sale_seen"][_vid_s] = int(actual_sale_price)
            try:
                _prev = price_watch.previous_sale(_watch_ctx["prev_state"], _vid_s)
                _since = (_watch_ctx["prev_state"]["coupons"].get(_vid_s) or {}).get('issued_at')
                if _prev and _prev != int(actual_sale_price) and \
                        not price_watch.own_change_since(_watch_ctx["prev_state"], _vid_s, _since):
                    _watch_ctx["alerts"].append(price_watch.sale_change_line(
                        product.get('name', product_key), _prev, actual_sale_price))
            except Exception as e:
                print(f"[WATCH] 판매가 비교 실패(비차단): {e}")

        if not actual_sale_price:
            # API 조회 실패 시 config 값 사용 (경고 포함)
            actual_sale_price = config_original_price
            print(f"[APPLY] WARNING: Could not get actual price for {product_key}, using config: {config_original_price}")
        
        print(f"[APPLY] {product_key}: config_original={config_original_price}, actual_sale={actual_sale_price}")
        
        if not actual_sale_price:
            results.append({
                "product": product.get('name', product_key),
                "success": False,
                "error": "가격 정보를 가져올 수 없음"
            })
            continue
        
        # 목표 가격 계산
        pack_price, pack_reason, pack_fallback = None, "", False
        pack_follow_blocked = False   # 경쟁사가 우리 원가 아래 → 추종 불가(바닥선 발행)
        if price_frozen:
            # 낡은 경쟁가 → 재계산 금지. 직전에 발행했던 가격을 그대로 쓴다.
            frozen_price = product.get('current_price')
            if not frozen_price:
                results.append({
                    "product": product.get('name', product_key),
                    "success": False,
                    "hold": True,
                    "error": (f"보류: 경쟁사 가격을 신뢰할 수 없고({freeze_reason}) "
                              f"직전 발행가도 없어 동결할 기준이 없습니다.")
                })
                continue
            target_price = int(frozen_price)
        else:
            # ★★★ 병수 매칭 (2026-08-20, 대표 지시) ★★★
            # 우리 병수(multiplier)와 '같은 병수'의 경쟁사 실측가가 있으면 그걸 쓴다 — 곱하지 않는다.
            # 없으면 종전 그대로 (1병가 - gap) × 병수 로 환산하고 fallback 임을 로그에 남긴다.
            # 임의의 공격적 환산(최저 1정당가 적용 등)은 하지 않는다 — 승인 없이 가격을 더 내리지 않는다.
            if price_direction == 'lower':
                # ★★★ 경쟁 추종 배제 (2026-08-21, 대표 판정) ★★★
                # 경쟁사의 그 병수 가격이 우리 원가바닥(be_floor) 미만이면 그 경쟁사를 산정에서 뺀다.
                # 전부 빠지면 '추종 불가' — 발행은 멈추지 않고 바닥선으로 낸다(멈추면 정가로 튄다).
                pack_sel = select_competitor_pack_price(group, multiplier, be_status["be_floor"])
                pack_price, pack_reason = pack_sel["price"], pack_sel["reason"]
                for _ex in pack_sel["excluded"]:
                    print(f"[APPLY][COMP-EXCL] {group_key} {product_key}: "
                          f"경쟁 {_ex['price']:,} < 원가바닥 {_ex['be_floor']:,} → 추종 배제, "
                          f"바닥선 {effective_floor:,} 발행 ({_ex['name']})")
                if pack_sel["all_excluded"]:
                    pack_follow_blocked = True
                    comp_excluded_options.append({
                        "product_key": product_key,
                        "product_name": product.get('name', product_key),
                        "multiplier": multiplier,
                        "competitor_name": min(pack_sel["excluded"], key=lambda e: e["price"])["name"],
                        "competitor_price": min(e["price"] for e in pack_sel["excluded"]),
                        "be_floor": be_status["be_floor"],
                        "effective_floor": effective_floor,
                        "diff": min(e["price"] for e in pack_sel["excluded"]) - be_status["be_floor"],
                        "collected_at": min(pack_sel["excluded"], key=lambda e: e["price"]).get("collected_at"),
                    })
                    base_price = effective_floor
                elif pack_price is not None:
                    base_price = pack_price - price_gap
                else:
                    pack_fallback = True
                    base_price = (competitor_price - price_gap) * multiplier
            else:
                # 'higher' 방향은 기존 동작 유지(현재 전 그룹이 'lower' 라 실사용 경로 아님).
                base_price = (competitor_price + price_gap) * multiplier

            if pack_follow_blocked:
                # 추종 불가 — 추가 할인율을 얹지 않는다. 어차피 아래 max(effective_floor, ...) 가
                # 바닥선으로 되돌리지만, '왜 이 값인지' 를 계산에 드러내 둔다.
                target_price = effective_floor
            elif extra_discount > 0:
                target_price = round(base_price * (1 - extra_discount / 100) / 10) * 10
            else:
                target_price = round(base_price / 10) * 10

            if price_direction == 'lower':
                if pack_follow_blocked:
                    # 경쟁사가 2곳 이상일 때만 요약 한 줄 — 1곳이면 위 [COMP-EXCL] 줄과 중복이다.
                    if len(pack_sel["excluded"]) > 1:
                        print(f"[APPLY][COMP-EXCL] {product_key}: 추종 가능한 경쟁사 없음 "
                              f"→ 바닥선 {target_price:,} 발행 ({pack_reason})")
                elif pack_price is not None:
                    print(f"[APPLY][COMP] {product_key}: 경쟁사 {multiplier}병 실측 {pack_price:,} "
                          f"→ 목표 {target_price:,}")
                else:
                    print(f"[APPLY][COMP] {product_key}: 경쟁사 {multiplier}병 없음 "
                          f"→ 1병×{multiplier} 환산(fallback), 목표 {target_price:,} ({pack_reason})")

        # 안전장치 적용 (하한 = effective_floor = max(min_price, be_floor))
        # 동결가에도 그대로 적용한다 — 원가가 오른 뒤라면 옛 가격도 원가밑일 수 있다.
        target_price = max(effective_floor, min(max_price, target_price))

        # ★★★ 급락 가드 (2026-08-10) ★★★
        # 목표가가 상한가 대비 25% 넘게 낮으면 사람 확인 없이는 발행하지 않는다.
        # 경쟁가 오타·할인율 자릿수 오입력이 여기서 전부 걸린다. 원가 수치는 노출하지 않는다.
        if not check_drop_guard(target_price, max_price, product.get('current_price')):
            _anchor = drop_guard_anchor(max_price, product.get('current_price')) or 0
            drop_pct = (1 - target_price / _anchor) * 100 if _anchor else 0
            print(f"[APPLY][HOLD] {group_key}/{product_key}: 급락 가드 "
                  f"(목표 {target_price:,} vs 기준 {_anchor:,}, -{drop_pct:.0f}%)")
            results.append({
                "product": product.get('name', product_key),
                "success": False,
                "hold": True,
                "error": (f"보류: 목표가 {target_price:,}원이 기준가 {_anchor:,}원 대비 "
                          f"{drop_pct:.0f}% 하락 (허용 {int((1-PRICE_DROP_GUARD_RATIO)*100)}%까지) — "
                          f"경쟁사 가격·추가 할인율 입력을 확인하세요.")
            })
            continue

        # ★★★ 할인금액 = 실제 쿠팡 판매가 - 목표가격 (정가 아닌 판매가 기준!) ★★★
        discount_amount = actual_sale_price - target_price
        
        if discount_amount <= 0:
            # 이미 목표가보다 싸면 쿠폰 불필요
            results.append({
                "product": product.get('name', product_key),
                "success": False,
                "error": f"쿠폰 불필요 (현재 판매가 {actual_sale_price:,}원 ≤ 목표가 {target_price:,}원)"
            })
            continue
        
        # 안전 검증: 할인 후 가격이 마진 바닥선(effective_floor) 밑으로 내려가면 차단(하드 가드).
        # 상세 수치(원가/바닥)는 내부 로그에만 — 알림엔 '바닥선 위반' 사실만(원가 기밀 룰).
        final_price = actual_sale_price - discount_amount
        if not check_floor_guard(final_price, effective_floor):
            print(f"[APPLY][FLOOR-BLOCK] {group_key}/{product_key}(x{multiplier}): "
                  f"final={final_price} < floor={effective_floor} "
                  f"(min={min_price}, be_floor={be_status['be_floor']}, "
                  f"min_margin={min_margin_krw}{'/기본값' if mm_res['is_default'] else '/config'})")
            results.append({
                "product": product.get('name', product_key),
                "success": False,
                "floor_blocked": True,
                "error": "손실쿠폰 차단 — 승인 필요 (바닥선 위반)"
            })
            continue
        
        item = dict(product_key=product_key, product=product, vendor_item_id=vendor_item_id,
                    multiplier=multiplier, actual_sale_price=actual_sale_price, target_price=target_price,
                    effective_floor=effective_floor, discount_amount=discount_amount,
                    pack_price=pack_price, pack_fallback=pack_fallback)
        if attached is None:
            _issue_one(**item)
        else:
            plans.append(item)

    if attached is not None:
        all_vids = [str(p['vendor_item_id']) for _, p in sorted_products if p.get('vendor_item_id')]
        planned = {str(it['vendor_item_id']): it['discount_amount'] for it in plans}
        keep, reason = _keep_unchanged_decision(
            planned, attached, all_vids, protected_patterns,
            group.get('keep_min_remaining_minutes', 300), get_kst_now())
        if keep:
            for it in plans:
                _issue_one(**it, kept=attached[str(it['vendor_item_id'])][0])
            _watch_ctx["cleaned"] = True  # 회차 끝 대조 및 감시 기록 교체
            message = f"{group_key}: 옵션 {len(plans)}개 값 그대로 · 쿠폰 유지({reason})"
            print(f"[APPLY][KEEP-UNCHANGED] {message}")
            log_action("COUPON_KEEP", message)
        else:
            print(f"[APPLY][REISSUE] {group_key}: {reason}")
            _do_cleanup()
            for it in plans:
                _issue_one(**it)

    save_config(config, preserve_policy=True)  # 기계 경로 — 사람이 정한 정책값 되돌리기 금지

    # ★ 경쟁 추종 불가 → 대표 보고 (하루 1회, #아콘-알림 전용). 알림 실패가 발행 결과를 깨면 안 된다.
    if comp_excluded_options:
        try:
            notify_competitor_exclusion(group_key, group, comp_excluded_options)
        except Exception as e:
            print(f"[COMP-EXCL][ALERT] 알림 처리 중 예외(비차단): {e}")

    # 상품이 하나도 처리되지 않은 경우 → 명확한 실패
    if not results:
        error_msg = f"처리된 상품이 없습니다. vendor_item_id 설정을 확인하세요."
        log_action("APPLY_PRICES", f"가격 적용 실패: {group_key} - {error_msg}")
        if not silent_jandi:
            send_jandi_notification(
                f"🚨 {group_name} 쿠폰 발행 실패",
                f"처리된 상품 0개 — vendor_item_id가 설정되지 않았거나 상품 데이터가 없습니다.\n\n관리자 확인 필요",
                "red"
            )
        return jsonify({
            "success": False,
            "error": error_msg,
            "results": [],
            "cancelled_coupons": cancelled_coupons,
            "blocked_coupons": blocked_coupons,
            "min_margin_krw": min_margin_krw,
            "min_margin_is_default": mm_res["is_default"],
            "warning": min_margin_warning,
            "applied_at": format_kst_datetime()
        })
    
    # 결과 요약
    success_count = sum(1 for r in results if r.get('success'))
    fail_count = sum(1 for r in results if not r.get('success'))
    blocked_count = sum(1 for r in results if r.get('blocked_by'))
    
    # 실제 성공 여부 판단: 1개 이상 성공해야 true
    overall_success = success_count > 0
    
    log_action("APPLY_PRICES", f"가격 적용: {group_key} ({success_count}/{len(results)}개 성공, {fail_count}개 실패, {blocked_count}개 차단)", results)
    
    # 잔디 알림 (수동 호출 시만, 자동 체크 시에는 통합 메시지로 발송)
    if not silent_jandi:
        if success_count > 0:
            body = "\n".join([
                f"✅ {r['product']}: 판매가 {r.get('actual_sale_price', 0):,} → 할인 {r.get('discount_amount', 0):,} → 최종 {r.get('expected_final_price', 0):,}원"
                for r in results if r.get('success')
            ])
            if blocked_count > 0:
                body += f"\n\n🔒 고정 쿠폰 차단: {blocked_count}개 (수동 해제 필요)"
            if cancelled_coupons:
                body += f"\n🗑️ 기존 쿠폰 {len(cancelled_coupons)}개 파기됨"
            send_jandi_notification(
                f"🎫 {group_name} 쿠폰 발행",
                body,
                "green" if success_count == len(results) else "yellow"
            )
        
        if fail_count > 0:
            fail_body = "\n".join([
                f"❌ {r['product']}: {r.get('error', '알 수 없는 오류')}"
                for r in results if not r.get('success')
            ])
            send_jandi_notification(
                f"⚠️ {group_name} 쿠폰 발행 실패 ({fail_count}건)",
                fail_body,
                "red"
            )
    
    return jsonify({
        "success": overall_success,
        "results": results,
        "cancelled_coupons": cancelled_coupons,
        "blocked_coupons": blocked_coupons,
        # 기본값으로 돌고 있다는 사실을 응답에 실어 보낸다 — UI 가 배너로 띄운다.
        "min_margin_krw": min_margin_krw,
        "min_margin_is_default": mm_res["is_default"],
        "warning": min_margin_warning,
        "applied_at": format_kst_datetime()
    })


@app.route('/api/debug/apply-prices/<group_key>', methods=['POST'])
def debug_apply_prices(group_key):
    """디버그용 - 가격 적용 단계별 테스트"""
    import traceback
    steps = []
    
    try:
        # Step 1: Config load
        config = load_config()
        steps.append({"step": 1, "name": "load_config", "ok": config is not None})
        
        if not config:
            return jsonify({"steps": steps, "error": "Config not found"}), 404
        
        # Step 2: Group check
        groups = config.get('product_groups', {})
        group = groups.get(group_key)
        steps.append({"step": 2, "name": "get_group", "ok": group is not None, "group_name": group.get('name') if group else None})
        
        if not group:
            return jsonify({"steps": steps, "error": f"Group not found: {group_key}"}), 404
        
        # Step 3: Competitors
        competitors = group.get('competitors', [])
        competitor_price = competitors[0].get('last_price', 0) if competitors else 0
        steps.append({"step": 3, "name": "competitors", "count": len(competitors), "price": competitor_price})
        
        # Step 4: Contract ID
        contract_id = resolve_contract_id(config, group)
        steps.append({"step": 4, "name": "contract_id", "ok": bool(contract_id), "value": contract_id})

        # Step 5: CoupangAPI init
        api = CoupangAPI.for_group(config, group)
        steps.append({"step": 5, "name": "CoupangAPI", "ok": True})
        
        # Step 6: Get coupons
        coupons_result = api.get_coupons("APPLIED")
        steps.append({"step": 6, "name": "get_coupons", "ok": coupons_result.get('success', False)})
        
        # Step 7: Products
        products = group.get('products', {})
        product_info = {}
        for pk, pv in products.items():
            product_info[pk] = {
                "vendor_item_id": pv.get('vendor_item_id'),
                "original_price": pv.get('original_price')
            }
        steps.append({"step": 7, "name": "products", "data": product_info})
        
        return jsonify({"success": True, "steps": steps})
        
    except Exception as e:
        steps.append({"step": "ERROR", "exception": str(e), "traceback": traceback.format_exc()})
        return jsonify({"success": False, "steps": steps, "error": str(e)}), 500


@app.route('/api/debug/test-add-items/<coupon_id>/<vendor_item_id>', methods=['POST'])
def debug_add_items(coupon_id, vendor_item_id):
    """디버그용 - 특정 쿠폰에 상품 추가 테스트"""
    import traceback
    try:
        config = load_config()
        api = CoupangAPI(config)
        
        print(f"[DEBUG] Testing add_coupon_items: coupon={coupon_id}, item={vendor_item_id}")
        result = api.add_coupon_items(int(coupon_id), [int(vendor_item_id)])
        print(f"[DEBUG] Result: {result}")
        
        return jsonify({
            "success": True,
            "coupon_id": coupon_id,
            "vendor_item_id": vendor_item_id,
            "result": result
        })
    except Exception as e:
        return jsonify({
            "success": False,
            "error": str(e),
            "traceback": traceback.format_exc()
        }), 500


@app.route('/api/debug/check-request/<request_id>', methods=['GET'])
def debug_check_request(request_id):
    """디버그용 - 요청상태 확인 API"""
    try:
        config = load_config()
        api = CoupangAPI(config)
        
        result = api.get_coupon_request_status(request_id)
        return jsonify({
            "success": True,
            "request_id": request_id,
            "result": result
        })
    except Exception as e:
        import traceback
        return jsonify({
            "success": False,
            "error": str(e),
            "traceback": traceback.format_exc()
        }), 500


@app.route('/api/product-groups/<group_key>/update-original-prices', methods=['POST'])
def update_original_prices(group_key):
    """그룹 상품의 쿠팡 정가(취소선 가격) 변경"""
    config = load_config()
    if not config:
        return jsonify({"error": "설정 파일이 없습니다"}), 404
    
    groups = config.get('product_groups', {})
    if group_key not in groups:
        return jsonify({"error": f"그룹 없음: {group_key}"}), 404
    
    data = request.json or {}
    # {"1bottle": 90000, "3bottle": 270000, "6bottle": 540000}
    prices = data.get('prices', {})
    
    if not prices:
        return jsonify({"error": "prices를 지정해주세요. 예: {\"1bottle\": 90000}"}), 400

    api = CoupangAPI.for_group(config, groups[group_key])
    group = groups[group_key]
    products = group.get('products', {})
    results = []
    
    for product_key, new_price in prices.items():
        product = products.get(product_key)
        if not product:
            results.append({"product": product_key, "success": False, "error": "상품 없음"})
            continue
        
        vid = product.get('vendor_item_id')
        if not vid:
            results.append({"product": product_key, "success": False, "error": "vendor_item_id 없음"})
            continue
        
        old_price = product.get('original_price', 0)
        result = api.update_original_price(vid, int(new_price))
        
        if result.get('success'):
            product['original_price'] = int(new_price)
            results.append({
                "product": product.get('name', product_key),
                "vendor_item_id": vid,
                "old_original_price": old_price,
                "new_original_price": int(new_price),
                "success": True
            })
        else:
            results.append({
                "product": product.get('name', product_key),
                "success": False,
                "error": result.get('error', ''),
                "body": result.get('body', '')
            })
    
    save_config(config)
    log_action("UPDATE_ORIGINAL_PRICE", f"정가 변경: {group_key}", results)
    
    return jsonify({"success": True, "results": results})


@app.route('/api/test', methods=['GET'])
def test_connection():
    """API 연결 테스트 - 상세 결과 반환"""
    config = load_config()
    if not config:
        return jsonify({"success": False, "error": "설정 파일이 없습니다"}), 404
    
    api = CoupangAPI(config)
    
    # 새 구조 (product_groups) 우선
    groups = config.get('product_groups', {})
    active_key = config.get('active_group', '')
    
    vendor_item_id = None
    product_name = None
    
    if groups and active_key and active_key in groups:
        products = groups[active_key].get('products', {})
        # 첫 번째 상품 (multiplier 기준 정렬)
        sorted_prods = sorted(products.items(), key=lambda x: x[1].get('multiplier', int(re.search(r'(\d+)', x[0]).group(1)) if re.search(r'(\d+)', x[0]) else 1))
        for pk, pv in sorted_prods:
            if pv.get('vendor_item_id'):
                vendor_item_id = pv['vendor_item_id']
                product_name = f"{groups[active_key].get('name', '')} {pv.get('name', pk)}"
                break
    
    # 기존 구조 폴백
    if not vendor_item_id:
        old_products = config.get('products', {})
        for key, prod in old_products.items():
            if prod.get('vendor_item_id'):
                vendor_item_id = prod['vendor_item_id']
                product_name = prod.get('name', key)
                break
    
    if not vendor_item_id:
        return jsonify({"success": False, "error": "테스트할 상품이 없습니다"}), 404
    
    # 쿠팡 API 테스트
    result = api.get_inventory(vendor_item_id)
    
    if result.get('success'):
        data = result.get('data', {})
        inner = data.get('data', data) if isinstance(data, dict) else {}
        
        return jsonify({
            "success": True,
            "message": "쿠팡 Wing API 연결 성공!",
            "vendor_id": config.get('api', {}).get('vendor_id') or config.get('vendor_id'),
            "test_product": product_name,
            "vendor_item_id": vendor_item_id,
            "api_response": {
                "original_price": inner.get('originalPrice'),
                "sale_price": inner.get('salePrice'),
                "quantity": inner.get('quantity'),
                "status": inner.get('statusName') or inner.get('status')
            }
        })
    else:
        return jsonify({
            "success": False,
            "error": result.get('error', 'API 호출 실패'),
            "details": result
        })


@app.route('/api/debug/raw-inventory/<int:vendor_item_id>', methods=['GET'])
def debug_raw_inventory(vendor_item_id):
    """디버그: 쿠팡 WING API 원본 응답 확인 (인증 불필요)"""
    config = load_config()
    if not config:
        return jsonify({"error": "설정 파일이 없습니다"}), 404
    api = CoupangAPI(config)
    result = api.get_inventory(vendor_item_id)
    return jsonify({"vendor_item_id": vendor_item_id, "raw_response": result})


@app.route('/api/test-jandi', methods=['POST'])
def test_jandi():
    """잔디 알림 테스트"""
    success = send_jandi_notification(
        "🔔 [테스트 알림]",
        f"가격 경쟁 관리 시스템 알림 테스트\n\n⏰ {format_kst_datetime()}",
        "blue"
    )
    return jsonify({"success": success})


@app.route('/api/reset-weekend-jandi', methods=['POST'])
def reset_weekend_jandi():
    """주말 잔디 발송 기록 초기화"""
    save_to_gcs({'last_sent_date': '1970-01-01', 'reset_at': format_kst_datetime()}, 'jandi_weekend_status.json')
    return jsonify({"success": True, "message": "주말 잔디 기록 초기화 완료"})


# ==================== 계약서 API ====================

@app.route('/api/contracts', methods=['GET'])
def get_contracts():
    """계약서 목록 조회 - contractId 확인용. ?account=tera 로 멀티 계정 조회 (v33.11)"""
    config = load_config()
    if not config:
        return jsonify({"error": "설정 파일이 없습니다"}), 404

    account = request.args.get('account') or None
    try:
        api = CoupangAPI(config, account=account)
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    result = api.get_contracts()
    if account:
        result['account'] = account
        result['vendor_id'] = api.vendor_id
    return jsonify(result)


@app.route('/api/budget', methods=['GET'])
def get_budget():
    """쿠폰 예산 현황 조회"""
    config = load_config()
    if not config:
        return jsonify({"error": "설정 파일이 없습니다"}), 404
    
    api = CoupangAPI(config)
    result = api.get_budget()
    return jsonify(result)


# ==================== 즉시할인쿠폰 API ====================

@app.route('/api/instant-coupon/create', methods=['POST'])
def create_instant_coupon():
    """
    즉시할인쿠폰 생성
    
    Request Body:
    {
        "vendor_item_ids": [92195127705],  // 상품 옵션ID 배열
        "discount_amount": 16000,           // 할인 금액
        "contract_id": "계약서ID",          // 필수!
        "hours": 5,                         // 유효 시간 (선택)
        "end_date": "2026-03-31 23:59:00", // 종료일 (선택)
        "title": "프라임 NMN 할인"          // 쿠폰명 (선택)
    }
    """
    config = load_config()
    if not config:
        return jsonify({"error": "설정 파일이 없습니다"}), 404
    
    data = request.json
    vendor_item_ids = data.get('vendor_item_ids')
    discount_amount = data.get('discount_amount')
    contract_id = data.get('contract_id') or config.get('coupon_settings', {}).get('contract_id')
    hours = data.get('hours', config['settings'].get('discount_hours', 5))
    end_date = data.get('end_date')
    title = data.get('title')
    
    if not vendor_item_ids:
        return jsonify({"error": "상품을 지정해주세요 (vendor_item_ids)"}), 400
    if not discount_amount:
        return jsonify({"error": "할인 금액을 지정해주세요 (discount_amount)"}), 400
    if not contract_id:
        return jsonify({"error": "계약서 ID가 필요합니다. WING에서 예산 설정 후 /api/contracts 조회하세요"}), 400
    
    api = CoupangAPI(config)
    
    result = api.create_instant_coupon(
        vendor_item_ids=vendor_item_ids,
        discount_amount=discount_amount,
        contract_id=contract_id,
        hours=hours if not end_date else None,
        end_date=end_date,
        title=title
    )
    
    if result.get('success'):
        log_action("COUPON_CREATE", f"즉시할인쿠폰 생성 요청: {discount_amount:,}원 할인", result)
        
        # 비동기 처리이므로 requestId 반환됨
        request_id = result.get('data', {}).get('requestedId')
        if request_id:
            result['note'] = "비동기 처리입니다. /api/instant-coupon/status/{requestId}로 결과를 확인하세요."
    else:
        log_action("COUPON_ERROR", f"쿠폰 생성 실패: {result.get('error')}", result)
    
    return jsonify(result)


@app.route('/api/instant-coupon/status/<request_id>', methods=['GET'])
def get_coupon_status_by_request(request_id):
    """쿠폰 요청 상태 확인 (비동기 결과)"""
    config = load_config()
    if not config:
        return jsonify({"error": "설정 파일이 없습니다"}), 404
    
    api = CoupangAPI(config)
    result = api.get_coupon_request_status(request_id)
    return jsonify(result)


@app.route('/api/instant-coupon/cancel', methods=['POST'])
def cancel_instant_coupon():
    """즉시할인쿠폰 파기 (중지)"""
    config = load_config()
    if not config:
        return jsonify({"error": "설정 파일이 없습니다"}), 404
    
    data = request.json
    coupon_id = data.get('coupon_id')
    
    if not coupon_id:
        return jsonify({"error": "쿠폰 ID를 지정해주세요"}), 400
    
    api = CoupangAPI(config)
    result = api.cancel_coupon(coupon_id)
    
    if result.get('success'):
        log_action("COUPON_CANCEL", f"쿠폰 파기: {coupon_id}", result)
    
    return jsonify(result)


@app.route('/api/instant-coupon/add-items', methods=['POST'])
def add_coupon_items():
    """기존 쿠폰에 상품 추가"""
    config = load_config()
    if not config:
        return jsonify({"error": "설정 파일이 없습니다"}), 404
    
    data = request.json
    coupon_id = data.get('coupon_id')
    vendor_item_ids = data.get('vendor_item_ids')
    
    if not coupon_id:
        return jsonify({"error": "쿠폰 ID를 지정해주세요"}), 400
    if not vendor_item_ids:
        return jsonify({"error": "상품을 지정해주세요"}), 400
    
    api = CoupangAPI(config)
    result = api.add_coupon_items(coupon_id, vendor_item_ids)
    
    if result.get('success'):
        log_action("COUPON_ADD_ITEMS", f"쿠폰 {coupon_id}에 상품 추가", result)
    
    return jsonify(result)


@app.route('/api/save-contract-id', methods=['POST'])
def save_contract_id():
    """계약서 ID 저장 (설정에 기본값으로)"""
    config = load_config()
    if not config:
        return jsonify({"error": "설정 파일이 없습니다"}), 404
    
    data = request.json
    contract_id = data.get('contract_id')
    
    if not contract_id:
        return jsonify({"error": "계약서 ID를 지정해주세요"}), 400
    
    if 'coupon_settings' not in config:
        config['coupon_settings'] = {}
    
    config['coupon_settings']['contract_id'] = contract_id
    save_config(config)
    
    log_action("CONFIG_UPDATE", f"계약서 ID 저장: {contract_id}")
    return jsonify({"success": True, "contract_id": contract_id})


@app.route('/api/products', methods=['GET'])
def get_products():
    """상품 목록 조회 (실시간 가격 포함)"""
    config = load_config()
    if not config:
        return jsonify({"error": "설정 파일이 없습니다"}), 404
    
    api = CoupangAPI(config)
    products_data = {}
    
    for key, product in config['products'].items():
        if not product.get('enabled'):
            continue
        
        result = api.get_inventory(product['vendor_item_id'])
        if result['success'] and result.get('data'):
            data = result['data']
            products_data[key] = {
                **product,
                'api_data': {
                    'salePrice': data.get('salePrice'),
                    'originalPrice': data.get('originalPrice'),
                    'discountedPrice': data.get('discountedPrice'),
                    'usedSalePrice': data.get('usedSalePrice'),
                }
            }
        else:
            products_data[key] = {**product, 'api_data': None, 'api_error': result.get('error')}
    
    return jsonify(products_data)


@app.route('/api/apply-price', methods=['POST'])
def apply_price():
    """가격 적용 (수동)"""
    config = load_config()
    if not config:
        return jsonify({"error": "설정 파일이 없습니다"}), 404
    
    data = request.json
    target_price = data.get('target_price') or data.get('price')  # 둘 다 허용
    product_key = data.get('product_key', 'prime_nmn_1bottle_60')
    
    # 쿠폰명: 요청에서 먼저, 없으면 config에서, 그래도 없으면 기본값
    coupon_name = data.get('coupon_name') or config['settings'].get('coupon_name') or '본사이언스 프라임 NMN 할인쿠폰'
    
    if not target_price:
        return jsonify({"error": "목표 가격을 지정해주세요"}), 400
    
    product = config['products'].get(product_key)
    if not product:
        return jsonify({"error": "상품을 찾을 수 없습니다"}), 404
    
    target_price = round(int(target_price) / 10) * 10
    
    if target_price < product['min_price']:
        return jsonify({"error": f"최저가({product['min_price']:,}원) 미만입니다"}), 400
    if target_price > product['max_price']:
        return jsonify({"error": f"최고가({product['max_price']:,}원) 초과입니다"}), 400
    
    api = CoupangAPI(config)
    method = data.get('method') or config['settings'].get('price_method', 'coupon')
    hours = data.get('hours') or config['settings'].get('discount_hours', 5)
    contract_id = config.get('coupon_settings', {}).get('contract_id')
    old_price = product['current_price']
    
    if method == 'coupon':
        if not contract_id:
            return jsonify({"error": "계약서 ID가 설정되지 않았습니다. /api/contracts 조회 후 설정하세요."}), 400
        
        # 상품별 구분자 (쿠폰명에 붙임)
        product_tags = {
            'prime_nmn_1bottle_60': '[1병]',
            'prime_nmn_3bottle_60': '[3병]',
            'prime_nmn_6bottle_60': '[6병]',
        }
        product_tag = product_tags.get(product_key, '')
        
        # 상품별 할인금액 범위 (동일 상품 쿠폰 식별용)
        product_discount_ranges = {
            'prime_nmn_1bottle_60': (10000, 25000),   # 1병: 약 1만~2.5만원 할인
            'prime_nmn_3bottle_60': (30000, 50000),   # 3병: 약 3만~5만원 할인
            'prime_nmn_6bottle_60': (40000, 70000),   # 6병: 약 4만~7만원 할인
        }
        discount_range = product_discount_ranges.get(product_key, (0, 0))
        
        # 고정 쿠폰 키워드 (파기하면 안 되는 것들)
        fixed_coupon_keywords = ['2천원', '3천원', '5천원', '1만원', '피크하이트']
        
        # 기존 쿠폰 찾아서 파기
        coupons_result = api.get_coupons("APPLIED")
        cancelled_coupons = []
        
        if coupons_result.get('success'):
            coupon_data = coupons_result.get('data', {})
            if isinstance(coupon_data, dict):
                inner_data = coupon_data.get('data', {})
                if isinstance(inner_data, dict):
                    coupon_list = inner_data.get('content', [])
                else:
                    coupon_list = []
            else:
                coupon_list = []
            
            for coupon in coupon_list:
                promo_name = coupon.get('promotionName', '')
                coupon_id = coupon.get('couponId')
                discount = coupon.get('discount', 0)
                
                # 고정 쿠폰은 제외
                if any(kw in promo_name for kw in fixed_coupon_keywords):
                    continue
                
                # NMN 관련 쿠폰인지 확인
                is_nmn_coupon = 'NMN' in promo_name or 'nmn' in promo_name.lower() or '프라임' in promo_name
                
                if not is_nmn_coupon:
                    continue
                
                # 해당 상품 쿠폰인지 확인
                should_cancel = False
                
                # 방법 1: 구분자로 매칭
                if product_tag and product_tag in promo_name:
                    should_cancel = True
                
                # 방법 2: 할인금액 범위로 매칭 (구분자 없는 기존 쿠폰)
                if not should_cancel and discount_range[0] > 0:
                    if discount_range[0] <= discount <= discount_range[1]:
                        # 구분자가 없는 쿠폰만 (다른 상품 구분자가 없어야 함)
                        other_tags = [t for k, t in product_tags.items() if k != product_key]
                        if not any(t in promo_name for t in other_tags):
                            should_cancel = True
                
                if should_cancel and coupon_id:
                    cancel_result = api.cancel_coupon(coupon_id)
                    if cancel_result.get('success'):
                        cancelled_coupons.append(f"{promo_name} (ID: {coupon_id}, {int(discount):,}원)")
                        log_action("COUPON_CANCEL", f"기존 쿠폰 파기: {promo_name} (ID: {coupon_id})")
                    else:
                        log_action("COUPON_CANCEL_FAIL", f"쿠폰 파기 실패: {coupon_id}", cancel_result)
        
        # 새 쿠폰 발행 - 쿠폰명 끝에 상품 구분자 자동 추가
        discount_amount = product['original_price'] - target_price
        final_coupon_name = f"{coupon_name} {product_tag}".strip()
        
        result = api.create_instant_coupon(
            vendor_item_ids=[product['vendor_item_id']],
            discount_amount=discount_amount,
            contract_id=contract_id,
            hours=hours,
            title=final_coupon_name
        )
        
        # 파기된 쿠폰 정보 추가
        if cancelled_coupons:
            result['cancelled_coupons'] = cancelled_coupons
        
        # 실제 사용된 쿠폰명 저장
        result['coupon_name_used'] = final_coupon_name
    else:
        result = api.update_price(product['vendor_item_id'], target_price)
    
    if result.get('success'):
        config['products'][product_key]['current_price'] = target_price
        save_config(config)
        record_price_change(product_key, old_price, target_price, method)
        
        # 실제 사용된 쿠폰명 (구분자 포함)
        actual_coupon_name = result.get('coupon_name_used', coupon_name)
        log_action("PRICE_APPLY", f"{product['name']} 가격 적용: {old_price:,}원 → {target_price:,}원 (쿠폰명: {actual_coupon_name})")
        
        # 잔디 알림 전송
        discount_amount = product['original_price'] - target_price
        discount_rate = round((discount_amount / product['original_price']) * 100, 1)
        method_text = "🎫 즉시할인쿠폰" if method == 'coupon' else "💰 직접가격변경"
        
        jandi_msg = f"""📦 {product['name']}

{method_text}
🏷️ 쿠폰명: {actual_coupon_name}

💵 정가: {product['original_price']:,}원
🎫 할인: {discount_amount:,}원 ({discount_rate}%)
💰 판매가: {target_price:,}원

📊 이전가: {old_price:,}원 → {target_price:,}원"""

        if method == 'coupon':
            jandi_msg += f"\n⏱️ 유효시간: {hours}시간"
            
            # 파기된 기존 쿠폰 정보
            if result.get('cancelled_coupons'):
                jandi_msg += f"\n\n🗑️ 기존 쿠폰 파기: {len(result['cancelled_coupons'])}개"
                for c in result['cancelled_coupons'][:3]:  # 최대 3개만 표시
                    jandi_msg += f"\n  • {c}"
            
            # 상품 연결 실패 체크
            if result.get('coupon_id') and not result.get('items_added'):
                jandi_msg += f"\n\n⚠️ **상품 연결 실패!**"
                jandi_msg += f"\n쿠폰 ID: {result.get('coupon_id')}"
                jandi_msg += f"\n👉 확인 조치 필요"
                send_jandi_notification("⚠️ [가격 적용 - 확인 필요]", jandi_msg, "yellow")
                log_action("COUPON_ITEM_FAIL", f"쿠폰 상품 연결 실패: couponId={result.get('coupon_id')}", result)
                return jsonify(result)
        
        send_jandi_notification("✅ [가격 적용 완료]", jandi_msg, "green")
    
    return jsonify(result)


@app.route('/api/update-our-price', methods=['POST'])
def update_our_price():
    """우리 상품 판매가 직접 수정"""
    config = load_config()
    if not config:
        return jsonify({"error": "설정 파일이 없습니다"}), 404
    
    data = request.json
    product_key = data.get('product_key')
    new_price = data.get('price')
    
    if not product_key or not new_price:
        return jsonify({"error": "상품과 가격을 지정해주세요"}), 400
    
    product = config['products'].get(product_key)
    if not product:
        return jsonify({"error": "상품을 찾을 수 없습니다"}), 404
    
    new_price = round(int(new_price) / 10) * 10
    
    if new_price < product['min_price']:
        return jsonify({"error": f"최저가({product['min_price']:,}원) 미만입니다"}), 400
    if new_price > product['max_price']:
        return jsonify({"error": f"최고가({product['max_price']:,}원) 초과입니다"}), 400
    
    api = CoupangAPI(config)
    method = config['settings'].get('price_method', 'price')
    hours = config['settings'].get('discount_hours', 5)
    contract_id = config.get('coupon_settings', {}).get('contract_id')
    old_price = product['current_price']
    
    if method == 'coupon':
        if not contract_id:
            return jsonify({"error": "계약서 ID가 설정되지 않았습니다. /api/contracts 조회 후 설정하세요."}), 400
        
        discount_amount = product['original_price'] - new_price
        result = api.create_instant_coupon(
            vendor_item_ids=[product['vendor_item_id']],
            discount_amount=discount_amount,
            contract_id=contract_id,
            hours=hours,
            title=f"{product['name']} {discount_amount:,}원 할인"
        )
    else:
        result = api.update_price(product['vendor_item_id'], new_price)
    
    if result.get('success'):
        config['products'][product_key]['current_price'] = new_price
        save_config(config)
        record_price_change(product_key, old_price, new_price, method)
        log_action("PRICE_CHANGE", f"{product['name']} 가격 변경: {old_price:,}원 → {new_price:,}원")
        
        competitor_price = config['competitors']['rokit_america'].get('last_price', 0)
        price_diff = competitor_price - new_price
        send_jandi_notification(
            "🔔 [가격 변경 알림]",
            f"📦 상품: {product['name']}\n💰 {old_price:,}원 → {new_price:,}원\n🎯 경쟁사: {competitor_price:,}원\n{'✅ 우리가 ' + str(price_diff) + '원 저렴!' if price_diff > 0 else '⚠️ 경쟁사가 더 저렴'}",
            "green" if price_diff > 0 else "yellow"
        )
    
    return jsonify(result)


@app.route('/api/auto-mode', methods=['POST'])
def toggle_auto_mode():
    """오토모드 토글"""
    config = load_config()
    if not config:
        return jsonify({"error": "설정 파일이 없습니다"}), 404
    
    auto_mode = not config['settings'].get('auto_mode', False)
    config['settings']['auto_mode'] = auto_mode
    save_config(config)
    
    status = "활성화" if auto_mode else "비활성화"
    log_action("AUTO_MODE", f"오토모드 {status}")
    
    if auto_mode:
        send_jandi_notification(
            "🤖 [오토모드 활성화]",
            "경쟁사 가격 입력 시 자동으로 가격이 조정됩니다.\n\n⏰ 4시간마다 가격 체크 알림이 전송됩니다.",
            "green"
        )
    
    return jsonify({"success": True, "auto_mode": auto_mode})


@app.route('/api/save-safety-limits', methods=['POST'])
def save_safety_limits():
    """안전장치 가격 범위 저장"""
    config = load_config()
    if not config:
        return jsonify({"error": "설정 파일이 없습니다"}), 404
    
    data = request.json
    product_key = data.get('product_key')
    min_price = data.get('min_price')
    max_price = data.get('max_price')
    
    if not product_key or not min_price or not max_price:
        return jsonify({"error": "product_key, min_price, max_price가 필요합니다"}), 400
    
    if product_key not in config['products']:
        return jsonify({"error": f"상품을 찾을 수 없습니다: {product_key}"}), 404
    
    if min_price >= max_price:
        return jsonify({"error": "최소가가 최대가보다 작아야 합니다"}), 400
    
    old_min = config['products'][product_key].get('min_price')
    old_max = config['products'][product_key].get('max_price')
    
    config['products'][product_key]['min_price'] = int(min_price)
    config['products'][product_key]['max_price'] = int(max_price)
    save_config(config)
    
    product_name = config['products'][product_key].get('name', product_key)
    log_action("SAFETY_LIMITS", f"{product_name} 안전장치 변경: {old_min:,}~{old_max:,} → {min_price:,}~{max_price:,}")
    
    return jsonify({
        "success": True,
        "product_key": product_key,
        "product_name": product_name,
        "min_price": min_price,
        "max_price": max_price
    })


@app.route('/api/sync-prices', methods=['POST'])
def sync_prices():
    """쿠팡 API에서 실제 가격 동기화
    
    original_price(정가)와 current_price(현재 판매가)를 
    쿠팡 API에서 가져와서 config에 업데이트
    """
    config = load_config()
    if not config:
        return jsonify({"error": "설정 파일이 없습니다"}), 404
    
    api = CoupangAPI(config)
    results = []
    
    for product_key, product in config['products'].items():
        if not product.get('enabled'):
            continue
        
        vendor_item_id = product.get('vendor_item_id')
        if not vendor_item_id:
            continue
        
        # 쿠팡 API에서 가격 조회
        price_result = api.get_inventory(vendor_item_id)
        
        if price_result.get('success'):
            data = price_result.get('data', {})
            
            # 응답 구조 파싱 (여러 형태 대응)
            original_price = None
            sale_price = None
            
            if isinstance(data, dict):
                # data.data 구조일 수 있음
                inner_data = data.get('data', data)
                if isinstance(inner_data, dict):
                    original_price = inner_data.get('originalPrice') or inner_data.get('supplyPrice')
                    sale_price = inner_data.get('salePrice') or inner_data.get('originalPrice')
            
            if original_price:
                old_original = product.get('original_price')
                config['products'][product_key]['original_price'] = int(original_price)
                
            if sale_price:
                old_current = product.get('current_price')
                config['products'][product_key]['current_price'] = int(sale_price)
            
            results.append({
                "product": product.get('name'),
                "vendor_item_id": vendor_item_id,
                "original_price": original_price,
                "current_price": sale_price,
                "success": True
            })
        else:
            results.append({
                "product": product.get('name'),
                "vendor_item_id": vendor_item_id,
                "error": price_result.get('error'),
                "success": False
            })
    
    save_config(config, preserve_policy=True)  # 기계 경로 — 사람이 정한 정책값 되돌리기 금지
    log_action("SYNC_PRICES", f"가격 동기화 완료: {len([r for r in results if r['success']])}개 성공")
    
    return jsonify({
        "success": True,
        "results": results,
        "synced_at": format_kst_datetime()
    })


@app.route('/api/reset-coupon-usage', methods=['POST'])
def reset_coupon_usage():
    """쿠폰 사용량 리셋"""
    config = load_config()
    if not config:
        return jsonify({"error": "설정 파일이 없습니다"}), 404
    
    old_used = config['settings'].get('coupon_used', 0)
    config['settings']['coupon_used'] = 0
    save_config(config)
    
    log_action("COUPON_RESET", f"쿠폰 사용량 리셋: {old_used:,}원 → 0원")
    return jsonify({"success": True, "old_used": old_used})


@app.route('/api/coupons', methods=['GET'])
def get_coupons():
    """쿠폰 목록. ?account=tera 로 멀티 계정 조회 (v33.11 — 계정 연결 실측용)"""
    config = load_config()
    if not config:
        return jsonify({"error": "설정 파일이 없습니다"}), 404

    account = request.args.get('account') or None
    try:
        api = CoupangAPI(config, account=account)
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    result = api.get_coupons()
    if account:
        result['account'] = account
        result['vendor_id'] = api.vendor_id
    return jsonify(result)


@app.route('/api/coupon-status', methods=['GET'])
def get_coupon_status():
    """쿠폰 상태 조회"""
    config = load_config()
    if not config:
        return jsonify({"error": "설정 파일이 없습니다"}), 404
    
    api = CoupangAPI(config)
    
    applied_result = api.get_coupons("APPLIED")
    used_result = api.get_coupons("USED_OUT")
    
    vendor_item_ids = {
        str(p['vendor_item_id']): key 
        for key, p in config['products'].items() 
        if p.get('enabled')
    }
    
    coupon_status = {}
    
    if applied_result.get('success') and applied_result.get('data'):
        coupons = applied_result['data']
        if isinstance(coupons, list):
            for coupon in coupons:
                vendor_item_id = str(coupon.get('vendorItemId'))
                if vendor_item_id in vendor_item_ids:
                    product_key = vendor_item_ids[vendor_item_id]
                    coupon_status[product_key] = {
                        'status': 'active',
                        'coupon_id': coupon.get('couponId'),
                        'discount_value': coupon.get('discountValue'),
                        'end_date': coupon.get('endDate'),
                        'remaining_count': coupon.get('remainingCount'),
                        'raw': coupon
                    }
    
    for product_key in vendor_item_ids.values():
        if product_key not in coupon_status:
            coupon_status[product_key] = {'status': 'none'}
    
    return jsonify(coupon_status)


@app.route('/api/cleanup-nmn-coupons', methods=['POST'])
def cleanup_nmn_coupons():
    """중복된 NMN 쿠폰 정리 - 가장 최신 쿠폰만 남기고 나머지 파기"""
    config = load_config()
    if not config:
        return jsonify({"error": "설정 파일이 없습니다"}), 404
    
    api = CoupangAPI(config)
    coupons_result = api.get_coupons("APPLIED")
    
    if not coupons_result.get('success'):
        return jsonify({"error": "쿠폰 목록 조회 실패", "detail": coupons_result}), 500
    
    coupon_data = coupons_result.get('data', {})
    if isinstance(coupon_data, dict):
        inner_data = coupon_data.get('data', {})
        if isinstance(inner_data, dict):
            coupon_list = inner_data.get('content', [])
        else:
            coupon_list = []
    else:
        coupon_list = []
    
    # NMN 관련 쿠폰만 필터링 (기존 고정 쿠폰 제외)
    nmn_coupons = []
    fixed_coupon_names = ['2천원', '3천원', '5천원', '1만원', '피크하이트']  # 고정 쿠폰 키워드
    
    for coupon in coupon_list:
        promo_name = coupon.get('promotionName', '')
        # NMN 관련이고, 고정 쿠폰이 아닌 것만
        if 'NMN' in promo_name or 'nmn' in promo_name.lower():
            if not any(fixed in promo_name for fixed in fixed_coupon_names):
                nmn_coupons.append(coupon)
    
    if not nmn_coupons:
        return jsonify({"success": True, "message": "정리할 NMN 쿠폰이 없습니다", "cancelled": 0})
    
    # 상품별로 그룹화 (구분자 기준)
    groups = {'[1병]': [], '[3병]': [], '[6병]': [], 'unknown': []}
    
    for coupon in nmn_coupons:
        promo_name = coupon.get('promotionName', '')
        if '[1병]' in promo_name:
            groups['[1병]'].append(coupon)
        elif '[3병]' in promo_name:
            groups['[3병]'].append(coupon)
        elif '[6병]' in promo_name:
            groups['[6병]'].append(coupon)
        else:
            groups['unknown'].append(coupon)
    
    cancelled = []
    kept = []
    
    # 각 그룹에서 가장 최신(couponId가 큰 것)만 남기고 나머지 파기
    for group_name, group_coupons in groups.items():
        if len(group_coupons) <= 1:
            if group_coupons:
                kept.append(f"{group_coupons[0].get('promotionName')} (ID: {group_coupons[0].get('couponId')})")
            continue
        
        # couponId 기준 정렬 (내림차순 - 최신이 앞으로)
        sorted_coupons = sorted(group_coupons, key=lambda x: x.get('couponId', 0), reverse=True)
        
        # 첫 번째(최신)는 유지
        kept.append(f"{sorted_coupons[0].get('promotionName')} (ID: {sorted_coupons[0].get('couponId')})")
        
        # 나머지는 파기
        for coupon in sorted_coupons[1:]:
            coupon_id = coupon.get('couponId')
            promo_name = coupon.get('promotionName', '')
            cancel_result = api.cancel_coupon(coupon_id)
            if cancel_result.get('success'):
                cancelled.append(f"{promo_name} (ID: {coupon_id})")
                log_action("COUPON_CLEANUP", f"중복 쿠폰 파기: {promo_name} (ID: {coupon_id})")
    
    # unknown 그룹(구분자 없는 기존 쿠폰)은 전부 파기
    for coupon in groups['unknown']:
        coupon_id = coupon.get('couponId')
        promo_name = coupon.get('promotionName', '')
        cancel_result = api.cancel_coupon(coupon_id)
        if cancel_result.get('success'):
            cancelled.append(f"{promo_name} (ID: {coupon_id})")
            log_action("COUPON_CLEANUP", f"구분자 없는 쿠폰 파기: {promo_name} (ID: {coupon_id})")
    
    return jsonify({
        "success": True,
        "cancelled_count": len(cancelled),
        "cancelled": cancelled,
        "kept": kept
    })


@app.route('/api/logs', methods=['GET'])
def get_logs():
    """액션 로그"""
    return jsonify(action_logs[-50:])


@app.route('/api/price-history', methods=['GET'])
def get_price_history():
    """가격 변동 이력"""
    history = load_price_history()
    return jsonify(history)


@app.route('/api/sales-chart', methods=['GET'])
def get_sales_chart():
    """BigQuery에서 판매 차트 데이터"""
    client = get_bigquery_client()
    if not client:
        return jsonify({"error": "BigQuery 연결 실패", "data": []})
    
    days = request.args.get('days', 90, type=int)
    
    query = f"""
    SELECT 
        DATE(order_date) as date,
        product_code,
        SUM(quantity) as total_quantity,
        COUNT(DISTINCT order_id) as order_count
    FROM `novatra-test.release.total_sales`
    WHERE 
        channel = '[쿠팡]'
        AND product_code IN ('BS_NMN60 X1', 'BS_NMN60 X3', 'BS_NMN60 X6', 'BS_NMN72 X6')
        AND order_date >= DATE_SUB(CURRENT_DATE(), INTERVAL {days} DAY)
    GROUP BY date, product_code
    ORDER BY date
    """
    
    try:
        results = client.query(query).result()
        data = []
        for row in results:
            data.append({
                'date': row.date.isoformat(),
                'product_code': row.product_code,
                'total_quantity': row.total_quantity,
                'order_count': row.order_count
            })
        return jsonify({"success": True, "data": data})
    except Exception as e:
        return jsonify({"error": str(e), "data": []})


@app.route('/api/weekly-summary', methods=['GET'])
def get_weekly_summary():
    """주간 요약"""
    client = get_bigquery_client()
    if not client:
        return jsonify({"error": "BigQuery 연결 실패"})
    
    query = """
    WITH weekly AS (
        SELECT 
            DATE_TRUNC(DATE(order_date), WEEK(MONDAY)) as week_start,
            SUM(quantity) as total_quantity,
            COUNT(DISTINCT order_id) as order_count,
            SUM(total_price) as total_revenue
        FROM `novatra-test.release.total_sales`
        WHERE 
            channel = '[쿠팡]'
            AND product_code IN ('BS_NMN60 X1', 'BS_NMN60 X3', 'BS_NMN60 X6')
            AND order_date >= DATE_SUB(CURRENT_DATE(), INTERVAL 8 WEEK)
        GROUP BY week_start
        ORDER BY week_start DESC
        LIMIT 2
    )
    SELECT * FROM weekly
    """
    
    try:
        results = list(client.query(query).result())
        if len(results) >= 2:
            this_week = results[0]
            last_week = results[1]
            return jsonify({
                "this_week": {
                    "quantity": this_week.total_quantity,
                    "orders": this_week.order_count,
                    "revenue": float(this_week.total_revenue) if this_week.total_revenue else 0
                },
                "last_week": {
                    "quantity": last_week.total_quantity,
                    "orders": last_week.order_count,
                    "revenue": float(last_week.total_revenue) if last_week.total_revenue else 0
                }
            })
        return jsonify({"error": "데이터 부족"})
    except Exception as e:
        return jsonify({"error": str(e)})


# ==================== AI 인사이트 (마진 밸런스 분석) ====================

def get_today_kst():
    """오늘 날짜 (KST 기준) 문자열 반환"""
    return get_kst_now().strftime('%Y-%m-%d')


def can_generate_insight(config, group_key):
    """해당 제품 그룹이 오늘 AI 인사이트를 생성할 수 있는지 확인"""
    groups = config.get('product_groups', {})
    if group_key not in groups:
        return False, "제품 그룹을 찾을 수 없습니다"
    
    group = groups[group_key]
    ai_insight = group.get('ai_insight', {})
    last_date = ai_insight.get('last_date', '')
    today = get_today_kst()
    
    if last_date == today:
        return False, f"오늘({today}) 이미 분석을 완료했습니다. 다음 분석: 내일 00:00"
    
    return True, "분석 가능"


def calculate_price_elasticity(sales_data):
    """가격-판매량 데이터로 가격 탄력성 계산
    
    가격 탄력성 = (판매량 변화율) / (가격 변화율)
    """
    if len(sales_data) < 2:
        return -1.5  # 기본값
    
    # 간단한 회귀 분석 대용
    prices = [d['price'] for d in sales_data]
    quantities = [d['quantity'] for d in sales_data]
    
    avg_price = sum(prices) / len(prices)
    avg_qty = sum(quantities) / len(quantities)
    
    if avg_price == 0 or avg_qty == 0:
        return -1.5
    
    # 가격 변화에 따른 판매량 변화 추정
    price_changes = []
    qty_changes = []
    
    for i in range(1, len(sales_data)):
        if sales_data[i-1]['price'] > 0 and sales_data[i-1]['quantity'] > 0:
            price_change = (sales_data[i]['price'] - sales_data[i-1]['price']) / sales_data[i-1]['price']
            qty_change = (sales_data[i]['quantity'] - sales_data[i-1]['quantity']) / sales_data[i-1]['quantity']
            if price_change != 0:
                price_changes.append(price_change)
                qty_changes.append(qty_change)
    
    if not price_changes:
        return -1.5
    
    # 평균 탄력성
    elasticities = [q/p if p != 0 else 0 for p, q in zip(price_changes, qty_changes)]
    avg_elasticity = sum(elasticities) / len(elasticities) if elasticities else -1.5
    
    # 일반적으로 음수 (가격 오르면 판매량 감소)
    return round(avg_elasticity, 2)


def simulate_prices(current_price, cost, elasticity, current_qty, price_range):
    """다양한 가격대별 예상 판매량 및 수익 시뮬레이션"""
    simulations = []
    
    for price in price_range:
        if price <= 0:
            continue
        
        # 가격 변화율
        price_change_pct = (price - current_price) / current_price if current_price > 0 else 0
        
        # 예상 판매량 (탄력성 기반)
        qty_change_pct = elasticity * price_change_pct
        expected_qty = max(1, round(current_qty * (1 + qty_change_pct)))
        
        # 마진 계산
        margin = price - cost
        margin_rate = (margin / price * 100) if price > 0 else 0
        
        # 일 수익
        daily_profit = margin * expected_qty
        
        # 현재 대비 변화
        current_profit = (current_price - cost) * current_qty
        profit_change_pct = ((daily_profit - current_profit) / current_profit * 100) if current_profit > 0 else 0
        
        simulations.append({
            'price': price,
            'margin': margin,
            'margin_rate': round(margin_rate, 1),
            'expected_qty': expected_qty,
            'daily_profit': round(daily_profit),
            'profit_change_pct': round(profit_change_pct, 1)
        })
    
    return simulations


def find_optimal_price(simulations, min_margin_rate=35):
    """최적 가격 찾기 (마진율 유지하면서 수익 최대화)"""
    valid = [s for s in simulations if s['margin_rate'] >= min_margin_rate]
    if not valid:
        valid = simulations
    
    # 일 수익 최대화
    optimal = max(valid, key=lambda x: x['daily_profit'])
    return optimal


@app.route('/api/product-groups/<group_key>/ai-insight', methods=['GET'])
def get_ai_insight(group_key):
    """AI 인사이트 조회 (캐시된 결과 반환)"""
    config = load_config()
    if not config:
        return jsonify({"error": "설정 파일이 없습니다"}), 404
    
    groups = config.get('product_groups', {})
    if group_key not in groups:
        return jsonify({"error": f"제품 그룹을 찾을 수 없습니다: {group_key}"}), 404
    
    group = groups[group_key]
    ai_insight = group.get('ai_insight', {})
    
    can_generate, message = can_generate_insight(config, group_key)
    
    return jsonify({
        "group_key": group_key,
        "group_name": group.get('name', ''),
        "can_generate": can_generate,
        "message": message,
        "insight": ai_insight.get('result', None),
        "last_generated": ai_insight.get('last_date', ''),
        "last_time": ai_insight.get('last_time', '')
    })


@app.route('/api/product-groups/<group_key>/ai-insight', methods=['POST'])
def generate_ai_insight(group_key):
    """AI 인사이트 생성 (제품별 하루 1회 제한)"""
    config = load_config()
    if not config:
        return jsonify({"error": "설정 파일이 없습니다"}), 404
    
    groups = config.get('product_groups', {})
    if group_key not in groups:
        return jsonify({"error": f"제품 그룹을 찾을 수 없습니다: {group_key}"}), 404
    
    # 하루 1회 제한 체크
    can_generate, message = can_generate_insight(config, group_key)
    if not can_generate:
        return jsonify({
            "error": message,
            "can_generate": False,
            "insight": groups[group_key].get('ai_insight', {}).get('result', None)
        }), 429  # Too Many Requests
    
    group = groups[group_key]
    products = group.get('products', {})
    
    # 최소 병수 상품 기준 데이터 추출
    sorted_prods = sorted(products.items(), key=lambda x: x[1].get('multiplier', int(re.search(r'(\d+)', x[0]).group(1)) if re.search(r'(\d+)', x[0]) else 1))
    product_1 = sorted_prods[0][1] if sorted_prods else {}
    current_price = product_1.get('current_price', 0) or product_1.get('original_price', 0)
    original_price = product_1.get('original_price', 0)
    min_price = product_1.get('min_price', 0)
    max_price = product_1.get('max_price', 0)
    
    if current_price == 0:
        return jsonify({"error": "가격 정보가 없습니다. 먼저 쿠팡 가격을 동기화해주세요."}), 400
    
    # 원가 추정 (정가의 50~55% 가정, 실제로는 config에서 받아야 함)
    # None 가드(글로벌 룰): estimated_cost 가 명시적 None(공란 저장)이면 dict.get(k, default) 는
    # default 가 아니라 None 을 반환 → 아래 current_price - cost / cost > 0 에서 TypeError.
    # 키 누락뿐 아니라 명시 None 도 추정치로 대체한다.
    est = group.get('estimated_cost')
    if est is None:
        est = int(original_price * 0.5) if original_price > 0 else int(current_price * 0.55)
    cost = est
    
    # BigQuery에서 판매 데이터 조회 시도
    sales_data = []
    avg_daily_qty = 10  # 기본값
    
    if HAS_BIGQUERY:
        try:
            client = get_bigquery_client()
            if client:
                # 최근 30일 일별 판매 데이터 조회
                # TODO: 실제 product_code 매핑 필요
                query = f"""
                    SELECT 
                        DATE(order_date) as sale_date,
                        AVG(price) as avg_price,
                        SUM(quantity) as total_qty
                    FROM `novatra-test.release.total_sales`
                    WHERE order_date >= DATE_SUB(CURRENT_DATE(), INTERVAL 30 DAY)
                    GROUP BY sale_date
                    ORDER BY sale_date
                """
                # 실제 쿼리 실행은 product_code 매핑 후
                # results = client.query(query).result()
                pass
        except Exception as e:
            print(f"BigQuery 조회 실패: {e}")
    
    # 기본 분석 (BigQuery 없이도 동작)
    if not sales_data:
        # 샘플 데이터로 시뮬레이션
        sales_data = [
            {'price': current_price, 'quantity': avg_daily_qty}
        ]
    
    # 가격 탄력성 계산 (데이터 부족 시 기본값 사용)
    elasticity = calculate_price_elasticity(sales_data) if len(sales_data) > 1 else -1.8
    
    # 가격 시뮬레이션
    price_step = 500 if current_price < 50000 else 1000
    price_range = list(range(
        max(min_price, int(current_price * 0.8)),
        min(max_price, int(current_price * 1.2)) + price_step,
        price_step
    ))
    
    # 현재 가격 포함
    if current_price not in price_range:
        price_range.append(current_price)
        price_range.sort()
    
    simulations = simulate_prices(current_price, cost, elasticity, avg_daily_qty, price_range)
    
    # 최적 가격 찾기
    optimal = find_optimal_price(simulations, min_margin_rate=35)
    
    # 현재 상태 계산
    current_margin = current_price - cost
    current_margin_rate = (current_margin / current_price * 100) if current_price > 0 else 0
    current_daily_profit = current_margin * avg_daily_qty
    
    # 결과 구성
    result = {
        "current_state": {
            "price": current_price,
            "cost": cost,
            "margin": current_margin,
            "margin_rate": round(current_margin_rate, 1),
            "avg_daily_qty": avg_daily_qty,
            "daily_profit": current_daily_profit
        },
        "elasticity": elasticity,
        "simulations": simulations,
        "optimal": {
            "price": optimal['price'],
            "margin_rate": optimal['margin_rate'],
            "expected_qty": optimal['expected_qty'],
            "daily_profit": optimal['daily_profit'],
            "profit_change_pct": optimal['profit_change_pct'],
            "monthly_extra_profit": round((optimal['daily_profit'] - current_daily_profit) * 30)
        },
        "recommendation": f"최적 가격 {optimal['price']:,}원으로 변경 시, 마진율 {optimal['margin_rate']}% 유지하면서 월 수익 약 {abs(round((optimal['daily_profit'] - current_daily_profit) * 30 / 10000))}만원 {'증가' if optimal['profit_change_pct'] > 0 else '감소'} 예상",
        "warning": f"{int(cost / 0.65):,}원 이하로 내리면 마진율 35% 미만으로 수익성 악화" if cost > 0 else None
    }
    
    # 결과 저장 (캐시)
    if 'ai_insight' not in groups[group_key]:
        groups[group_key]['ai_insight'] = {}
    
    groups[group_key]['ai_insight']['result'] = result
    groups[group_key]['ai_insight']['last_date'] = get_today_kst()
    groups[group_key]['ai_insight']['last_time'] = format_kst_datetime()
    
    save_config(config, preserve_policy=True)  # 기계 경로 — 사람이 정한 정책값 되돌리기 금지
    
    log_action("AI_INSIGHT", f"AI 인사이트 생성: {group_key}", {
        "optimal_price": optimal['price'],
        "profit_change": optimal['profit_change_pct']
    })
    
    return jsonify({
        "success": True,
        "group_key": group_key,
        "group_name": group.get('name', ''),
        "insight": result,
        "generated_at": format_kst_datetime(),
        "next_available": "내일 00:00"
    })


# ==================== 전체 자동화 ====================

_auto_check_running_since = None  # 타임스탬프 기반 중복 방지 (lock 대신)
_AUTO_CHECK_MAX_DURATION = 600    # 최대 10분 — 이 이상이면 이전 실행 stuck으로 판단

@app.route('/api/auto-check-all', methods=['GET', 'POST'])
def auto_check_all():
    """전체 자동화 엔드포인트 (Cloud Scheduler 4시간마다 호출)
    
    각 그룹별로:
    1. 경쟁사 가격 크롤링 (Scrape.do)
    2. 가격 변동 감지
    3. auto_mode ON인 그룹 → 쿠폰 자동 재발행
    
    Cloud Scheduler 설정:
    - URL: /api/auto-check-all
    - Frequency: 0 */4 * * * (24시간, 4시간마다)
    """
    global _auto_check_running_since
    
    # 중복 실행 방지 (타임스탬프 기반, deadlock 불가능)
    if _auto_check_running_since:
        import time as _t
        elapsed = _t.time() - _auto_check_running_since
        if elapsed < _AUTO_CHECK_MAX_DURATION:
            return jsonify({"message": f"이미 실행 중 ({int(elapsed)}초 경과)", "executed": False, "skipped": True})
        else:
            print(f"[AUTO_CHECK] 이전 실행이 {int(elapsed)}초 동안 stuck — 강제 진행")
    
    _auto_check_running_since = __import__('time').time()

    # 2026-06-25: 동기 실행 시 크롤+초기쿠폰발행이 수 분 걸려 Cloud Scheduler(180s)/Cloud Run(300s)
    # 타임아웃 → 매번 504(실패 오인 + 재시도 위험). 백그라운드 스레드로 돌리고 즉시 202 반환 →
    # 호출자(스케줄러)는 즉시 성공 수신. 실제 작업은 no-cpu-throttling+min-instances=1 환경에서 완주
    # (15분 지연검증·이메일도 기존처럼 _start_delayed_verification 별도 스레드). 중복은 위
    # _auto_check_running_since 가드로 방지. UI 는 이 엔드포인트를 호출하지 않음(직원 화면 영향 0).
    def _bg_auto_check():
        global _auto_check_running_since
        try:
            with app.app_context():
                _do_auto_check_all()
        except Exception as e:
            print(f"[AUTO_CHECK] 치명적 오류: {e}")
        finally:
            _auto_check_running_since = None

    threading.Thread(target=_bg_auto_check, daemon=True).start()
    return jsonify({"message": "자동 체크 백그라운드 시작됨", "executed": True, "async": True, "success": True})


def _do_auto_check_all():
    """실제 자동 체크 로직 (락 내부에서 실행)"""
    config = load_config()
    if not config:
        return jsonify({"error": "설정 파일이 없습니다", "executed": False}), 404
    
    groups = config.get('product_groups', {})
    all_results = {}
    CoupangAPI._add_items_fail_streak = 0   # 연결 재시도 차단기는 사이클 단위 — 지난 사이클의 장애를 끌고 오지 않는다

    for group_key, group in groups.items():
        if not group.get('enabled', True):
            continue

        group_name = group.get('name', group_key)
        group_result = {
            'name': group_name,
            'channel': group.get('channel', 'C'),
            'auto_mode': group.get('auto_mode', False),
            'crawl': None,
            'price_changed': False,
            'applied': False,
        }
        
        # 1단계: 경쟁사 크롤링
        competitors = group.get('competitors', [])
        # 2026-10-09: 경쟁사 0건이면 예전엔 여기서 continue 해 2단계(쿠폰 재발행)까지 건너뛰었다.
        #   4시간 쿠폰이 만료돼도 재발행되지 않아 정가로 노출됐다(09-05 멜라더블, 10-07~ 브레인·파비플로라·
        #   레스베라트롤 TERA 쿠폰 공백 가드 G1). 대표 「타임세일은 계속 걸려야 한다」.
        #   크롤·추종 불가 스캔만 건너뛰고 발행은 탄다 — _apply_group_prices_core 가 경쟁사 미등록을
        #   「가격 동결」(직전 발행가 current_price 로 재발행)로 처리하므로 가격은 바뀌지 않는다.
        if not competitors:
            group_result['crawl'] = 'no competitors (가격 동결 재발행)'
            crawl_results = []
        else:
            crawl_results = None

        old_prices = {c.get('id', ''): c.get('last_price', 0) for c in competitors}

        if crawl_results is None:
            crawl_results = crawl_competitor_prices(group, silent_jandi=True)
            save_config(config)  # 크롤링 결과 저장
        
        success_count = sum(1 for r in crawl_results if r['success'])
        if competitors:
            group_result['crawl'] = f"{success_count}/{len(crawl_results)} success"
        
        # 크롤링 전체 실패 경고
        if success_count == 0 and len(crawl_results) > 0:
            group_result['crawl_failed'] = True
            old_prices_kept = [f"{r.get('competitor_name')}: {r.get('old_price_kept', 0):,}원" for r in crawl_results]
            group_result['crawl'] = f"0/{len(crawl_results)} ⚠️ 이전 가격 유지"
        
        # 가격 변동 확인 (잔디는 통합 메시지에서 발송)
        for r in crawl_results:
            if r['success']:
                comp_id = r.get('competitor_id', '')
                old_price = old_prices.get(comp_id, 0)
                new_price = r.get('price', 0)
                if old_price > 0 and new_price != old_price:
                    group_result['price_changed'] = True
                    change_pct = round((new_price - old_price) / old_price * 100, 1)
                    group_result['price_change_detail'] = f"{r.get('competitor_name','')}: {old_price:,}→{new_price:,}원 ({change_pct:+.1f}%)"
        
        # 1.5단계: 경쟁 추종 불가 스캔 (2026-08-21)
        # auto_mode OFF 그룹은 아래 발행 루프를 타지 않는다 — 실측 당일 유일하게 걸린 그룹이
        # 바로 OFF 였다. 발행 여부와 무관하게 '경쟁사가 우리 원가 아래' 사실은 대표에게 간다.
        # 읽기 전용 스캔이라 config 를 건드리지 않고, 예외가 사이클을 깨지 않게 감싼다.
        try:
            _excl = scan_competitor_exclusions(group_key, group)
            if _excl:
                group_result['competitor_excluded'] = [
                    {"pack": e["multiplier"], "competitor_price": e["competitor_price"]} for e in _excl]
                notify_competitor_exclusion(group_key, group, _excl)
        except Exception as e:
            print(f"[COMP-EXCL][SCAN] {group_key}: 스캔 예외(비차단): {e}")

        # 2단계: auto_mode ON이면 쿠폰 재발행
        if group.get('auto_mode'):
            try:
                with app.test_request_context():
                    apply_response = _apply_group_prices_core(group_key, silent_jandi=True)
                    # Flask Response에서 JSON 추출
                    if hasattr(apply_response, 'get_json'):
                        apply_data = apply_response.get_json()
                    else:
                        apply_data = apply_response
                    
                    apply_success = apply_data.get('success', False) if isinstance(apply_data, dict) else False
                    
                    if apply_success:
                        results_data = apply_data.get('results', [])
                        ok = sum(1 for r in results_data if r.get('success'))
                        fail = sum(1 for r in results_data if not r.get('success'))
                        total = len(results_data)
                        
                        if total == 0:
                            # 상품 0개 처리 = 실질적 실패
                            group_result['applied'] = False
                            group_result['apply_error'] = '상품 데이터 없음 (vendor_item_id 확인 필요)'
                        elif fail > 0:
                            # 부분 실패
                            group_result['applied'] = True
                            group_result['partial_fail'] = True
                            group_result['apply_detail'] = f"{ok}/{total} coupons issued ({fail} failed)"
                        else:
                            group_result['applied'] = True
                            group_result['apply_detail'] = f"{ok}/{total} coupons issued"
                    else:
                        group_result['applied'] = False
                        group_result['apply_error'] = apply_data.get('error', '발행 실패') if isinstance(apply_data, dict) else '발행 실패'
                    
            except Exception as e:
                group_result['applied'] = False
                group_result['apply_error'] = str(e)
                log_action("AUTO_CHECK_ERROR", f"자동 재발행 실패 ({group_key}): {str(e)}")
        
        all_results[group_key] = group_result
    
    log_action("AUTO_CHECK_ALL", f"전체 자동 체크 완료: {len(all_results)}개 그룹", all_results)
    
    checked_at = format_kst_datetime()
    
    # ==================== 잔디 통합 요약 (1건) ====================
    _send_cycle_summary_jandi(all_results, checked_at)
    
    # 이메일: 15분 후 쿠팡 쿠폰 적용 여부 검증 후 발송 (백그라운드)
    _start_delayed_verification(all_results, checked_at, config)
    
    return jsonify({
        "success": True,
        "groups": all_results,
        "checked_at": checked_at,
        "email": "15분 후 검증 완료 시 발송 예정"
    })


COUPON_VERIFY_DELAY_SECONDS = 15 * 60  # 15분
COUPON_RETRY_DELAY_SECONDS = 30 * 60   # 30분
COUPON_MAX_RETRIES = 2                  # 최대 재시도 횟수


def _is_jandi_quiet_hours():
    """잔디 quiet hours 판단 (KST 기준)
    
    - 평일(월~금) 20:00~09:00: quiet (잔디 억제)
    - 토/일: 하루 1번만 허용
    
    Returns:
        tuple: (is_quiet: bool, reason: str)
    """
    from datetime import datetime, timezone, timedelta
    
    kst = timezone(timedelta(hours=9))
    now = datetime.now(kst)
    hour = now.hour
    weekday = now.weekday()  # 0=월, 5=토, 6=일
    
    # 주말 (토/일)
    if weekday >= 5:
        return True, f"weekend_{now.strftime('%Y%m%d')}"
    
    # 평일 야간 (20:00~08:59)
    if hour >= 20 or hour < 9:
        return True, "weekday_night"
    
    # 평일 주간 (09:00~19:59)
    return False, "business_hours"


def _can_send_weekend_jandi():
    """주말/휴일에 오늘 이미 잔디를 보냈는지 확인 (하루 1번 제한)
    
    Returns:
        bool: True면 보낼 수 있음
    """
    from datetime import datetime, timezone, timedelta
    
    kst = timezone(timedelta(hours=9))
    today = datetime.now(kst).strftime('%Y-%m-%d')
    
    try:
        status = load_from_gcs('jandi_weekend_status.json')
        if status and status.get('last_sent_date') == today:
            return False  # 오늘 이미 보냄
    except:
        pass
    
    return True


def _mark_weekend_jandi_sent():
    """주말 잔디 발송 기록 저장"""
    from datetime import datetime, timezone, timedelta
    
    kst = timezone(timedelta(hours=9))
    today = datetime.now(kst).strftime('%Y-%m-%d')
    
    try:
        save_to_gcs({'last_sent_date': today, 'sent_at': format_kst_datetime()}, 'jandi_weekend_status.json')
    except Exception as e:
        print(f"[JANDI] 주말 발송 기록 저장 실패: {e}")


def _send_cycle_summary_jandi(all_results, checked_at):
    """자동 체크 사이클 통합 잔디 요약 (1건)"""
    lines = []
    has_error = False
    has_warning = False
    
    # 크롤링 결과
    crawl_parts = []
    for gk, gr in all_results.items():
        name = gr.get('name', gk)
        crawl = gr.get('crawl', '-')
        if gr.get('crawl_failed'):
            crawl_parts.append(f"{name}: ❌ 실패")
            has_warning = True
        elif 'success' in str(crawl):
            # 경쟁사 가격 추출
            crawl_parts.append(f"{name}: ✅ {crawl}")
        else:
            crawl_parts.append(f"{name}: {crawl}")
    if crawl_parts:
        lines.append("📊 크롤링: " + " | ".join(crawl_parts))
    
    # 가격 변동
    changes = []
    for gk, gr in all_results.items():
        if gr.get('price_changed') and gr.get('price_change_detail'):
            changes.append(gr['price_change_detail'])
    if changes:
        lines.append("📈 가격변동: " + " | ".join(changes))
    
    # 쿠폰 발행 결과
    coupon_parts = []
    for gk, gr in all_results.items():
        name = gr.get('name', gk)
        if not gr.get('auto_mode'):
            coupon_parts.append(f"{name}: ⏸ OFF")
            continue
        
        if gr.get('applied'):
            detail = gr.get('apply_detail', '성공')
            if gr.get('partial_fail'):
                coupon_parts.append(f"{name}: ⚠️ {detail}")
                has_warning = True
            else:
                coupon_parts.append(f"{name}: ✅ {detail}")
        else:
            error = gr.get('apply_error', '실패')
            coupon_parts.append(f"{name}: ❌ {error[:30]}")
            has_error = True
    if coupon_parts:
        lines.append("🎫 쿠폰: " + " | ".join(coupon_parts))
    
    lines.append(f"\n⏰ 15분 후 검증 예정")
    
    body = "\n".join(lines)
    
    if has_error:
        color = "red"
        title = f"⚠️ [가격관리] 자동 체크 ({checked_at})"
    elif has_warning:
        color = "yellow"
        title = f"[가격관리] 자동 체크 ({checked_at})"
    else:
        color = "green"
        title = f"✅ [가격관리] 자동 체크 ({checked_at})"
    
    # 잔디 quiet hours 확인
    is_quiet, reason = _is_jandi_quiet_hours()
    
    if is_quiet:
        if reason.startswith("weekend_"):
            # 주말: 하루 1번만
            if _can_send_weekend_jandi():
                sent = send_jandi_notification(title, body, color, force=True)
                if sent:
                    _mark_weekend_jandi_sent()
                    print(f"[JANDI] 주말 첫 메시지 발송 {'(에러 포함)' if has_error else ''}")
                else:
                    print(f"[JANDI] 주말 첫 메시지 발송 실패 — 다음 사이클에 재시도")
            else:
                if has_error:
                    send_jandi_notification(title, body, color, force=True)
                    print(f"[JANDI] 주말 추가 발송 (에러 긴급)")
                else:
                    print(f"[JANDI] 주말 — 오늘 이미 발송됨, 잔디 억제 (이메일만)")
        else:
            # 평일 야간 (20:00~09:00)
            if has_error:
                # 에러는 야간이라도 무조건 발송
                send_jandi_notification(title, body, color, force=True)
                print(f"[JANDI] 야간 긴급 발송 (에러)")
            else:
                print(f"[JANDI] 평일 야간 quiet hours — 잔디 억제 (이메일만)")
    else:
        # 평일 주간 (09:00~19:59) — 정상 발송
        send_jandi_notification(title, body, color, force=True)


def _start_delayed_verification(all_results, checked_at, config):
    """백그라운드 스레드: 15분 후 검증 → 실패 시 30분 후 재발행+검증 (최대 2회)"""
    
    # GCS에 검증 대기 상태 저장
    try:
        save_to_gcs({
            'all_results': all_results,
            'checked_at': checked_at,
            'verify_after': format_kst_datetime(offset_minutes=15),
            'status': 'pending'
        }, 'pending_verification.json')
    except Exception as e:
        print(f"[VERIFY] GCS 저장 실패: {e}")
    
    def _delayed_verify():
        import time as _time
        
        current_results = all_results
        retry_count = 0
        
        # === 1단계: 최초 15분 후 검증 ===
        print(f"[VERIFY] {COUPON_VERIFY_DELAY_SECONDS//60}분 후 검증 예정...")
        _time.sleep(COUPON_VERIFY_DELAY_SECONDS)
        
        try:
            with app.app_context():
                while True:
                    print(f"[VERIFY] 쿠폰 검증 시작 (시도 {retry_count + 1}/{COUPON_MAX_RETRIES + 1})")
                    
                    # 최신 config 로드
                    fresh_config = load_config()
                    verified_results = _verify_coupon_application(current_results, fresh_config)
                    verified_at = format_kst_datetime()
                    
                    # 실패 그룹 확인
                    failed_groups = {gk: gr for gk, gr in verified_results.items() 
                                    if gr.get('verify_ok') == False and gr.get('auto_mode', False)}
                    
                    if not failed_groups:
                        # 전부 성공 → 이메일 발송
                        print(f"[VERIFY] ✅ 전체 검증 통과!")
                        subject, text, html = build_verified_email(verified_results, checked_at, verified_at)
                        send_email_notification(subject, text, html)
                        log_action("VERIFY_COMPLETE", f"쿠폰 검증 완료 (재시도 {retry_count}회)", verified_results)
                        break
                    
                    # 실패 그룹 있음
                    if retry_count >= COUPON_MAX_RETRIES:
                        # 최대 재시도 초과 → 긴급 알림 1건 + 이메일
                        print(f"[VERIFY] ❌ 최대 재시도 {COUPON_MAX_RETRIES}회 초과 — 사람 확인 필요")
                        
                        fail_summary = "\n".join([
                            f"❌ {gr.get('name', gk)}: {gr.get('verify_status', '실패')}"
                            for gk, gr in failed_groups.items()
                        ])
                        send_jandi_notification(
                            f"🚨 [가격관리] 쿠폰 {COUPON_MAX_RETRIES}회 재시도 후 최종 실패",
                            f"자동 복구 불가 — 담당자 수동 확인 필요\n\n{fail_summary}",
                            "red"
                        )
                        
                        subject, text, html = build_verified_email(verified_results, checked_at, verified_at)
                        send_email_notification(subject, text, html)
                        log_action("VERIFY_FAILED", f"쿠폰 검증 최종 실패 (재시도 {retry_count}회)", verified_results)
                        break
                    
                    # === 재발행 시도 ===
                    retry_count += 1
                    failed_names = ', '.join(gr.get('name', gk) for gk, gr in failed_groups.items())
                    print(f"[VERIFY] ⚠️ 실패 그룹: {failed_names} → {COUPON_RETRY_DELAY_SECONDS//60}분 후 재발행 (재시도 {retry_count}/{COUPON_MAX_RETRIES})")
                    log_action("VERIFY_RETRY", f"재발행 시도 {retry_count}/{COUPON_MAX_RETRIES}: {failed_names}")
                    
                    _time.sleep(COUPON_RETRY_DELAY_SECONDS)
                    
                    # 실패 그룹만 재발행
                    print(f"[VERIFY] 재발행 시작 ({retry_count}/{COUPON_MAX_RETRIES})")
                    for gk in failed_groups:
                        try:
                            with app.test_request_context():
                                apply_response = _apply_group_prices_core(gk, silent_jandi=True)
                                if hasattr(apply_response, 'get_json'):
                                    apply_data = apply_response.get_json()
                                else:
                                    apply_data = apply_response
                                
                                ok = sum(1 for r in apply_data.get('results', []) if r.get('success'))
                                total = len(apply_data.get('results', []))
                                print(f"[VERIFY] 재발행 {gk}: {ok}/{total}")
                                
                                current_results[gk]['applied'] = apply_data.get('success', False)
                                current_results[gk]['apply_detail'] = f"{ok}/{total} coupons re-issued (retry {retry_count})"
                        except Exception as e:
                            print(f"[VERIFY] 재발행 실패 {gk}: {e}")
                            current_results[gk]['apply_error'] = str(e)
                    
                    # 재발행 후 15분 검증 대기
                    print(f"[VERIFY] 재발행 완료 → {COUPON_VERIFY_DELAY_SECONDS//60}분 후 재검증...")
                    _time.sleep(COUPON_VERIFY_DELAY_SECONDS)
                
                # GCS 상태 업데이트
                try:
                    save_to_gcs({'status': 'completed', 'verified_at': format_kst_datetime(), 'retries': retry_count}, 'pending_verification.json')
                except:
                    pass
                    
        except Exception as e:
            print(f"[VERIFY] 검증 프로세스 오류: {e}")
            try:
                for gk in current_results:
                    current_results[gk]['verify_status'] = f'검증 오류: {str(e)[:50]}'
                    current_results[gk]['verify_ok'] = False
                subject, text, html = build_verified_email(current_results, checked_at, format_kst_datetime())
                send_email_notification(subject, text, html)
            except Exception as e2:
                print(f"[VERIFY] 이메일도 실패: {e2}")
                send_jandi_notification("🚨 [긴급] 검증 프로세스 전체 오류", f"오류: {str(e)}\n이메일: {str(e2)}", "red")
    
    t = threading.Thread(target=_delayed_verify, daemon=True)
    t.start()
    print(f"[VERIFY] 검증 스레드 시작 (15분 후 검증 → 실패 시 30분 후 재발행, 최대 {COUPON_MAX_RETRIES}회)")


VERIFY_COUPON_PAGE_SIZE = 50
VERIFY_COUPON_MAX_PAGES = 20


def _fetch_all_applied_coupons(api, size=VERIFY_COUPON_PAGE_SIZE, max_pages=VERIFY_COUPON_MAX_PAGES):
    """APPLIED 쿠폰을 마지막 페이지까지 조회. 반환 (coupons, None) 또는 (None, 오류).
    한 페이지라도 실패하면 목록 전체를 버린다 — 부분 목록으로 판정하면 뒤 페이지 쿠폰이
    '미발견'이 되어 헛재발행(할인 공백)을 부른다."""
    coupons = []
    seen_ids = set()
    for page in range(1, max_pages + 1):
        resp = api.get_coupons("APPLIED", page=page, size=size) or {}
        if not resp.get('success'):
            return None, f"page {page}: {resp.get('error') or '응답 없음'}"
        data = resp.get('data', {})
        content = []
        if isinstance(data, dict):
            inner = data.get('data', data)
            if isinstance(inner, dict):
                if inner.get('success') is False:
                    return None, f"page {page}: 쿠팡 응답 success=false"
                content = inner.get('content') or []
            elif isinstance(inner, list):
                content = inner
        elif isinstance(data, list):
            content = data

        new_count = 0
        for c in content:
            cid = c.get('couponId')
            if cid is not None:
                if cid in seen_ids:
                    continue
                seen_ids.add(cid)
            coupons.append(c)
            new_count += 1
        # new_count==0: page 파라미터를 무시하고 같은 페이지를 돌려주는 응답 방어
        if len(content) < size or new_count == 0:
            return coupons, None
    return None, f"{max_pages}페이지({max_pages * size}건) 초과 — 목록 불완전"


def _verify_coupon_application(all_results, config):
    """쿠팡 API로 각 그룹별 쿠폰 활성 여부 검증 (쿠폰명 매칭 방식).
    그룹 account(tera/arta, 없으면 NOVA) 계정의 목록과 대조한다. 2026-09-17 이전엔 NOVA 목록
    1페이지만 봐서 TERA/ARTA 그룹이 헛실패(→재발행×2, 발급마다 할인 공백)하거나 NOVA 동명
    쿠폰에 매칭돼 헛통과했다."""
    groups = config.get('product_groups', {})
    coupon_cache = {}  # account(None=NOVA) -> (coupons | None, error | None)

    def _active_coupons_for(group_config):
        account = group_config.get('account') or None
        if account not in coupon_cache:
            try:
                api = CoupangAPI.for_group(config, group_config)
                coupons, err = _fetch_all_applied_coupons(api)
            except Exception as e:
                coupons, err = None, f"{type(e).__name__}: {e}"
            if coupons is None:
                print(f"[VERIFY] {account or 'nova'} 계정 쿠폰 조회 실패 — 이 계정 그룹은 검증 불가: {err}")
            else:
                print(f"[VERIFY] {account or 'nova'} 계정 활성 쿠폰 {len(coupons)}개 조회됨")
            coupon_cache[account] = (coupons, err)
        return coupon_cache[account]

    def _multiplier(pk, product):
        mult = product.get('multiplier')
        if mult is None:
            m = re.search(r'(\d+)', pk)
            mult = int(m.group(1)) if m else 1
        return mult

    for group_key, gr in all_results.items():
        if not gr.get('applied'):
            gr['verify_status'] = '발행 안 함'
            gr['verify_ok'] = None
            continue

        group_config = groups.get(group_key, {})
        coupon_name = group_config.get('coupon_name', group_config.get('name', ''))
        products = group_config.get('products', {})

        active_coupons, fetch_err = _active_coupons_for(group_config)
        if active_coupons is None:
            # 조회 실패를 False(미적용)로 두면 재발행 루프가 멀쩡한 쿠폰을 취소·재발급해 할인 공백만 만든다.
            # 재발행으로 조회 오류가 고쳐지지도 않으므로 None(재발행 제외) + 표시만 한다.
            gr['verify_status'] = f"⚠️ 검증 불가 ({group_config.get('account') or 'nova'} 쿠폰 조회 실패: {str(fetch_err)[:80]})"
            gr['verify_ok'] = None
            gr['verify_unavailable'] = True
            gr['verify_details'] = []
            print(f"[VERIFY] {group_key}: {gr['verify_status']}")
            continue
        gr.pop('verify_unavailable', None)

        verified = 0
        failed = 0
        details = []

        # 동적 상품 목록 (multiplier 기준 정렬)
        sorted_prods = sorted(products.items(), key=lambda x: _multiplier(x[0], x[1]))

        for pk, product in sorted_prods:
            if not product.get('vendor_item_id'):
                continue

            mult = _multiplier(pk, product)
            label = f"{mult}병"
            
            # 쿠폰명에 그룹명+병수가 포함된 활성 쿠폰 찾기
            found = None
            for c in active_coupons:
                c_name = c.get('promotionName', c.get('title', ''))
                c_status = c.get('status', c.get('couponStatus', ''))
                
                if c_status == 'APPLIED' and coupon_name in c_name and label in c_name:
                    found = c
                    break
            
            if found:
                discount = found.get('discount')
                if discount is None:
                    discount = found.get('discountValue')
                if discount is None:
                    discount = 0
                verified += 1
                details.append(f"✅ {product.get('name', pk)}: 쿠폰 활성 (할인 {int(discount):,}원, ID:{found.get('couponId')})")
            else:
                failed += 1
                details.append(f"❌ {product.get('name', pk)}: 쿠폰 미적용 ('{coupon_name} {label}' 패턴 미발견)")
        
        total = verified + failed
        if total == 0:
            gr['verify_status'] = '검증 대상 없음'
            gr['verify_ok'] = None
        elif failed == 0:
            gr['verify_status'] = f'✅ {verified}/{total} 쿠폰 확인'
            gr['verify_ok'] = True
        else:
            gr['verify_status'] = f'❌ {failed}/{total} 미적용'
            gr['verify_ok'] = False
        
        gr['verify_details'] = details
        print(f"[VERIFY] {group_key}: {gr['verify_status']} {details}")
    
    return all_results


def build_verified_email(groups_result, issued_at, verified_at):
    """검증 완료 후 이메일 HTML 생성"""
    
    # 전체 상태 판단
    any_fail = any(gr.get('verify_ok') == False for gr in groups_result.values())
    all_ok = all(gr.get('verify_ok') in (True, None) for gr in groups_result.values())
    
    if any_fail:
        subject = f"🚨 [가격관리] 쿠폰 적용 실패 감지 ({verified_at})"
        header_bg = '#b71c1c'
        header_text = '⚠️ 쿠폰 적용 실패 감지'
    else:
        subject = f"[가격관리] 자동 체크 결과 ({verified_at})"
        header_bg = '#1a1a2e'
        header_text = '🏷️ 가격관리 자동 체크 결과'
    
    rows = ""
    for gk, gr in groups_result.items():
        channel = gr.get('channel', 'C')
        name = f"[{channel}] {gr.get('name', gk)}"
        auto = '🤖 ON' if gr.get('auto_mode') else '⏸️ OFF'
        crawl = gr.get('crawl', '-')
        changed = '📊 변동!' if gr.get('price_changed') else '변동 없음'
        
        # 검증 결과 기반 상태 표시
        verify_ok = gr.get('verify_ok')
        if verify_ok is True:
            applied = f"✅ {gr.get('verify_status', '확인됨')}"
            row_color = '#e8f5e9'
        elif verify_ok is False:
            applied = f"❌ {gr.get('verify_status', '실패')}"
            row_color = '#ffebee'
        elif gr.get('auto_mode'):
            applied = gr.get('verify_status', gr.get('apply_error', '확인 불가'))
            row_color = '#fff3e0'
        else:
            applied = '— (auto OFF)'
            row_color = '#f5f5f5'
        
        rows += f"""<tr style="background:{row_color}">
            <td style="padding:8px;border:1px solid #ddd;font-weight:bold">{name}</td>
            <td style="padding:8px;border:1px solid #ddd;text-align:center">{auto}</td>
            <td style="padding:8px;border:1px solid #ddd">{crawl}</td>
            <td style="padding:8px;border:1px solid #ddd">{changed}</td>
            <td style="padding:8px;border:1px solid #ddd">{applied}</td>
        </tr>"""
    
    # 실패 상세 정보
    fail_details_html = ""
    for gk, gr in groups_result.items():
        if gr.get('verify_ok') == False and gr.get('verify_details'):
            fail_details_html += f"<div style='margin:10px 0;padding:10px;background:#fff3e0;border-left:4px solid #f44336;border-radius:4px'>"
            fail_details_html += f"<b>{gr.get('name', gk)}</b><br>"
            fail_details_html += "<br>".join(gr['verify_details'])
            fail_details_html += "</div>"
    
    html = f"""
    <div style="font-family:Arial,sans-serif;max-width:600px;margin:0 auto">
        <div style="background:{header_bg};color:white;padding:20px;border-radius:10px 10px 0 0">
            <h2 style="margin:0">{header_text}</h2>
            <p style="margin:5px 0 0;opacity:0.8">발행: {issued_at} | 검증: {verified_at}</p>
        </div>
        <div style="padding:20px;background:white;border:1px solid #ddd">
            <table style="width:100%;border-collapse:collapse">
                <tr style="background:#1a1a2e;color:white">
                    <th style="padding:10px;text-align:left">그룹</th>
                    <th style="padding:10px;text-align:center">모드</th>
                    <th style="padding:10px">크롤링</th>
                    <th style="padding:10px">가격변동</th>
                    <th style="padding:10px">쿠폰 검증</th>
                </tr>
                {rows}
            </table>
            {fail_details_html}
        </div>
        <div style="padding:15px;background:#f8f9fa;border-radius:0 0 10px 10px;border:1px solid #ddd;border-top:0;font-size:12px;color:#666">
            <p>이 메일은 가격관리 시스템에서 자동 발송되었습니다. (쿠폰 발행 15분 후 검증 완료)</p>
            <p><a href="https://coupang-price-manager-221865276835.asia-northeast3.run.app">관리 대시보드 바로가기</a></p>
        </div>
    </div>"""
    
    # 텍스트 버전
    text = f"가격관리 자동 체크 결과 (발행: {issued_at}, 검증: {verified_at})\n\n"
    for gk, gr in groups_result.items():
        channel = gr.get('channel', 'C')
        name = f"[{channel}] {gr.get('name', gk)}"
        text += f"{name}: {gr.get('verify_status', '확인 불가')}\n"
    
    return subject, text, html


# ==================== 스케줄러 ====================

@app.route('/api/scheduled-check', methods=['GET', 'POST'])
def api_scheduled_check():
    """Cloud Scheduler가 호출하는 자동 체크 엔드포인트
    
    → auto_check_all()로 위임 (product_groups 기반 신규 로직)
    
    Cloud Scheduler 설정:
    - URL: https://your-cloud-run-url.run.app/api/scheduled-check
    - HTTP Method: POST
    - Frequency: 0 */2 9-22 * * (09~22시, 2시간마다)
    """
    return auto_check_all()


def _startup_scheduled_check():
    """서버 시작 후 자동으로 스케줄러 실행 (배포 후 공백 방지)"""
    import time as _time
    _time.sleep(15)  # 서버 완전 기동 대기
    
    try:
        print("[STARTUP] 서버 시작 - 자동 스케줄러 실행 시작")
        with app.app_context():
            with app.test_request_context():
                result = api_scheduled_check()
                if hasattr(result, 'get_json'):
                    data = result.get_json()
                else:
                    data = result
                success = data.get('success', False) if isinstance(data, dict) else False
                print(f"[STARTUP] 자동 스케줄러 결과: {'성공' if success else '실패'}")
    except Exception as e:
        print(f"[STARTUP] 자동 스케줄러 실행 실패: {e}")
        # 실패 시 잔디 알림
        try:
            send_jandi_notification(
                "⚠️ [서버 시작] 자동 스케줄러 실패",
                f"서버 시작 후 자동 스케줄러 실행이 실패했습니다.\n오류: {str(e)[:200]}\n\n수동 확인 필요: /api/scheduled-check",
                "red"
            )
        except:
            pass

# Cloud Run 환경에서만 시작 시 자동 실행 (로컬 개발 제외)
if os.environ.get('K_SERVICE'):
    _startup_thread = threading.Thread(target=_startup_scheduled_check, daemon=True)
    _startup_thread.start()
    print("[STARTUP] 자동 스케줄러 백그라운드 스레드 시작됨 (15초 후 실행)")


# ==================== [2026-12-10] 가격 사고 차단 장치 (5분 감시 · 판매 급증 감시) ====================
# 배경: 12-07 ARTA 칼슘젤리 1팩이 3,390원에 238개 팔렸다(목표 9,900). 판매가 18,900 + 쿠폰 9,000 이
#   걸린 사이 쿠팡 자동가격조정이 판매가를 12,390 으로 내렸는데, 엔진은 4시간마다 쿠폰을 낼 때만 판매가를
#   읽어 몰랐다(11-30 도 같은 일). 대표 12-10 「앞으로 이런 사고가 발생하지 않아야해」 · 요청 #1210-ebac04.
# 할 수 있는 일은 「그 옵션 쿠폰을 끊고 같은 목표가로 다시 내기」와 「알림」뿐 — 목표가·판매가·하한은 안 바꾼다.
# 판정·조치 로직 = price_watch.py(순수 함수, test_price_watch.py). 여기는 저장소·API·주소만.
# 끄기 = Cloud Scheduler coupang-price-watch / coupang-sales-watch 일시정지(코드는 그대로 둬도 아무 일 안 함).

COUPON_STATE_PATH = 'coupon_state.json'
PRICE_WATCH_LOG_PATH = 'price_watch_log.json'
SALES_BASELINE_PATH = 'sales_baseline.json'
_COUPON_STATE_LOCAL = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'coupon_state.json')
_coupon_state_lock = threading.Lock()
_price_watch_running_since = None
_sales_watch_running_since = None


def load_coupon_state():
    """쿠폰 기록(쿠폰 낼 때 적는다) — 없거나 못 읽으면 빈 상태."""
    try:
        if HAS_GCS:
            blob = storage.Client().bucket(GCS_BUCKET_NAME).blob(COUPON_STATE_PATH)
            if not blob.exists():
                return price_watch.empty_state()
            return price_watch.norm_state(json.loads(blob.download_as_text()))
        if os.path.exists(_COUPON_STATE_LOCAL):
            with open(_COUPON_STATE_LOCAL, 'r', encoding='utf-8') as f:
                return price_watch.norm_state(json.load(f))
    except Exception as e:
        print(f"[WATCH] 쿠폰 기록 읽기 실패: {e}")
    return price_watch.empty_state()


def _trim_state(s):
    """오래된 칸 정리 — 끝난 쿠폰·하루 지난 표시."""
    now = get_kst_now()
    day = timedelta(days=1)
    for key in ('coupons',):
        for vid in list(s[key].keys()):
            end = price_watch.parse_iso((s[key][vid] or {}).get('end_at'))
            if end and now - end > day:
                s[key].pop(vid, None)
    for key in ('alerts', 'own_price_change'):
        for k in list(s[key].keys()):
            t = price_watch.parse_iso(s[key][k])
            if t and now - t > timedelta(days=3):
                s[key].pop(k, None)
    for vid in list(s['actions'].keys()):
        s['actions'][vid] = [a for a in (s['actions'][vid] or [])
                             if price_watch.parse_iso(a) and now - price_watch.parse_iso(a) < day]
        if not s['actions'][vid]:
            s['actions'].pop(vid, None)
    return s


def update_coupon_state(fn):
    """읽고-고치고-쓰기. GCS 세대 번호로 동시 쓰기를 막는다(5번까지 다시)."""
    with _coupon_state_lock:
        if not HAS_GCS:
            s = fn(load_coupon_state())
            s = _trim_state(price_watch.norm_state(s))
            with open(_COUPON_STATE_LOCAL, 'w', encoding='utf-8') as f:
                json.dump(s, f, ensure_ascii=False, indent=1)
            return s
        bucket = storage.Client().bucket(GCS_BUCKET_NAME)
        last_err = None
        for _ in range(5):
            blob = bucket.blob(COUPON_STATE_PATH)
            try:
                blob.reload()
                gen = blob.generation
                cur = json.loads(blob.download_as_text(if_generation_match=gen))
            except Exception as e:
                if 'Not Found' in str(e) or '404' in str(e):
                    gen, cur = 0, price_watch.empty_state()
                else:
                    last_err = e
                    time_module.sleep(0.5)
                    continue
            s = _trim_state(price_watch.norm_state(fn(price_watch.norm_state(cur))))
            try:
                blob.upload_from_string(json.dumps(s, ensure_ascii=False, indent=1),
                                        content_type='application/json', if_generation_match=gen)
                return s
            except Exception as e:
                last_err = e
                time_module.sleep(0.3)
        raise RuntimeError(f"쿠폰 기록 저장 5회 실패: {last_err}")


def _mark_own_price_change(vendor_item_id):
    """우리 엔진이 판매가·정가를 바꾼 시각(판매가 변경 알림에서 뺀다). 실패해도 본 작업은 계속."""
    try:
        at = price_watch.iso(get_kst_now())

        def _m(s):
            s['own_price_change'][str(vendor_item_id)] = at
            return s
        update_coupon_state(_m)
    except Exception as e:
        print(f"[WATCH] 우리 가격 변경 표시 실패(비차단): {e}")


def _lock_floor(group_key, product_key, product):
    lock = (PRICE_LOCKS.get(group_key) or {}).get('loss_floor') or {}
    v = lock.get(product_key)
    return int(v) if v else (int(product.get('min_price') or 0) or None)


def _paid_floor(group_key, product_key, product):
    """판매 급증 감시의 「하한 아래 결제」 선. 잠금 하한이 있으면 그것, 없으면 최저가의 80%
    (손님이 내려받는 고정 쿠폰까지 뺀 결제가라 최저가 그대로 쓰면 평소 주문도 걸린다)."""
    lock = (PRICE_LOCKS.get(group_key) or {}).get('loss_floor') or {}
    if lock.get(product_key):
        return int(lock[product_key])
    mp = int(product.get('min_price') or 0)
    return int(mp * 0.8) if mp else None


class _WatchDeps:
    def __init__(self):
        self.mem_busy = set(_GROUP_BUSY_MEM)
        if _auto_check_running_since is not None:
            # 정기 회차가 도는 중이면 아직 차례가 안 온 그룹도 곧 쿠폰을 끊고 새로 낸다 → 전부 건너뜀
            self.mem_busy |= set((load_config() or {}).get('product_groups', {}).keys())
        self._apis = {}

    def now(self):
        return get_kst_now()

    def load_config(self):
        return load_config()

    def api_for(self, group):
        acct = group.get('account') or 'nova'
        if acct not in self._apis:
            self._apis[acct] = CoupangAPI.for_group(load_config(), group)
        return self._apis[acct]

    def load_state(self):
        return load_coupon_state()

    def update_state(self, fn):
        return update_coupon_state(fn)

    def notify(self, title, body):
        send_jandi_notification(title, body, "red", force=True)

    def sleep(self, sec):
        time_module.sleep(sec)

    def lock_floor(self, gk, pk, p):
        return _lock_floor(gk, pk, p)

    def paid_floor(self, gk, pk, p):
        return _paid_floor(gk, pk, p)

    def contract_for(self, group):
        return resolve_contract_id(load_config(), group)

    def reissue_guard(self, gk, pk, p, target, sale):
        """다시 낼 쿠폰이 정기 회차와 같은 안전장치를 통과하는지."""
        config = load_config()
        g = config.get('product_groups', {}).get(gk, {})
        mult = price_watch.multiplier_of(pk, p)
        be = get_be_floor_status(g, pk, mult)
        if not be.get('ok'):
            return False, f"손익바닥 무효({be.get('reason')})"
        floor = compute_effective_floor(p.get('min_price') or 0, be['be_floor'],
                                        resolve_min_margin_krw(g)['value'], mult)
        if not check_floor_guard(target, floor):
            return False, "목표가가 바닥선 아래"
        if not check_drop_guard(target, p.get('max_price'), p.get('current_price')):
            return False, "급락 가드"
        lf = _lock_floor(gk, pk, p)
        if lf and target < lf:
            return False, "잠금 하한 아래"
        if not resolve_contract_id(config, g):
            return False, "계약 ID 없음"
        return True, ""


def _append_watch_log(entry, path=PRICE_WATCH_LOG_PATH, keep=150):
    if not HAS_GCS:
        return
    try:
        log = load_from_gcs(path) or []
        log.append(entry)
        save_to_gcs(log[-keep:], path)
    except Exception as e:
        print(f"[WATCH] 기록 저장 실패: {e}")


def _run_price_watch_job():
    global _price_watch_running_since
    try:
        out = price_watch.run_price_watch(_WatchDeps(), dry=False)
        s = out['summary']
        print(f"[PRICE_WATCH] {json.dumps(s, ensure_ascii=False)}")
        _append_watch_log({"summary": s, "acted": [r for r in out['rows']
                                                    if r.get('action') not in (None, 'none', '')]})
    except Exception as e:
        print(f"[PRICE_WATCH] 오류: {e}")
        log_action("PRICE_WATCH_ERROR", str(e))
    finally:
        _price_watch_running_since = None


@app.route('/api/price-watch', methods=['GET', 'POST'])
def api_price_watch():
    """5분 감시. ?dry=1 = 판정표만(쿠폰·알림 손대지 않음). 아니면 뒤에서 돌고 바로 돌려준다."""
    global _price_watch_running_since
    dry = request.args.get('dry') in ('1', 'true', 'yes')
    if dry:
        out = price_watch.run_price_watch(_WatchDeps(), dry=True)
        return jsonify(out)
    if _price_watch_running_since and time_module.time() - _price_watch_running_since < 240:
        return jsonify({"started": False, "reason": "이전 감시가 아직 도는 중"})
    _price_watch_running_since = time_module.time()
    threading.Thread(target=_run_price_watch_job, daemon=True).start()
    return jsonify({"started": True})


@app.route('/api/price-watch/log', methods=['GET'])
def api_price_watch_log():
    n = int(request.args.get('n', 12))
    which = request.args.get('kind', 'price')
    path = SALES_WATCH_LOG_PATH if which == 'sales' else PRICE_WATCH_LOG_PATH
    return jsonify((load_from_gcs(path) or [])[-n:])


# ---- 판매 급증 감시 (10분) ----
SALES_WATCH_LOG_PATH = 'sales_watch_log.json'
SALES_ACCOUNTS = ('nova', 'tera', 'arta')


def _sales_api(config, acct):
    return CoupangAPI(config, account=None if acct == 'nova' else acct)


def _fetch_sheet_orders(api, date_from, date_to, statuses):
    out = []
    path = f"/v2/providers/openapi/apis/api/v4/vendors/{api.vendor_id}/ordersheets"
    for st in statuses:
        token = ''
        for _ in range(40):
            q = f"createdAtFrom={date_from}&createdAtTo={date_to}&status={st}&maxPerPage=50"
            if token:
                q += f"&nextToken={token}"
            r = api._request("GET", path, q)
            if not r.get('success'):
                raise RuntimeError(f"ordersheets {st} {r.get('error')}")
            d = r.get('data') or {}
            out.extend(d.get('data') or [])
            token = d.get('nextToken') or ''
            if not token or token == '0':
                break
            time_module.sleep(0.2)
    return out


def _fetch_rg_orders(api, date_from, date_to):
    out = []
    path = f"/v2/providers/rg_open_api/apis/api/v1/vendors/{api.vendor_id}/rg/orders"
    token = ''
    for _ in range(60):
        q = f"paidDateFrom={date_from}&paidDateTo={date_to}" + (f"&nextToken={token}" if token else '')
        r = api._request("GET", path, q)
        if not r.get('success'):
            raise RuntimeError(f"rg/orders {r.get('error')}")
        d = r.get('data') or {}
        out.extend(d.get('data') or [])
        token = d.get('nextToken') or ''
        if not token:
            break
        time_module.sleep(0.2)
    return out


def _collect_order_lines(days_back, statuses, samples=None):
    """세 계정 주문(일반 + 로켓그로스) → [(vid, at, units, paid)] · 계정별 오류."""
    config = load_config()
    now = get_kst_now()
    d0 = (now - timedelta(days=days_back)).date()
    lines, errors = [], {}
    for acct in SALES_ACCOUNTS:
        try:
            api = _sales_api(config, acct)
        except Exception as e:
            errors[acct] = f"계정 없음: {e}"
            continue
        try:
            for o in _fetch_sheet_orders(api, d0.isoformat(), now.date().isoformat(), statuses):
                lines.extend(price_watch.order_lines(o, 'sheet'))
                if samples is not None and f"{acct}:sheet" not in samples and o.get('orderItems'):
                    samples[f"{acct}:sheet"] = {"order_keys": sorted(o.keys()),
                                                "item_keys": sorted(o['orderItems'][0].keys())}
        except Exception as e:
            errors[f"{acct}:sheet"] = str(e)[:200]
        try:
            # paidDateTo 는 그 날 0시까지라 오늘 주문이 빠진다(12-10 실측) → 내일까지
            for o in _fetch_rg_orders(api, d0.strftime('%Y%m%d'), (now + timedelta(days=1)).strftime('%Y%m%d')):
                lines.extend(price_watch.order_lines(o, 'rg'))
                if samples is not None and f"{acct}:rg" not in samples and o.get('orderItems'):
                    samples[f"{acct}:rg"] = {"order_keys": sorted(o.keys()),
                                             "item_keys": sorted(o['orderItems'][0].keys())}
        except Exception as e:
            errors[f"{acct}:rg"] = str(e)[:200]
    return lines, errors


def _sales_baseline():
    """14일 시간당 평균의 바탕(옵션별 주문 건수). 하루 한 번 다시 만든다."""
    b = load_from_gcs(SALES_BASELINE_PATH) if HAS_GCS else None
    built = price_watch.parse_iso((b or {}).get('built_at'))
    if b and built and get_kst_now() - built < timedelta(hours=24):
        return b
    now = get_kst_now()
    days = price_watch.SPIKE_BASELINE_DAYS
    lines, errors = _collect_order_lines(days, ["ACCEPT", "INSTRUCT", "DEPARTURE", "DELIVERING", "FINAL_DELIVERY"])
    start = now - timedelta(days=days)
    counts = {}
    for vid, at, units, paid in lines:
        if at and start <= at < now - timedelta(hours=1):
            counts[vid] = counts.get(vid, 0) + 1
    b = {"built_at": price_watch.iso(now), "hours": days * 24 - 1, "counts": counts, "errors": errors}
    if HAS_GCS:
        save_to_gcs(b, SALES_BASELINE_PATH)
    return b


def _run_sales_watch(dry=False):
    now = get_kst_now()
    samples = {} if dry else None
    lines, errors = _collect_order_lines(1, ["ACCEPT", "INSTRUCT"], samples)
    seen, recent = set(), []
    for ln in lines:
        vid, at, units, paid = ln
        if at and now - at <= timedelta(hours=1):
            recent.append(ln)
    base = _sales_baseline()
    out = price_watch.run_sales_watch(_WatchDeps(), recent, base, dry=dry)
    out['errors'] = errors
    out['baseline_built_at'] = base.get('built_at')
    if dry:
        out['samples'] = samples
    return out


def _run_sales_watch_job():
    global _sales_watch_running_since
    try:
        out = _run_sales_watch(dry=False)
        print(f"[SALES_WATCH] 1시간 {out['orders_1h']}건 · 걸림 {len(out['flagged'])} · 오류 {list(out['errors'])}")
        _append_watch_log({k: out[k] for k in ('checked_at', 'orders_1h', 'paid_price_known', 'flagged',
                                               'price_check', 'errors')}, SALES_WATCH_LOG_PATH)
    except Exception as e:
        print(f"[SALES_WATCH] 오류: {e}")
        log_action("SALES_WATCH_ERROR", str(e))
    finally:
        _sales_watch_running_since = None


@app.route('/api/sales-watch', methods=['GET', 'POST'])
def api_sales_watch():
    """판매 급증 감시. ?dry=1 = 판정만(+주문 칸 이름 견본)."""
    global _sales_watch_running_since
    if request.args.get('dry') in ('1', 'true', 'yes'):
        return jsonify(_run_sales_watch(dry=True))
    if _sales_watch_running_since and time_module.time() - _sales_watch_running_since < 540:
        return jsonify({"started": False, "reason": "이전 감시가 아직 도는 중"})
    _sales_watch_running_since = time_module.time()
    threading.Thread(target=_run_sales_watch_job, daemon=True).start()
    return jsonify({"started": True})


# ==================== [2026-07-27 임시] 멜라더블 팩트필드 집행용 admin 엔드포인트 ====================
# additive only — 기존 쿠폰·가격 핸들러 무손대. 인증=기존 SECRET_KEY bearer(X-Admin-Token 헤더).
# body-driven: GET(스키마 학습) + PATCH(서버측 GET→field-path 적용→deep-diff assert→dry_run/PUT→read-back).
# 집행(멜라더블 spid 16040883061 팩트필드) 완료 후 제거 예정.
import copy as _sp_copy
import re as _sp_re

def _sp_parse_path(path):
    """'notices[3].content' / 'items[0].attributes[5].value' → ['notices',3,'content'] 토큰."""
    tokens = []
    for part in str(path).split('.'):
        m = _sp_re.match(r'^([^\[\]]*)((?:\[\d+\])*)$', part)
        if not m:
            tokens.append(part)
            continue
        name, idxs = m.group(1), m.group(2)
        if name != '':
            tokens.append(name)
        for i in _sp_re.findall(r'\[(\d+)\]', idxs):
            tokens.append(int(i))
    return tokens

def _sp_get(obj, tokens):
    cur = obj
    for t in tokens:
        try:
            cur = cur[t]
        except (KeyError, IndexError, TypeError):
            return (False, None)
    return (True, cur)

def _sp_set(obj, tokens, value):
    cur = obj
    for t in tokens[:-1]:
        cur = cur[t]
    last = tokens[-1]
    try:
        old = cur[last]
    except Exception:
        old = None
    cur[last] = value
    return old

def _sp_deep_diff(a, b, path=''):
    diffs = []
    if isinstance(a, dict) and isinstance(b, dict):
        for k in (set(a.keys()) | set(b.keys())):
            np = f'{path}.{k}' if path else str(k)
            if k not in a:
                diffs.append({'path': np, 'before': None, 'after': b[k]})
            elif k not in b:
                diffs.append({'path': np, 'before': a[k], 'after': None})
            else:
                diffs += _sp_deep_diff(a[k], b[k], np)
    elif isinstance(a, list) and isinstance(b, list):
        if len(a) != len(b):
            diffs.append({'path': path + '[len]', 'before': len(a), 'after': len(b)})
        for i in range(min(len(a), len(b))):
            diffs += _sp_deep_diff(a[i], b[i], f'{path}[{i}]')
    else:
        if a != b:
            diffs.append({'path': path, 'before': a, 'after': b})
    return diffs

def _sp_covered(patch_paths, diff_path):
    for pp in patch_paths:
        if diff_path == pp or diff_path.startswith(pp + '.') or diff_path.startswith(pp + '['):
            return True
    return False

def _sp_auth_ok():
    tok = request.headers.get('X-Admin-Token', '')
    key = os.environ.get('SECRET_KEY') or ''
    return bool(key) and tok == key

@app.route('/api/admin/seller-product-get', methods=['POST'])
def admin_seller_product_get():
    if not _sp_auth_ok():
        return jsonify({'error': 'unauthorized'}), 401
    b = request.get_json(force=True, silent=True) or {}
    spid = str(b.get('spid', '')).strip()
    if not spid:
        return jsonify({'error': 'spid required'}), 400
    cfg = load_config()
    api = CoupangAPI(cfg, account=b.get('account', 'arta'))
    path = f"/v2/providers/seller_api/apis/api/v1/marketplace/seller-products/{spid}"
    return jsonify(api._request('GET', path))

@app.route('/api/admin/seller-product-patch', methods=['POST'])
def admin_seller_product_patch():
    if not _sp_auth_ok():
        return jsonify({'error': 'unauthorized'}), 401
    b = request.get_json(force=True, silent=True) or {}
    spid = str(b.get('spid', '')).strip()
    patches = b.get('patches') or []
    dry_run = b.get('dry_run', True)
    if not spid or not patches:
        return jsonify({'error': 'spid and patches required'}), 400
    cfg = load_config()
    api = CoupangAPI(cfg, account=b.get('account', 'arta'))
    path = f"/v2/providers/seller_api/apis/api/v1/marketplace/seller-products/{spid}"
    got = api._request('GET', path)
    if not got.get('success'):
        return jsonify({'stage': 'get', 'result': got}), 502
    raw = got.get('data')
    original = raw.get('data') if isinstance(raw, dict) and 'data' in raw else raw
    modified = _sp_copy.deepcopy(original)
    applied = []
    for p in patches:
        toks = _sp_parse_path(p.get('path'))
        found, before = _sp_get(modified, toks)
        try:
            _sp_set(modified, toks, p.get('value'))
            applied.append({'path': p.get('path'), 'found': found, 'before': before, 'after': p.get('value'), 'ok': True})
        except Exception as e:
            applied.append({'path': p.get('path'), 'found': found, 'before': before, 'ok': False, 'err': str(e)})
    diffs = _sp_deep_diff(original, modified)
    patch_paths = [p.get('path') for p in patches]
    off_target = [d for d in diffs if not _sp_covered(patch_paths, d['path'])]
    _FORBIDDEN = ('saleprice', 'price', 'stock', 'quantity', 'salestatus', 'itemsalestatus',
                  'vendoritemid', 'itemname', 'sellerproductname', 'image')
    forbidden_hit = [d for d in diffs if any(f in d['path'].lower() for f in _FORBIDDEN)]
    assert_ok = (len(off_target) == 0 and len(forbidden_hit) == 0 and all(a['ok'] for a in applied))
    resp = {'spid': spid, 'account': b.get('account', 'arta'), 'dry_run': bool(dry_run),
            'applied': applied, 'diff_count': len(diffs), 'diffs': diffs[:300],
            'off_target': off_target, 'forbidden_hit': forbidden_hit, 'assert_ok': assert_ok}
    if dry_run or not assert_ok:
        resp['put'] = 'skipped'
        return jsonify(resp)
    put_path = b.get('put_path') or '/v2/providers/seller_api/apis/api/v1/marketplace/seller-products'
    resp['put_result'] = api._request('PUT', put_path, data=modified)
    resp['readback'] = api._request('GET', path)
    return jsonify(resp)
# ==================== [끝] 멜라더블 팩트필드 admin 엔드포인트 ====================


# ==================== 메인 ====================

if __name__ == "__main__":
    print("\n" + "=" * 60)
    print("Coupang Price Manager Server")
    print("=" * 60)
    
    try:
        config = load_config()
        if config:
            print(f"   Vendor ID: {config['api']['vendor_id']}")
            print(f"   Check Interval: {config['settings'].get('check_interval', 4)}h")
            print(f"   Discount Hours: {config['settings'].get('discount_hours', 5)}h")
            print(f"   Auto Mode: {'ON' if config['settings'].get('auto_mode', False) else 'OFF'}")

            # 병당 최소기여이익 설정 감사 — 배포/재시작마다 1회. 미설정 그룹을 이름으로 박아둔다.
            # (기본값이 조용히 적용되는 걸 막는 게 목적. 자세한 현황은 GET /api/margin-audit)
            print(f"   Default Min Margin: {DEFAULT_MIN_MARGIN_KRW:,} KRW/bottle")
            _unset = []
            for _gk, _g in (config.get('product_groups') or {}).items():
                if not isinstance(_g, dict):
                    continue
                _mm = resolve_min_margin_krw(_g)
                _live = sum(1 for _p in (_g.get('products') or {}).values()
                            if isinstance(_p, dict) and _p.get('vendor_item_id'))
                if _mm["is_default"] and _g.get('enabled', True) and _live > 0:
                    _unset.append(f"{_gk}({_live})")
            if _unset:
                print(f"   WARNING: min_margin_krw 미설정 → 기본값 적용 중인 실노출 그룹 "
                      f"{len(_unset)}개: {', '.join(_unset)}")
        else:
            print("   WARNING: config.json not found, using defaults")
    except Exception as e:
        print(f"   WARNING: Config load error: {e}")
        config = None
    
    # Cloud Run 환경 감지 - 스케줄러 비활성화
    # Cloud Run에서는 Cloud Scheduler + Cloud Tasks 사용 권장
    is_cloud_run = os.environ.get('K_SERVICE') is not None
    
    if is_cloud_run:
        print("   Running on Cloud Run - Scheduler disabled")
    else:
        print("   Running locally - Scheduler disabled (use Cloud Scheduler for production)")
    
    # Cloud Run 포트
    port = int(os.environ.get('PORT', 8080))
    
    print(f"\n   Server starting on port {port}...")
    print("=" * 60 + "\n")
    
    app.run(host='0.0.0.0', port=port, debug=False, use_reloader=False)
