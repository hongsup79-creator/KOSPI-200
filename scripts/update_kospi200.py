"""
정배열 대시보드 데이터 생성 스크립트 (코스피200 · 코스닥150 공통)
※ 파일 이름은 자동 실행 설정(update.yml)과 맞추기 위해 그대로 둡니다.

실행:  python scripts/update_kospi200.py          # 실제 데이터
       python scripts/update_kospi200.py --demo   # 가짜 데이터로 화면 미리보기

데이터 출처 (모두 로그인 불필요)
  (참고: jblee1031/ETF_trend 와 같은 출처)
  - 구성종목          : 지수 추종 ETF 보유종목 (네이버 wisereport)
                        코스피200 = KODEX 200(069500), 코스닥150 = KODEX 코스닥150(229200)
  - 국내 일별 종가    : 네이버 차트 (fchart.stock.naver.com) — 넥스트레이드 애프터마켓이 섞인 통합 종가
                        → 구성종목은 야후 파이낸스(.KS/.KQ) 거래소 정규장 종가로 덮어씀(krx_overlay)
                        ※ '26.12. 진단: 코나아이 12/2 정규장 19,360 vs 네이버 22,450
  - 미국 일별 종가    : 야후 파이낸스
  - 업종(섹터)        : 네이버 업종 분류 (실패 시 한국거래소 KIND)

결과
  data/kospi200/YYYY-MM-DD.json, data/kospi200/dates.json
  data/kosdaq150/YYYY-MM-DD.json, data/kosdaq150/dates.json
  data/sectors.json   (섹터 흐름 탭용)
  data/kr_trend.json, data/us_trend.json  (국내 ETF·미국 탭용, 묶음은 config/groups.json)

정배열 정의 (SECTIONS만 고치면 기준 변경)
  1. 단기 정배열 : 5일선 > 10일선 > 20일선
  2. 중기 정배열 : 20일선 > 60일선 > 120일선
  * 완전정배열 배지 : 종가 > 5 > 10 > 20 > 60 > 120
"""

import argparse
import json
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np
import pandas as pd

KST = timezone(timedelta(hours=9))
ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"

SECTIONS = [
    {"id": "short", "title": "단기 정배열", "mas": [5, 10, 20]},
    {"id": "mid", "title": "중기 정배열", "mas": [20, 60, 120]},
]
FULL_MAS = [5, 10, 20, 60, 120]
HISTORY_DAYS = 1250  # 약 5년 (하락장이 포함되도록; 120일선 + 신호 성적표 검증 기간)
SNAPSHOT_DAYS = 20

INDEXES = [
    {"id": "kospi200", "name": "코스피200", "suffix": ".KS", "min": 150,
     "naver": ["KPI200"], "etf": "069500", "market_type": "KOSPI",
     "fallback_market": "KOSPI", "fallback_n": 200},
    # 네이버에 코스닥150 구성종목 목록이 없어, 지수를 그대로 복제하는
    # KODEX 코스닥150(229200)의 실제 보유종목을 구성종목으로 사용
    {"id": "kosdaq150", "name": "코스닥150", "suffix": ".KQ", "min": 110,
     "naver": [], "etf": "229200", "market_type": "KOSDAQ",
     "fallback_market": "KOSDAQ", "fallback_n": 150},
]

UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/130.0 Safari/537.36",
      "Referer": "https://m.stock.naver.com/"}
CODE_KEYS = ("itemCode", "stockCode", "code", "symbolCode")
NAME_KEYS = ("stockName", "itemName", "name", "stockNameKor")


def warn(msg):
    print(f"::warning::{msg}")


CACHE = DATA / "cache"
WORKERS = 8          # 동시에 받는 개수 (너무 크면 네이버가 막을 수 있음)


def pmap(fn, items):
    """여러 건을 동시에 처리 (순서 유지)"""
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=WORKERS) as ex:
        return list(ex.map(fn, items))


def load_cache(name, max_age_days=None):
    f = CACHE / f"{name}.json"
    try:
        d = json.loads(f.read_text(encoding="utf-8"))
    except Exception:
        return None
    if max_age_days is not None:
        saved = datetime.fromisoformat(d.get("_saved", "2000-01-01T00:00:00+09:00"))
        if datetime.now(KST) - saved > timedelta(days=max_age_days):
            return None
    return d


def save_cache(name, d):
    CACHE.mkdir(parents=True, exist_ok=True)
    d["_saved"] = datetime.now(KST).isoformat(timespec="seconds")
    (CACHE / f"{name}.json").write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")


def _norm(name):
    return re.sub(r"\s+", "", str(name))


# ---------------------------------------------------------------- 수집 도구
def _get(url, as_json=True):
    import requests
    last = None
    for attempt in range(3):
        try:
            r = requests.get(url, headers=UA, timeout=15)
            if 400 <= r.status_code < 500:      # 요청 자체가 거부된 경우는 재시도해도 소용없음
                raise RuntimeError(f"{r.status_code} 거부")
            r.raise_for_status()
            return r.json() if as_json else r
        except RuntimeError:
            raise
        except Exception as e:
            last = e
            time.sleep(1.5)
    raise RuntimeError(f"접속 실패: {url} ({last})")


def _cap_from(d):
    """시가총액(원). '432조 9,104억' 우선, 없으면 marketValue(억 단위)."""
    txt = str(d.get("marketValueHangeul") or "")
    m = re.search(r"(?:([\d,]+)조)?\s*(?:([\d,]+)억)?", txt)
    if txt and m and (m.group(1) or m.group(2)):
        jo = int((m.group(1) or "0").replace(",", ""))
        eok = int((m.group(2) or "0").replace(",", ""))
        return (jo * 10_000 + eok) * 100_000_000
    v = str(d.get("marketValue") or "").replace(",", "")
    return int(float(v)) * 100_000_000 if re.fullmatch(r"[\d.]+", v) else 0


def parse_stock_list(data):
    """JSON 어디에 있든 {종목코드, 종목명}을 가진 항목을 찾아낸다."""
    found = []

    def walk(o):
        if isinstance(o, dict):
            code = next((str(o[k]) for k in CODE_KEYS if k in o), "")
            name = next((str(o[k]) for k in NAME_KEYS if k in o), "")
            if re.fullmatch(r"[0-9A-Z]{6}", code) and name:
                found.append((code, name, _cap_from(o)))
                return
            for v in o.values():
                walk(v)
        elif isinstance(o, list):
            for v in o:
                walk(v)

    walk(data)
    return found


def _paged(url_tmpl, max_pages=10):
    stocks, seen = [], set()
    for page in range(1, max_pages + 1):
        data = _get(url_tmpl.format(page=page))
        rows = [r for r in parse_stock_list(data) if r[0] not in seen]
        if page == 1 and not rows:
            print(f"  응답 형식: {json.dumps(data, ensure_ascii=False)[:300]}")
        if not rows:
            break
        seen.update(r[0] for r in rows)
        stocks += rows
        time.sleep(0.05)
    return stocks


def universe_from_etf(etf_code, market_type, caps, name_map=None):
    """지수 추종 ETF의 보유종목(wisereport) → [(코드, 이름, 시가총액)]"""
    r = _get(f"https://navercomp.wisereport.co.kr/v2/ETF/index.aspx?cmp_cd={etf_code}", as_json=False)
    m = re.search(r"var CU_data = (\{.*?\});", r.text, re.S)
    if not m:
        raise RuntimeError("ETF 보유종목 데이터를 찾지 못했습니다.")
    rows = json.loads(m.group(1)).get("grid_data", [])
    known = (load_cache("codes") or {}).get("map", {})     # 이전에 확인한 이름→코드
    name_map = name_map or {}
    names, codes = [], {}
    for row in rows:
        name = str(row.get("STK_NM_KOR", "")).strip()
        if not name or name in ("원화현금", "현금"):
            continue
        names.append(name)
        code = next((re.sub(r"^A", "", str(v)) for v in row.values()
                     if re.fullmatch(r"A?\d{6}", str(v))), None)
        codes[name] = code or known.get(name) or name_map.get(_norm(name))
    todo = [n for n in names if not codes[n]]
    if todo:                                                 # 남은 것만 검색 (동시에)
        for n, c in zip(todo, pmap(lambda n: _code_by_name(n, market_type), todo)):
            codes[n] = c
    known.update({n: c for n, c in codes.items() if c})
    save_cache("codes", {"map": known})
    out = [(codes[n], n, caps.get(codes[n], 0)) for n in names if codes[n]]
    unresolved = [n for n in names if not codes[n]]
    if unresolved:
        print(f"  종목코드 못 찾음 {len(unresolved)}개: {unresolved[:8]}")
    print(f"  이름→코드: 저장분·업종목록 {len(names) - len(todo)}개, 새로 검색 {len(todo)}개")
    return out


def _code_by_name(name, market_type):
    import urllib.parse
    try:
        data = _get(f"https://ac.stock.naver.com/ac?q={urllib.parse.quote(name)}&target=stock")
    except Exception:
        return None
    hit = []

    def walk(o):
        if isinstance(o, dict):
            if o.get("name") == name and str(o.get("typeCode", "")).upper() == market_type \
                    and re.fullmatch(r"\d{6}", str(o.get("code", ""))):
                hit.append(str(o["code"]))
            for v in o.values():
                walk(v)
        elif isinstance(o, list):
            for v in o:
                walk(v)

    walk(data)
    return hit[0] if hit else None


def fetch_industry():
    """네이버 업종 분류 → ({코드: 업종}, {코드: 시가총액}, {이름: 코드}). 업종은 7일마다 새로 받음"""
    cached = load_cache("industry", max_age_days=7)
    if cached:
        print(f"  업종: 저장분 사용 ({cached['_saved'][:10]}, 종목 {len(cached['sectors'])}개)")
        return cached["sectors"], cached["caps"], cached["names"]
    groups, seen = [], set()
    for page in range(1, 6):
        try:
            data = _get(f"https://m.stock.naver.com/api/stocks/industry?page={page}")
        except Exception:
            break
        found = []

        def walk(o):
            if isinstance(o, dict):
                no = next((o[k] for k in ("no", "industryCode", "upjongNo") if k in o), None)
                nm = next((o[k] for k in ("name", "industryName", "upjongName") if k in o), None)
                if no is not None and nm and str(no) not in seen:
                    found.append((str(no), str(nm)))
                    return
                for v in o.values():
                    walk(v)
            elif isinstance(o, list):
                for v in o:
                    walk(v)

        walk(data)
        if not found:
            break
        seen.update(g[0] for g in found)
        groups += found

    def one(g):
        no, _ = g
        for size in (50, 20):
            try:
                return _paged(f"https://m.stock.naver.com/api/stocks/industry/{no}?page={{page}}&pageSize={size}",
                              max_pages=10)
            except Exception:
                continue
        return []

    sectors, caps, names = {}, {}, {}
    for (no, nm), rows in zip(groups, pmap(one, groups)):
        for code, name, cap in rows:
            sectors[code] = nm
            names[_norm(name)] = code
            if cap:
                caps[code] = cap
    print(f"  네이버 업종 {len(groups)}개, 종목 {len(sectors)}개")
    if len(sectors) > 1000:
        save_cache("industry", {"sectors": sectors, "caps": caps, "names": names})
    return sectors, caps, names


def fetch_constituents(ix, caps=None, name_map=None):
    # 1순위: 지수 추종 ETF 보유종목 (참고 대시보드와 같은 방식)
    if ix.get("etf"):
        try:
            stocks = universe_from_etf(ix["etf"], ix["market_type"], caps or {}, name_map)
            if len(stocks) >= ix["min"]:
                print(f"  구성종목 출처: {ix['etf']} ETF 보유종목 ({len(stocks)}개)")
                return stocks, "etf"
            print(f"  ETF 보유종목 {len(stocks)}개뿐 → 다음 방법")
        except Exception as e:
            print(f"  ETF 보유종목 실패: {str(e)[:120]}")
    # 2순위: 네이버 지수 구성종목 목록 (pageSize 상한 때문에 50 → 20)
    for code in ix["naver"]:
        for size in (50, 20):
            url = (f"https://m.stock.naver.com/api/index/{code}/enrollStocks"
                   f"?page={{page}}&pageSize={size}")
            try:
                stocks = _paged(url, max_pages=12)
            except Exception as e:
                print(f"  {code} (pageSize={size}) 실패: {str(e)[:120]}")
                continue
            if len(stocks) >= ix["min"]:
                print(f"  구성종목 출처: 네이버 {code} ({len(stocks)}개)")
                return stocks, "official"
            print(f"  {code} (pageSize={size}): {len(stocks)}개 → 다음 후보")
            break
    # 3순위: 시가총액 상위 N종목
    for size in (50, 20):
        url = (f"https://m.stock.naver.com/api/stocks/marketValue/{ix['fallback_market']}"
               f"?page={{page}}&pageSize={size}")
        try:
            stocks = _paged(url, max_pages=10)[: ix["fallback_n"]]
        except Exception as e:
            print(f"  시가총액 목록 (pageSize={size}) 실패: {str(e)[:120]}")
            continue
        if len(stocks) >= ix["min"]:
            warn(f"{ix['name']} 공식 구성종목을 못 찾아 시가총액 상위 {len(stocks)}종목으로 대체했습니다.")
            return stocks, "marketcap"
    raise RuntimeError(f"{ix['name']} 구성종목을 가져오지 못했습니다.")


