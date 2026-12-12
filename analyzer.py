# -*- coding: utf-8 -*-
"""청약 공고 조회 + 주변 실거래가 비교 + 점수 계산.

데이터 출처
  - 한국부동산원 청약홈 분양정보 조회 서비스 (api.odcloud.kr)
  - 국토교통부 아파트 매매 실거래가 상세 자료 (apis.data.go.kr)
"""
import datetime as dt
import hashlib
import json
import os
import re
import statistics
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor

import lh_notice
from regions import parse_address

APPLYHOME_BASE = "https://api.odcloud.kr/api/ApplyhomeInfoDetailSvc/v1"
RTMS_URL = "https://apis.data.go.kr/1613000/RTMSDataSvcAptTradeDev/getRTMSDataSvcAptTradeDev"
RENT_URL = "https://apis.data.go.kr/1613000/RTMSDataSvcAptRent/getRTMSDataSvcAptRent"
MYHOME_URL = "https://apis.data.go.kr/1613000/HWSPR02/rsdtRcritNtcList"
LH_LIST_URL = "https://apis.data.go.kr/B552555/lhLeaseNoticeInfo1/lhLeaseNoticeInfo1"
LH_SUPPLY_URL = "https://apis.data.go.kr/B552555/lhLeaseNoticeSplInfo1/getLeaseNoticeSplInfo1"
BRTC_CODES = {"서울": "11", "인천": "28", "경기": "41"}

# ── 점수 기준 (바꾸고 싶으면 여기만 고치면 된다) ─────────────────────────
PRICE_MAX = 70          # 가격 메리트 만점
GAP_FLOOR = -0.10       # 시세보다 10% 비싸면 가격 점수 0점
GAP_CEIL = 0.30         # 시세보다 30% 싸면 가격 점수 만점
AREA_BAND = 0.10        # 전용면적 ±10% (최소 ±5㎡) 거래만 비교
MIN_DONG_SAMPLES = 10   # 같은 읍면동 거래가 이만큼 있으면 읍면동 기준 사용
MIN_SAMPLES = 5         # 시군구 기준 비교에 필요한 최소 거래 수
SUSPECT_HIGH = 0.60     # 분양가가 시세보다 60% 넘게 싸면 비교 대상이 맞지 않는 것으로 본다
SUSPECT_LOW = -1.00     # 분양가가 시세의 2배를 넘어도 마찬가지
TRADE_WORKERS = 3       # 실거래가 API 동시 요청 수 (초당 요청 제한 때문에 낮게 둔다)
NEW_BUILD_YEARS = 10    # 준공 10년 이내를 '신축'으로 본다
GRADES = [(70, "A", "가격 메리트 큼"), (55, "B", "메리트 있음"), (40, "C", "보통"),
          (25, "D", "메리트 낮음"), (-1, "E", "메리트 없음")]


class ApiError(Exception):
    pass


# ── 공통 HTTP / 캐시 ─────────────────────────────────────────────────────
def _normalize_key(key):
    key = (key or "").strip()
    return urllib.parse.unquote(key) if "%" in key else key


def _short_error(body):
    """오류 응답 본문에서 사람이 읽을 한 줄만 뽑는다."""
    m = re.search(r"<returnAuthMsg>([^<]+)</returnAuthMsg>", body) or re.search(r'"msg"\s*:\s*"([^"]+)"', body)
    return m.group(1) if m else " ".join(body.split())[:150]


def _http_get(url, timeout=25, retries=2):
    last, attempt, limit = None, 0, retries
    while attempt <= limit:
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "cheongyak-dashboard/1.0"})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read()
        except urllib.error.HTTPError as e:
            msg = _short_error(e.read().decode("utf-8", "replace"))
            if e.code in (401, 403):
                raise ApiError(
                    f"인증 실패(HTTP {e.code}: {msg}). API 키가 맞는지, 해당 API 활용신청이 승인됐는지 확인하세요. "
                    f"방금 발급한 키는 반영까지 1~2시간 걸릴 수 있습니다.")
            if e.code == 429:
                if "초당" not in msg and "PER_SECOND" not in msg:
                    raise ApiError(f"요청 한도 초과: {msg}")   # 하루 한도는 기다려도 풀리지 않는다
                limit = max(limit, 7)                          # 초당 제한은 잠깐 쉬었다 다시 시도
            last = ApiError(f"HTTP {e.code}: {msg}")
        except Exception as e:  # 타임아웃, 연결 오류 등
            last = ApiError(f"요청 실패: {e}")
        attempt += 1
        time.sleep(0.8 * attempt)
    raise last


class FileCache:
    def __init__(self, directory):
        self.dir = directory
        os.makedirs(directory, exist_ok=True)

    def _path(self, key):
        return os.path.join(self.dir, hashlib.sha1(key.encode("utf-8")).hexdigest()[:20] + ".json")

    def get(self, key, ttl):
        try:
            with open(self._path(key), encoding="utf-8") as f:
                box = json.load(f)
            if time.time() - box["ts"] <= ttl:
                return box["data"]
        except Exception:
            pass
        return None

    def put(self, key, data):
        tmp = self._path(key) + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"ts": time.time(), "key": key, "data": data}, f, ensure_ascii=False)
        os.replace(tmp, self._path(key))


# ── 응답 파싱 ────────────────────────────────────────────────────────────
def parse_odcloud(raw):
    """청약홈(odcloud) JSON 응답 → (행 목록, 조건에 맞는 전체 건수)."""
    try:
        doc = json.loads(raw.decode("utf-8") if isinstance(raw, bytes) else raw)
    except Exception:
        raise ApiError("청약홈 API 응답을 해석하지 못했습니다: " + str(raw[:200]))
    if "data" not in doc:
        raise ApiError(f"청약홈 API 오류: {doc.get('msg') or doc}")
    return doc["data"], int(doc.get("matchCount") or doc.get("totalCount") or len(doc["data"]))


def _first(item, *tags):
    for tag in tags:
        el = item.find(tag)
        if el is not None and el.text and el.text.strip():
            return el.text.strip()
    return ""


def _to_int(text):
    digits = re.sub(r"[^\d]", "", text or "")
    return int(digits) if digits else None


