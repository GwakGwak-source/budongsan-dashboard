# -*- coding: utf-8 -*-
"""조건에 맞는 공공임대 공고가 새로 올라오면 텔레그램으로 알린다.

  python notify.py --dry-run     보내지 않고, 지금 조건에 맞는 공고와 메시지 내용만 출력
  python notify.py --history     최근 150일 LH 공고 중 조건에 맞았던 것 출력 (조건 점검용)
  python notify.py --find-chat   봇에게 메시지를 보낸 대화의 chat id 찾기

GitHub Actions 에서는 build_site.py 가 이 모듈을 불러 쓴다.
봇 토큰과 chat id 는 환경변수 TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID 로 받는다 (저장소 Secrets).
한 번 알린 공고는 cache/notified.json 에 적어 두고 다시 알리지 않는다.
"""
import argparse
import datetime as dt
import getpass
import html
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request

import analyzer

ROOT = os.path.dirname(os.path.abspath(__file__))
STATE_PATH = os.path.join(ROOT, "cache", "notified.json")
CHAT_PATH = os.path.join(ROOT, "cache", "telegram_chat.json")
OPEN_LH = ("공고중", "접수중")          # LH 공고 상태 중 아직 신청할 수 있는 것
SKIP_TYPES = ("어린이집", "상가")        # 주택 모집이 아닌 공고
MAX_PER_RUN = 10


def _note(message):
    """GitHub Actions 실행 결과 화면에 한 줄 남긴다. (로그를 열지 않아도 알림 상태가 보이게)"""
    print("[알림]", message)
    if os.environ.get("GITHUB_ACTIONS"):
        print("::notice::텔레그램 알림 — " + " ".join(str(message).split()))


# ── 알림 대상 고르기 ─────────────────────────────────────────────────────
def _rule(cfg):
    rule = cfg.get("alert") or {}
    return (rule.get("regions") or ["경기"], rule.get("income") or ["none", "relaxed"], rule.get("types") or [])


def candidates(source, cfg, rentals, today, include_closed=False):
    """알림 조건에 맞는 공고 목록. 공고 한 건이 알림 한 건이다."""
    regions, incomes, types = _rule(cfg)
    found = {}

    # 1) 대시보드에 나오는 공고 (마이홈: LH·SH·GH·지방공사)
    for l in rentals["listings"]:
        if l["income"] not in incomes or (types and l["type"] not in types):
            continue
        if not set(l.get("regions") or [l["region"]]) & set(regions):
            continue
        if l["status"] == "접수마감" and not include_closed:
            continue
        key = l.get("pan") or f"myhome-{l.get('notice_id')}"
        a = found.setdefault(key, {
            "key": key, "title": l["notice"] or l["name"], "type": l["type"], "provider": l.get("provider"),
            "region": "·".join(r for r in (l.get("regions") or [l["region"]]) if r in regions),
            "income": l["income"], "income_label": l.get("income_label"), "basis": l.get("income_basis"),
            "evidence": l.get("income_evidence") or [],
            "apply_start": l["apply_start"], "apply_end": l["apply_end"],
            "status": l["status"], "supply": 0, "complexes": [], "url": l.get("url") or l.get("myhome_url"),
        })
        a["supply"] += l.get("supply") or 0
        if l["kind"] == "complex":
            a["complexes"].append({"name": l["name"], "grade": l["grade"], "score": l["score"], "gap": l["gap"]})

    # 2) LH 공고 목록 (마이홈에 아직 안 올라온 공고까지 잡는다)
    try:
        lh_rows = source.fetch_lh_notices(today)
    except analyzer.ApiError as e:
        print("LH 공고 목록 조회 실패 — 대시보드 공고만으로 알림을 판단합니다:", e)
        lh_rows = []
    for r in lh_rows:
        key, title, kind = r.get("PAN_ID"), r.get("PAN_NM") or "", r.get("AIS_TP_CD_NM") or ""
        if not key or key in found or any(s in kind for s in SKIP_TYPES):
            continue
        if not any(reg in (r.get("CNP_CD_NM") or "") for reg in regions):
            continue
        if r.get("PAN_SS") not in OPEN_LH and not include_closed:
            continue
        if types and kind not in types:
            continue
        income, income_label, basis, evidence = analyzer.income_of(source, title, key, r.get("DTL_URL"))
        if income not in incomes:
            continue
        found[key] = {
            "key": key, "title": title, "type": kind, "provider": "LH", "region": r.get("CNP_CD_NM"),
            "income": income, "income_label": income_label, "basis": basis, "evidence": evidence,
            "apply_start": None, "apply_end": (r.get("CLSG_DT") or "").replace(".", "-") or None,
            "posted": (r.get("PAN_NT_ST_DT") or "").replace(".", "-") or None,
            "status": r.get("PAN_SS"), "supply": 0, "complexes": [], "url": r.get("DTL_URL"),
        }
    return list(found.values())