def fetch_sectors():
    """KIND 상장법인 목록 → {종목코드: 업종}"""
    try:
        r = _get("https://kind.krx.co.kr/corpgeneral/corpList.do?method=download", as_json=False)
        r.encoding = "euc-kr"
        from io import StringIO
        df = pd.read_html(StringIO(r.text), header=0)[0]
        df["종목코드"] = df["종목코드"].astype(str).str.zfill(6)
        sec = df.set_index("종목코드")["업종"].astype(str)
        sec = sec.str.replace(r"\s*제조업$", "", regex=True).str.strip()
        print(f"  업종 정보 {len(sec)}개")
        return sec.to_dict()
    except Exception as e:
        warn(f"업종 정보를 가져오지 못했습니다: {e}")
        return {}


# ---------------------------------------------------------------- 재무 (저평가 판단용)
ROW_KEYS = {"eps": r"^\s*EPS", "bps": r"^\s*BPS", "roe": r"^\s*ROE"}


def _num(v):
    if isinstance(v, dict):
        v = v.get("value", v.get("val"))
    v = str(v if v is not None else "").replace(",", "").strip()
    try:
        return float(v)
    except ValueError:
        return None


def parse_annual(data):
    """네이버 연간 재무 → {'202312': {'eps':..,'bps':..,'roe':..}} (실적만, 추정치 제외)"""
    box = []

    def walk(o):
        if isinstance(o, dict):
            if "rowList" in o and ("trTitleList" in o or "columnList" in o):
                box.append(o)
                return
            for v in o.values():
                walk(v)
        elif isinstance(o, list):
            for v in o:
                walk(v)
    walk(data)
    if not box:
        return {}
    fi = box[0]
    titles = fi.get("trTitleList") or fi.get("columnList") or []
    actual = [str(t.get("key")) for t in titles
              if isinstance(t, dict) and str(t.get("isConsensus", "N")).upper() != "Y" and t.get("key")]
    out = {}
    for row in fi.get("rowList") or []:
        title = str(row.get("title", ""))
        name = next((k for k, rx in ROW_KEYS.items() if re.match(rx, title)), None)
        if not name:
            continue
        cols = row.get("columns") or {}
        if isinstance(cols, list):
            cols = {str(c.get("key")): c for c in cols if isinstance(c, dict)}
        for key in actual:
            v = _num(cols.get(key))
            if v is not None and re.fullmatch(r"\d{6}", key):
                out.setdefault(key, {})[name] = v
    return out


def fetch_fundamentals(codes):
    """종목별 연간 EPS·BPS·ROE (7일마다 새로 받음, 실패한 종목만 다시 시도)"""
    cached = load_cache("fund") or {}
    fresh = load_cache("fund", max_age_days=7) is not None
    data = dict(cached.get("data", {})) if fresh else {}
    todo = [c for c in codes if not data.get(c)]
    first_err = []

    def one(c):
        try:
            d = _get(f"https://m.stock.naver.com/api/stock/{c}/finance/annual")
            r = parse_annual(d)
            if not r and not first_err:
                first_err.append(f"{c} 형식: {json.dumps(d, ensure_ascii=False)[:300]}")
            return r
        except Exception as e:
            if not first_err:
                first_err.append(f"{c}: {str(e)[:150]}")
            return {}
    for c, r in zip(todo, pmap(one, todo)):
        if r:
            data[c] = r
        elif cached.get("data", {}).get(c):
            data[c] = cached["data"][c]          # 실패하면 예전 값이라도
    got = sum(1 for c in codes if data.get(c))
    print(f"  재무 {got}/{len(codes)}개 (새로 받음 {len(todo)}개)")
    if first_err:
        print(f"  재무 첫 실패: {first_err[0]}")
    if got:
        save_cache("fund", {"data": data})
    return {c: data[c] for c in codes if data.get(c)}


def demo_fund(price, rng):
    out = {}
    for c in price.columns:
        eps0, bps0, roe0 = rng.uniform(1500, 8000), rng.uniform(20000, 90000), rng.uniform(-3, 20)
        out[c] = {f"{y}12": {"eps": round(eps0 * rng.uniform(0.6, 1.4)), "bps": round(bps0 * (1 + 0.05 * (y - 2020))),
                             "roe": round(roe0 + rng.normal(0, 3), 1)} for y in range(2020, 2026)}
    return out


LOW_PER = 4.0      # 이보다 낮은 PER은 일회성 이익(자산 매각 등)일 가능성이 커서 확인 표시
VAL_ROE = 5.0      # 최소 수익성(ROE %): 너무 낮으면 '싼 이유가 있는' 종목으로 봄


def value_panel(price, info, fund):
    """그날 알 수 있었던 재무만으로 PER·PBR·ROE를 매일 계산 (결산 후 3개월 뒤부터 반영)"""
    if not fund:
        return None
    eps = pd.DataFrame(np.nan, index=price.index, columns=price.columns)
    bps, roe = eps.copy(), eps.copy()
    for c, years in fund.items():
        if c not in price.columns:
            continue
        for key in sorted(years):
            y, m = int(key[:4]), int(key[4:])
            avail = pd.Timestamp(year=y, month=m, day=1) + pd.DateOffset(months=4)   # 12월 결산 → 다음 해 4월 1일부터
            v = years[key]
            for df, k in ((eps, "eps"), (bps, "bps"), (roe, "roe")):
                if v.get(k) is not None:
                    df.loc[df.index >= avail, c] = v[k]
    per = (price / eps).where(eps > 0)
    pbr = (price / bps).where(bps > 0)
    sec = pd.Series({c: info[c]["sector"] for c in price.columns})

    def rel(x):
        med = x.T.groupby(sec).transform("median").T
        cnt = x.notna().T.groupby(sec).transform("sum").T
        uni = x.median(axis=1)
        med = med.where(cnt >= 4, np.repeat(uni.to_numpy()[:, None], x.shape[1], axis=1))
        return x / med
    rper, rpbr = rel(per), rel(pbr)
    cheap = _b(rper < 1) & _b(rpbr < 1) & _b(roe >= VAL_ROE)
    vscore = (rper.rank(axis=1, pct=True, ascending=False) + rpbr.rank(axis=1, pct=True, ascending=False)
              + roe.rank(axis=1, pct=True)) / 3 * 100
    print(f"  저평가 데이터: {int(per.iloc[-1].notna().sum())}종목 PER 계산, 오늘 저평가 {int(cheap.iloc[-1].sum())}종목")
    return {"per": per, "pbr": pbr, "roe": roe, "rper": rper, "rpbr": rpbr, "cheap": cheap, "vscore": vscore}


def naver_history(code, count):
    """네이버 차트(fchart) 일봉 → DataFrame[close, vol, high, low] (참고 대시보드와 같은 출처)
    한 줄 형식: 날짜|시가|고가|저가|종가|거래량"""
    url = (f"https://fchart.stock.naver.com/sise.nhn?symbol={code}"
           f"&timeframe=day&count={count}&requestType=0")
    r = _get(url, as_json=False)
    text = r.content.decode("euc-kr", errors="replace")
    rows = {}
    for d, h, l, c, v in re.findall(r'data="(\d{8})\|[^|]*\|([\d.]*)\|([\d.]*)\|([\d.]+)\|([\d.]*)', text):
        rows[pd.Timestamp(d)] = (float(c), float(v) if v else np.nan,
                                 float(h) if h else np.nan, float(l) if l else np.nan)
    df = pd.DataFrame.from_dict(rows, orient="index", columns=["close", "vol", "high", "low"])
    return df.sort_index()


def fetch_prices(codes, count=HISTORY_DAYS, with_volume=False, with_hl=False):
    def one(c):
        try:
            return naver_history(c, count)
        except Exception:
            return None
    closes, vols, highs, lows, failed = {}, {}, {}, {}, []
    for c, df in zip(codes, pmap(one, codes)):
        if df is not None and len(df):
            closes[c], vols[c] = df["close"], df["vol"]
            highs[c], lows[c] = df["high"], df["low"]
        else:
            failed.append(c)
    print(f"  시세 {len(closes)}/{len(codes)}개 수집")
    if failed:
        print(f"  시세 실패 {len(failed)}개: {failed[:10]}")
    price = pd.DataFrame(closes).sort_index().dropna(how="all").tail(count).replace(0, np.nan)
    price = drop_intraday(price)
    if not with_volume:
        return price
    vol = pd.DataFrame(vols).reindex(index=price.index, columns=price.columns)
    if not with_hl:
        return price, vol
    hl = tuple(pd.DataFrame(x).reindex(index=price.index, columns=price.columns).replace(0, np.nan)
               for x in (highs, lows))
    return price, vol, hl


def drop_intraday(df):
    """오늘 값이 아직 확정 전이면 빼고 어제까지로 계산.
    네이버 차트 가격은 대체거래소(넥스트레이드) 애프터마켓(~20:00)까지 반영되어 20:00 이후에 확정됨"""
    now = datetime.now(KST)
    if len(df) and df.index[-1].date() == now.date() and (now.hour, now.minute) < (20, 5):
        print(f"  장중 실행({now:%H:%M}) → 오늘({now:%m-%d}) 가격 제외, 어제 종가까지로 계산")
        return df.iloc[:-1]
    return df


NXT_START = pd.Timestamp("2025-03-04")   # 넥스트레이드 출범일 — 이전은 네이버 = 정규장


def yahoo_close(code, suffix):
    """야후 파이낸스 일봉 → Series(날짜 → 거래소 정규장 종가)"""
    j = _get(f"https://query1.finance.yahoo.com/v8/finance/chart/{code}{suffix}?range=2y&interval=1d")
    res = ((j or {}).get("chart") or {}).get("result") or []
    if not res:
        return None
    ts = res[0].get("timestamp") or []
    cl = (res[0].get("indicators", {}).get("quote") or [{}])[0].get("close") or []
    s = {pd.Timestamp(datetime.fromtimestamp(t, KST).date()): float(x) for t, x in zip(ts, cl) if x}
    return pd.Series(s, dtype=float).sort_index() if s else None


def krx_overlay(price, hi, lo, suffix, tol=0.005):
    """네이버 통합 종가를 거래소 정규장 종가로 교체.
    야후 값이 그날 네이버 고가~저가 안에 있을 때만 채택(분할 전 수정주가·이상값 차단). 실패 종목은 네이버 그대로"""
    cols = list(price.columns)

    def one(c):
        try:
            return yahoo_close(c, suffix)
        except Exception:
            return None
    got, changed = 0, 0
    price = price.copy()
    for c, ys in zip(cols, pmap(one, cols)):
        if ys is None:
            continue
        got += 1
        y = ys.reindex(price.index)
        ok = (y.notna() & (price.index >= NXT_START)
              & (y >= lo[c] * (1 - tol)) & (y <= hi[c] * (1 + tol)))
        changed += int((ok & ((y - price[c]).abs() > 0.5)).sum())
        price.loc[ok, c] = y[ok]
    print(f"  정규장 종가(야후) {got}/{len(cols)}종목 수신, 넥스트레이드 혼입 {changed}건 교정")
    if cols and got < len(cols) * 0.5:
        warn(f"야후 정규장 종가를 {got}/{len(cols)}종목만 받았습니다 — 나머지는 넥스트레이드가 섞인 네이버 종가입니다.")
    return price


def adjust_splits(price, extra=()):
    """하루 ±30%(가격제한폭)를 넘는 변동은 액면분할·병합 같은 기업행위로 보고 그 이전 가격을 비율만큼 보정.
    (데이터가 이미 수정주가면 이런 변동이 없으므로 아무것도 바뀌지 않음)
    extra(고가·저가 등)에도 종가와 같은 비율을 적용"""
    p = price.copy()
    extra = [x.copy() for x in extra]
    fixed = 0
    for c in p.columns:
        s = p[c]
        r = s / s.shift(1)
        bad = r[(r < 0.65) | (r > 1.45)].dropna()
        for d, ratio in bad.items():
            p.loc[p.index < d, c] = p.loc[p.index < d, c] * ratio
            for x in extra:
                if c in x.columns:
                    x.loc[x.index < d, c] = x.loc[x.index < d, c] * ratio
            fixed += 1
    if fixed:
        print(f"  분할·병합 추정 보정 {fixed}건")
    return (p, tuple(extra)) if extra else p