def _rtms_root(raw):
    """실거래가 계열 XML 응답의 오류를 확인하고 루트 요소를 돌려준다."""
    try:
        root = ET.fromstring(raw)
    except ET.ParseError:
        text = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else str(raw)
        raise ApiError("실거래가 API 응답을 해석하지 못했습니다: " + text[:200])
    err = root.find(".//cmmMsgHeader")
    if err is not None:
        msg = _first(err, "returnAuthMsg") or _first(err, "errMsg")
        raise ApiError(f"실거래가 API 오류: {msg} (코드 {_first(err, 'returnReasonCode')})")
    code = _first(root, "header/resultCode")
    if code and set(code) != {"0"}:
        raise ApiError(f"실거래가 API 오류: {_first(root, 'header/resultMsg')} (코드 {code})")
    return root


def parse_rents_xml(raw):
    """전월세 실거래가 XML 응답 → (계약 목록, 전체 건수). 갱신 계약은 뺀다."""
    root = _rtms_root(raw)
    rents = []
    for it in root.iter("item"):
        if _first(it, "contractType") == "갱신":
            continue  # 갱신 계약은 인상률 제한으로 시세보다 낮다
        deposit = _to_int(_first(it, "deposit"))
        monthly = _to_int(_first(it, "monthlyRent")) or 0
        try:
            area = float(_first(it, "excluUseAr"))
        except ValueError:
            area = 0
        if deposit is None or area <= 0 or (deposit == 0 and monthly == 0):
            continue
        rents.append({"apt": _first(it, "aptNm"), "area": area, "deposit": deposit, "monthly": monthly,
                      "dong": _first(it, "umdNm"), "build": _to_int(_first(it, "buildYear"))})
    total = _to_int(_first(root, "body/totalCount"))
    return rents, (total if total is not None else len(rents))


def _json_or_error(raw, label):
    try:
        doc = json.loads(raw.decode("utf-8") if isinstance(raw, bytes) else raw)
    except Exception:
        text = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else str(raw)
        raise ApiError(f"{label} 응답을 해석하지 못했습니다: {text[:200]}")
    if isinstance(doc, dict) and "OpenAPI_ServiceResponse" in doc:
        h = doc["OpenAPI_ServiceResponse"].get("cmmMsgHeader", {})
        raise ApiError(f"{label} 오류: {h.get('returnAuthMsg') or h.get('errMsg')}")
    return doc


def parse_myhome(raw):
    """마이홈 공공임대 모집공고 JSON 응답 → (공고 행 목록, 전체 건수)."""
    doc = _json_or_error(raw, "마이홈 모집공고 API")
    resp = doc.get("response", {})
    code = str(resp.get("header", {}).get("resultCode", "00"))
    if code == "03":        # NODATA_ERROR: 그 지역에 모집 중인 공고가 없다는 뜻이지 오류가 아니다
        return [], 0
    if set(code) != {"0"}:
        raise ApiError(f"마이홈 모집공고 API 오류: {resp.get('header', {}).get('resultMsg')} (코드 {code})")
    body = resp.get("body") or {}
    items = body.get("item") or []
    if isinstance(items, dict):
        items = [items]
    return items, int(body.get("totalCount") or len(items))


def parse_lh(raw, label="LH 공고 API"):
    """LH API JSON 응답(딕셔너리 목록) → {데이터셋 이름: 행 목록}."""
    doc = _json_or_error(raw, label)
    out = {}
    for part in doc if isinstance(doc, list) else []:
        for k, v in part.items():
            if isinstance(v, list):
                out.setdefault(k, []).extend(v)
    head = (out.get("resHeader") or [{}])[0]
    if head.get("SS_CODE") not in (None, "Y"):
        raise ApiError(f"{label} 오류: {head}")
    return out


def parse_trades_xml(raw):
    """실거래가 XML 응답 → (거래 목록, 전체 건수). 해제된 거래는 뺀다."""
    root = _rtms_root(raw)
    trades = []
    for it in root.iter("item"):
        if _first(it, "cdealType", "해제여부"):
            continue  # 계약 해제 건
        price = _to_int(_first(it, "dealAmount", "거래금액"))
        try:
            area = float(_first(it, "excluUseAr", "전용면적"))
        except ValueError:
            area = 0
        if not price or area <= 0:
            continue
        trades.append({
            "apt": _first(it, "aptNm", "아파트"),
            "area": area,
            "price": price,  # 만원
            "date": "%s-%02d-%02d" % (_first(it, "dealYear", "년") or "0",
                                      _to_int(_first(it, "dealMonth", "월")) or 0,
                                      _to_int(_first(it, "dealDay", "일")) or 0),
            "dong": _first(it, "umdNm", "법정동"),
            "build": _to_int(_first(it, "buildYear", "건축년도")),
            "floor": _first(it, "floor", "층"),
        })
    total = _to_int(_first(root, "body/totalCount"))
    return trades, (total if total is not None else len(trades))


