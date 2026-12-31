"""관심종목 일봉 수집(pykrx, 한국거래소) → data/watchlist/charts.json

- 대상: config/watchlist.json 전 종목 (지수 밖 종목 포함: 지니언스·엑스게이트·HD현대에너지솔루션 등)
- 종목별 약 1년치 시가·고가·저가·종가·거래량 + 이평선 요약
- 요약 stage: 경고 단계(⚠1 5일선 아래, ⚠2 20일선 아래, ⚠3 20일선<60일선, ⚠4 60일선 아래)
- 접속 실패 시 상태만 기록하고 정상 종료
"""
import json
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
WATCH = ROOT / "config" / "watchlist.json"
OUT = ROOT / "data" / "watchlist" / "charts.json"
KST = timezone(timedelta(hours=9))


def write(p):
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(p, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")


def ma(xs, n):
    return round(sum(xs[-n:]) / n) if len(xs) >= n else None


def rsi(c, n=2):
    """Wilder 방식 n일 RSI (코너스 2일 RSI)"""
    if len(c) <= n:
        return None
    g = sum(max(c[i] - c[i - 1], 0) for i in range(1, n + 1)) / n
    lo = sum(max(c[i - 1] - c[i], 0) for i in range(1, n + 1)) / n
    for i in range(n + 1, len(c)):
        ch = c[i] - c[i - 1]
        g = (g * (n - 1) + max(ch, 0)) / n
        lo = (lo * (n - 1) + max(-ch, 0)) / n
    return 100.0 if lo == 0 else round(100 - 100 / (1 + g / lo), 1)


def summary(c, h, l):
    last = c[-1]
    m5, m20, m60, m120, m200 = ma(c, 5), ma(c, 20), ma(c, 60), ma(c, 120), ma(c, 200)
    r2 = rsi(c, 2)
    hi52 = max(h[-250:])
    stage = []
    if m5 and last < m5:
        stage.append("⚠1 5일선 아래")
    if m20 and last < m20:
        stage.append("⚠2 20일선 아래")
    if m20 and m60 and m20 < m60:
        stage.append("⚠3 20일선<60일선")
    if m60 and last < m60:
        stage.append("⚠4 60일선 아래")
    return {
        "close": last,
        "chg_pct": round((last / c[-2] - 1) * 100, 2) if len(c) > 1 else None,
        "ma5": m5, "ma20": m20, "ma60": m60, "ma120": m120,
        "ma200": m200,
        "gap200": round(last / m200 * 100) if m200 else None,
        "rsi2": r2,
        # 눌림 깊이: 200일선 위(이격도 110 이상) + 2일 RSI 10 이하 → 5일선 회복 양봉 나오면 A급 신호
        "deep_pullback": bool(r2 is not None and r2 <= 10 and m200 and last >= m200 * 1.1),
        "gap20_pct": round((last / m20 - 1) * 100, 1) if m20 else None,
        "hi52": hi52, "hi52_pct": round((last / hi52 - 1) * 100, 1),
        "low5": min(l[-5:]), "low20": min(l[-20:]),
        "stage": stage,
    }


def main():
    now = datetime.now(KST)
    base = {"updated": now.strftime("%Y-%m-%d %H:%M"), "source": "pykrx(KRX) 일봉"}
    try:
        from pykrx import stock
    except Exception as e:
        write({**base, "status": "error", "message": f"pykrx 없음: {e}", "stocks": {}})
        return 0

    watch = json.loads(WATCH.read_text(encoding="utf-8"))["stocks"]
    bgn = (now - timedelta(days=380)).strftime("%Y%m%d")
    end = now.strftime("%Y%m%d")
    out, errors = {}, []
    for s in watch:
        code = s["code"]
        try:
            df = stock.get_market_ohlcv_by_date(bgn, end, code)
            if df is None or df.empty:
                errors.append(f"{s['name']}: 데이터 없음")
                continue
            df = df[df["종가"] > 0]
            o = [int(x) for x in df["시가"]]
            h = [int(x) for x in df["고가"]]
            l = [int(x) for x in df["저가"]]
            c = [int(x) for x in df["종가"]]
            v = [int(x) for x in df["거래량"]]
            out[code] = {
                "n": s["name"], "group": s.get("group"),
                "d": [i.strftime("%Y-%m-%d") for i in df.index],
                "o": o, "h": h, "l": l, "c": c, "v": v,
                "summary": summary(c, h, l),
            }
        except Exception as e:
            errors.append(f"{s['name']}: {e}")
        time.sleep(0.3)

    last = max((x["d"][-1] for x in out.values()), default=None)
    write({**base, "status": "ok" if out else "error", "last_date": last,
           "count": len(out), "errors": errors, "stocks": out})
    print(f"관심종목 {len(out)}개, 오류 {len(errors)}건, 마지막 거래일 {last}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