def fetch_real(ix, sectors, caps=None, name_map=None):
    stocks, source = fetch_constituents(ix, caps, name_map)
    caps = caps or {}
    stocks = [(c, n, cap or caps.get(c, 0)) for c, n, cap in stocks]
    price, vol, (hi, lo) = fetch_prices([c for c, *_ in stocks], with_volume=True, with_hl=True)
    price = krx_overlay(price, hi, lo, ix["suffix"])
    missing = [c for c, *_ in stocks if c not in price.columns or price[c].notna().sum() == 0]
    if missing:
        print(f"  시세 없음 {len(missing)}개 제외: {missing[:10]}")
    info = {c: {"name": n, "sector": sectors.get(c, "-"), "cap": cap}
            for c, n, cap in stocks if c not in missing}
    cols = list(info)
    price, (hi, lo) = adjust_splits(price[cols], (hi[cols], lo[cols]))
    vol = vol[cols]
    if price.shape[1] < ix["min"] * 0.8:
        raise RuntimeError(f"시세를 받은 종목이 너무 적습니다: {price.shape[1]}개")
    print(f"  거래일 {len(price)}일 ({price.index[0]:%Y-%m-%d}~{price.index[-1]:%Y-%m-%d})")
    return price, vol, info, source, (hi, lo)


def fetch_demo(ix, _sectors, _caps=None, _names=None):
    rng = np.random.default_rng(7 if ix["id"] == "kospi200" else 11)
    secs = ["반도체", "자동차", "화학", "은행", "바이오", "해운", "유틸리티", "인터넷", "2차전지", "소프트웨어"]
    n = 40 if ix["id"] == "kospi200" else 30
    days = pd.bdate_range(end=datetime.now(KST).date(), periods=HISTORY_DAYS)
    price, vol, info = {}, {}, {}
    for i in range(n):
        code = f"{(i + 1) * 1371 % 999999:06d}"
        r = rng.normal(rng.normal(0.0004, 0.0012), 0.018, len(days))
        price[code] = 50000 * np.exp(np.cumsum(r))
        vol[code] = rng.lognormal(12, 0.5, len(days))
        info[code] = {"name": f"{ix['name']} 샘플{i + 1}", "sector": secs[i % len(secs)],
                      "cap": int(rng.uniform(1e11, 4e14))}
    return pd.DataFrame(price, index=days), pd.DataFrame(vol, index=days), info, "demo", None


# ---------------------------------------------------------------- 계산
def streak(mask):
    arr = mask.to_numpy(dtype=bool)
    out = np.zeros(arr.shape, dtype=int)
    for i in range(len(arr)):
        out[i] = np.where(arr[i], (out[i - 1] if i else 0) + 1, 0)
    return pd.DataFrame(out, index=mask.index, columns=mask.columns)


def aligned(ma, periods):
    cond = None
    for a, b in zip(periods, periods[1:]):
        c = ma[a] > ma[b]
        cond = c if cond is None else (cond & c)
    return cond


def _r(v, nd=1):
    return None if v is None or pd.isna(v) else round(float(v), nd)


BREADTH_DAYS = 120


def breadth(price, sec_mask, full):
    """시장 체온계: 날짜별 정배열 종목 비율(%)"""
    valid = price.notna().sum(axis=1).replace(0, np.nan)
    out = {"dates": [d.strftime("%Y-%m-%d") for d in price.index[-BREADTH_DAYS:]]}
    for k, m in list(sec_mask.items()) + [("full", full)]:
        pct = (m.sum(axis=1) / valid * 100).iloc[-BREADTH_DAYS:]
        out[k] = [_r(v) for v in pct]
    return out


HORIZONS = [5, 10, 20]
START = 130          # 이평선(120일)이 안정된 뒤부터만 성적 계산

# ---------------------------------------------------------------- 초입·이탈 신호
# 기준값 (성적표를 보며 조정)
SQUEEZE = 3.0        # 이평선 밀집: 5·20·60일선 간격(%) 이하
VOL_MULT = 2.0       # 거래량 급증: 20일 평균의 몇 배
HOT = 15.0           # 과열: 20일선 대비 이격도(%)
DRAW = 8.0           # 고점 대비 하락(%)
RECENT = 3           # 초입 신호를 '최근'으로 보는 거래일 수
COOLDOWN = 20        # 같은 종목의 같은 신호는 20거래일 안에 한 번만 셈

EARLY = [
    {"id": "A", "name": "밀집 돌파", "desc": f"5·20·60일선이 {SQUEEZE:g}% 안에 모였다가 종가가 셋 모두를 위로 돌파"},
    {"id": "B", "name": "20일선 전환", "desc": "20일선(5일 기울기)이 하락에서 상승으로 바뀌고 종가가 20일선 위"},
    {"id": "C", "name": "거래량 신고가", "desc": f"종가가 직전 60일 고점 돌파 + 거래량 20일 평균 {VOL_MULT:g}배 이상"},
    {"id": "D", "name": "상대강도 개선", "desc": "20일 수익률 순위가 10일 전 하위 50%에서 상위 30%로 올라섬"},
]
EXITS = [
    {"id": "W1", "name": "20일선 이탈", "desc": "종가가 20일선 아래 (거래량 1.5배 이상이면 ‘대량’ 표시)"},
    {"id": "W2", "name": "단기 데드크로스", "desc": "5일선이 10일선 아래로"},
    {"id": "W3", "name": "과열 후 꺾임", "desc": f"최근 10일 중 이격도 +{HOT:g}% 이상이었다가 3일 연속 축소"},
    {"id": "W4", "name": f"고점 대비 −{DRAW:g}%", "desc": f"최근 20일 고점 대비 {DRAW:g}% 이상 하락"},
]


def _b(df):
    return df.fillna(False).astype(bool)


def recent(fire, n=RECENT):
    return fire.astype(int).rolling(n, min_periods=1).max().fillna(0).astype(bool)


def fresh(fire, n=None):
    """화면 표시용 '새로 켜짐': 직전 며칠(CAND_DAYS) 안에 같은 신호가 없었던 날만 (성적 계산용 20일 쿨다운과 구분)"""
    n = n or CAND_DAYS
    return fire & ~recent(fire.shift(1, fill_value=False), n)


def dedupe(fire, cooldown=COOLDOWN):
    """같은 종목에서 cooldown 거래일 안에 다시 켜진 신호는 버림 (중복 집계 방지)"""
    a = fire.to_numpy(dtype=bool)
    out = np.zeros_like(a)
    last = np.full(a.shape[1], -10 ** 9)
    for i in range(len(a)):
        hit = a[i] & (i - last > cooldown)
        out[i] = hit
        last[hit] = i
    out[:START] = False
    return pd.DataFrame(out, index=fire.index, columns=fire.columns)


def compute_signals(price, vol, ma, gap20, sec_mask):
    p = price
    hi = np.fmax(np.fmax(ma[5], ma[20]), ma[60])
    lo = np.fmin(np.fmin(ma[5], ma[20]), ma[60])
    width = (hi / lo - 1) * 100
    squeezed = recent(_b(width <= SQUEEZE), 5)
    above = _b(p > hi)
    A = squeezed.shift(1, fill_value=False) & above & ~above.shift(1, fill_value=False)

    s5 = ma[20] / ma[20].shift(5) - 1
    B = _b(s5 > 0) & _b(s5.shift(1) <= 0) & _b(p > ma[20])

    vavg = vol.shift(1).rolling(20, min_periods=10).mean()
    prior_hi = p.shift(1).rolling(60, min_periods=40).max()
    C = _b(p > prior_hi) & _b(vol >= VOL_MULT * vavg)

    rk = (p / p.shift(20) - 1).rank(axis=1, pct=True)
    d_state = _b(rk >= 0.7) & _b(rk.shift(10) <= 0.5)
    D = d_state & ~d_state.shift(1, fill_value=False)

    fires = {"A": A, "B": B, "C": C, "D": D}
    active = {k: recent(v) for k, v in fires.items()}
    escore = sum(v.astype(int) for v in active.values())

    W1 = _b(p < ma[20])
    W1vol = W1 & _b(vol >= 1.5 * vavg)
    W2 = _b(ma[5] < ma[10])
    W3 = (_b(gap20.rolling(10, min_periods=3).max() >= HOT) & _b(gap20 < gap20.shift(1))
          & _b(gap20.shift(1) < gap20.shift(2)) & _b(gap20.shift(2) < gap20.shift(3)))
    hi20 = p.rolling(20, min_periods=10).max()
    W4 = _b(p <= hi20 * (1 - DRAW / 100))
    warns = {"W1": W1, "W2": W2, "W3": W3, "W4": W4}
    wcount = sum(v.astype(int) for v in warns.values())
    aligned_any = sec_mask["short"] | sec_mask["mid"]
    was_aligned = recent(aligned_any, 5)          # 최근 5일 안에 정배열이었던 종목
    dd20 = (p / hi20 - 1) * 100
    return {"fires": fires, "active": active, "escore": escore, "rk": rk,
            "warns": warns, "W1vol": W1vol, "wcount": wcount, "was_aligned": was_aligned,
            "aligned_any": aligned_any, "dd20": dd20}


def market_series(price, sec_mask):
    valid = price.notna().sum(axis=1).replace(0, np.nan)
    short = sec_mask["short"].sum(axis=1) / valid * 100
    ew = (price / price.shift(1)).mean(axis=1).fillna(1).cumprod()   # 동일가중 지수
    return short, ew


def regime_flags(short, ew):
    d5 = short - short.shift(5)
    crash = d5 <= -20
    hollow = (ew >= ew.rolling(20, min_periods=10).max() * 0.98) & \
             (short <= short.rolling(20, min_periods=10).max() - 15)
    rebound = (short.rolling(10, min_periods=5).min() <= 20) & (d5 >= 15)
    return {"crash": crash.fillna(False), "hollow": hollow.fillna(False), "rebound": rebound.fillna(False)}


REGIME_TEXT = {
    "crash": ("warn", "급랭", "단기 정배열 비율이 5일 만에 20%p 이상 줄었습니다. (5년 검증: 이후 20일 성과는 평소와 비슷 — 매도 근거로는 약함)"),
    "hollow": ("danger", "속 빈 상승", "지수는 고점 근처인데 정배열 종목은 줄고 있습니다. (5년 검증: 이후 20일 수익이 평소보다 약 1%p 낮았음 — 신규 매수 신중)"),
    "rebound": ("good", "바닥 회복 신호", "정배열 비율이 바닥(20% 이하)에서 5일 만에 15%p 이상 반등. (5년 검증: 코스피는 좋았고 코스닥은 아니었음 — 참고)"),
}


SIG_T = 2.0         # 월별로 묶은 t값이 이 이상이면 '우연으로 보기 어려운 차이'
SIG_T_A = 2.5       # 규칙 A등급은 더 엄격하게 (규칙 16개를 동시에 시험하므로 우연 통과 방지)
MIN_MONTHS = 12
COST = 0.3          # 매매 비용(수수료+세금, 왕복 %): 평균 대비가 이보다 커야 의미
ENTRY_LAG = 1       # 신호는 장 마감 후에 알 수 있으므로 '다음 날 종가'에 산다고 가정


def fwd_ret(price, h, lag=ENTRY_LAG):
    """신호일 t → (t+lag) 종가에 사서 (t+lag+h) 종가에 판 수익률(%)"""
    return (price.shift(-(lag + h)) / price.shift(-lag) - 1) * 100


def month_t(vals, months):
    """같은 달의 신호끼리는 서로 닮았으므로(같은 장세), 달별 평균을 한 표본으로 보고 t값 계산.
    종목 수만큼 표본을 세면 신뢰도가 과장되기 때문."""
    if vals.size == 0:
        return None, 0
    df = pd.DataFrame({"v": vals, "m": months}).groupby("m")["v"].mean()
    k = len(df)
    if k < 3 or df.std(ddof=1) == 0:
        return None, k
    return float(df.mean() / (df.std(ddof=1) / np.sqrt(k))), k


