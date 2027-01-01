"""전 종목 주도주 스캐너(pykrx, 한국거래소) → data/scan/leaders.json

코스피·코스닥 전 종목 중 시가총액 3천억 원 이상(우선주·스팩 제외)을 매일 훑어
세 종류의 주도 후보를 찾는다. 매수 신호가 아니라 '먼저 찾아 관찰에 올릴 종목' 목록이다.

  돌파   : 종가가 52주(250거래일) 최고 종가를 경신 + 거래대금이 20일 평균의 2배 이상
  주도   : 중기 정배열(20>60>120일선) + 60일 수익률 상위 10% + 52주 고점 -5% 이내
  EP     : 하루 +10% 이상 + 거래대금 20일 평균의 3배 이상 + 직전 60일 수익률 -20%~+25%

일별 전 종목 시세는 data/cache/daily/YYYYMMDD.json 에 저장(Actions 캐시, 저장소에 커밋 안 함).
접속 실패 시 상태만 기록하고 정상 종료.
"""
import json
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CACHE = ROOT / "data" / "cache" / "daily"
OUT = ROOT / "data" / "scan" / "leaders.json"
HIST = ROOT / "data" / "scan" / "history.json"
WATCH = ROOT / "config" / "watchlist.json"
KST = timezone(timedelta(hours=9))

MIN_CAP = 3000 * 10**8     # 시가총액 3천억
LOOKBACK = 260             # 거래일
MAX_FETCH = 280            # 한 번 실행에서 새로 받을 최대 일수


def log(*a):
    print(*a, flush=True)


def write(p):
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(p, ensure_ascii=False, indent=1), encoding="utf-8")


def trading_days(stock, now):
    bgn = (now - timedelta(days=420)).strftime("%Y%m%d")
    end = now.strftime("%Y%m%d")
    df = stock.get_market_ohlcv_by_date(bgn, end, "005930")
    return [d.strftime("%Y%m%d") for d in df.index][-LOOKBACK:]


def fetch_day(stock, day):
    f = CACHE / f"{day}.json"
    if f.exists():
        return json.loads(f.read_text(encoding="utf-8"))
    df = stock.get_market_ohlcv(day, market="ALL")
    if df is None or df.empty:
        raise RuntimeError(f"{day} 시세 없음")
    rows = {}
    for t, r in df.iterrows():
        c = int(r["종가"])
        if c <= 0:
            continue
        amt = int(r["거래대금"]) if "거래대금" in df.columns else int(r["거래량"]) * c
        rows[str(t)] = [int(r["시가"]), int(r["고가"]), int(r["저가"]), c, int(r["거래량"]), amt]
    CACHE.mkdir(parents=True, exist_ok=True)
    f.write_text(json.dumps(rows, separators=(",", ":")), encoding="utf-8")
    time.sleep(0.2)
    return rows


def names_and_sectors(stock, day):
    names, sectors = {}, {}
    for mkt in ("KOSPI", "KOSDAQ"):
        try:
            df = stock.get_market_sector_classifications(day, mkt)
            for t, r in df.iterrows():
                names[str(t)] = r.get("종목명")
                sectors[str(t)] = r.get("업종명")
        except Exception as e:
            log("업종 분류 실패", mkt, e)
    return names, sectors


def ma(xs, n):
    return sum(xs[-n:]) / n if len(xs) >= n else None


def rsi2(c):
    if len(c) < 4:
        return None
    g = sum(max(c[i] - c[i - 1], 0) for i in (1, 2)) / 2
    lo = sum(max(c[i - 1] - c[i], 0) for i in (1, 2)) / 2
    for i in range(3, len(c)):
        ch = c[i] - c[i - 1]
        g = (g + max(ch, 0)) / 2
        lo = (lo + max(-ch, 0)) / 2
    return 100.0 if lo == 0 else round(100 - 100 / (1 + g / lo), 1)


