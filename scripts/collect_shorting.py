"""공매도 잔고 수집(pykrx, 한국거래소) → data/shorting.json

- 대상: config/watchlist.json
- 종목별 최근 약 20거래일 공매도 잔고·잔고 비중
- 거래소 접속이 안 되거나 형식이 바뀌면 상태만 기록하고 정상 종료
"""
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
WATCH = ROOT / "config" / "watchlist.json"
OUT = ROOT / "data" / "shorting.json"
KST = timezone(timedelta(hours=9))


def write(p):
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(p, ensure_ascii=False, indent=1), encoding="utf-8")


def main():
    now = datetime.now(KST)
    base = {"updated": now.strftime("%Y-%m-%d %H:%M"),
            "note": "잔고는 2~3거래일 늦게 공시됨. 비중 1% 미만이면 압력 거의 없음"}
    try:
        from pykrx import stock
    except Exception as e:
        write({**base, "status": "error", "message": f"pykrx 없음: {e}", "stocks": []})
        return 0

    watch = json.loads(WATCH.read_text(encoding="utf-8"))["stocks"]
    bgn = (now - timedelta(days=35)).strftime("%Y%m%d")
    end = now.strftime("%Y%m%d")
    out, errors = [], []
    for s in watch:
        try:
            df = stock.get_shorting_balance_by_date(bgn, end, s["code"])
            if df is None or df.empty:
                errors.append(f"{s['name']}: 데이터 없음")
                continue
            cols = list(df.columns)
            bal = next((c for c in cols if "잔고수량" in c or c == "공매도잔고"), cols[0])
            ratio = next((c for c in cols if "비중" in c), None)
            rows = []
            for idx, r in df.tail(20).iterrows():
                rows.append({"date": idx.strftime("%Y-%m-%d"),
                             "balance": int(r[bal]),
                             "ratio": (float(r[ratio]) if ratio else None)})
            last, first = rows[-1], rows[0]
            trend = None
            if last["ratio"] is not None and first["ratio"] is not None:
                trend = round(last["ratio"] - first["ratio"], 3)
            out.append({"code": s["code"], "name": s["name"], "group": s["group"],
                        "last_date": last["date"], "balance": last["balance"],
                        "ratio_pct": last["ratio"], "ratio_change_20d": trend, "history": rows})
        except Exception as e:
            errors.append(f"{s['name']}: {e}")
    status = "ok" if out else "error"
    write({**base, "status": status, "errors": errors, "stocks": out})
    print(f"공매도 {len(out)}종목, 오류 {len(errors)}건")
    return 0


if __name__ == "__main__":
    sys.exit(main())