# ── 실제 API 데이터 원천 ─────────────────────────────────────────────────
class ApiSource:
    name = "live"

    def __init__(self, service_key, cache_dir):
        self.key = _normalize_key(service_key)
        self.cache = FileCache(cache_dir)
        self.notice_stats = {"새로 읽음": 0, "실패": 0, "실패 사유": set()}   # 공고문 본문 읽기 현황

    def _odcloud(self, endpoint, conds):
        rows, page = [], 1
        while True:
            params = {"page": page, "perPage": 500, "serviceKey": self.key}
            params.update(conds)
            raw = _http_get(f"{APPLYHOME_BASE}/{endpoint}?{urllib.parse.urlencode(params)}")
            data, match = parse_odcloud(raw)
            rows.extend(data)
            if not data or len(rows) >= match or page >= 20:
                return rows
            page += 1

    def fetch_listings(self, region, since, refresh=False):
        key = f"listings|{region}|{since}"
        hit = None if refresh else self.cache.get(key, 3600)
        if hit is None:
            hit = self._odcloud("getAPTLttotPblancDetail", {
                "cond[SUBSCRPT_AREA_CODE_NM::EQ]": region,
                "cond[RCRIT_PBLANC_DE::GTE]": since,
            })
            self.cache.put(key, hit)
        return hit

    def fetch_models(self, house_manage_no, refresh=False):
        key = f"models|{house_manage_no}"
        hit = None if refresh else self.cache.get(key, 24 * 3600)
        if hit is None:
            hit = self._odcloud("getAPTLttotPblancMdl", {"cond[HOUSE_MANAGE_NO::EQ]": house_manage_no})
            self.cache.put(key, hit)
        return hit

    def fetch_trades(self, lawd_cd, ym, recent=True):
        # 최근 달은 신고가 계속 들어오므로 하루, 지난 달은 일주일 보관
        key = f"trades|{lawd_cd}|{ym}"
        hit = self.cache.get(key, 24 * 3600 if recent else 7 * 24 * 3600)
        if hit is None:
            hit, page = [], 1
            while True:
                q = urllib.parse.urlencode({"serviceKey": self.key, "LAWD_CD": lawd_cd, "DEAL_YMD": ym,
                                            "pageNo": page, "numOfRows": 1000})
                trades, total = parse_trades_xml(_http_get(f"{RTMS_URL}?{q}"))
                hit.extend(trades)
                if not trades or page * 1000 >= total or page >= 10:
                    break
                page += 1
            self.cache.put(key, hit)
        return hit

    # ── 공공임대(행복주택) ──
    def fetch_rents(self, lawd_cd, ym, recent=True):
        key = f"rents|{lawd_cd}|{ym}"
        hit = self.cache.get(key, 24 * 3600 if recent else 7 * 24 * 3600)
        if hit is None:
            hit, page = [], 1
            while True:
                q = urllib.parse.urlencode({"serviceKey": self.key, "LAWD_CD": lawd_cd, "DEAL_YMD": ym,
                                            "pageNo": page, "numOfRows": 1000})
                rents, total = parse_rents_xml(_http_get(f"{RENT_URL}?{q}"))
                hit.extend(rents)
                if page * 1000 >= total or page >= 10:
                    break
                page += 1
            self.cache.put(key, hit)
        return hit

    def fetch_rental_notices(self, region, refresh=False):
        key = f"myhome|{region}"
        hit = None if refresh else self.cache.get(key, 3600)
        if hit is None:
            hit, page = [], 1
            while True:
                q = urllib.parse.urlencode({"serviceKey": self.key, "brtcCode": BRTC_CODES[region],
                                            "pageNo": page, "numOfRows": 500})
                rows, total = parse_myhome(_http_get(f"{MYHOME_URL}?{q}"))
                hit.extend(rows)
                if not rows or len(hit) >= total or page >= 10:
                    break
                page += 1
            self.cache.put(key, hit)
        return hit

    def fetch_lh_index(self, today, refresh=False):
        """최근 LH 임대 공고의 {공고아이디: 공급정보 조회에 필요한 코드}."""
        fields = ("SPL_INF_TP_CD", "CCR_CNNT_SYS_DS_CD", "UPP_AIS_TP_CD", "AIS_TP_CD")
        return {r.get("PAN_ID"): {k: r.get(k) for k in fields} for r in self.fetch_lh_notices(today, refresh)}

    def fetch_lh_notices(self, today, refresh=False):
        """최근 150일 LH 임대·주거복지 공고 목록(제목, 지역, 상태, 마감일 등)."""
        key = "lhrows"
        hit = None if refresh else self.cache.get(key, 3 * 3600)
        if hit is None:
            hit = []
            keep = ("PAN_ID", "PAN_NM", "CNP_CD_NM", "PAN_SS", "AIS_TP_CD_NM", "AIS_TP_CD", "UPP_AIS_TP_CD",
                    "SPL_INF_TP_CD", "CCR_CNNT_SYS_DS_CD", "PAN_NT_ST_DT", "CLSG_DT", "DTL_URL")
            for upp in ("06", "13"):          # 06 임대주택, 13 주거복지(매입임대 등)
                page = 1
                while True:
                    q = urllib.parse.urlencode({
                        "ServiceKey": self.key, "PG_SZ": 500, "PAGE": page, "UPP_AIS_TP_CD": upp,
                        "PAN_ST_DT": (today - dt.timedelta(days=150)).strftime("%Y%m%d"),
                        "PAN_ED_DT": today.strftime("%Y%m%d")})
                    rows = parse_lh(_http_get(f"{LH_LIST_URL}?{q}")).get("dsList", [])
                    hit.extend({k: r.get(k) for k in keep} for r in rows)
                    total = int((rows[0].get("ALL_CNT") if rows else 0) or 0)
                    if not rows or page * 500 >= total or page >= 6:
                        break
                    page += 1
            self.cache.put(key, hit)
        return hit

    def fetch_notice_income(self, pan_id, url):
        """LH 공고문 본문을 읽어 분류한 소득·자산 요건. 읽지 못하면 None (제목으로 추정하게 된다)."""
        # 공고문은 바뀌지 않으므로 소득·자산을 언급한 문장만 추려 오래 보관한다
        hit = self.cache.get(f"noticelines|{pan_id}", 120 * 24 * 3600)
        if hit is None:
            if self.cache.get(f"noticefail|{pan_id}", 6 * 3600) is not None:    # 실패는 6시간 뒤 다시 시도
                self.notice_stats["실패"] += 1
                return None
            text, info = lh_notice.fetch_text(url)
            if text is None:
                self.cache.put(f"noticefail|{pan_id}", {"reason": info})
                self.notice_stats["실패"] += 1
                self.notice_stats["실패 사유"].add(info)
                return None
            hit = {"lines": lh_notice.relevant_lines(text), "file": info}
            self.cache.put(f"noticelines|{pan_id}", hit)
            self.notice_stats["새로 읽음"] += 1
        return lh_notice.classify(hit["lines"])

    def fetch_lh_supply(self, pan_id, codes, refresh=False):
        """LH 공고 한 건의 단지·주택형별 공급정보 행 목록."""
        key = f"lhsupply|{pan_id}"
        hit = None if refresh else self.cache.get(key, 24 * 3600)
        if hit is None:
            q = urllib.parse.urlencode({"ServiceKey": self.key, "PAN_ID": pan_id, **codes})
            sets = parse_lh(_http_get(f"{LH_SUPPLY_URL}?{q}"), "LH 공급정보 API")
            hit = [r for k, v in sets.items() if k.startswith("dsList") and not k.endswith("Nm") for r in v]
            self.cache.put(key, hit)
        return hit


# ── 계산 ─────────────────────────────────────────────────────────────────
def recent_months(today, n):
    out, y, m = [], today.year, today.month
    for _ in range(n):
        out.append("%04d%02d" % (y, m))
        m -= 1
        if m == 0:
            y, m = y - 1, 12
    return out