def _stats(r, ex=None, months=None):
    keep = ~np.isnan(r) if ex is None else (~np.isnan(r) & ~np.isnan(ex))
    r = r[keep]
    if r.size == 0:
        return None
    out = {"n": int(r.size), "avg": _r(r.mean(), 2), "win": _r((r > 0).mean() * 100)}
    if ex is not None:
        e = ex[keep]
        out.update({"excess": _r(e.mean(), 2), "beat": _r((e > 0).mean() * 100)})
        if months is not None:
            t, k = month_t(e, months[keep])
            out.update({"t": _r(t, 1), "months": k,
                        "sig": bool(t is not None and k >= MIN_MONTHS and abs(t) >= SIG_T)})
    return out


def scorecard(price, sec_streak, sig, short, ew, regime):
    fwd = {h: fwd_ret(price, h) for h in HORIZONS}
    bench = {h: fwd[h].mean(axis=1) for h in HORIZONS}
    exc = {h: fwd[h].sub(bench[h], axis=0) for h in HORIZONS}
    hot = (short >= 50).to_numpy()[:, None]
    cold = (short <= 20).to_numpy()[:, None]
    T, N = price.shape
    mon_row = price.index.to_period("M").astype(str).to_numpy()
    MON = np.repeat(mon_row[:, None], N, axis=1)
    YEAR = np.repeat(price.index.year.to_numpy()[:, None], N, axis=1)

    def entry_row(sid, name, events):
        row = {"id": sid, "name": name, "h": {}}
        ev = events.to_numpy(dtype=bool)
        for h in HORIZONS:
            r, e = fwd[h].to_numpy(), exc[h].to_numpy()
            row["h"][str(h)] = _stats(np.where(ev, r, np.nan).ravel(), np.where(ev, e, np.nan).ravel(), MON.ravel())
        r20, e20 = fwd[20].to_numpy(), exc[20].to_numpy()
        row["hot"] = _stats(np.where(ev & hot, r20, np.nan).ravel(), np.where(ev & hot, e20, np.nan).ravel(), MON.ravel())
        row["cold"] = _stats(np.where(ev & cold, r20, np.nan).ravel(), np.where(ev & cold, e20, np.nan).ravel(), MON.ravel())
        # 연도별 20일 평균 대비 (일관성 확인용)
        yr = {}
        ee = np.where(ev, e20, np.nan)
        for y in sorted(set(YEAR[ev].tolist())):
            v = ee[(YEAR == y) & ev]
            v = v[~np.isnan(v)]
            if v.size >= 10:
                yr[str(y)] = {"excess": _r(v.mean(), 2), "n": int(v.size)}
        row["years"] = yr
        return row

    entries = [entry_row("short", "단기 정배열 신규", dedupe(sec_streak["short"] == 1)),
               entry_row("mid", "중기 정배열 신규", dedupe(sec_streak["mid"] == 1))]
    for e in EARLY:
        entries.append(entry_row(e["id"], f"{e['id']}. {e['name']}", dedupe(sig["fires"][e["id"]])))
    es = sig["escore"]
    entries.append(entry_row("E2", "초입 점수 2 이상", dedupe((es >= 2) & (es.shift(1) < 2))))

    # 이탈 경보 효과: 경보 뜬 정배열 종목 vs 같은 날 경보 없는 정배열 종목
    entry = price.shift(-ENTRY_LAG)
    fmin = price.iloc[::-1].rolling(20, min_periods=20).min().iloc[::-1].shift(-(ENTRY_LAG + 1))
    dd_next = ((fmin / entry - 1) * 100).to_numpy()
    r20 = fwd[20].to_numpy()
    base = sig["was_aligned"].to_numpy(dtype=bool)
    ctrl = sig["aligned_any"].to_numpy(dtype=bool) & (sig["wcount"].to_numpy() == 0)
    ctrl[:START] = False
    ctrl_ret = np.nanmean(np.where(ctrl, r20, np.nan))
    ctrl_dd = np.nanmean(np.where(ctrl, dd_next, np.nan))
    # 달별 '경보 없는 정배열 종목' 평균 (같은 달끼리 비교)
    cm = pd.Series(np.where(ctrl, r20, np.nan).ravel()).groupby(MON.ravel()).mean()
    exits = []
    ma60 = price.rolling(60, min_periods=60).mean()
    up60 = _b(ma60 > ma60.shift(5))
    l2 = sig["wcount"] >= 2
    defs = [(w["id"], w["name"], sig["warns"][w["id"]], None) for w in EXITS] + \
           [("L2", "경보 2개 이상 (▼ 전체)", l2, None),
            ("L2p", "▼ 눌림 (60일선 상승 중)", l2, up60),
            ("L2d", "▼ 하락 경고 (60일선 하락 중)", l2, ~up60)]
    for wid, name, m, flt in defs:
        ev = dedupe(m & ~m.shift(1, fill_value=False)).to_numpy(dtype=bool) & base
        if flt is not None:
            ev &= flt.to_numpy(dtype=bool)
        r, dd = np.where(ev, r20, np.nan).ravel(), np.where(ev, dd_next, np.nan).ravel()
        k = ~np.isnan(r) & ~np.isnan(dd)
        if k.sum() == 0:
            exits.append({"id": wid, "name": name, "n": 0})
            continue
        wm = pd.Series(r[k]).groupby(MON.ravel()[k]).mean()
        diff = (wm - cm.reindex(wm.index)).dropna()
        t = None
        if len(diff) >= 3 and diff.std(ddof=1) > 0:
            t = float(diff.mean() / (diff.std(ddof=1) / np.sqrt(len(diff))))
        exits.append({"id": wid, "name": name, "n": int(k.sum()), "ret20": _r(r[k].mean(), 2),
                      "dd20": _r(dd[k].mean(), 2), "ctrl20": _r(ctrl_ret, 2), "ctrl_dd": _r(ctrl_dd, 2),
                      "t": _r(t, 1), "months": int(len(diff)),
                      "sig": bool(t is not None and len(diff) >= MIN_MONTHS and abs(t) >= SIG_T)})

    # 국면 경보 효과: 경보 다음 20일 구성종목 평균(동일가중) 수익률
    ew20 = ((ew.shift(-(20 + ENTRY_LAG)) / ew.shift(-ENTRY_LAG) - 1) * 100)
    all20 = ew20.iloc[START:].mean()
    market = []
    for k, flag in regime.items():
        f = flag.copy()
        f.iloc[:START] = False
        ev = f & ~f.shift(1, fill_value=False)
        v = ew20[ev].dropna()
        market.append({"id": k, "name": REGIME_TEXT[k][1], "n": int(v.size),
                       "ret20": _r(v.mean(), 2) if v.size else None, "all20": _r(all20, 2)})
    first = price.index[START] if len(price) > START else price.index[0]
    return {"from": first.strftime("%Y-%m-%d"), "to": price.index[-1].strftime("%Y-%m-%d"),
            "entries": entries, "exits": exits, "market": market,
            "years": sorted({y for e in entries for y in e["years"]})}


# ---------------------------------------------------------------- 검증된 조합 규칙
# 5년 성적에서 쓸모가 보인 재료만 조합. 규칙은 미리 고정하고,
# 앞 기간과 뒤 기간 '둘 다' 통한 규칙만 화면 후보로 올린다(과거 맞추기 방지).
SPLIT = "2025-01-01"
HOLD_MARGIN = 0.15   # 어제 B였던 규칙은 평균 대비가 비용(0.3%)보다 0.15%p 이상 낮아져야 C로 내림
CAND_DAYS = 3        # 규칙이 최근 며칠 안에 켜진 종목을 오늘 후보로 보여 줄지 (늦을수록 성과가 떨어짐)

RULES = [
    {"id": "R1", "name": "거래량 신고가", "desc": "직전 60일 고점 돌파 + 거래량 20일 평균 2배 이상"},
    {"id": "R2", "name": "거래량 신고가 + 중기 정배열", "desc": "R1이 켜진 날 20>60>120일선 정배열 상태"},
    {"id": "R3", "name": "거래량 신고가 + 과열 아님", "desc": f"R1 + 20일선 대비 이격도 {HOT:g}% 미만"},
    {"id": "R4", "name": "거래량 신고가 + 속 빈 상승 아님", "desc": "R1 + 시장 '속 빈 상승' 경보가 없는 날"},
    {"id": "R5", "name": "중기 정배열 신규", "desc": "20>60>120일선 정배열이 새로 완성된 날"},
    {"id": "R6", "name": "중기 정배열 신규 + 최근 거래량 신고가", "desc": "R5 + 최근 20일 안에 R1이 있었음"},
    {"id": "R7", "name": "눌림목: 중기 정배열 중 20일선 이탈", "desc": "중기 정배열을 유지한 채 종가가 20일선 아래로 처음 내려온 날"},
    {"id": "R8", "name": "깊은 눌림목: 중기 정배열 중 고점 −8%", "desc": "중기 정배열을 유지한 채 20일 고점 대비 8% 이상 하락한 첫날"},
    {"id": "V0", "name": "저평가 종목 (매월 초)", "desc": f"PER·PBR이 모두 같은 업종 중간값보다 낮고 ROE {VAL_ROE:g}% 이상인 종목을 매달 첫 거래일에 산다고 가정 (비교 기준)"},
    {"id": "V1", "name": "저평가 + 중기 정배열 신규", "desc": "저평가 상태에서 20>60>120일선 정배열이 새로 완성된 날"},
    {"id": "V2", "name": "저평가 + 거래량 신고가", "desc": "저평가 상태에서 60일 고점을 거래량 2배 이상으로 돌파한 날"},
    {"id": "V3", "name": "저평가 + 단기 정배열 신규", "desc": "저평가 상태에서 5>10>20일선 정배열이 새로 완성된 날"},
]


def rule_fires(price, sig, sec_mask, sec_streak, gap20, regime, val=None):
    C = sig["fires"]["C"]
    mid = sec_mask["mid"]
    hollow = pd.DataFrame(np.repeat(regime["hollow"].to_numpy()[:, None], price.shape[1], axis=1),
                          index=price.index, columns=price.columns)
    mid_new = sec_streak["mid"] == 1
    W1, W4 = sig["warns"]["W1"], sig["warns"]["W4"]
    first = lambda m: m & ~m.shift(1, fill_value=False)
    if val is not None:
        cheap = val["cheap"]
        mon = pd.Series(price.index.to_period("M"), index=price.index)
        mfirst = (mon != mon.shift(1)).to_numpy()[:, None] & np.ones((1, price.shape[1]), dtype=bool)
        vf = {"V0": cheap & pd.DataFrame(mfirst, index=price.index, columns=price.columns),
              "V1": mid_new & cheap, "V2": C & cheap, "V3": (sec_streak["short"] == 1) & cheap}
    else:
        none = pd.DataFrame(False, index=price.index, columns=price.columns)
        vf = {k: none for k in ("V0", "V1", "V2", "V3")}
    return {**vf,
        "R1": C,
        "R2": C & mid,
        "R3": C & _b(gap20 < HOT),
        "R4": C & ~hollow,
        "R5": mid_new,
        "R6": mid_new & recent(C, 20),
        "R7": first(W1) & mid,
        "R8": first(W4) & mid,
    }


def grade_rules(price, fires, short=None, prev=None, rules=None, nodedupe=("V0",)):
    T, N = price.shape
    MON = np.repeat(price.index.to_period("M").astype(str).to_numpy()[:, None], N, axis=1)
    early = np.repeat((price.index < SPLIT)[:, None], N, axis=1)
    ret = {lag: fwd_ret(price, 20, lag) for lag in (ENTRY_LAG, 3)}
    exc = {lag: ret[lag].sub(ret[lag].mean(axis=1), axis=0).to_numpy() for lag in ret}
    out = []
    for rd in (rules or RULES):
        ev = (fires[rd["id"]] if rd["id"] in nodedupe else dedupe(fires[rd["id"]])).to_numpy(dtype=bool)   # 매달 1번짜리는 쿨다운 불필요

        def part(mask, lag=ENTRY_LAG):
            v = np.where(ev & mask, exc[lag], np.nan).ravel()
            r = np.where(ev & mask, ret[lag].to_numpy(), np.nan).ravel()
            k = ~np.isnan(v)
            if k.sum() < 20:
                return None
            t, m = month_t(v[k], MON.ravel()[k])
            return {"n": int(k.sum()), "excess": _r(v[k].mean(), 2), "beat": _r((v[k] > 0).mean() * 100),
                    "win": _r((r[k] > 0).mean() * 100), "avg": _r(r[k].mean(), 2), "t": _r(t, 1), "months": m}
        allp, tr, te = part(np.ones_like(ev)), part(early), part(~early)
        late = part(np.ones_like(ev), 3)            # 사흘 늦게 샀다면
        hot = cold = None
        if short is not None:
            hot = part(np.repeat((short >= 50).to_numpy()[:, None], N, axis=1))
            cold = part(np.repeat((short <= 20).to_numpy()[:, None], N, axis=1))
        ok_split = bool(tr and te and tr["excess"] > COST and te["excess"] > COST)
        t_all = (allp or {}).get("t") or 0
        months = (allp or {}).get("months") or 0
        grade = ("A" if ok_split and t_all >= SIG_T_A and months >= MIN_MONTHS
                 else "B" if ok_split and t_all >= 1.0 else "C")
        # 등급이 하루하루 흔들리지 않도록: 기준선 근처에서는 어제 등급 유지 (확실히 나빠져야 강등)
        held = False
        pg = (prev or {}).get(rd["id"])
        if pg in ("A", "B") and grade != pg and tr and te and allp:
            near_split = min(tr["excess"], te["excess"]) > COST - HOLD_MARGIN
            if pg == "A" and grade == "B" and t_all >= SIG_T_A - 0.3 and months >= MIN_MONTHS:
                grade, held = "A", True
            elif grade == "C" and near_split and t_all >= 1.0 - 0.3:
                grade, held = "B", True
        out.append({**rd, "all": allp, "train": tr, "test": te, "late": late, "hot": hot, "cold": cold,
                    "grade": grade, "held": held})
    return out