def format_alert(a, cfg):
    """텔레그램 HTML 형식 메시지."""
    e = html.escape
    md = lambda d: d[5:].replace("-", "/") if d else "미정"
    lines = [f"<b>[공공임대 알림] {e(a.get('income_label') or '조건에 맞는 공고')}</b>", e(a["title"]),
             "유형: " + e(" · ".join(x for x in (a["type"], a["provider"], a["region"]) if x))]
    if a["apply_start"]:
        lines.append(f"접수: {md(a['apply_start'])} ~ {md(a['apply_end'])} ({e(a['status'] or '')})")
    elif a["apply_end"]:
        lines.append(f"마감: {md(a['apply_end'])} ({e(a['status'] or '')})")
    if a["supply"]:
        lines.append(f"모집: {a['supply']:,}호")
    scored = [c for c in a["complexes"] if c["score"] is not None]
    for c in scored[:5]:
        gap = f"시세보다 {abs(c['gap']) * 100:.0f}% {'낮음' if c['gap'] > 0 else '높음'}"
        lines.append(f"· {e(c['name'])}: {c['grade']} {c['score']}점, {gap}")
    links = []
    if a.get("url"):
        links.append(f'<a href="{e(a["url"], quote=True)}">공고 원문</a>')
    if cfg.get("site_url"):
        links.append(f'<a href="{e(cfg["site_url"], quote=True)}">대시보드</a>')
    if links:
        lines.append(" · ".join(links))
    if a.get("basis") == "공고문":
        if a.get("evidence"):
            lines.append("공고문에서 찾은 문구:")
            lines += ["· " + e(x if len(x) <= 110 else x[:110] + "…") for x in a["evidence"][:3]]
        lines.append("공고문 본문을 읽어 분류했습니다. 세부 조건은 공고문에서 확인하세요.")
    else:
        lines.append("공고 제목의 표현으로 분류했습니다. 공고문에서 확인하세요.")
    return "\n".join(lines)


# ── 텔레그램 ─────────────────────────────────────────────────────────────
def _telegram(token, method, params):
    """텔레그램 Bot API 호출. 오류 메시지에 토큰이 섞이지 않게 한다."""
    data = urllib.parse.urlencode(params).encode("utf-8")
    try:
        with urllib.request.urlopen(f"https://api.telegram.org/bot{token}/{method}", data=data, timeout=20) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        try:
            reason = json.loads(e.read().decode("utf-8")).get("description")
        except Exception:
            reason = None
        raise RuntimeError(f"텔레그램 오류 (HTTP {e.code}): {reason or '응답 없음'}") from None
    except Exception as e:
        raise RuntimeError(f"텔레그램 연결 실패: {type(e).__name__}") from None


def send(token, chat_id, text):
    _telegram(token, "sendMessage", {"chat_id": chat_id, "text": text, "parse_mode": "HTML",
                                     "disable_web_page_preview": "true"})


def find_chats(token):
    """봇에게 메시지를 보낸 대화 목록 [(chat id, 이름)] — 오래된 것부터. 텔레그램은 최근 24시간 것만 알려 준다."""
    chats = []
    for u in _telegram(token, "getUpdates", {}).get("result", []):
        chat = (u.get("message") or u.get("channel_post") or {}).get("chat") or {}
        if chat.get("id") is not None and chat["id"] not in [c[0] for c in chats]:
            chats.append((chat["id"], chat.get("title") or chat.get("first_name") or chat.get("username") or ""))
    return chats


def _resolve_chat(token):
    """알림을 받을 chat id 를 정한다 → (chat id, 이번에 새로 찾았는지).

    TELEGRAM_CHAT_ID 가 등록돼 있으면 그것을 쓰고, 없으면 봇에게 처음 메시지를 보낸 대화를 찾아
    cache/telegram_chat.json 에 적어 두고 계속 쓴다. (나중에 다른 사람이 봇에게 말을 걸어도 바뀌지 않는다)
    """
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if chat_id:
        return chat_id, False
    try:
        with open(CHAT_PATH, encoding="utf-8") as f:
            saved = str(json.load(f).get("chat_id") or "")
        if saved:
            return saved, False
    except Exception:
        pass
    chats = find_chats(token)
    if not chats:
        return None, False
    os.makedirs(os.path.dirname(CHAT_PATH), exist_ok=True)
    with open(CHAT_PATH, "w", encoding="utf-8") as f:
        json.dump({"chat_id": chats[0][0]}, f)
    return str(chats[0][0]), True


