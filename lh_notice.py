# -*- coding: utf-8 -*-
"""LH 공고문 본문을 읽어 소득·자산 요건을 분류한다.

공고 상세 페이지(apply.lh.or.kr)에서 첨부된 공고문(hwpx, 없으면 pdf)을 받아 글자만 뽑고,
"소득요건 배제", "총자산요건 배제", "소득기준 완화" 같은 문장을 찾는다.
공고문을 읽지 못하면 None 을 돌려주고, 그때는 공고 제목으로 추정한다(analyzer.income_rule).
"""
import html
import io
import re
import time
import urllib.parse
import urllib.request
import zipfile

FILE_URL = "https://apply.lh.or.kr/lhapply/lhFile.do?fileid="
MAX_FILE_BYTES = 25 * 1024 * 1024
_UA = {"User-Agent": "Mozilla/5.0 (compatible; budongsan-dashboard)"}

# 요건을 보지 않는다는 표현 / 완화한다는 표현
_NONE_WORDS = r"(배제|적용하지\s*않|적용\s*제외|미적용|무관|관계\s*없이|불문|제한\s*없|(?:요건|기준)\s*없)"
_RELAX_WORDS = r"완화"
# '소득' 또는 '자산' 뒤 가까운 곳(같은 줄, 20자 안)에 위 표현이 오는 경우만 본다
_TERM = r"(소득|자산)"
_NEAR = r"[^\n]{0,20}?"
# 요건과 상관없는 문맥 (산정 방법, 검증 절차, 출생자녀 가구에 늘 적용되는 완화기준 등)
_IGNORE = re.compile(r"산정|조회|검증|초과|이하로\s*제한|재계약|갱신|할증|증빙|서류|차량가액\s*제외|금융정보"
                     r"|완화\s*기준|출생|소득\s*없음|변동")


def _get(url, timeout=40):
    req = urllib.request.Request(url, headers=_UA)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read(MAX_FILE_BYTES + 1)


def list_files(page_html):
    """공고 페이지에 첨부된 파일 [(파일번호, 파일명)]."""
    return [(fid, html.unescape(name).strip())
            for fid, name in re.findall(r"fileDownLoad\('(\d+)'\);\">([^<]+)</a>", page_html)]


def pick_notice_file(files):
    """첨부 파일 중 공고문 본문을 고른다. hwpx 를 먼저, 없으면 pdf."""
    def is_form(name):       # 신청 양식, 주택 목록, 팜플렛처럼 공고문이 아닌 파일
        return bool(re.search(r"양식|서식|서류|목록|평면|팜플렛|위임장|확약서|특성", name))

    def is_attachment(name):
        return bool(re.match(r"\s*[\(\[]?\s*(별첨|붙임|첨부)", name))
    for ext in (".hwpx", ".pdf"):
        pool = [(fid, n) for fid, n in files if n.lower().endswith(ext) and not is_form(n)]
        # 이름에 '공고'가 있으면 '첨부1.' 같은 머리말이 붙어 있어도 공고문으로 본다
        best = [x for x in pool if "공고" in x[1]] or [x for x in pool if not is_attachment(x[1])]
        if best:
            return best[0]
    return None


def hwpx_text(data):
    """hwpx(압축된 XML) 문서에서 글자만 뽑는다."""
    out = []
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        for name in sorted(n for n in z.namelist() if re.match(r"Contents/section\d+\.xml$", n)):
            xml = z.read(name).decode("utf-8", "replace")
            xml = re.sub(r"</hp:p>", "\n", xml)
            out.append(html.unescape(re.sub(r"<[^>]+>", "", xml)))
    return "\n".join(out)


def pdf_text(data):
    """pdf 문서에서 글자를 뽑는다. pypdf 가 설치돼 있을 때만 동작한다."""
    try:
        from pypdf import PdfReader
    except ImportError:
        return None
    reader = PdfReader(io.BytesIO(data))
    return "\n".join((page.extract_text() or "") for page in reader.pages[:60])