# ---------------------------------------------------------------- 실전 기록 (진짜 검증)
FWD_HORIZONS = [5, 10, 20]


def forward_log(ix_id, price, cands_today, today, gmap, rfires=None):
    """오늘의 A·B 후보(오늘 켜진 것만)를 종목당 하루 1건으로 기록해 두고, 이후 실제 성과를 매일 계산.
    규칙을 고를 때 본 적 없는 '미래' 데이터라서 가장 정직한 검증."""
    f = DATA / "forward" / f"{ix_id}.json"
    try:
        log = json.loads(f.read_text(encoding="utf-8"))
    except Exception:
        log = {"since": today, "items": []}
    # 예전 형식(규칙마다 1건)을 종목·날짜당 1건으로 합치기
    merged = {}
    for it in log["items"]:
        k = (it["date"], it["code"])
        m = merged.setdefault(k, {"date": it["date"], "code": it["code"], "name": it["name"],
                                  "rules": [], "grade": it.get("grade", "B")})
        for r in it.get("rules") or [it.get("rule")]:
            if r and r not in m["rules"]:
                m["rules"].append(r)
        if it.get("grade") == "A":
            m["grade"] = "A"
    items = sorted(merged.values(), key=lambda x: (x["date"], x["code"]))
    # 기록 날짜에 실제로 켜진 규칙만 남김 (전날 켜진 규칙이 다음 날로 잘못 기록된 것 정리)
    if rfires is not None:
        fixed = []
        for it in items:
            dt = pd.Timestamp(it["date"])
            if dt in price.index:
                it["rules"] = [r for r in it["rules"] if r in rfires and it["code"] in rfires[r].columns
                               and bool(rfires[r].loc[dt, it["code"]])]
            if it["rules"]:
                fixed.append(it)
        items = fixed
    seen = {i["code"] for i in items if (pd.Timestamp(today) - pd.Timestamp(i["date"])).days < 30}
    for c in cands_today:
        if c.get("ago", 9) != 0 or c["code"] in seen:
            continue
        rs = [r for r in c.get("r0", c["rules"]) if gmap.get(r) in ("A", "B")]   # 오늘 켜진 규칙만
        if rs:
            items.append({"date": today, "code": c["code"], "name": c["name"], "rules": rs,
                          "grade": "A" if any(gmap[r] == "A" for r in rs) else "B"})
            seen.add(c["code"])
    log["items"] = items
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(json.dumps(log, ensure_ascii=False), encoding="utf-8")

    # 성과 계산 (다음 날 종가 진입, 같은 기간 구성종목 평균 대비)
    idx = {d.strftime("%Y-%m-%d"): i for i, d in enumerate(price.index)}
    res = {str(h): [] for h in FWD_HORIZONS}
    rows = []
    for it in items:
        i = idx.get(it["date"])
        row = {"date": it["date"], "name": it["name"], "code": it["code"], "rules": it["rules"], "grade": it["grade"]}
        if i is not None and it["code"] in price.columns and i + ENTRY_LAG < len(price):
            j0 = i + ENTRY_LAG
            p0 = price.iloc[j0]
            row["entry"] = _r(p0[it["code"]], 0)
            for h in FWD_HORIZONS:
                j1 = min(j0 + h, len(price) - 1)
                p1 = price.iloc[j1]
                r = (p1[it["code"]] / p0[it["code"]] - 1) * 100
                ex = r - ((p1 / p0 - 1) * 100).mean()
                if np.isnan(r):
                    continue
                if j0 + h < len(price):
                    res[str(h)].append(ex)
                    row[f"x{h}"] = _r(ex, 1)
                elif "now" not in row:
                    row["now"] = _r(ex, 1)          # 아직 기간이 안 끝난 것: 지금까지
                    row["days"] = j1 - j0
        rows.append(row)
    summ = {h: ({"n": len(v), "excess": _r(np.mean(v), 2), "beat": _r(np.mean(np.array(v) > 0) * 100)}
                if v else {"n": 0}) for h, v in res.items()}
    return {"since": log["since"], "logged": len(items), "h": summ, "items": rows[::-1][:60]}


# ---------------------------------------------------------------- 윌리엄스 %R (관찰용 — 기존 신호·규칙에는 쓰지 않음)
WR_N = 14          # 기간(거래일)
WR_PULL = -80.0    # 이 이하면 '눌림'(최근 14일 범위의 하단 20%)


WR_TESTS = [
    {"id": "WT0", "name": "중기 정배열 종목 (매월 초, 비교 기준)", "desc": "중기 정배열 종목을 매달 첫 거래일에 산다고 가정 — 아래 줄들이 이보다 나아야 %R이 쓸모 있음"},
    {"id": "WT1", "name": "정배열 + %R −80 아래로 진입", "desc": "중기 정배열 종목의 %R이 −80 이하로 처음 내려간 날 (바닥권 진입)"},
    {"id": "WT2", "name": "정배열 + %R −80 위로 복귀 (바닥 탈출)", "desc": "−80 이하였던 %R이 −80 위로 다시 올라온 날"},
    {"id": "WT3", "name": "정배열 + %R −20 위로 진입 (꼭대기)", "desc": "%R이 −20 이상으로 처음 올라간 날 (최근 2주 꼭대기)"},
    {"id": "WT4", "name": "정배열 + %R −20 아래로 이탈 (꼭대기 이탈)", "desc": "−20 이상이던 %R이 −20 아래로 내려온 날"},
    {"id": "WT7", "name": "역배열 종목 (매월 초, 비교 기준)", "desc": "20<60<120일선 역배열(하락 추세) 종목을 매달 첫 거래일에 산다고 가정"},
    {"id": "WT5", "name": "역배열 + 2주 저점 근처로 내려온 날", "desc": "역배열 종목의 %R이 −80 이하로 처음 내려간 날"},
    {"id": "WT6", "name": "역배열 + 2주 저점 근처에서 벗어난 날", "desc": "역배열 종목의 %R이 −80 이하에서 −80 위로 올라온 날 (반등 시작)"},
]


def wr_test_fires(price, wr, mid, rev=None):
    """%R 기준선(−80, −20)을 지나는 날을 5년치로 검증하기 위한 사건 (관찰용 — 후보·등급과 무관)"""
    lo, hi = _b(wr <= WR_PULL), _b(wr >= -20)
    lo_p, hi_p = lo.shift(1, fill_value=False), hi.shift(1, fill_value=False)
    valid = wr.notna() & wr.shift(1).notna()
    mon = pd.Series(price.index.to_period("M"), index=price.index)
    mfirst = pd.DataFrame(np.repeat((mon != mon.shift(1)).to_numpy()[:, None], price.shape[1], axis=1),
                          index=price.index, columns=price.columns)
    return {"WT0": mid & mfirst,
            "WT1": mid & valid & lo & ~lo_p,
            "WT2": mid & valid & ~lo & lo_p,
            "WT3": mid & valid & hi & ~hi_p,
            "WT4": mid & valid & ~hi & hi_p,
            **({} if rev is None else {
                "WT7": rev & mfirst,
                "WT5": rev & valid & lo & ~lo_p,
                "WT6": rev & valid & ~lo & lo_p})}


def williams_r(price, hl=None, n=WR_N):
    """%R = (14일 최고가 − 종가) / (14일 최고가 − 최저가) × −100.  0(꼭대기) ~ −100(바닥)
    고가·저가가 없으면(데모) 종가로 대신 계산"""
    hi, lo = hl if hl is not None else (price, price)
    hi = hi.reindex_like(price).fillna(price)
    lo = lo.reindex_like(price).fillna(price)
    hh = hi.rolling(n, min_periods=n).max()
    ll = lo.rolling(n, min_periods=n).min()
    rng = (hh - ll).replace(0, np.nan)
    return (hh - price) / rng * -100


def forward_wr(ix_id, price, wr, trend_mask, info, today):
    """관찰 기록: '중기 정배열 전체' vs '중기 정배열 + %R 눌림(−80 이하로 처음 들어간 날)'의 이후 성과.
    기록 시작일 이후 데이터만 쓰므로 실전 기록과 같은 '미래' 검증. 기준값은 처음 정한 그대로 고정."""
    f = DATA / "forward" / f"{ix_id}_wr.json"
    try:
        log = json.loads(f.read_text(encoding="utf-8"))
    except Exception:
        log = {"since": today, "n": WR_N, "pull": WR_PULL, "trend": "mid"}
    since = pd.Timestamp(log["since"])
    pull = _b(wr <= log["pull"])
    ev = dedupe(trend_mask & pull & ~pull.shift(1, fill_value=False))   # 같은 종목은 20거래일에 1번
    idx = price.index
    i0 = int(np.searchsorted(idx, since))
    res = {"base": {str(h): [] for h in FWD_HORIZONS}, "pull": {str(h): [] for h in FWD_HORIZONS}}
    rows = []
    for i in range(i0, len(idx)):
        j0 = i + ENTRY_LAG
        on_ev = ev.iloc[i]
        for t in on_ev[on_ev].index:
            rows.append({"date": idx[i].strftime("%Y-%m-%d"), "code": t, "name": info[t]["name"],
                         "wr": _r(wr.iloc[i][t], 0)})
        if j0 >= len(idx):
            continue
        p0 = price.iloc[j0]
        for h in FWD_HORIZONS:
            if j0 + h >= len(idx):
                continue
            p1 = price.iloc[j0 + h]
            r = (p1 / p0 - 1) * 100
            ex = r - r.mean()
            m = trend_mask.iloc[i]
            res["base"][str(h)] += [v for v in ex[m[m].index] if not np.isnan(v)]
            res["pull"][str(h)] += [v for v in ex[on_ev[on_ev].index] if not np.isnan(v)]
    summ = {g: {h: ({"n": len(v), "excess": _r(np.mean(v), 2), "beat": _r(np.mean(np.array(v) > 0) * 100)}
                    if v else {"n": 0}) for h, v in d.items()} for g, d in res.items()}
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(json.dumps(log, ensure_ascii=False), encoding="utf-8")
    return {**log, "h": summ, "events": len(rows), "items": rows[::-1][:40]}


# ---------------------------------------------------------------- 종목 차트 (진입·경고 시점 표시)
CHART_DAYS = 120      # 화면에 보이는 기간
CHART_PAD = 120       # 120일선 계산용 앞 구간 (화면에는 최근 120일만)