def exclusive_area(house_ty):
    """주택형 '084.9543A' → 전용면적 84.9543"""
    m = re.match(r"\s*0*(\d+(?:\.\d+)?)", house_ty or "")
    return float(m.group(1)) if m else None


def _dong_match(dong, trade_dong):
    if not dong or not trade_dong:
        return False
    return dong == trade_dong or dong in trade_dong.split()   # '남사읍' ↔ '남사읍 아곡리'


def _reference(pool, area, scope, basis):
    ppa = statistics.median(t["price"] / t["area"] for t in pool)
    return {"scope": scope, "basis": basis, "n": len(pool),
            "price": round(ppa * area), "ppa": round(ppa, 1)}


def compare_type(area, price, trades, dong, year):
    """한 주택형의 분양가를 비슷한 면적의 최근 실거래와 비교한다."""
    def is_new(t):
        return t["build"] and t["build"] >= year - NEW_BUILD_YEARS

    # 새 아파트는 새 아파트끼리 비교해야 하므로 신축 거래를 먼저 쓴다.
    # 신축 안에서는 면적이 가까운 거래(±10%) → 조금 넓힌 범위(±20%) 순,
    # 각 범위 안에서는 같은 읍면동 → 시군구 순으로 거래 수가 충분한 첫 기준을 고른다.
    refs = []
    for basis in ("신축", "구축 포함"):
        for mult in (1, 2):
            band = max(5.0, area * AREA_BAND) * mult
            pool = [t for t in trades if abs(t["area"] - area) <= band
                    and (basis != "신축" or is_new(t))]
            dpool = [t for t in pool if _dong_match(dong, t["dong"])]
            for scope, use, need in (("읍면동", dpool, MIN_DONG_SAMPLES), ("시군구", pool, MIN_SAMPLES)):
                if len(use) >= need:
                    ref = _reference(use, area, scope, basis)
                    ref["wide"] = mult > 1
                    refs.append(ref)
    if not refs:
        return {"ref": None, "refs": [], "gap": None, "price_score": None}
    ref = refs[0]
    gap = (ref["price"] - price) / ref["price"]
    out = {"ref": ref, "refs": refs[1:4], "gap": round(gap, 4), "diff": ref["price"] - price,
           "price_score": None, "suspect": False}
    solid = ref["basis"] == "신축" and ref["n"] >= 20
    # 차이가 지나치게 크면 비교 대상이 맞지 않는 것으로 보고 점수에서 뺀다.
    # 단, 신축 거래가 충분한데도 분양가가 훨씬 비싼 경우는 실제로 비싼 것이므로 그대로 둔다.
    if gap > SUSPECT_HIGH or (gap < SUSPECT_LOW and not solid) or (gap < -0.5 and ref["basis"] != "신축"):
        out.update(suspect=True, confidence="낮음")
        return out
    ratio = (gap - GAP_FLOOR) / (GAP_CEIL - GAP_FLOOR)
    out["price_score"] = round(PRICE_MAX * min(1.0, max(0.0, ratio)), 1)
    out["confidence"] = "낮음" if (ref["basis"] != "신축" or ref["wide"]) else ("높음" if solid else "보통")
    return out


def _status(row, today):
    start, end = row.get("RCEPT_BGNDE") or "", row.get("RCEPT_ENDDE") or ""
    t = today.isoformat()
    if start and t < start:
        return "접수예정"
    if end and t > end:
        return "접수마감"
    return "접수중" if start else "일정미정"


def _yes(row, field):
    return (row.get(field) or "").strip().upper() == "Y"


