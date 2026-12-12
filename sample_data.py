# -*- coding: utf-8 -*-
"""API 키 없이 화면을 미리 보기 위한 가상 데이터.

단지명·분양가·거래가는 모두 지어낸 값이다. 실제 API 와 같은 형식(JSON / XML)으로
만들어 같은 파서를 거치게 하므로, 프로그램 동작 점검용으로도 쓴다.
"""
import datetime as dt
import json
import random

from analyzer import parse_lh, parse_myhome, parse_odcloud, parse_rents_xml, parse_trades_xml

# (이름, 지역, 주소, 민영/국민, 공급규모, 상한제, 공공택지, 임대, 접수 시작까지 일수, [(주택형, 공급면적, 세대, 분양가 만원)])
_LISTINGS = [
    ("[샘플] 둔촌 가람마을", "서울", "서울특별시 강동구 둔촌동 100 일원", "민영", 1240, "Y", "N", "0", 5,
     [("059.9800A", "84.12", 310, 98000), ("084.9700A", "112.40", 620, 129000), ("114.9100", "148.30", 310, 171000)]),
    ("[샘플] 동탄 새빛시티", "경기", "경기도 화성시 동탄구 신동 A-12블록", "민영", 820, "Y", "Y", "0", -1,
     [("074.9500", "99.80", 240, 52000), ("084.9900A", "113.20", 580, 59000)]),
    ("[샘플] 검단 푸른숲", "인천", "인천광역시 검단구 원당동 55", "국민", 640, "Y", "Y", "0", 12,
     [("059.9500", "83.70", 300, 37000), ("084.9300", "112.00", 340, 49500)]),
    ("[샘플] 광명 센트럴뷰", "경기", "경기도 광명시 철산동 300 일대", "민영", 410, "N", "N", "0", 3,
     [("059.8800", "84.50", 200, 88000), ("084.9600", "113.90", 210, 118000)]),
    ("[샘플] 은평 한빛", "서울", "서울특별시 은평구 불광동 12-3", "민영", 260, "N", "N", "0", 9,
     [("059.9100", "82.90", 140, 79000), ("084.9000", "111.70", 120, 109000)]),
    ("[샘플] 고덕 리버타운", "경기", "경기도 평택시 고덕국제화계획지구 A-50블록", "민영", 980, "Y", "Y", "0", -12,
     [("084.9800", "113.50", 700, 46000), ("101.9500", "134.60", 280, 55500)]),
    ("[샘플] 송도 오션파크", "인천", "인천광역시 연수구 송도동 400", "민영", 530, "N", "N", "0", 16,
     [("084.9400A", "114.10", 380, 92000), ("120.5300", "158.80", 150, 138000)]),
    ("[샘플] 향동 행복주택", "경기", "경기도 고양시 덕양구 향동동 77", "국민", 350, "N", "Y", "1", 7,
     [("049.9300", "71.20", 350, 21000)]),
    ("[샘플] 가평 숲속마을", "경기", "경기도 가평군 가평읍 읍내리 10", "민영", 180, "N", "N", "0", 20,
     [("084.9700", "112.80", 180, 38000)]),
]

# 지역코드별 (전용 ㎡당 가상 시세 만원, 동 이름들). 가평(41820)은 거래가 거의 없는 경우를 보여준다.
_MARKET = {
    "11740": (1750, ["둔촌동", "성내동", "천호동"]),
    "41597": (880, ["신동", "영천동", "오산동"]),
    "28290": (610, ["원당동", "당하동", "마전동"]),
    "41210": (1230, ["철산동", "하안동", "광명동"]),
    "11380": (1150, ["불광동", "응암동", "녹번동"]),
    "41220": (480, ["고덕동", "비전동", "동삭동"]),
    "28185": (1020, ["송도동", "연수동", "동춘동"]),
    "41281": (760, ["향동동", "행신동", "화정동"]),
    "41820": (310, ["가평읍 읍내리"]),
}
_AREAS = [59.9, 74.9, 84.9, 101.9, 114.9]