def fetch_text(notice_url):
    """공고 상세 페이지 주소 → (공고문 글자, 파일명). 읽지 못하면 (None, 이유)."""
    if "apply.lh.or.kr" not in urllib.parse.urlparse(notice_url or "").netloc:
        return None, "LH 공고가 아님"
    try:
        page = _get(notice_url).decode("utf-8", "replace")
    except Exception as e:
        return None, f"공고 페이지를 열지 못함 ({type(e).__name__})"
    picked = pick_notice_file(list_files(page))
    if not picked:
        return None, "공고문 파일(hwpx·pdf)을 찾지 못함"
    fid, name = picked
    try:
        time.sleep(0.3)
        data = _get(FILE_URL + fid)
    except Exception as e:
        return None, f"공고문을 받지 못함 ({type(e).__name__})"
    if len(data) > MAX_FILE_BYTES:
        return None, "공고문 파일이 너무 큼"
    try:
        text = hwpx_text(data) if name.lower().endswith(".hwpx") else pdf_text(data)
    except Exception as e:
        return None, f"공고문을 해석하지 못함 ({type(e).__name__})"
    if not text or len(text) < 500:
        return None, "공고문에서 글자를 뽑지 못함"
    text = re.sub(r"[ \t ]+", " ", text)
    return re.sub(r"\n\s*\n+", "\n", text), name


# 모집 자체의 완화가 아니라 상품 설명이나 출산 가구 우대처럼 늘 들어가는 문장
_SKIP_LINE = re.compile(r"출산|출생|자녀|입양|태아|보다\s")
MIN_RELAX_LINES = 2      # '완화'는 흔한 말이라, 서로 다른 문장 2개 이상에서 나와야 완화 모집으로 본다


def relevant_lines(text):
    """공고문에서 소득·자산을 언급한 짧은 문장만 추린다. (보관해 두면 규칙을 바꿔도 다시 받을 필요가 없다)"""
    out = []
    for line in text.split("\n"):
        line = line.strip()
        if 4 <= len(line) <= 220 and ("소득" in line or "자산" in line) and line not in out:
            out.append(line)
    return out


def classify(lines):
    """소득·자산을 언급한 문장들 → {"income": .., "asset": .., "evidence": [근거 문장]}.

    값은 none(요건을 보지 않음) / relaxed(완화) / standard(별도 표현 없음).
    """
    hits = {("소득", "none"): [], ("소득", "relaxed"): [], ("자산", "none"): [], ("자산", "relaxed"): []}
    for line in lines:
        if _SKIP_LINE.search(line):
            continue
        for m in re.finditer(_TERM + _NEAR + "(?:" + _NONE_WORDS + "|(" + _RELAX_WORDS + "))", line):
            if _IGNORE.search(line[m.start():m.end() + 6]):
                continue
            kind = "relaxed" if m.group(3) else "none"
            span = line[m.start():m.end()]
            if kind == "none":
                # '소득요건 배제'처럼 요건·기준을 가리키거나, '총자산 배제'처럼 바로 붙어 있을 때만 인정한다
                # ('소득변동 등에 따라 변경 적용하지 않습니다' 같은 문장을 걸러낸다)
                last_term_end = max(t.end() for t in re.finditer(_TERM, span))
                gap = (m.start(2) - m.start()) - last_term_end
                if not re.search(r"요건|기준|조건|제한|충족", span) and gap > 4:
                    continue
            # '소득 및 총자산 배제'처럼 한 구절에 둘 다 걸린 경우 둘 다에 적용한다.
            # 단, '부모 소득'은 신청자 본인의 소득 요건이 아니므로 뺀다.
            for t in re.finditer(_TERM, span):
                before = line[max(0, m.start() + t.start() - 4):m.start() + t.start()]
                if t.group(1) == "소득" and "부모" in before:
                    continue
                if line not in hits[(t.group(1), kind)]:
                    hits[(t.group(1), kind)].append(line)

    def level(term):
        if hits[(term, "none")]:
            return "none"
        return "relaxed" if len(hits[(term, "relaxed")]) >= MIN_RELAX_LINES else "standard"
    result = {"income": level("소득"), "asset": level("자산")}
    evidence = []
    for term, key in (("소득", "income"), ("자산", "asset")):      # 판단에 실제로 쓰인 문장만 근거로 남긴다
        if result[key] != "standard":
            for line in hits[(term, result[key])]:
                if line not in evidence:
                    evidence.append(line)
    result["evidence"] = sorted(evidence, key=len)[:5]              # 짧고 분명한 문장부터
    return result


def overall(result):
    """소득·자산 결과를 대시보드 분류 하나로 합친다."""
    inc, ast = result["income"], result["asset"]
    if inc == "none":
        return "none"
    if "none" in (inc, ast) or "relaxed" in (inc, ast):
        return "relaxed"
    return "standard"


def label(result):
    """화면에 붙일 짧은 설명."""
    words = {"none": "안 봄", "relaxed": "완화", "standard": "기본 요건"}
    inc, ast = result["income"], result["asset"]
    if inc == ast:
        return {"none": "소득·자산 안 봄", "relaxed": "소득·자산 완화", "standard": None}[inc]
    return f"소득 {words[inc]} · 자산 {words[ast]}"