def analyze(source, config, today=None, refresh=False):
    """공고 목록을 모아 점수를 매긴 결과(dict)를 돌려준다."""
    today = today or dt.date.today()
    regions = config.get("regions") or ["서울", "경기", "인천"]
    since = (today - dt.timedelta(days=int(config.get("lookback_days", 60)))).isoformat()
    months = recent_months(today, int(config.get("trade_months", 6)))
    overrides = config.get("lawd_overrides") or {}

    rows = []
    for region in regions:
        rows.extend(source.fetch_listings(region, since, refresh))
    seen, listings = set(), []
    for r in rows:
        hid = str(r.get("HOUSE_MANAGE_NO") or "")
        if hid and hid not in seen:
            seen.add(hid)
            listings.append(r)

    warnings = []
    with ThreadPoolExecutor(max_workers=4) as pool:
        def get_models(r):
            try:
                return source.fetch_models(str(r["HOUSE_MANAGE_NO"]), refresh)
            except ApiError as e:
                warnings.append(f"{r.get('HOUSE_NM')}: 주택형 조회 실패 — {e}")
                return []
        models = list(pool.map(get_models, listings))

    parsed = [parse_address(r.get("HSSPLY_ADRES"), overrides) for r in listings]
    need = sorted({(c, ym) for p in parsed for c in p[2] for ym in months})
    trade_err, trade_map = {}, {}

    def get_trades(job):
        code, ym = job
        if code in trade_err:
            return []
        try:
            return source.fetch_trades(code, ym, recent=ym in months[:2])
        except ApiError as e:
            trade_err[code] = str(e)
            return []
    with ThreadPoolExecutor(max_workers=TRADE_WORKERS) as pool:
        for job, res in zip(need, pool.map(get_trades, need)):
            trade_map.setdefault(job[0], []).extend(res)
    for code in trade_err:          # 일부 달만 받아온 지역은 통째로 뺀다
        trade_map.pop(code, None)
    reasons = {}
    for code, msg in trade_err.items():
        reasons.setdefault(msg, []).append(code)
    for msg, codes_ in reasons.items():
        warnings.append(f"실거래가 조회 실패 (지역코드 {', '.join(sorted(codes_))}) — {msg} "
                        f"해당 지역은 시세 비교에서 빠졌습니다. 잠시 뒤 '새로 조회'를 눌러 주세요.")

    out = []
    for row, mdls, (sido, sigungu, codes, dong) in zip(listings, models, parsed):
        notes = []
        trades = [t for c in codes for t in trade_map.get(c, [])]
        is_rent = str(row.get("RENT_SECD") or "0") == "1"
        land_lease = "토지임대부" in (row.get("HOUSE_NM") or "")
        skip = is_rent or land_lease
        if is_rent:
            notes.append("분양전환 가능 임대주택이라 매매 시세와 비교하지 않았습니다.")
        elif land_lease:
            notes.append("토지임대부 주택은 분양가에 땅값이 빠져 있고 토지 임대료를 따로 내므로 일반 매매 시세와 비교하지 않았습니다.")
        elif not codes:
            notes.append("주소에서 시군구를 찾지 못해 시세를 비교하지 못했습니다.")
        elif any(c in trade_err for c in codes):
            notes.append("실거래가 조회에 실패해 시세를 비교하지 못했습니다.")
        elif not trades:
            notes.append(f"최근 {len(months)}개월 실거래가 0건입니다. 지역코드({', '.join(codes)})가 바뀌었을 수 있습니다.")

        types = []
        for m in mdls:
            area = exclusive_area(m.get("HOUSE_TY"))
            price = _to_int(str(m.get("LTTOT_TOP_AMOUNT") or ""))
            units = int(m.get("SUPLY_HSHLDCO") or 0) + int(m.get("SPSPLY_HSHLDCO") or 0)
            try:
                supply_area = float(m.get("SUPLY_AR") or 0) or None
            except ValueError:
                supply_area = None
            t = {"type": (m.get("HOUSE_TY") or "").strip(), "area": area, "supply_area": supply_area,
                 "units": units, "price": price, "ref": None, "refs": [], "gap": None, "price_score": None}
            if area and price and trades and not skip:
                t.update(compare_type(area, price, trades, dong, today.year))
            types.append(t)
        types.sort(key=lambda t: (t["area"] or 0, t["type"]))

        scored = [t for t in types if t["price_score"] is not None]
        supply = int(row.get("TOT_SUPLY_HSHLDCO") or 0)
        reg = (10 if _yes(row, "PARCPRC_ULS_AT") else 0) + (
            5 if any(_yes(row, f) for f in ("PUBLIC_HOUSE_EARTH_AT", "LRSCL_BLDLND_AT",
                                            "NPLN_PRVOPR_PUBLIC_HOUSE_AT")) else 0)
        scale = 15 if supply >= 1000 else 11 if supply >= 500 else 7 if supply >= 300 else 3
        if scored:
            w = [max(1, t["units"]) for t in scored]
            price_score = round(sum(t["price_score"] * x for t, x in zip(scored, w)) / sum(w), 1)
            gap = round(sum(t["gap"] * x for t, x in zip(scored, w)) / sum(w), 4)
            total = round(price_score + reg + scale)
            grade, label = next((g, l) for cut, g, l in GRADES if total >= cut)
            if len(scored) < len(types):
                notes.append(f"주택형 {len(types)}개 중 {len(scored)}개만 믿을 만한 비교 거래가 있어 그 기준으로 계산했습니다.")
            if any(t["ref"]["basis"] != "신축" for t in scored):
                notes.append("신축 거래가 부족해 오래된 아파트까지 포함해 비교한 주택형이 있습니다. 실제보다 비싸게 보일 수 있습니다.")
        else:
            price_score = gap = total = None
            grade, label = "-", "판단 불가"
            if trades and not skip and types:
                notes.append("비슷한 면적의 최근 거래가 부족하거나 비교 대상이 맞지 않아 판단하지 못했습니다.")
            if not types:
                notes.append("주택형별 분양가 정보가 아직 없습니다.")
        if any(t.get("suspect") for t in types):
            notes.append("분양가와 비교 시세가 너무 크게 벌어진 주택형은 비교 대상이 맞지 않는 것으로 보고 점수에서 뺐습니다.")

        tags = []
        if row.get("HOUSE_DTL_SECD_NM"):
            tags.append(row["HOUSE_DTL_SECD_NM"])
        if row.get("HOUSE_SECD_NM") and row.get("HOUSE_SECD") not in ("01", None):
            tags.append(row["HOUSE_SECD_NM"])
        for field, text in (("PARCPRC_ULS_AT", "분양가상한제"), ("PUBLIC_HOUSE_EARTH_AT", "공공주택지구"),
                            ("LRSCL_BLDLND_AT", "대규모 택지"), ("IMPRMN_BSNS_AT", "정비사업"),
                            ("SPECLT_RDN_EARTH_AT", "투기과열지구")):
            if _yes(row, field):
                tags.append(text)
        if is_rent:
            tags.append("임대")
        if land_lease:
            tags.append("토지임대부")

        out.append({
            "id": str(row.get("HOUSE_MANAGE_NO")),
            "name": (row.get("HOUSE_NM") or "").strip(),
            "region": row.get("SUBSCRPT_AREA_CODE_NM") or sido,
            "sigungu": sigungu, "dong": dong, "lawd": codes,
            "address": row.get("HSSPLY_ADRES"),
            "supply": supply,
            "builder": row.get("CNSTRCT_ENTRPS_NM"),
            "announce": row.get("RCRIT_PBLANC_DE"),
            "apply_start": row.get("RCEPT_BGNDE"), "apply_end": row.get("RCEPT_ENDDE"),
            "special_start": row.get("SPSPLY_RCEPT_BGNDE"),
            "rank1_start": row.get("GNRL_RNK1_CRSPAREA_RCPTDE"),
            "winner": row.get("PRZWNER_PRESNATN_DE"),
            "move_in": row.get("MVN_PREARNGE_YM"),
            "url": row.get("PBLANC_URL"), "homepage": row.get("HMPG_ADRES"),
            "status": _status(row, today),
            "tags": tags,
            "score": total, "grade": grade, "grade_label": label, "gap": gap,
            "breakdown": {"price": price_score, "regulation": reg, "scale": scale},
            "types": types, "notes": notes,
        })

    out.sort(key=lambda x: (x["score"] is None, -(x["score"] or 0)))
    return {
        "generated": dt.datetime.now().strftime("%Y-%m-%d %H:%M"),
        "today": today.isoformat(),
        "mode": source.name,
        "regions": regions,
        "months": [months[-1], months[0]],
        "criteria": {"price_max": PRICE_MAX, "gap_floor": GAP_FLOOR, "gap_ceil": GAP_CEIL,
                     "area_band": AREA_BAND, "new_build_years": NEW_BUILD_YEARS,
                     "grades": [{"min": c, "grade": g, "label": l} for c, g, l in GRADES]},
        "listings": out,
        "warnings": warnings,
    }