def _load_state():
    try:
        with open(STATE_PATH, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def _save_state(state, today):
    cutoff = (today - dt.timedelta(days=200)).isoformat()
    state = {k: v for k, v in state.items() if v >= cutoff}      # 오래된 기록은 지운다
    os.makedirs(os.path.dirname(STATE_PATH), exist_ok=True)
    with open(STATE_PATH, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=0)


def run(source, cfg, rentals, today=None, dry_run=False, hello=False):
    """새로 조건에 맞은 공고를 알린다. 보낸 건수를 돌려준다."""
    today = today or dt.date.today()
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    alerts = candidates(source, cfg, rentals, today)
    state = _load_state()
    fresh = [a for a in alerts if a["key"] not in state]
    regions, incomes, _types = _rule(cfg)
    summary = (f"조건({'·'.join(regions)} / " + ", ".join(analyzer.INCOME_LABELS[i] for i in incomes if analyzer.INCOME_LABELS.get(i))
               + f")에 맞는 진행 중 공고 {len(alerts)}건, 그중 아직 알리지 않은 공고 {len(fresh)}건")
    print("[알림]", summary)

    if dry_run:
        for a in fresh:
            print("-" * 40)
            print(format_alert(a, cfg))
        return 0
    if not token:
        _note("TELEGRAM_BOT_TOKEN 이 없어 보내지 않았습니다.")
        return 0
    chat_id, newly_found = _resolve_chat(token)
    if not chat_id:
        _note("봇 토큰은 있지만 알림을 받을 대화를 찾지 못했습니다. 텔레그램에서 봇과의 대화창을 열어 "
              "아무 메시지나 보낸 뒤 24시간 안에 다시 실행하세요. (또는 TELEGRAM_CHAT_ID 를 등록)")
        return 0
    hello = hello or newly_found      # 처음 연결됐을 때는 확인 메시지를 보낸다

    sent = 0
    if hello:       # 수동 실행 때는 연결 확인 메시지를 먼저 보낸다
        send(token, chat_id, "<b>[공공임대 알림] 연결 확인</b>\n정상적으로 연결돼 있습니다.\n" + html.escape(summary))
    for a in fresh[:MAX_PER_RUN]:
        send(token, chat_id, format_alert(a, cfg))
        state[a["key"]] = today.isoformat()
        sent += 1
    if len(fresh) > MAX_PER_RUN:
        rest = fresh[MAX_PER_RUN:]
        send(token, chat_id, f"조건에 맞는 새 공고가 {len(rest)}건 더 있습니다. 대시보드에서 확인하세요.\n"
             + html.escape(cfg.get("site_url") or ""))
        for a in rest:
            state[a["key"]] = today.isoformat()
    _save_state(state, today)
    _note(f"연결됨. 이번 실행에서 새 공고 알림 {sent}건 전송" + (", 연결 확인 메시지 전송" if hello else "")
          + f" (조건에 맞는 진행 중 공고 {len(alerts)}건)")
    return sent


# ── 직접 실행 ────────────────────────────────────────────────────────────
def main():
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    import server
    ap = argparse.ArgumentParser(description="공공임대 텔레그램 알림")
    ap.add_argument("--dry-run", action="store_true", help="보내지 않고 내용만 출력")
    ap.add_argument("--history", action="store_true", help="최근 150일 LH 공고 중 조건에 맞았던 것 출력")
    ap.add_argument("--find-chat", action="store_true", help="chat id 찾기")
    args = ap.parse_args()

    if args.find_chat:
        token = os.environ.get("TELEGRAM_BOT_TOKEN") or getpass.getpass("봇 토큰을 붙여 넣고 Enter (화면에 표시되지 않습니다): ")
        try:
            chats = find_chats(token.strip())
        except RuntimeError as e:
            print(e)
            return 1
        if not chats:
            print("대화를 찾지 못했습니다. 텔레그램에서 봇에게 아무 메시지나 먼저 보낸 뒤 다시 실행하세요.")
            return 1
        for cid, name in chats:
            print(f"chat id: {cid}  ({name})")
        return 0

    cfg = server.load_config()
    if not cfg["service_key"]:
        print("API 키가 없습니다. config.json 의 service_key 를 설정하세요.")
        return 1
    source = analyzer.ApiSource(cfg["service_key"], os.path.join(ROOT, "cache"))
    today = dt.date.today()
    rentals = analyzer.analyze_rentals(source, cfg)
    if args.history:
        rows = candidates(source, cfg, rentals, today, include_closed=True)
        print(f"최근 150일 동안 조건에 맞았던 공고 {len(rows)}건")
        for a in sorted(rows, key=lambda a: a.get("posted") or a.get("apply_start") or "", reverse=True):
            print(f"  [{a.get('income_label')} / {a.get('basis')} 기준] {a['status']} | {a['type']} | {a['region']} | {a['title']}")
        return 0
    run(source, cfg, rentals, today, dry_run=not (os.environ.get("TELEGRAM_BOT_TOKEN") and not args.dry_run))
    return 0


if __name__ == "__main__":
    sys.exit(main())
