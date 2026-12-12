# -*- coding: utf-8 -*-
"""웹에 올릴 정적 사이트를 만든다.

  python build_site.py            실제 데이터로 site/ 폴더 생성 (API 키 필요)
  python build_site.py --sample   샘플 데이터로 생성 (화면 점검용)

site/index.html 과 site/data/*.json 이 만들어지고, 이 폴더를 그대로 웹에 올리면 된다.
API 키는 결과물에 들어가지 않는다. GitHub Actions 가 이 스크립트를 정해진 시간마다 실행한다.
"""
import argparse
import json
import os
import shutil
import sys

import analyzer
import notify
import server
from sample_data import SampleSource

ROOT = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(ROOT, "site")


def fail(message):
    """실패 이유를 출력한다. GitHub Actions 에서는 실행 결과 화면에 바로 보이도록 표시한다."""
    print(message)
    if os.environ.get("GITHUB_ACTIONS"):
        print("::error::" + " ".join(str(message).split()))
    return 1


def report_notice_reading(source):
    """공고문 본문을 얼마나 읽었는지 알린다. 전부 실패하면(예: 접속 차단) 실행 결과 화면에 경고를 남긴다."""
    stats = getattr(source, "notice_stats", None)
    if not stats:
        return
    reasons = ", ".join(sorted(stats["실패 사유"])) or "-"
    print(f"[공고문] 새로 읽음 {stats['새로 읽음']}건, 읽지 못함 {stats['실패']}건 (사유: {reasons})")
    if stats["실패"] and os.environ.get("GITHUB_ACTIONS"):
        print(f"::warning::공고문 {stats['실패']}건을 읽지 못해 제목으로 분류했습니다. 사유: {reasons}")


def main():
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser(description="정적 사이트 생성")
    ap.add_argument("--sample", action="store_true", help="샘플 데이터로 생성")
    ap.add_argument("--hello", action="store_true", help="텔레그램 연결 확인 메시지도 보낸다")
    args = ap.parse_args()

    cfg = server.load_config()
    if args.sample:
        source = SampleSource()
    elif cfg["service_key"]:
        source = analyzer.ApiSource(cfg["service_key"], os.path.join(ROOT, "cache"))
    else:
        return fail("API 키가 없습니다. 저장소 Settings → Secrets and variables → Actions 에 "
                    "BUDONGSAN_SERVICE_KEY 라는 이름으로 공공데이터포털 인증키를 등록하세요. "
                    "(내 PC 에서는 config.json 의 service_key)")

    results = {}
    for name, run in (("listings", analyzer.analyze), ("rentals", analyzer.analyze_rentals)):
        try:
            results[name] = run(source, cfg)
        except analyzer.ApiError as e:
            # 실패하면 사이트를 덮어쓰지 않도록 여기서 멈춘다 (이전에 올린 내용이 그대로 남는다)
            return fail(f"[실패] {name} 분석 — {e}")
        data = results[name]
        print(f"[완료] {name}: {len(data['listings'])}건, 경고 {len(data['warnings'])}건")
        for w in data["warnings"]:
            print("   경고:", w)

    shutil.rmtree(OUT, ignore_errors=True)
    os.makedirs(os.path.join(OUT, "data"))
    for name, data in results.items():
        with open(os.path.join(OUT, "data", f"{name}.json"), "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, separators=(",", ":"))

    with open(os.path.join(ROOT, "static", "index.html"), encoding="utf-8") as f:
        html = f.read()
    marker = "<script>"
    if marker not in html:
        print("static/index.html 에서 <script> 위치를 찾지 못했습니다.")
        return 1
    # 정적 모드 표시 + 검색엔진 수집 제외
    html = html.replace(marker, "<script>window.STATIC_SITE = true;</script>\n" + marker, 1)
    html = html.replace("<title>", '<meta name="robots" content="noindex, nofollow">\n<title>', 1)
    with open(os.path.join(OUT, "index.html"), "w", encoding="utf-8") as f:
        f.write(html)
    open(os.path.join(OUT, ".nojekyll"), "w").close()
    print(f"site 폴더 생성 완료: {OUT}")

    # 조건에 맞는 새 공공임대 공고를 텔레그램으로 알린다. 알림이 실패해도 사이트 갱신은 그대로 진행한다.
    if not args.sample:
        try:
            notify.run(source, cfg, results["rentals"], hello=args.hello)
        except Exception as e:
            print(f"[알림] 전송 실패 — {e}")
            if os.environ.get("GITHUB_ACTIONS"):
                print("::warning::텔레그램 알림 전송 실패 — " + " ".join(str(e).split()))
    report_notice_reading(source)
    return 0


if __name__ == "__main__":
    try:
        code = main()
    except Exception as e:      # 예상하지 못한 오류도 이유가 보이게 한다
        code = fail(f"예상하지 못한 오류: {type(e).__name__}: {e}")
    sys.exit(code)