# ── 공공임대(행복주택) 분석 ─────────────────────────────────────────────
RENT_MAX = 80           # 임대료 메리트 만점
RENT_GAP_CEIL = 0.50    # 주변 시세보다 50% 싸면 만점, 같거나 비싸면 0점
RENTAL_GRADES = [(70, "A", "임대료 메리트 큼"), (55, "B", "메리트 있음"), (40, "C", "보통"),
                 (25, "D", "메리트 낮음"), (-1, "E", "메리트 없음")]
LH_SPL_FALLBACK = {"10": "063", "07": "062", "11": "062"}   # 행복주택 / 국민임대 / 장기전세
NOTICE_ONLY = {"매입임대", "전세임대"}     # 단지·임대조건이 API 로 제공되지 않아 일정과 물량만 보여주는 유형
INCOME_LABELS = {"none": "소득·자산 안 봄", "relaxed": "자격 완화", "standard": None}


def income_rule(title):
    """공고 제목의 문구로 소득·자산 요건을 추정한다. (API 에 소득 기준 항목은 없다)

    none: 소득·자산을 보지 않음 / relaxed: 요건 완화 모집 / standard: 별도 표시 없음(기본 요건 적용)
    """
    t = re.sub(r"\s", "", title or "")
    if "든든전세" in t or re.search(r"(소득|자산)[^)\]]{0,12}(배제|무관|미적용)", t):
        return "none"
    if re.search(r"자격완화|소득완화|기준완화|요건완화|완화모집|(소득|자산)[^)\]]{0,12}완화", t):
        return "relaxed"
    return "standard"


def income_of(source, title, pan, url):
    """공고의 소득·자산 요건 → (분류, 화면 표시, 근거 종류, 근거 문장들).

    LH 공고는 공고문 본문을 읽어 분류하고, 읽지 못하거나 다른 기관 공고면 제목으로 추정한다.
    """
    result = None
    if pan and url and hasattr(source, "fetch_notice_income"):
        try:
            result = source.fetch_notice_income(pan, url)
        except Exception:
            result = None
    by_title = income_rule(title)
    if not result:
        return by_title, INCOME_LABELS[by_title], "제목", []
    by_doc = lh_notice.overall(result)
    rank = {"standard": 0, "relaxed": 1, "none": 2}
    if rank[by_title] > rank[by_doc]:
        # 공고문에는 문구가 없지만 제목이 더 분명한 경우 (예: 든든전세는 상품 자체가 소득·자산을 보지 않는다)
        return by_title, INCOME_LABELS[by_title], "제목", ["공고문에는 배제·완화 문구가 따로 없어 제목의 표현을 따랐습니다."]
    return by_doc, lh_notice.label(result), "공고문", result.get("evidence") or []


def _pan_of(row):
    q = urllib.parse.parse_qs(urllib.parse.urlparse(row.get("url") or "").query)
    return (q.get("panId") or [None])[0], (q.get("aisTpCd") or [None])[0]


def _status_of(begin, end, today):
    t = today.isoformat()
    if not begin:
        return "일정미정"
    if t < begin:
        return "접수예정"
    return "접수마감" if end and t > end else "접수중"


def monthly_equiv(deposit, monthly, rate):
    """보증금(만원)과 월세(만원)를 전월세전환율로 합친 환산 월세(만원)."""
    return monthly + deposit * rate / 12


def market_rent(area, rents, rate):
    """비슷한 면적 아파트의 최근 전월세 계약으로 추정한 환산 월세(만원)."""
    for mult in (1, 2):
        band = max(5.0, area * AREA_BAND) * mult
        pool = [t for t in rents if abs(t["area"] - area) <= band]
        if len(pool) >= MIN_SAMPLES:
            per = statistics.median(monthly_equiv(t["deposit"], t["monthly"], rate) / t["area"] for t in pool)
            return {"n": len(pool), "monthly": round(per * area, 1), "wide": mult > 1}
    return None


def _ymd(text):
    text = re.sub(r"[^0-9]", "", str(text or ""))
    return f"{text[:4]}-{text[4:6]}-{text[6:8]}" if len(text) == 8 else None


def _norm_name(name):
    name = re.sub(r"\(.*?\)", "", name or "")
    return re.sub(r"(행복주택|통합공공임대|국민임대주택|국민임대|영구임대주택|영구임대|장기전세|아파트|\s)", "", name)


def _common_len(a, b):
    """두 문자열이 공유하는 가장 긴 연속 구간의 길이."""
    best = 0
    for i in range(len(a)):
        for j in range(i + 1 + best, len(a) + 1):
            if a[i:j] in b:
                best = j - i
            else:
                break
    return best


def match_complexes(names, lh_names):
    """마이홈 단지명과 LH 공급정보의 단지명을 짝짓는다. {마이홈 단지명: LH 단지명}"""
    pairs, left = {}, list(dict.fromkeys(lh_names))
    scored = sorted(((_common_len(_norm_name(a), _norm_name(b)), a, b) for a in names for b in left),
                    key=lambda x: -x[0])
    for score, a, b in scored:
        if score >= 2 and a not in pairs and b in left:
            pairs[a] = b
            left.remove(b)
    rest = [a for a in names if a not in pairs]
    if len(rest) == 1 and len(left) == 1:     # 하나씩만 남으면 서로 짝으로 본다
        pairs[rest[0]] = left[0]
    return pairs