class SampleSource:
    name = "sample"

    def __init__(self, today=None):
        self.today = today or dt.date.today()

    def _listing_rows(self):
        rows = []
        for i, (name, region, addr, kind, supply, uls, public, rent, in_days, _types) in enumerate(_LISTINGS):
            start = self.today + dt.timedelta(days=in_days)
            rows.append({
                "HOUSE_MANAGE_NO": str(2026900001 + i), "PBLANC_NO": str(2026900001 + i),
                "HOUSE_NM": name, "HOUSE_SECD": "01", "HOUSE_SECD_NM": "APT",
                "HOUSE_DTL_SECD": "01" if kind == "민영" else "03", "HOUSE_DTL_SECD_NM": kind,
                "RENT_SECD": rent, "RENT_SECD_NM": "분양전환 가능임대" if rent == "1" else "분양주택",
                "SUBSCRPT_AREA_CODE_NM": region, "HSSPLY_ADRES": addr, "TOT_SUPLY_HSHLDCO": supply,
                "RCRIT_PBLANC_DE": (start - dt.timedelta(days=10)).isoformat(),
                "RCEPT_BGNDE": start.isoformat(), "RCEPT_ENDDE": (start + dt.timedelta(days=3)).isoformat(),
                "SPSPLY_RCEPT_BGNDE": start.isoformat(),
                "GNRL_RNK1_CRSPAREA_RCPTDE": (start + dt.timedelta(days=1)).isoformat(),
                "PRZWNER_PRESNATN_DE": (start + dt.timedelta(days=10)).isoformat(),
                "CNSTRCT_ENTRPS_NM": "샘플건설(주)", "MVN_PREARNGE_YM": "202906",
                "PARCPRC_ULS_AT": uls, "PUBLIC_HOUSE_EARTH_AT": public, "LRSCL_BLDLND_AT": "N",
                "IMPRMN_BSNS_AT": "N", "SPECLT_RDN_EARTH_AT": "N", "NPLN_PRVOPR_PUBLIC_HOUSE_AT": "N",
                "PBLANC_URL": "https://www.applyhome.co.kr", "HMPG_ADRES": "",
            })
        return rows

    def fetch_listings(self, region, since, refresh=False):
        rows = [r for r in self._listing_rows()
                if r["SUBSCRPT_AREA_CODE_NM"] == region and r["RCRIT_PBLANC_DE"] >= since]
        raw = json.dumps({"page": 1, "perPage": 500, "totalCount": len(rows), "currentCount": len(rows),
                          "matchCount": len(rows), "data": rows}, ensure_ascii=False).encode("utf-8")
        return parse_odcloud(raw)[0]

    def fetch_models(self, house_manage_no, refresh=False):
        idx = int(house_manage_no) - 2026900001
        rows = [{"HOUSE_MANAGE_NO": house_manage_no, "PBLANC_NO": house_manage_no, "MODEL_NO": "%02d" % (n + 1),
                 "HOUSE_TY": ty, "SUPLY_AR": sup, "SUPLY_HSHLDCO": units // 2,
                 "SPSPLY_HSHLDCO": units - units // 2, "LTTOT_TOP_AMOUNT": str(price)}
                for n, (ty, sup, units, price) in enumerate(_LISTINGS[idx][9])]
        raw = json.dumps({"page": 1, "perPage": 500, "totalCount": len(rows), "currentCount": len(rows),
                          "matchCount": len(rows), "data": rows}, ensure_ascii=False).encode("utf-8")
        return parse_odcloud(raw)[0]

    def fetch_trades(self, lawd_cd, ym, recent=True):
        ppa, dongs = _MARKET.get(lawd_cd, (700, ["샘플동"]))
        rng = random.Random(f"{lawd_cd}-{ym}")
        count = 3 if lawd_cd == "41820" else 48
        items = []
        for n in range(count):
            area = rng.choice(_AREAS) + rng.uniform(-0.5, 0.5)
            build = rng.choice([1998, 2005, 2011, 2018, 2021, 2023, 2025])
            age = 1.18 if build >= 2017 else 0.9
            near = 1.06 if n % len(dongs) == 0 else 0.97   # 첫 번째 동을 조금 비싸게
            price = int(ppa * area * age * near * rng.uniform(0.93, 1.07) / 100) * 100
            cancel = "O" if n == 7 else ""   # 해제 거래는 걸러지는지 확인용
            items.append(
                "<item><aptNm>샘플아파트%d</aptNm><buildYear>%d</buildYear><cdealType>%s</cdealType>"
                "<dealAmount>%s</dealAmount><dealDay>%d</dealDay><dealMonth>%d</dealMonth><dealYear>%s</dealYear>"
                "<excluUseAr>%.4f</excluUseAr><floor>%d</floor><sggCd>%s</sggCd><umdNm>%s</umdNm></item>"
                % (n % 9 + 1, build, cancel, format(price, ","), rng.randint(1, 28), int(ym[4:]), ym[:4],
                   area, rng.randint(1, 25), lawd_cd, dongs[n % len(dongs)]))
        xml = ("<?xml version=\"1.0\" encoding=\"UTF-8\"?><response><header><resultCode>000</resultCode>"
               "<resultMsg>OK</resultMsg></header><body><items>%s</items><numOfRows>1000</numOfRows>"
               "<pageNo>1</pageNo><totalCount>%d</totalCount></body></response>" % ("".join(items), count))
        return parse_trades_xml(xml.encode("utf-8"))[0]


    # ── 공공임대(행복주택) 샘플 ──
    # (공고아이디, 단지명, 지역, 시군구, PNU, 모집 호수, 보증금 원, 월임대료 원, 접수까지 일수, [(주택형, 전용, 이번 모집)])
    _RENTALS = [
        ("S1", "[샘플] 가좌 행복주택", "서울", "마포구", "1144012500100010000", 160, 36000000, 150000, 4,
         [("16형(대학생·청년)", "16.20", 110), ("36형(신혼부부)", "36.40", 50)]),
        ("S1", "[샘플] 휘경 행복주택", "서울", "동대문구", "1123010900100010000", 60, 52000000, 230000, 4,
         [("26형(청년)", "26.50", 60)]),
        ("S2", "[샘플] 동탄 행복주택", "경기", "화성시 동탄구", "4159710100100010000", 240, 30000000, 140000, 10,
         [("21형(청년)", "21.30", 140), ("44형(신혼부부)", "44.80", 100)]),
        ("S3", "[샘플] 검단 행복주택", "인천", "검단구", "2829010100100010000", 25, 61000000, 410000, -1,
         [("36형(신혼부부)", "36.10", 25)]),
        (None, "[샘플] 도시공사 청년주택", "경기", "안양시 동안구", "4117310400100010000", 8, 120000000, 500000, 2, []),
    ]
    # 매입임대 샘플: (공고아이디, 공고명, [(지역, 시군구, 호수)], [(주택, 공급호수, 모집인원)])
    _BUYS = [
        ("S8", "[샘플] 든든전세주택 입주자 모집공고(비분양전환형)", [("서울", "강서구", 12), ("서울", "은평구", 7)],
         [("강서화곡동(샘플빌)", 12, 36), ("은평갈현동(샘플하우스)", 7, 21)]),
        ("S9", "[샘플] 청년 매입임대주택 예비입주자 모집공고", [("경기", "수원시 장안구", 20), ("인천", "부평구", 9)],
         [("수원조원동(샘플타워)", 20, 60), ("부평십정동(샘플스테이)", 9, 27)]),
    ]
    _RENT_MARKET = {"11440": 4.6, "11230": 3.9, "41597": 2.4, "28290": 1.9, "41173": 3.0}   # ㎡당 환산 월세(만원)

    def fetch_rental_notices(self, region, refresh=False):
        items = []
        for i, (pan, name, reg, sgg, pnu, count, dep, rent, in_days, _t) in enumerate(self._RENTALS):
            if reg != region:
                continue
            start = self.today + dt.timedelta(days=in_days)
            kind = {1: "국민임대", 3: "장기전세"}.get(i, "행복주택")
            if kind == "장기전세":            # 전세형: 월임대료 없이 보증금만
                dep, rent = dep * 3, 0
            url = ("https://apply.lh.or.kr/sample?panId=%s&ccrCnntSysDsCd=03&uppAisTpCd=06&aisTpCd=10" % pan
                   if pan else "https://www.myhome.go.kr")
            items.append({
                "pblancId": str(90000 + i), "houseSn": 1, "sttusNm": "일반공고", "beforePblancId": "",
                "pblancNm": f"[샘플] {kind} {'입주자격완화 ' if i == 2 else ''}예비입주자 모집공고", "suplyInsttNm": "LH" if pan else "샘플도시공사",
                "houseTyNm": "아파트", "suplyTyNm": kind, "hsmpNm": name, "brtcNm": reg, "signguNm": sgg,
                "fullAdres": f"{reg} {sgg} 샘플로 {i + 1}", "pnu": pnu, "totHshldCo": 400, "sumSuplyCo": count,
                "rentGtn": dep, "mtRntchrg": rent, "rcritPblancDe": (start - dt.timedelta(days=12)).strftime("%Y%m%d"),
                "beginDe": start.strftime("%Y%m%d"), "endDe": (start + dt.timedelta(days=2)).strftime("%Y%m%d"),
                "przwnerPresnatnDe": (start + dt.timedelta(days=60)).strftime("%Y%m%d"),
                "url": url, "pcUrl": "https://www.myhome.go.kr",
            })
        for n, (pan, title, areas, _houses) in enumerate(self._BUYS):
            start = self.today + dt.timedelta(days=6 + n)
            for reg, sgg, count in areas:
                if reg != region:
                    continue
                items.append({
                    "pblancId": str(91000 + n), "houseSn": 0, "sttusNm": "일반공고", "beforePblancId": "",
                    "pblancNm": title, "suplyInsttNm": "LH", "houseTyNm": "다가구주택", "suplyTyNm": "매입임대",
                    "hsmpNm": "", "brtcNm": reg, "signguNm": sgg, "fullAdres": "", "pnu": "", "sumSuplyCo": count,
                    "rentGtn": 0, "mtRntchrg": 0, "rcritPblancDe": (start - dt.timedelta(days=10)).strftime("%Y%m%d"),
                    "beginDe": start.strftime("%Y%m%d"), "endDe": (start + dt.timedelta(days=2)).strftime("%Y%m%d"),
                    "przwnerPresnatnDe": (start + dt.timedelta(days=70)).strftime("%Y%m%d"),
                    "url": "https://apply.lh.or.kr/sample?panId=%s&ccrCnntSysDsCd=03&uppAisTpCd=13&aisTpCd=26" % pan,
                    "pcUrl": "https://www.myhome.go.kr",
                })
        raw = json.dumps({"response": {"header": {"resultCode": "00", "resultMsg": "NORMAL SERVICE"},
                                       "body": {"totalCount": str(len(items)), "item": items}}}, ensure_ascii=False)
        return parse_myhome(raw.encode("utf-8"))[0]

    def fetch_lh_index(self, today, refresh=False):
        index = {pan: {"SPL_INF_TP_CD": "063", "CCR_CNNT_SYS_DS_CD": "03", "UPP_AIS_TP_CD": "06", "AIS_TP_CD": "10"}
                 for pan in {r[0] for r in self._RENTALS if r[0]}}
        index.update({b[0]: {"SPL_INF_TP_CD": "131", "CCR_CNNT_SYS_DS_CD": "03", "UPP_AIS_TP_CD": "13",
                             "AIS_TP_CD": "26"} for b in self._BUYS})
        return index

    def fetch_lh_notices(self, today, refresh=False):
        return []

    def fetch_lh_supply(self, pan_id, codes, refresh=False):
        rows = [{"SBD_LGO_NM": name.replace("[샘플] ", "") + " 1단지", "HTY_NNA": ty, "DDO_AR": area,
                 "HSH_CNT": str(units * 2), "NOW_HSH_CNT": str(units), "LS_GMY": "공고문 참조", "RFE": "공고문 참조"}
                for pan, name, *_rest, types in self._RENTALS if pan == pan_id for ty, area, units in types]
        rows += [{"DNG_HS_ADR": house, "CNP_NM": "샘플시", "LTR_SPL_RMNO": str(units), "QUP_CNT": str(people)}
                 for pan, _title, _areas, houses in self._BUYS if pan == pan_id for house, units, people in houses]
        raw = json.dumps([{"dsSch": [{"PAN_ID": pan_id}]}, {"resHeader": [{"SS_CODE": "Y"}]}, {"dsList01": rows}],
                         ensure_ascii=False)
        sets = parse_lh(raw.encode("utf-8"))
        return [r for k, v in sets.items() if k.startswith("dsList") and not k.endswith("Nm") for r in v]

    def fetch_rents(self, lawd_cd, ym, recent=True):
        per = self._RENT_MARKET.get(lawd_cd, 2.5)
        rng = random.Random(f"rent-{lawd_cd}-{ym}")
        items = []
        for n in range(40):
            area = rng.choice([16.5, 21.0, 26.5, 36.3, 44.9, 59.9]) + rng.uniform(-0.6, 0.6)
            total = per * area * rng.uniform(0.85, 1.15)          # 환산 월세(만원)
            monthly = int(total * rng.choice([0, 0.5, 0.7]))
            deposit = int((total - monthly) * 12 / 0.05 / 100) * 100
            items.append(
                "<item><aptNm>샘플아파트%d</aptNm><buildYear>%d</buildYear><contractType>%s</contractType>"
                "<dealDay>%d</dealDay><dealMonth>%d</dealMonth><dealYear>%s</dealYear><deposit>%s</deposit>"
                "<excluUseAr>%.2f</excluUseAr><monthlyRent>%d</monthlyRent><sggCd>%s</sggCd><umdNm>샘플동</umdNm></item>"
                % (n % 7 + 1, rng.choice([2004, 2015, 2022]), "갱신" if n % 9 == 0 else "신규", rng.randint(1, 28),
                   int(ym[4:]), ym[:4], format(deposit, ","), area, monthly, lawd_cd))
        xml = ("<?xml version=\"1.0\" encoding=\"utf-8\"?><response><header><resultCode>000</resultCode>"
               "<resultMsg>OK</resultMsg></header><body><items>%s</items><totalCount>%d</totalCount></body></response>"
               % ("".join(items), len(items)))
        return parse_rents_xml(xml.encode("utf-8"))[0]
