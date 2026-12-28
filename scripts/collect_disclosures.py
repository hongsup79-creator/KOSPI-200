"""OpenDART 공시 수집 → data/disclosures.json

- 대상: config/watchlist.json
- 최근 LOOKBACK_DAYS일 공시를 받아 8개 유형으로 분류
- DART_API_KEY 환경변수가 없으면 상태만 기록하고 정상 종료(워크플로가 실패하지 않게)
"""
import io
import json
import os
import sys
import time
import zipfile
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parent.parent
WATCH = ROOT / "config" / "watchlist.json"
OUT = ROOT / "data" / "disclosures.json"
CORP_CACHE = ROOT / "data" / "cache" / "dart_corp_codes.json"
KST = timezone(timedelta(hours=9))
LOOKBACK_DAYS = 30
API = "https://opendart.fss.or.kr/api"

# 유형 분류 (12/27 Jason과 정한 8분류). 위에서부터 먼저 맞는 것으로.
TYPES = [
    ("⑥ 위험 신호", "강한 악재", [
        "감사의견", "의견거절", "한정", "관리종목", "상장폐지", "상장적격성", "횡령", "배임",
        "회생절차", "파산", "부도", "영업정지", "생산중단", "불성실공시", "감사보고서 제출 지연"]),
    ("⑦ 거래소 조치", "과열", [
        "투자주의", "투자경고", "투자위험", "단기과열", "매매거래정지", "거래정지", "조회공시"]),
    ("④ 자금조달(희석)", "악재", [
        "유상증자", "전환사채", "신주인수권부사채", "교환사채", "전환가액", "전환청구", "주식관련사채"]),
    ("① 실적", "재무", [
        "영업(잠정)실적", "잠정실적", "매출액또는손익구조", "손익구조", "분기보고서", "반기보고서",
        "사업보고서", "연결재무제표"]),
    ("② 수주·계약", "호재", [
        "단일판매", "공급계약", "수주", "기술이전", "라이선스", "기술도입"]),
    ("③ 주주환원", "호재", [
        "자기주식취득", "자기주식 취득", "자기주식소각", "주식소각", "현금ㆍ현물배당", "현금배당",
        "배당결정", "주주환원"]),
    ("⑤ 지분 변동", "수급", [
        "최대주주", "대량보유", "주식등의대량보유", "임원ㆍ주요주주", "임원·주요주주",
        "특정증권등소유상황", "자기주식처분"]),
]
OTHER = ("⑧ 기타", "사안별")
ALERT_TYPES = {"⑥ 위험 신호", "⑦ 거래소 조치", "④ 자금조달(희석)"}


def classify(title: str):
    t = title.replace(" ", "")
    # 자회사 공시·사채 되사기는 본사 희석이 아님 → 기타
    if "종속회사" in t and any(w in t for w in ("유상증자", "사채")):
        return "⑧ 기타", "자회사 자금조달(본사 희석 아님)"
    if "사채취득" in t:
        return "⑧ 기타", "사채 되사기(희석 줄어듦)"
    for name, tone, words in TYPES:
        if any(w.replace(" ", "") in t for w in words):
            return name, tone
    return OTHER


def write(payload):
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")


def load_corp_codes(key):
    """종목코드 → DART 고유번호. 7일마다 새로 받음."""
    if CORP_CACHE.exists():
        c = json.loads(CORP_CACHE.read_text(encoding="utf-8"))
        if time.time() - c.get("_ts", 0) < 7 * 86400:
            return c["map"]
    r = requests.get(f"{API}/corpCode.xml", params={"crtfc_key": key}, timeout=60)
    r.raise_for_status()
    zf = zipfile.ZipFile(io.BytesIO(r.content))
    root = ET.fromstring(zf.read(zf.namelist()[0]))
    m = {}
    for el in root.iter("list"):
        sc = (el.findtext("stock_code") or "").strip()
        if sc:
            m[sc] = el.findtext("corp_code").strip()
    CORP_CACHE.parent.mkdir(parents=True, exist_ok=True)
    CORP_CACHE.write_text(json.dumps({"_ts": time.time(), "map": m}, ensure_ascii=False), encoding="utf-8")
    return m


def fetch_list(key, corp_code, bgn, end):
    items, page = [], 1
    while True:
        r = requests.get(f"{API}/list.json", params={
            "crtfc_key": key, "corp_code": corp_code, "bgn_de": bgn, "end_de": end,
            "page_no": page, "page_count": 100}, timeout=30)
        r.raise_for_status()
        j = r.json()
        st = j.get("status")
        if st == "013":  # 조회된 데이터 없음
            return items
        if st != "000":
            raise RuntimeError(f"DART {st}: {j.get('message')}")
        items += j.get("list", [])
        if page >= int(j.get("total_page", 1)):
            return items
        page += 1
        time.sleep(0.2)


def main():
    now = datetime.now(KST)
    key = os.environ.get("DART_API_KEY", "").strip()
    base = {"updated": now.strftime("%Y-%m-%d %H:%M"), "lookback_days": LOOKBACK_DAYS}
    if not key:
        write({**base, "status": "no_key", "message": "DART_API_KEY 비밀값이 없음", "items": [], "alerts": []})
        print("DART_API_KEY 없음 — 상태만 기록")
        return 0

    watch = json.loads(WATCH.read_text(encoding="utf-8"))["stocks"]
    try:
        cmap = load_corp_codes(key)
    except Exception as e:  # 키 오류 등
        write({**base, "status": "error", "message": f"고유번호 목록 실패: {e}", "items": [], "alerts": []})
        print("corpCode 실패:", e)
        return 0

    bgn = (now - timedelta(days=LOOKBACK_DAYS)).strftime("%Y%m%d")
    end = now.strftime("%Y%m%d")
    items, errors = [], []
    for s in watch:
        cc = cmap.get(s["code"])
        if not cc:
            errors.append(f"{s['name']}: 고유번호 없음")
            continue
        try:
            for d in fetch_list(key, cc, bgn, end):
                title = d.get("report_nm", "").strip()
                typ, tone = classify(title)
                items.append({
                    "date": d.get("rcept_dt"), "code": s["code"], "name": s["name"], "group": s["group"],
                    "type": typ, "tone": tone, "title": title, "filer": d.get("flr_nm"),
                    "rcept_no": d.get("rcept_no"),
                    "url": f"https://dart.fss.or.kr/dsaf001/main.do?rcpNo={d.get('rcept_no')}",
                })
        except Exception as e:
            errors.append(f"{s['name']}: {e}")
        time.sleep(0.3)

    items.sort(key=lambda x: (x["date"] or "", x["rcept_no"] or ""), reverse=True)
    alerts = [i for i in items if i["type"] in ALERT_TYPES]
    write({**base, "status": "ok", "count": len(items), "errors": errors,
           "items": items, "alerts": alerts})
    print(f"공시 {len(items)}건, 경고 {len(alerts)}건, 오류 {len(errors)}건")
    return 0


if __name__ == "__main__":
    sys.exit(main())
