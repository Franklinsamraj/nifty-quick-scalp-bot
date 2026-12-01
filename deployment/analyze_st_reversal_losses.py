import json
import sqlite3


path = "/opt/nifty-quick-scalp/runtime/quick_scalp_live.sqlite3"
db = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
db.row_factory = sqlite3.Row

rows = db.execute(
    """
    select trading_date, execution_mode, strategy_id, side, entry_price, exit_price,
           entry_index_price, exit_index_price, exit_reason
      from trades
     where strategy_id like 'NIFTY%INDEX_CONSENSUS'
       and status = 'CLOSED'
       and (exit_reason like 'Nifty 3m close%' or exit_reason like 'Nifty 5m close%')
     order by entry_time
    """
).fetchall()

for timeframe in ("3m", "5m"):
    group = [row for row in rows if row["exit_reason"].startswith(f"Nifty {timeframe} close")]
    option_losses = [row["entry_price"] - row["exit_price"] for row in group]
    index_losses = [
        (row["entry_index_price"] - row["exit_index_price"])
        * (1 if row["side"] == "CALL" else -1)
        for row in group
        if row["entry_index_price"] is not None and row["exit_index_price"] is not None
    ]
    print(json.dumps({
        "timeframe": timeframe,
        "trades": len(group),
        "dates": sorted({row["trading_date"] for row in group}),
        "option_avg_points_lost": sum(option_losses) / len(option_losses) if option_losses else None,
        "option_median_points_lost": sorted(option_losses)[len(option_losses) // 2] if option_losses else None,
        "index_avg_points_lost": sum(index_losses) / len(index_losses) if index_losses else None,
        "details": [dict(row) | {
            "option_points_lost": round(row["entry_price"] - row["exit_price"], 2),
            "index_points_lost": (
                round((row["entry_index_price"] - row["exit_index_price"])
                      * (1 if row["side"] == "CALL" else -1), 2)
                if row["entry_index_price"] is not None and row["exit_index_price"] is not None
                else None
            ),
        } for row in group],
    }, default=str))