def main():
    now = datetime.now(KST)
    base = {"updated": now.strftime("%Y-%m-%d %H:%M"), "source": "pykrx(KRX) 전 종목 일봉",
            "rules": __doc__.split("\n\n")[1].strip(),
            "note": "가격은 수정주가가 아니라 액면분할·감자 종목은 52주 고점 대비가 틀릴 수 있음"}
    try:
        from pykrx import stock
    except Exception as e:
        write({**base, "status": "error", "message": f"pykrx 없음: {e}"})
        return 0

    try:
        days = trading_days(stock, now)
    except Exception as e:
        write({**base, "status": "error", "message": f"거래일 목록 실패: {e}"})
        return 0
    last = days[-1]
    log("거래일", days[0], "~", last, len(days))

    data, missing = {}, []
    fetched = 0
    for d in days:
        if not (CACHE / f"{d}.json").exists():
            if fetched >= MAX_FETCH:
                missing.append(d)
                continue
            fetched += 1
        try:
            data[d] = fetch_day(stock, d)
        except Exception as e:
            log("실패", d, e)
            missing.append(d)
    log("새로 받은 일수", fetched, "빠진 일수", len(missing))
    if last not in data:
        write({**base, "status": "error", "message": f"최근 거래일 {last} 시세 없음", "missing": missing[:20]})
        return 0
    days = [d for d in days if d in data]

    try:
        cap_df = stock.get_market_cap(last, market="ALL")
        caps = {str(t): int(r["시가총액"]) for t, r in cap_df.iterrows()}
    except Exception as e:
        write({**base, "status": "error", "message": f"시가총액 실패: {e}"})
        return 0
    names, sectors = names_and_sectors(stock, last)

    watch = {s["code"]: s for s in json.loads(WATCH.read_text(encoding="utf-8"))["stocks"]}
    universe = [t for t, cap in caps.items()
                if cap >= MIN_CAP and t.endswith("0") and t in data[last]
                and "스팩" not in (names.get(t) or "")]
    log("대상 종목", len(universe))

    rows = []
    for t in universe:
      try:
        series = [data[d][t] for d in days if t in data[d]]
        if len(series) < 130 or series[-1][4] == 0:   # 데이터 부족·오늘 거래 없음(거래정지) 제외
            continue
        o = [x[0] or x[3] for x in series]; h = [max(x[1], x[3]) for x in series]
        c = [x[3] for x in series]; amt = [x[5] for x in series]
        close = c[-1]
        m5, m20, m60, m120 = ma(c, 5), ma(c, 20), ma(c, 60), ma(c, 120)
        prev_hi_close = max(c[-251:-1]) if len(c) > 1 else close
        hi52 = max(h[-250:])
        avg_amt20 = sum(amt[-21:-1]) / 20 if len(amt) > 21 else None
        amt_ratio = amt[-1] / avg_amt20 if avg_amt20 else None
        r20 = close / c[-21] - 1 if len(c) > 21 else None
        r60 = close / c[-61] - 1 if len(c) > 61 else None
        r60_prev = c[-2] / c[-62] - 1 if len(c) > 62 else None
        chg = close / c[-2] - 1
        rows.append({
            "code": t, "name": names.get(t) or t, "sector": sectors.get(t),
            "cap_eok": round(caps[t] / 10**8), "close": close, "open": o[-1],
            "chg_pct": round(chg * 100, 2),
            "ma5": round(m5), "ma20": round(m20), "ma60": round(m60), "ma120": round(m120),
            "gap20_pct": round((close / m20 - 1) * 100, 1),
            "hi52": hi52, "hi52_pct": round((close / hi52 - 1) * 100, 1),
            "new_high": close > prev_hi_close,
            "amt_eok": round(amt[-1] / 10**8), "amt_ratio": round(amt_ratio, 1) if amt_ratio else None,
            "r20_pct": round(r20 * 100, 1) if r20 is not None else None,
            "r60_pct": round(r60 * 100, 1) if r60 is not None else None,
            "r60_prev": r60_prev,
            "aligned": m20 > m60 > m120, "rsi2": rsi2(c[-30:]),
            "in_watchlist": t in watch,
        })
      except Exception as e:
        log("계산 실패", t, e)

    r60s = sorted(x["r60_pct"] for x in rows if x["r60_pct"] is not None)
    cut = r60s[int(len(r60s) * 0.9)] if r60s else None
    breakout, leader, ep = [], [], []
    for x in rows:
        tags = []
        if x["new_high"] and (x["amt_ratio"] or 0) >= 2:
            tags.append("돌파")
        if x["aligned"] and cut is not None and (x["r60_pct"] or -999) >= cut and x["hi52_pct"] >= -5:
            tags.append("주도")
        rp = x["r60_prev"]
        if x["chg_pct"] >= 10 and (x["amt_ratio"] or 0) >= 3 and rp is not None and -0.20 <= rp <= 0.25:
            tags.append("EP")
        x["tags"] = tags
        x["overheated"] = x["gap20_pct"] >= 15
        x.pop("r60_prev", None)
        if "돌파" in tags: breakout.append(x)
        if "주도" in tags: leader.append(x)
        if "EP" in tags: ep.append(x)

    breakout.sort(key=lambda x: -(x["amt_ratio"] or 0))
    leader.sort(key=lambda x: -(x["r60_pct"] or 0))
    ep.sort(key=lambda x: -x["chg_pct"])

    # 반복 등장(최근 10거래일) 기록
    hist = json.loads(HIST.read_text(encoding="utf-8")) if HIST.exists() else {}
    hist[last] = sorted({x["code"] for x in breakout + leader + ep})
    keep = sorted(hist)[-20:]
    hist = {k: hist[k] for k in keep}
    HIST.parent.mkdir(parents=True, exist_ok=True)
    HIST.write_text(json.dumps(hist, ensure_ascii=False), encoding="utf-8")
    recent = keep[-10:]
    for x in breakout + leader + ep:
        x["days_in_10"] = sum(1 for k in recent if x["code"] in hist[k])

    themes = {}
    for x in {y["code"]: y for y in breakout + leader + ep}.values():
        s = x["sector"] or "미분류"
        themes.setdefault(s, []).append(x["name"])
    theme_list = sorted(({"sector": k, "count": len(v), "stocks": v[:8]} for k, v in themes.items()),
                        key=lambda z: -z["count"])

    write({**base, "status": "ok", "date": last, "universe": len(rows),
           "r60_top10_cut_pct": cut, "missing_days": missing[:20],
           "counts": {"돌파": len(breakout), "주도": len(leader), "EP": len(ep)},
           "themes": theme_list[:15],
           "breakout": breakout[:40], "leader": leader[:40], "ep": ep[:20]})
    log(f"{last} 대상 {len(rows)} · 돌파 {len(breakout)} · 주도 {len(leader)} · EP {len(ep)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