def chart_data(ix_id, price, info, rfires, gmap, sig, val=None):
    n = CHART_DAYS + CHART_PAD
    p = price.iloc[-n:]
    off = len(price) - len(p)
    buys = {r: fresh(f).to_numpy(dtype=bool) for r, f in rfires.items()}   # 🔔 그날 신호와 같은 기준
    lvl2 = _b(sig["wcount"] >= 2) & sig["was_aligned"]
    sell = dedupe(lvl2 & ~lvl2.shift(1, fill_value=False)).to_numpy(dtype=bool)
    ma60 = price.rolling(60, min_periods=60).mean()
    up60 = _b(ma60 > ma60.shift(5)).to_numpy(dtype=bool)        # 60일선이 오르는 중이면 '눌림'
    p20 = price.rolling(20, min_periods=20).mean()
    wnames = list(sig["warns"].keys())
    warr = {w: sig["warns"][w].to_numpy(dtype=bool) for w in wnames}
    stocks = {}
    for j, t in enumerate(price.columns):
        c = p[t].to_numpy(dtype=float)
        if np.isnan(c).all():
            continue
        close = [None if np.isnan(v) else (round(v) if v >= 1000 else round(v, 2)) for v in c]
        b, x = [], []
        for i in range(CHART_PAD, len(p)):
            gi = off + i
            rs = [r for r in buys if buys[r][gi, j]]
            if rs:
                b.append([i, rs])
            if sell[gi, j]:
                x.append([i, [w for w in wnames if warr[w][gi, j]], "pull" if up60[gi, j] else "down"])
        # 손절선 재료: 20일선, 최근 20일 하루 평균 변동폭(%)
        dchg = (p[t] / p[t].shift(1) - 1).abs().iloc[-20:].mean() * 100
        stocks[t] = {"n": info[t]["name"], "c": close, "b": b, "x": x,
                     "m20": _r(p20[t].iloc[-1], 0), "dv": _r(dchg, 2)}
        if val is not None:
            stocks[t]["v"] = [_r(val["per"][t].iloc[-1]), _r(val["pbr"][t].iloc[-1], 2), _r(val["roe"][t].iloc[-1]),
                              bool(val["cheap"][t].iloc[-1])]
    out = {"dates": [d.strftime("%Y-%m-%d") for d in p.index], "pad": CHART_PAD,
           "grades": gmap, "stocks": stocks}
    (DATA / ix_id / "charts.json").write_text(json.dumps(out, ensure_ascii=False, separators=(",", ":")),
                                              encoding="utf-8")


def build(ix, price, vol, info, source, demo, updated, fund=None, hl=None):
    out_dir = DATA / ix["id"]
    all_p = sorted({p for s in SECTIONS for p in s["mas"]} | set(FULL_MAS))
    ma = {p: price.rolling(p, min_periods=p).mean() for p in all_p}
    ma[0] = price
    full = aligned(ma, [0] + FULL_MAS).fillna(False)
    sec_mask = {s["id"]: aligned(ma, s["mas"]).fillna(False) for s in SECTIONS}
    sec_streak = {k: streak(v) for k, v in sec_mask.items()}

    # --- 과열(이격도)·품질 점수 재료
    gap20 = (price / ma[20] - 1) * 100                              # 20일선 대비 이격도(%)
    spread = (ma[5] / ma[20] - 1) * 100                             # 이평선 간격
    slope20 = (ma[20] / ma[20].shift(5) - 1) * 100                  # 20일선 5일 기울기
    volr = vol.rolling(5, min_periods=3).mean() / vol.rolling(20, min_periods=10).mean()  # 거래량 증가
    hi52 = price / price.rolling(250, min_periods=120).max()        # 52주 고점 대비
    parts = [spread, slope20, volr, hi52]
    score = sum(p.rank(axis=1, pct=True) for p in parts) / len(parts) * 100

    wr = williams_r(price, hl)                                      # 관찰용 %R
    sig = compute_signals(price, vol, ma, gap20, sec_mask)
    up60 = _b(ma[60] > ma[60].shift(5))
    # 그날의 하락 경고/눌림: 정배열이던 종목에서 경보 2개 이상이 처음 켜진 날 (차트의 ▼·▽와 같은 기준)
    lvl2 = _b(sig["wcount"] >= 2) & sig["was_aligned"]
    sell_ev = dedupe(lvl2 & ~lvl2.shift(1, fill_value=False))
    mshort, ew = market_series(price, sec_mask)
    BREADTH_FULL[ix["id"]] = mshort
    regime = regime_flags(mshort, ew)
    val = value_panel(price, info, fund)
    rfires = rule_fires(price, sig, sec_mask, sec_streak, gap20, regime, val)
    try:
        prev = {r["id"]: r["grade"] for r in json.loads((out_dir / "dates.json").read_text(encoding="utf-8")).get("rules", [])}
    except Exception:
        prev = {}
    rgrades = grade_rules(price, rfires, mshort, None if demo else prev)
    gmap = {g["id"]: g["grade"] for g in rgrades}
    ractive = {k: recent(v, CAND_DAYS) for k, v in rfires.items() if k != "V0"}
    fresh_fires = {k: fresh(v) for k, v in rfires.items() if k != "V0"}   # V0는 비교 기준이라 후보에서 제외

    def vinfo(d, t):
        if val is None:
            return {}
        g = lambda k, nd=1: _r(val[k].loc[d, t], nd)
        per = g("per")
        return {"per": per, "pbr": g("pbr", 2), "roe": g("roe"), "vs": g("vscore", 0),
                "cheap": bool(val["cheap"].loc[d, t]), "oneoff": bool(per is not None and per < LOW_PER)}

    out_dir.mkdir(parents=True, exist_ok=True)
    dates = list(price.index[-SNAPSHOT_DAYS:])
    flow = {s["id"]: {} for s in SECTIONS}  # {section: {sector: [count per date]}}

    for di, d in enumerate(dates):
        prev = price.index[price.index.get_loc(d) - 1]
        sections = []
        for s in SECTIONS:
            m_today, st = sec_mask[s["id"]].loc[d], sec_streak[s["id"]].loc[d]
            m_prev, st_prev = sec_mask[s["id"]].loc[prev], sec_streak[s["id"]].loc[prev]
            items = [{"code": t, **info[t], "days": int(st[t]), "full": bool(full.loc[d, t]),
                      "gap": _r(gap20.loc[d, t]), "score": _r(score.loc[d, t], 0),
                      "volr": _r(volr.loc[d, t], 2), "wr": _r(wr.loc[d, t], 0),
                      # 이동평균은 늦게 따라오므로, 종가가 이미 꺾였거나 큰 흐름이 하락이면 표시 (정배열 판정 자체는 그대로)
                      "x5": bool(price.loc[d, t] < ma[5].loc[d, t]),
                      "bigdn": bool(ma[60].loc[d, t] < ma[120].loc[d, t] and price.loc[d, t] < ma[60].loc[d, t])}
                     for t in m_today[m_today].index]
            dropped = [{"code": t, "name": info[t]["name"], "days": int(st_prev[t])}
                       for t in m_prev[m_prev & ~m_today].index]
            sections.append({"id": s["id"], "title": s["title"], "mas": s["mas"],
                              "items": sorted(items, key=lambda x: (-x["days"], -x["cap"])),
                              "dropped": dropped})
            for it in items:
                flow[s["id"]].setdefault(it["sector"], [0] * len(dates))[di] += 1
        # 초입 후보: 최근 3일 안에 켜진 초입 신호가 하나 이상
        es = sig["escore"].loc[d]
        early = []
        for t in es[es >= 1].index:
            early.append({"code": t, **info[t], "escore": int(es[t]),
                          "signals": [e["id"] for e in EARLY if sig["active"][e["id"]].loc[d, t]],
                          "rs": _r(sig["rk"].loc[d, t] * 100, 0), "gap": _r(gap20.loc[d, t]),
                          "aligned": [x["id"] for x in SECTIONS if sec_mask[x["id"]].loc[d, t]]})
        # 아직 단기 정배열이 아닌(진짜 초입) 종목을 위로
        early.sort(key=lambda x: (-x["escore"], "short" in x["aligned"], -(x["rs"] or 0)))
        # 이탈 경보: 최근 5일 안에 정배열이었던 종목 중 경보가 켜진 것
        wc = sig["wcount"].loc[d]
        wa = sig["was_aligned"].loc[d]
        exits = []
        for t in wc[(wc >= 1) & wa].index:
            exits.append({"code": t, **info[t], "level": int(wc[t]),
                          "warns": [w["id"] for w in EXITS if sig["warns"][w["id"]].loc[d, t]],
                          "bigvol": bool(sig["W1vol"].loc[d, t]), "gap": _r(gap20.loc[d, t]),
                          "dd": _r(sig["dd20"].loc[d, t]),
                          "up60": bool(up60.loc[d, t]),
                          "aligned": [x["id"] for x in SECTIONS if sec_mask[x["id"]].loc[d, t]]})
        exits.sort(key=lambda x: (-x["level"], x["dd"] if x["dd"] is not None else 0))
        # 검증된 후보: 최근 5일 안에 규칙이 켜진 종목 (등급과 함께)
        # 그날 신호 (종목 옆 배지용): ▲ 그날 켜진 규칙, ▼/▽ 그날 처음 뜬 경고
        day_sig = {}
        for rid, f in fresh_fires.items():
            row = f.loc[d]
            for t in row[row].index:
                day_sig.setdefault(t, {}).setdefault("u", []).append(rid)
        se = sell_ev.loc[d]
        for t in se[se].index:
            day_sig.setdefault(t, {})["d"] = "pull" if bool(up60.loc[d, t]) else "down"
        for t, v in day_sig.items():
            if v.get("u"):
                v["g"] = min((gmap[r] for r in v["u"]), key=lambda g: {"A": 0, "B": 1, "C": 2}[g])
        today_list = sorted(({"code": t, **info[t], **v, "gap": _r(gap20.loc[d, t]),
                              "aligned": [x["id"] for x in SECTIONS if sec_mask[x["id"]].loc[d, t]]}
                             for t, v in day_sig.items()),
                            key=lambda x: ({"A": 0, "B": 1, "C": 2}.get(x.get("g"), 3), -(x["cap"] or 0)))
        cands = {}
        pos = price.index.get_loc(d)
        for rid, act in ractive.items():
            row = act.loc[d]
            for t in row[row].index:
                c = cands.setdefault(t, {"code": t, **info[t], **vinfo(d, t), "rules": [], "gap": _r(gap20.loc[d, t]), "ago": 9,
                                         "aligned": [x["id"] for x in SECTIONS if sec_mask[x["id"]].loc[d, t]]})
                c["rules"].append(rid)
                if bool(rfires[rid].loc[d, t]):
                    c.setdefault("r0", []).append(rid)
                fired = rfires[rid][t].iloc[max(0, pos - CAND_DAYS + 1):pos + 1].to_numpy()
                hits = np.where(fired)[0]
                if hits.size:
                    c["ago"] = min(c["ago"], int(len(fired) - 1 - hits[-1]))
        rank = {"A": 0, "B": 1, "C": 2}
        for c in cands.values():
            c["best"] = min((gmap[r] for r in c["rules"]), key=lambda g: rank[g])
        cands = sorted(cands.values(), key=lambda c: (rank[c["best"]], c["ago"], -len(c["rules"]), -(c["cap"] or 0)))
        alerts = [{"kind": REGIME_TEXT[k][0], "title": REGIME_TEXT[k][1], "desc": REGIME_TEXT[k][2]}
                  for k, f in regime.items() if bool(f.loc[d])]
        # 저평가 목록: 오늘 저평가 조건을 만족하는 종목 (추세 상태·최근 규칙과 함께)
        value = []
        if val is not None:
            ch = val["cheap"].loc[d]
            for t in ch[ch].index:
                value.append({"code": t, **info[t], **vinfo(d, t), "gap": _r(gap20.loc[d, t]),
                              "aligned": [x["id"] for x in SECTIONS if sec_mask[x["id"]].loc[d, t]],
                              "rules": [r for r, act in ractive.items() if bool(act.loc[d, t])]})
            value.sort(key=lambda x: -(x["vs"] or 0))
        out = {"date": d.strftime("%Y-%m-%d"), "updated": updated, "index": ix["name"],
               "universe": len(info), "source": source, "demo": demo, "sections": sections,
               "early": early[:60], "exits": exits[:60], "alerts": alerts, "cands": cands[:80],
               "value": value[:80], "has_value": val is not None,
               "sig": {t: v for t, v in day_sig.items()}, "today": today_list}
        (out_dir / f"{out['date']}.json").write_text(json.dumps(out, ensure_ascii=False), encoding="utf-8")

    keep = {d.strftime("%Y-%m-%d") for d in dates}
    for f in out_dir.glob("????-??-??.json"):
        if f.stem not in keep:
            f.unlink()
    chart_data(ix["id"], price, info, {k: v for k, v in rfires.items() if k != "V0"}, gmap, sig, val)
    fwd_summary = None if demo else forward_log(ix["id"], price, cands, dates[-1].strftime("%Y-%m-%d"), gmap, rfires)
    wr_summary = None   # %R 관찰 기록은 5년 검증(⑥-1)으로 대체 — 검증상 쓸모가 없어 중단
    rev = _b(ma[20] < ma[60]) & _b(ma[60] < ma[120])
    wr_test = grade_rules(price, wr_test_fires(price, wr, sec_mask["mid"], rev), mshort,
                          rules=WR_TESTS, nodedupe=("WT0", "WT7"))
    meta = {"wr_test": wr_test, "regime_now": _r(mshort.iloc[-1]), "forward": fwd_summary, "forward_wr": wr_summary, "cost": COST, "dates": sorted(keep, reverse=True), "updated": updated, "demo": demo, "source": source,
            "breadth": breadth(price, sec_mask, full),
            "scorecard": scorecard(price, sec_streak, sig, mshort, ew, regime),
            "defs": {"early": EARLY, "exits": EXITS}, "rules": rgrades, "split": SPLIT}
    (out_dir / "dates.json").write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")

    universe = {}
    for t in info:
        universe[info[t]["sector"]] = universe.get(info[t]["sector"], 0) + 1
    print(f"  저장 완료: {out_dir.name} (최신 {meta['dates'][0]})")
    last = sections  # 가장 최근 기준일의 섹션 (루프 마지막)
    b = meta["breadth"]
    summary = {"early": [], "cands": [c for c in cands if c["best"] in ("A", "B")],
               "exits": [e for e in exits if e["level"] >= 2], "alerts": alerts,
               "name": ix["name"], "date": meta["dates"][0],
               "short": b["short"][-1], "short5": b["short"][-1] - b["short"][-6] if len(b["short"]) > 5 else 0,
               "sections": [{"title": x["title"],
                             "count": len(x["items"]),
                             "new": sorted([i for i in x["items"] if i["days"] == 1], key=lambda i: -(i["score"] or 0)),
                             "dropped": x["dropped"],
                             "hot": [i for i in x["items"] if (i["gap"] or 0) >= 15]} for x in last]}
    return {"name": ix["name"], "dates": [d.strftime("%Y-%m-%d") for d in dates],
            "universe": universe, "flow": flow}, summary