def analyze_rentals(source, config, today=None, refresh=False):
    """행복주택 등 공공임대 모집공고를 모아 주변 전월세 시세와 비교한다."""
    today = today or dt.date.today()
    regions = [r for r in (config.get("regions") or ["서울", "경기", "인천"]) if r in BRTC_CODES]
    wanted = config.get("rental_types") or ["행복주택", "통합공공임대", "국민임대", "영구임대", "장기전세", "매입임대", "전세임대"]
    rate = float(config.get("rent_conversion_rate", 0.05))
    months = recent_months(today, int(config.get("trade_months", 6)))
    warnings = []

    rows = []
    for region in regions:
        for r in source.fetch_rental_notices(region, refresh):
            if r.get("suplyTyNm") in wanted:
                rows.append(dict(r, _region=region))
    replaced = {str(r.get("beforePblancId")) for r in rows if r.get("beforePblancId")}
    rows = [r for r in rows if str(r.get("pblancId")) not in replaced]   # 정정공고가 있으면 원 공고는 뺀다
    groups = {}                                  # 매입임대·전세임대는 공고 단위로 묶는다
    for r in rows:
        if r.get("suplyTyNm") in NOTICE_ONLY:
            groups.setdefault(str(r.get("pblancId")), []).append(r)
    rows = [r for r in rows if r.get("suplyTyNm") not in NOTICE_ONLY]

    # LH 공고는 공급정보 API 에서 주택형별 전용면적을 가져온다
    by_pan = {}
    for r in rows:
        r["_pan"], r["_ais"] = _pan_of(r)
        if r["_pan"]:
            by_pan.setdefault(r["_pan"], []).append(r)
    lh_index = {}
    if by_pan or groups:
        try:
            lh_index = source.fetch_lh_index(today, refresh)
        except ApiError as e:
            warnings.append(f"LH 공고 목록 조회 실패 — {e}")
    for pan, group in by_pan.items():
        codes = lh_index.get(pan)
        if not codes and group[0]["_ais"] in LH_SPL_FALLBACK:
            codes = {"SPL_INF_TP_CD": LH_SPL_FALLBACK[group[0]["_ais"]], "CCR_CNNT_SYS_DS_CD": "03",
                     "UPP_AIS_TP_CD": "06", "AIS_TP_CD": group[0]["_ais"]}
        if not codes:
            continue
        try:
            supply = source.fetch_lh_supply(pan, codes, refresh)
        except ApiError as e:
            warnings.append(f"LH 공급정보 조회 실패 ({group[0].get('pblancNm')}) — {e}")
            continue
        names = [g.get("hsmpNm") or "" for g in group]
        pairs = match_complexes(names, [s.get("SBD_LGO_NM") or "" for s in supply])
        for g in group:
            target = pairs.get(g.get("hsmpNm") or "")
            g["_types"] = [s for s in supply if target and s.get("SBD_LGO_NM") == target]

    # 전월세 실거래가
    need = sorted({(str(r.get("pnu") or "")[:5], ym) for r in rows for ym in months
                   if re.fullmatch(r"\d{5}", str(r.get("pnu") or "")[:5])})
    rent_err, rent_map = {}, {}

    def get_rents(job):
        code, ym = job
        if code in rent_err:
            return []
        try:
            return source.fetch_rents(code, ym, recent=ym in months[:2])
        except ApiError as e:
            rent_err[code] = str(e)
            return []
    with ThreadPoolExecutor(max_workers=TRADE_WORKERS) as pool:
        for job, res in zip(need, pool.map(get_rents, need)):
            rent_map.setdefault(job[0], []).extend(res)
    for code in rent_err:
        rent_map.pop(code, None)
    reasons = {}
    for code, msg in rent_err.items():
        reasons.setdefault(msg, []).append(code)
    for msg, codes_ in reasons.items():
        warnings.append(f"전월세 실거래가 조회 실패 (지역코드 {', '.join(sorted(codes_))}) — {msg} "
                        f"해당 지역은 시세 비교에서 빠졌습니다.")

    out = []
    for r in rows:
        notes = []
        code = str(r.get("pnu") or "")[:5]
        rents = rent_map.get(code, [])
        deposit = (r.get("rentGtn") or 0) / 10000            # 원 → 만원
        rent = (r.get("mtRntchrg") or 0) / 10000
        own = round(monthly_equiv(deposit, rent, rate), 1) if (deposit or rent) else None

        types, seen = [], set()
        for s in r.get("_types") or []:
            try:
                area = float(s.get("DDO_AR"))
            except (TypeError, ValueError):
                continue
            name = " ".join(str(s.get("HTY_NNA") or "").split())
            if (name, area) in seen:
                continue
            seen.add((name, area))
            t = {"name": name, "area": area, "units_now": _to_int(str(s.get("NOW_HSH_CNT") or "")),
                 "units_total": _to_int(str(s.get("HSH_CNT") or "")),
                 "market": market_rent(area, rents, rate) if rents else None, "own": None}
            dep_t, rent_t = _to_int(str(s.get("LS_GMY") or "")), _to_int(str(s.get("RFE") or ""))
            if dep_t:   # LH 가 주택형별 임대조건을 숫자로 준 경우
                t["own"] = {"deposit": dep_t / 10000, "rent": (rent_t or 0) / 10000,
                            "monthly": round(monthly_equiv(dep_t / 10000, (rent_t or 0) / 10000, rate), 1)}
            types.append(t)
        types.sort(key=lambda t: (t["area"], t["name"]))

        # 대표 임대조건이 어느 주택형 것인지 알 수 없으므로, 가장 작은 주택형의 시세와 비교한다(보수적)
        gap = basis = None
        with_market = [t for t in types if t["market"]]
        if own is None:
            notes.append("임대보증금·월임대료 정보가 없어 판단하지 못했습니다.")
        elif not types:
            notes.append("주택형별 전용면적 정보가 없어 시세와 비교하지 못했습니다. 공고문을 확인하세요.")
        elif code in rent_err:
            notes.append("전월세 실거래가 조회에 실패해 시세를 비교하지 못했습니다.")
        elif not with_market:
            notes.append(f"최근 {len(months)}개월 동안 비슷한 면적의 아파트 전월세 계약이 부족해 판단하지 못했습니다.")
        else:
            basis = with_market[0]
            gap = (basis["market"]["monthly"] - own) / basis["market"]["monthly"]
            if gap > 0.9 or gap < -1.0:
                notes.append("대표 임대조건과 비교 시세가 너무 크게 벌어져 비교 대상이 맞지 않는 것으로 보고 판단하지 않았습니다.")
                gap = None
        supply_now = r.get("sumSuplyCo") or 0
        supply_pts = 20 if supply_now >= 200 else 15 if supply_now >= 100 else 10 if supply_now >= 30 else 5
        if gap is not None:
            rent_pts = round(RENT_MAX * min(1.0, max(0.0, gap / RENT_GAP_CEIL)), 1)
            total = round(rent_pts + supply_pts)
            grade, label = next((g, l) for cut, g, l in RENTAL_GRADES if total >= cut)
            if len({t["area"] for t in types}) > 1:
                notes.append("대표 임대조건이 어느 주택형 기준인지는 제공되지 않습니다. 가장 작은 주택형의 주변 시세와 "
                             "비교했으므로, 실제로는 이보다 더 저렴할 수 있습니다.")
            if basis["market"]["wide"] or basis["market"]["n"] < 20:
                notes.append("비슷한 면적의 전월세 계약이 적어 비교 신뢰도가 낮습니다.")
        else:
            rent_pts = total = None
            grade, label = "-", "판단 불가"

        begin, end = _ymd(r.get("beginDe")), _ymd(r.get("endDe"))
        t_iso = today.isoformat()
        status = _status_of(begin, end, today)
        tags = [x for x in (r.get("suplyTyNm"), r.get("suplyInsttNm"), r.get("houseTyNm")) if x]
        if r.get("sttusNm") == "정정공고":
            tags.append("정정공고")
        income, income_label, income_basis, income_evidence = income_of(
            source, r.get("pblancNm"), r.get("_pan"), r.get("url"))
        out.append({
            "id": f"{r.get('pblancId')}-{r.get('houseSn')}",
            "name": (r.get("hsmpNm") or r.get("pblancNm") or "").strip(),
            "notice": (r.get("pblancNm") or "").strip(),
            "type": r.get("suplyTyNm"), "kind": "complex",
            "notice_id": str(r.get("pblancId")), "pan": r.get("_pan"), "provider": r.get("suplyInsttNm"),
            "income": income, "income_label": income_label,
            "income_basis": income_basis, "income_evidence": income_evidence,
            "region": r["_region"], "regions": [r["_region"]], "sigungu": r.get("signguNm"), "lawd": code,
            "address": (r.get("fullAdres") or "").strip(),
            "supply": supply_now, "households": _to_int(str(r.get("totHshldCo") or "")),
            "deposit": round(deposit), "rent": round(rent, 1), "monthly": own,
            "announce": _ymd(r.get("rcritPblancDe")), "apply_start": begin, "apply_end": end,
            "winner": _ymd(r.get("przwnerPresnatnDe")),
            "url": r.get("url"), "myhome_url": r.get("pcUrl"),
            "status": status, "tags": tags,
            "score": total, "grade": grade, "grade_label": label,
            "gap": round(gap, 4) if gap is not None else None,
            "basis": {"name": basis["name"], "area": basis["area"]} if basis and gap is not None else None,
            "breakdown": {"rent": rent_pts, "supply": supply_pts},
            "types": types, "notes": notes,
        })

    # 매입임대·전세임대: 공고 한 건을 카드 하나로, 지역별 모집 호수와 주택 목록을 붙인다
    for pid, group in groups.items():
        first = group[0]
        kind = first.get("suplyTyNm")
        pan, _ais = _pan_of(first)
        houses = []
        if pan and pan in lh_index:
            try:
                for s in source.fetch_lh_supply(pan, lh_index[pan], refresh):
                    name = (s.get("DNG_HS_ADR") or s.get("SBD_LGO_ADR") or "").strip()
                    if name:
                        houses.append({"name": name, "area": (s.get("SGG_NM") or s.get("CNP_NM") or "").strip(),
                                       "units": _to_int(str(s.get("LTR_SPL_RMNO") or "")),
                                       "people": _to_int(str(s.get("QUP_CNT") or "")),
                                       "note": (s.get("HTY_DS_NM") or "").strip()})
            except ApiError as e:
                warnings.append(f"LH 공급정보 조회 실패 ({first.get('pblancNm')}) — {e}")
        areas = {}
        for g in group:
            label = f"{g['_region']} {g.get('signguNm') or ''}".strip()
            areas[label] = areas.get(label, 0) + (g.get("sumSuplyCo") or 0)
        areas = [{"name": k, "units": v} for k, v in sorted(areas.items(), key=lambda kv: -kv[1])]
        supply = sum(a["units"] for a in areas) or _to_int(str(first.get("suplyHoCo") or "").split("호")[0]) or 0
        begin, end = _ymd(first.get("beginDe")), _ymd(first.get("endDe"))
        income, income_label, income_basis, income_evidence = income_of(
            source, first.get("pblancNm"), pan, first.get("url"))
        reg_list = sorted({g["_region"] for g in group}, key=regions.index)
        named = [a["name"] for a in areas if " " in a["name"]]
        if kind == "전세임대":
            note = "전세임대는 입주자가 직접 고른 집의 전세금을 지원받는 방식이라 비교할 단지가 없습니다. 일정과 물량만 보여줍니다."
        else:
            note = "매입임대는 주택마다 임대조건이 다르고 API 로 제공되지 않아 시세와 비교하지 못합니다. 일정과 물량만 보여줍니다."
        tags = [x for x in (kind, first.get("suplyInsttNm")) if x]
        if first.get("sttusNm") == "정정공고":
            tags.append("정정공고")
        out.append({
            "id": f"notice-{pid}", "name": (first.get("pblancNm") or "").strip(), "notice": "",
            "type": kind, "kind": "notice", "notice_id": pid, "pan": pan,
            "provider": first.get("suplyInsttNm"), "income_basis": income_basis,
            "income_evidence": income_evidence, "income": income, "income_label": income_label,
            "region": reg_list[0], "regions": reg_list, "sigungu": None, "lawd": None,
            "address": (", ".join(named[:6]) + (f" 외 {len(named) - 6}곳" if len(named) > 6 else ""))
                       if named else "·".join(reg_list) + " 전역",
            "supply": supply, "households": None, "deposit": None, "rent": None, "monthly": None,
            "announce": _ymd(first.get("rcritPblancDe")), "apply_start": begin, "apply_end": end,
            "winner": _ymd(first.get("przwnerPresnatnDe")),
            "url": first.get("url"), "myhome_url": first.get("pcUrl"),
            "status": _status_of(begin, end, today), "tags": tags,
            "score": None, "grade": "-", "grade_label": "시세 비교 없음", "gap": None, "basis": None,
            "breakdown": {"rent": None, "supply": None},
            "types": [], "areas": areas, "houses": houses, "notes": [note],
        })

    out.sort(key=lambda x: (x["score"] is None, x["kind"] == "notice", -(x["score"] or 0)))
    return {
        "generated": dt.datetime.now().strftime("%Y-%m-%d %H:%M"),
        "today": today.isoformat(), "mode": source.name, "regions": regions,
        "months": [months[-1], months[0]], "types": wanted,
        "criteria": {"rent_max": RENT_MAX, "gap_ceil": RENT_GAP_CEIL, "rate": rate,
                     "grades": [{"min": c, "grade": g, "label": l} for c, g, l in RENTAL_GRADES]},
        "listings": out, "warnings": warnings,
    }
