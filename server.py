# -*- coding: utf-8 -*-
"""청약 분석 대시보드 서버.

  python server.py            대시보드 실행 (키가 없으면 샘플 데이터로 실행)
  python server.py --sample   키가 있어도 샘플 데이터로 실행
  python server.py --check    API 키와 활용신청 상태 점검
"""
import argparse
import datetime as dt
import json
import os
import sys
import threading
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import analyzer
from sample_data import SampleSource

ROOT = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(ROOT, "config.json")
DEFAULTS = {"service_key": "", "regions": ["서울", "경기", "인천"], "lookback_days": 60,
            "trade_months": 6, "port": 8765, "lawd_overrides": {},
            "rental_types": ["행복주택", "통합공공임대", "국민임대", "영구임대", "장기전세", "매입임대", "전세임대"],
            "rent_conversion_rate": 0.05,
            # 텔레그램 알림 조건: 지역, 소득조건 분류(none=소득·자산 안 봄, relaxed=자격 완화), 공급유형(비우면 전체)
            "alert": {"regions": ["경기"], "income": ["none", "relaxed"], "types": []},
            "site_url": "https://gwakgwak-source.github.io/budongsan-dashboard/"}


def load_config():
    cfg = dict(DEFAULTS)
    if os.path.exists(CONFIG_PATH):
        with open(CONFIG_PATH, encoding="utf-8-sig") as f:
            cfg.update(json.load(f))
    cfg["service_key"] = (os.environ.get("CHEONGYAK_SERVICE_KEY") or cfg.get("service_key") or "").strip()
    return cfg


def make_source(cfg, force_sample=False):
    if force_sample or not cfg["service_key"]:
        return SampleSource()
    return analyzer.ApiSource(cfg["service_key"], os.path.join(ROOT, "cache"))


class State:
    """분석 결과를 종류별(분양 / 임대)로 30분 동안 기억한다."""
    KINDS = {"sale": analyzer.analyze, "rent": analyzer.analyze_rentals}

    def __init__(self, force_sample):
        self.force_sample = force_sample
        self.locks = {k: threading.Lock() for k in self.KINDS}
        self.results = {}

    def get(self, kind, refresh):
        with self.locks[kind]:
            hit = self.results.get(kind)
            fresh = hit and (dt.datetime.now() - hit[1]).total_seconds() < 1800
            if refresh or not fresh:
                cfg = load_config()
                source = make_source(cfg, self.force_sample)
                hit = (self.KINDS[kind](source, cfg, refresh=refresh), dt.datetime.now())
                self.results[kind] = hit
            return hit[0]


class Handler(BaseHTTPRequestHandler):
    state = None

    def _send(self, code, body, ctype):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        url = urlparse(self.path)
        if url.path in ("/", "/index.html"):
            with open(os.path.join(ROOT, "static", "index.html"), "rb") as f:
                self._send(200, f.read(), "text/html; charset=utf-8")
        elif url.path in ("/api/listings", "/api/rentals"):
            refresh = parse_qs(url.query).get("refresh", ["0"])[0] == "1"
            kind = "sale" if url.path == "/api/listings" else "rent"
            try:
                body, code = self.state.get(kind, refresh), 200
            except analyzer.ApiError as e:
                body, code = {"error": str(e)}, 502
            except Exception as e:  # 화면에 원인을 보여주기 위해 잡는다
                body, code = {"error": f"내부 오류: {type(e).__name__}: {e}"}, 500
            self._send(code, json.dumps(body, ensure_ascii=False).encode("utf-8"),
                       "application/json; charset=utf-8")
        else:
            self._send(404, b"not found", "text/plain")

    def log_message(self, fmt, *args):
        pass


def check(cfg):
    """키와 두 API 활용신청 상태를 한 번씩 호출해 확인한다."""
    if not cfg["service_key"]:
        print("config.json 의 service_key 가 비어 있습니다. README.md 의 발급 안내를 따라 주세요.")
        return 1
    src = analyzer.ApiSource(cfg["service_key"], os.path.join(ROOT, "cache"))
    today, ok = dt.date.today(), True
    since = (today - dt.timedelta(days=60)).isoformat()
    try:
        rows = src.fetch_listings("서울", since, refresh=True)
        print(f"[정상] 청약홈 분양정보 API — 서울 최근 60일 공고 {len(rows)}건")
        if rows:
            print("        예:", rows[0].get("HOUSE_NM"), "/", rows[0].get("HSSPLY_ADRES"))
    except analyzer.ApiError as e:
        ok = False
        print("[실패] 청약홈 분양정보 API —", e)
    try:
        ym = analyzer.recent_months(today, 2)[1]
        trades = src.fetch_trades("11680", ym, recent=True)
        print(f"[정상] 아파트 매매 실거래가 API — 서울 강남구 {ym} 거래 {len(trades)}건")
        if trades:
            print("        예:", trades[0]["apt"], trades[0]["area"], "㎡", trades[0]["price"], "만원")
        else:
            print("        (0건이면 응답 형식이 바뀌었을 수 있습니다. 알려 주세요.)")
    except analyzer.ApiError as e:
        ok = False
        print("[실패] 아파트 매매 실거래가 API —", e)
    # 공공임대 탭에서 쓰는 API
    probes = [
        ("마이홈 공공임대 모집공고 API", lambda: f"서울 공고 {len(src.fetch_rental_notices('서울', refresh=True))}건"),
        ("아파트 전월세 실거래가 API", lambda: f"서울 강남구 {ym} 계약 {len(src.fetch_rents('11680', ym))}건"),
        ("LH 분양임대공고문 API", lambda: f"최근 임대 공고 {len(src.fetch_lh_index(today, refresh=True))}건"),
    ]
    for label, run in probes:
        try:
            print(f"[정상] {label} — {run()}")
        except analyzer.ApiError as e:
            ok = False
            print(f"[실패] {label} —", e)
    print("        (LH 공급정보 API 는 공공임대 탭을 열 때 함께 확인됩니다.)")
    return 0 if ok else 1


def main():
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser(description="청약 분석 대시보드")
    ap.add_argument("--sample", action="store_true", help="샘플 데이터로 실행")
    ap.add_argument("--check", action="store_true", help="API 키 점검")
    ap.add_argument("--no-browser", action="store_true", help="브라우저를 자동으로 열지 않음")
    ap.add_argument("--port", type=int)
    args = ap.parse_args()
    cfg = load_config()
    if args.check:
        sys.exit(check(cfg))

    port = args.port or int(cfg.get("port", 8765))
    Handler.state = State(args.sample)
    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    url = f"http://localhost:{port}"
    mode = "샘플 데이터" if (args.sample or not cfg["service_key"]) else "실제 데이터"
    print(f"청약 분석 대시보드 실행 중 ({mode}): {url}")
    print("끝내려면 이 창에서 Ctrl+C 를 누르세요.")
    if not args.no_browser:
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n종료합니다.")


if __name__ == "__main__":
    main()