# ---------------------------------------------------------------- ETF·미국 추이
CONFIG = ROOT / "config" / "groups.json"
TREND_DAYS = 500   # 약 2년


def _yf_close(tickers):
    import yfinance as yf
    raw = yf.download(tickers, period="2y", interval="1d", auto_adjust=True,
                      progress=False, threads=True)
    close = raw["Close"] if isinstance(raw.columns, pd.MultiIndex) else raw[["Close"]]
    if not isinstance(raw.columns, pd.MultiIndex):
        close.columns = tickers
    close.index = pd.to_datetime(close.index).tz_localize(None).normalize()
    return close.sort_index()


def build_trend(market, groups, demo, updated):
    """market: 'kr' | 'us'  →  data/{market}_trend.json"""
    def ticker(code):
        return code + ".KS" if market == "kr" else code

    codes = [it["code"] for g in groups for it in g["items"]]
    if demo:
        rng = np.random.default_rng(3 if market == "kr" else 5)
        days = pd.bdate_range(end=datetime.now(KST).date(), periods=TREND_DAYS)
        close = pd.DataFrame({ticker(c): 10000 * np.exp(np.cumsum(rng.normal(0.0003, 0.02, len(days))))
                              for c in codes}, index=days)
    elif market == "kr":
        # 국내: 네이버 차트 (참고 대시보드와 같은 출처)
        close = fetch_prices(codes, count=TREND_DAYS)
        close.columns = [ticker(c) for c in close.columns]
    else:
        # 미국: 야후 파이낸스 (참고 대시보드와 같은 출처)
        close = _yf_close([ticker(c) for c in codes])
        # 환율(KRW=X)처럼 아시아 시간에도 거래되는 것 때문에 미국 장이 안 열린 날짜가 생기면
        # 다른 종목이 전날 값으로 채워져 '1일 변동 0%'가 되므로, 절반 이상 값이 있는 날만 남김
        close = close[close.notna().mean(axis=1) >= 0.5]
    close = close.tail(TREND_DAYS)

    out_groups = []
    for g in groups:
        series = []
        for it in g["items"]:
            col = ticker(it["code"])
            if col not in close or close[col].notna().sum() < 5:
                warn(f"{it['name']}({it['code']}) 시세 없음 — groups.json 코드를 확인하세요.")
                continue
            v = close[col].ffill()
            series.append({"code": it["code"], "name": it["name"],
                           "close": [None if pd.isna(x) else round(float(x), 4) for x in v]})
        if series:
            out_groups.append({"name": g["name"], "series": series})
    out = {"updated": updated, "demo": demo, "market": market,
           "dates": [d.strftime("%Y-%m-%d") for d in close.index], "groups": out_groups}
    DATA.mkdir(exist_ok=True)
    (DATA / f"{market}_trend.json").write_text(json.dumps(out, ensure_ascii=False), encoding="utf-8")
    print(f"  저장 완료: {market}_trend.json (묶음 {len(out_groups)}개, 최신 {out['dates'][-1]})")


# ---------------------------------------------------------------- 🌡️ 바닥·고점 지표판 (시장 전체)
BREADTH_FULL = {}          # 지수별 단기 정배열 비율(전체 기간) — build()가 채움
GAUGE_DAYS = 5200          # 약 20년
GAUGE_COOL = 60            # 같은 신호는 60거래일(약 3개월)에 1번만 셈 → 서로 다른 '국면'으로 셈
GAUGE_H = [20, 60, 120]


def _episodes(flag, cool=GAUGE_COOL):
    """True가 처음 켜진 날만, 앞 신호와 cool일 이상 떨어진 것만"""
    f = flag.fillna(False).astype(bool).to_numpy()
    out, last = np.zeros(len(f), bool), -10 ** 9
    for i in range(1, len(f)):
        if f[i] and not f[i - 1] and i - last >= cool:
            out[i], last = True, i
    return pd.Series(out, index=flag.index)


def _fwd_stats(px, ev):
    """신호 다음 날 종가에 지수를 샀다면 20·60·120일 뒤 수익률 vs 아무 날이나 샀을 때"""
    res = {}
    for h in GAUGE_H:
        f = (px.shift(-(1 + h)) / px.shift(-1) - 1) * 100
        base = f.dropna()
        v = f[ev].dropna()
        res[str(h)] = {"n": int(len(v)), "avg": _r(v.mean(), 1) if len(v) else None,
                       "win": _r((v > 0).mean() * 100, 0) if len(v) else None,
                       "base": _r(base.mean(), 1), "base_win": _r((base > 0).mean() * 100, 0)}
    return res


def _vix_on(dates, vix):
    """한국 날짜 t에 쓸 수 있는 VIX = t 이전 마지막 미국 종가"""
    if vix is None or not len(vix):
        return pd.Series(np.nan, index=dates)
    idx = np.searchsorted(vix.index.values, dates.values, side="left") - 1
    vals = np.where(idx >= 0, vix.to_numpy()[np.clip(idx, 0, None)], np.nan)
    return pd.Series(vals, index=dates)


def gauge_signals(px, vix_k, breadth=None):
    ma120 = px.rolling(120, min_periods=120).mean()
    gap = (px / ma120 - 1) * 100
    dd = (px / px.rolling(252, min_periods=60).max() - 1) * 100
    vmax10 = vix_k.rolling(10, min_periods=1).max()
    sig = {
        "gap_lo": ("바닥", "120일선 대비 −10% 아래로 하락", gap <= -10),
        "dd20": ("바닥", "1년 고점 대비 −20% 이상 하락", dd <= -20),
        "vix_turn": ("바닥", "VIX 30 이상 급등 후 20% 이상 꺾임", (vmax10 >= 30) & (vix_k <= vmax10 * 0.8)),
        "gap_hi": ("고점", "120일선 대비 +15% 위로 과열", gap >= 15),
        "vix_calm": ("고점", "VIX 13 아래 (방심)", vix_k < 13),
    }
    if breadth is not None:
        b = breadth.reindex(px.index)
        bmin10, bmax10 = b.rolling(10, min_periods=1).min(), b.rolling(10, min_periods=1).max()
        sig["br_up"] = ("바닥", "체온계 10% 이하 → 20% 이상 회복", (bmin10 <= 10) & (b >= 20))
        sig["br_dn"] = ("고점", "체온계 70% 이상 → 50% 아래로 꺾임", (bmax10 >= 70) & (b < 50))
    now = {"gap": _r(gap.iloc[-1], 1), "dd": _r(dd.iloc[-1], 1), "vix": _r(vix_k.iloc[-1], 1),
           "vix_max10": _r(vmax10.iloc[-1], 1),
           "breadth": None if breadth is None else _r(breadth.reindex(px.index).iloc[-1], 1),
           "br_min10": None if breadth is None else _r(breadth.reindex(px.index).rolling(10, min_periods=1).min().iloc[-1], 1)}
    return sig, now


def build_gauge(demo, updated):
    """코스피·코스닥 지수 약 20년 + VIX로 바닥·고점 신호를 검증하고 오늘 위치를 저장"""
    if demo:
        rng = np.random.default_rng(11)
        days = pd.bdate_range(end=datetime.now(KST).date(), periods=GAUGE_DAYS)
        idx = {k: pd.Series(1000 * np.exp(np.cumsum(rng.normal(0.0003, 0.012, len(days)))), index=days)
               for k in ("KOSPI", "KOSDAQ")}
        vix = pd.Series(np.clip(18 + np.cumsum(rng.normal(0, 1.2, len(days))) * 0.3, 9, 80), index=days)
    else:
        idx = {}
        for k in ("KOSPI", "KOSDAQ"):
            try:
                df = naver_history(k, GAUGE_DAYS)
                idx[k] = df["close"].replace(0, np.nan).dropna()
            except Exception as e:
                warn(f"{k} 지수 이력 실패: {e}")
        try:
            import yfinance as yf
            raw = yf.download("^VIX", period="25y", interval="1d", auto_adjust=True, progress=False)
            v = raw["Close"]
            v = v.iloc[:, 0] if isinstance(v, pd.DataFrame) else v
            v.index = pd.to_datetime(v.index).tz_localize(None).normalize()
            vix = v.dropna().sort_index()
        except Exception as e:
            warn(f"VIX 이력 실패: {e}")
            vix = None
    out = {"updated": updated, "demo": demo, "cool": GAUGE_COOL, "markets": []}
    for k, name, bid in (("KOSPI", "코스피", "kospi200"), ("KOSDAQ", "코스닥", "kosdaq150")):
        px = idx.get(k)
        if px is None or len(px) < 300:
            continue
        px = drop_intraday(px.to_frame("c"))["c"]
        vix_k = _vix_on(px.index, vix)
        br = BREADTH_FULL.get(bid)
        sig, now = gauge_signals(px, vix_k, br)
        tests, events = [], []
        for sid, (kind, label, flag) in sig.items():
            ev = _episodes(flag)
            tests.append({"id": sid, "kind": kind, "name": label, "h": _fwd_stats(px, ev),
                          "from": (br.dropna().index[0] if sid.startswith("br") and br is not None else
                                   (vix_k.dropna().index[0] if sid.startswith("vix") else px.index[0])).strftime("%Y-%m-%d"),
                          "active": bool(flag.fillna(False).iloc[-5:].any())})
            pos = {d: i for i, d in enumerate(px.index)}
            for d in ev[ev].index:
                i = pos[d]
                e = {"date": d.strftime("%Y-%m-%d"), "id": sid, "kind": kind}
                for h in (60, 120):
                    if i + 1 + h < len(px):
                        e[f"r{h}"] = _r((px.iloc[i + 1 + h] / px.iloc[i + 1] - 1) * 100, 1)
                events.append(e)
        wk = px.resample("W-FRI").last().dropna()
        out["markets"].append({
            "id": k, "name": name, "from": px.index[0].strftime("%Y-%m-%d"), "to": px.index[-1].strftime("%Y-%m-%d"),
            "last": _r(px.iloc[-1], 2), "now": now, "tests": tests, "events": sorted(events, key=lambda e: e["date"]),
            "weekly": {"dates": [d.strftime("%Y-%m-%d") for d in wk.index], "close": [_r(x, 2) for x in wk]}})
        print(f"  {name} 지수 {px.index[0]:%Y-%m-%d}~{px.index[-1]:%Y-%m-%d} ({len(px)}일), 신호 {len(events)}건")
    if not out["markets"]:
        raise RuntimeError("지수 이력을 하나도 받지 못했습니다")
    DATA.mkdir(exist_ok=True)
    (DATA / "market_gauge.json").write_text(json.dumps(out, ensure_ascii=False), encoding="utf-8")


# ---------------------------------------------------------------- 🛢️ 유가 vs 코스피 (관찰용)
# "유가는 코스피를 선행한다"는 주장을 데이터로 직접 확인하는 탭. 기존 규칙·등급에는 쓰지 않음.
OIL_TICKERS = {"brent": "BZ=F", "wti": "CL=F"}   # 통계는 브렌트(두바이유와 비슷하게 움직이고, WTI는 2020.4 마이너스 가격 왜곡)
# 단위별 시차(+k = 유가가 k단위 먼저)와 '최근' 구간(약 3년, 이동 비율 창도 같은 길이)
OIL_UNITS = {
    "d": {"lags": [0, 1, 2, 3, 5, 10, 20], "recent": 750, "roll_lags": [0, 1]},
    "w": {"lags": [0, 1, 2, 3, 4, 6, 8, 12], "recent": 156, "roll_lags": [0, 1]},
    "m": {"lags": [0, 1, 2, 3, 4, 5, 6], "recent": 36, "roll_lags": [0, 1]},
}


def _same_dir(a, b):
    """두 수익률이 같은 방향이면 1, 반대면 0, 한쪽이 없거나 0이면 NaN"""
    sa, sb = np.sign(a), np.sign(b)
    ok = a.notna() & b.notna() & (sa != 0) & (sb != 0)
    return (sa == sb).astype(float).where(ok)


def build_oil(demo, updated):
    if demo:
        rng = np.random.default_rng(21)
        days = pd.bdate_range(end=datetime.now(KST).date(), periods=GAUGE_DAYS // 2)
        z = np.cumsum(rng.normal(0, 0.012, len(days)))
        kospi = pd.Series(2000 * np.exp(0.6 * z + np.cumsum(rng.normal(0.0002, 0.009, len(days)))), index=days)
        oil = {"brent": pd.Series(70 * np.exp(z + np.cumsum(rng.normal(0, 0.012, len(days)))), index=days)}
        oil["wti"] = oil["brent"] * 0.94
    else:
        kospi = naver_history("KOSPI", GAUGE_DAYS)["close"].replace(0, np.nan).dropna()
        kospi = drop_intraday(kospi.to_frame("c"))["c"]
        import yfinance as yf
        oil = {}
        for k, t in OIL_TICKERS.items():
            raw = yf.download(t, period="25y", interval="1d", auto_adjust=True, progress=False)
            v = raw["Close"]
            v = v.iloc[:, 0] if isinstance(v, pd.DataFrame) else v
            v.index = pd.to_datetime(v.index).tz_localize(None).normalize()
            oil[k] = v.dropna().sort_index()
    br = oil["brent"]
    start = max(kospi.index[0], br.index[0])
    kospi, oil = kospi[kospi.index >= start], {k: v[v.index >= start] for k, v in oil.items()}

    # 월말 종가 (조건부 성적용)
    km = kospi.resample("ME").last()
    om = oil["brent"].resample("ME").last().reindex(km.index)

    # 단위별(일·주·월) '같은 방향' 비율. 일 단위는 한국 장 마감 전 마지막 미국 종가(전날 밤 유가)에 맞춤
    br_d = _vix_on(kospi.index, oil["brent"])
    series = {"d": (kospi, br_d),
              "w": (kospi.resample("W-FRI").last(), br_d.resample("W-FRI").last()),
              "m": (km, br_d.resample("ME").last())}
    units = {}
    for u_, (kp, op) in series.items():
        kp, op = kp.dropna(), op.reindex(kp.dropna().index)
        kr, orr = kp.pct_change(), op.pct_change()
        rec_n, roll_n = OIL_UNITS[u_]["recent"], OIL_UNITS[u_]["recent"]
        recent = kr.index[-rec_n:]
        rows = []
        for k in OIL_UNITS[u_]["lags"]:
            same = _same_dir(orr.shift(k), kr)
            sr = same.loc[recent].dropna()
            rows.append({"k": k, "agree": _r(same.mean() * 100, 1), "agree_n": int(same.notna().sum()),
                         "agree_recent": _r(sr.mean() * 100, 1) if len(sr) else None, "agree_n_recent": int(len(sr))})
        roll_idx = kr.index if u_ != "d" else kr.index[::5]          # 일 단위 이동 비율은 5일마다만 저장(용량)
        roll = {str(k): [_r(x * 100, 0) for x in _same_dir(orr.shift(k), kr)
                         .rolling(roll_n, min_periods=roll_n // 2).mean().reindex(roll_idx)]
                for k in OIL_UNITS[u_]["roll_lags"]}
        units[u_] = {"lags": rows, "recent": rec_n, "roll_dates": [d.strftime("%Y-%m-%d") for d in roll_idx], "roll": roll}

    # 조건부 성적: 직전 3개월 유가가 올랐을 때/내렸을 때, 그다음 1·3개월 코스피
    o3 = om.pct_change(3) * 100
    f1, f3 = (km.shift(-1) / km - 1) * 100, (km.shift(-3) / km - 1) * 100
    def bucket(mask):
        out = {}
        for h, f in (("1", f1), ("3", f3)):
            v = f[mask].dropna()
            out[h] = {"n": int(len(v)), "avg": _r(v.mean(), 1) if len(v) else None,
                      "win": _r((v > 0).mean() * 100, 0) if len(v) else None}
        return out
    cond = [{"id": "up", "name": "유가 3개월 +10% 이상 상승", "h": bucket(o3 >= 10)},
            {"id": "dn", "name": "유가 3개월 −10% 이상 하락", "h": bucket(o3 <= -10)},
            {"id": "base", "name": "평소 (아무 달이나)", "h": bucket(o3.notna())}]

    wk = pd.DataFrame({"kospi": kospi, **oil}).resample("W-FRI").last().dropna(subset=["kospi"]).ffill()
    out = {"updated": updated, "demo": demo, "from": start.strftime("%Y-%m-%d"),
           "to": kospi.index[-1].strftime("%Y-%m-%d"),
           "now": {"brent": _r(oil["brent"].iloc[-1], 2), "wti": _r(oil["wti"].iloc[-1], 2),
                   "oil_date": oil["brent"].index[-1].strftime("%Y-%m-%d"),
                   "brent_3m": _r(o3.iloc[-1], 1), "kospi": _r(kospi.iloc[-1], 2),
                   "brent_1m": _r((oil["brent"].iloc[-1] / oil["brent"].iloc[-22] - 1) * 100, 1)},
           "units": units, "cond": cond,
           "daily": {"dates": [d.strftime("%Y-%m-%d") for d in kospi.index], "kospi": [_r(x, 2) for x in kospi],
                     "brent": [_r(x, 2) for x in br_d], "wti": [_r(x, 2) for x in _vix_on(kospi.index, oil["wti"])]},
           "weekly": {"dates": [d.strftime("%Y-%m-%d") for d in wk.index],
                      **{c: [_r(x, 2) for x in wk[c]] for c in wk.columns}}}
    DATA.mkdir(exist_ok=True)
    (DATA / "oil.json").write_text(json.dumps(out, ensure_ascii=False), encoding="utf-8")
    print(f"  유가 {out['from']}~{out['to']} ({len(km)}개월), 같은 방향 비율 "
          + ", ".join(f"{u_}{units[u_]['lags'][1]['k']}={units[u_]['lags'][1]['agree']}%" for u_ in units))


# ---------------------------------------------------------------- 텔레그램 알림
DASHBOARD_URL = "https://hongsup79-creator.github.io/KOSPI-200/"


def telegram_text(summaries):
    def names(items, n=6, with_score=False):
        if not items:
            return "없음"
        import html
        out = [html.escape(f"{i['name']}({i['score']:.0f})" if with_score and i.get("score") is not None else i["name"])
               for i in items[:n]]
        return ", ".join(out) + (f" 외 {len(items) - n}" if len(items) > n else "")

    lines = [f"📡 <b>Stock Trend Radar</b> {summaries[0]['date']}"]
    for sm in summaries:
        d = sm["short5"]
        mood = ("🔥 추세 확산" if sm["short"] >= 50 and d >= 0 else "⚠️ 확산 둔화" if sm["short"] >= 50
                else "🌱 회복 중" if d > 0 else "❄️ 약세")
        lines.append(f"\n<b>[{sm['name']}]</b> 단기 정배열 {sm['short']:.0f}% (5일 {d:+.1f}%p) {mood}")
        for a in sm.get("alerts", []):
            lines.append(f"  🚨 {a['title']}")
        if sm.get("cands"):
            import html as _h
            lines.append("  🎯 검증 후보: " + ", ".join(
                _h.escape(f"{c['name']}({c['best']})") for c in sm["cands"][:8]))
        if sm.get("early"):
            import html as _h
            lines.append("  🚀 초입 후보: " + ", ".join(
                _h.escape(f"{e['name']}({'+'.join(e['signals'])})") for e in sm["early"][:6]))
        if sm.get("exits"):
            pass
        for sec in sm["sections"]:
            lines.append(f"· {sec['title']} {sec['count']}종목")
            lines.append(f"  🆕 편입: {names(sec['new'], with_score=True)}")
            if sec["dropped"]:
                lines.append(f"  ↘ 편출: {names(sec['dropped'])}")
            if sec["hot"]:
                lines.append(f"  🌡 과열: {names(sec['hot'])}")
    lines.append(f"\n👉 {DASHBOARD_URL}")
    return "\n".join(lines)


def send_telegram(summaries):
    """GitHub Secrets에 TELEGRAM_TOKEN, TELEGRAM_CHAT_ID가 있을 때만 전송"""
    import os
    import requests
    token, chat = os.getenv("TELEGRAM_TOKEN"), os.getenv("TELEGRAM_CHAT_ID")
    if not token or not chat:
        print("텔레그램: 설정 없음 → 건너뜀")
        return
    try:
        r = requests.post(f"https://api.telegram.org/bot{token}/sendMessage", timeout=15,
                          data={"chat_id": chat, "text": telegram_text(summaries)[:4000],
                                "parse_mode": "HTML", "disable_web_page_preview": "true"})
        print("텔레그램: 전송 완료" if r.ok else f"텔레그램: 실패 {r.status_code} {r.text[:150]}")
    except Exception as e:
        warn(f"텔레그램 전송 실패: {e}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--demo", action="store_true")
    args = ap.parse_args()
    updated = datetime.now(KST).isoformat(timespec="seconds")
    sectors, caps, name_map = {}, {}, {}
    if not args.demo:
        t_ind = time.time()
        nav_sec, caps, name_map = fetch_industry()
        print(f"  업종 수집 {time.time() - t_ind:.0f}초")
        kind = fetch_sectors() if len(nav_sec) < 1000 else {}
        sectors = {**kind, **nav_sec}   # 네이버 업종 우선, 없으면 KIND

    sector_file = DATA / "sectors.json"
    try:
        sector_out = json.loads(sector_file.read_text(encoding="utf-8"))
    except Exception:
        sector_out = {}

    ok = 0
    t0 = time.time()
    summaries = []
    for ix in INDEXES:
        print(f"[{ix['name']}]  (+{time.time() - t0:.0f}초)")
        try:
            price, vol, info, source, hl = (fetch_demo if args.demo else fetch_real)(ix, sectors, caps, name_map)
            try:
                fund = (demo_fund(price, np.random.default_rng(3)) if args.demo
                        else fetch_fundamentals(list(price.columns)))
            except Exception as e:
                warn(f"{ix['name']} 재무 수집 실패(저평가 기능만 빠짐): {e}")
                fund = None
            sector_out[ix["id"]], summ = build(ix, price, vol, info, source, args.demo, updated, fund, hl)
            summaries.append(summ)
            ok += 1
        except Exception as e:
            warn(f"{ix['name']} 실패: {e}")

    try:
        cfg = json.loads(CONFIG.read_text(encoding="utf-8"))
        for market, label in (("kr", "국내 ETF"), ("us", "미국 주식/ETF")):
            print(f"[{label}]")
            try:
                build_trend(market, cfg.get(market, []), args.demo, updated)
                ok += 1
            except Exception as e:
                warn(f"{label} 실패: {e}")
    except Exception as e:
        warn(f"config/groups.json 읽기 실패: {e}")

    print("[바닥·고점 지표판]")
    try:
        build_gauge(args.demo, updated)
    except Exception as e:
        warn(f"바닥·고점 지표판 실패(다른 기능은 정상): {e}")

    print("[유가 vs 코스피]")
    try:
        build_oil(args.demo, updated)
    except Exception as e:
        warn(f"유가 탭 실패(다른 기능은 정상): {e}")

    if ok:
        sector_out["updated"] = updated
        sector_out["demo"] = args.demo
        DATA.mkdir(exist_ok=True)
        sector_file.write_text(json.dumps(sector_out, ensure_ascii=False), encoding="utf-8")
    print(f"총 소요 {time.time() - t0:.0f}초")
    if ok < len(INDEXES) + 2:
        print(f"일부 실패: {ok}/{len(INDEXES) + 2} 성공", file=sys.stderr)
    if ok == 0:
        sys.exit(1)


if __name__ == "__main__":
    main()
