"""飆股雷達 v71 一次性歷史補資料。
以日 K 近似重播 A（盤中 A 的兩輪確認、同期量比及即時大盤狀態不能從日 K 還原），
只有仍在 MA10 之上的 A 進 signal_history.json；B 只產生 initial_pools.json 候選，絕不進歷史追蹤。
BACKFILL_RESCAN_ONLY=1: 基準日和追蹤清單一致時只重建 v71 initial_pools.json。
BACKFILL_FORCE=1: 已有 A 追蹤時只新增、不覆蓋；重置 v71 建議先提交空白 signal_history.json。
BACKFILL_NO_SCAN=1: 只補 A 追蹤，不建立隔天的選股池（不能直接進行次日盤中掃描）。
"""
import csv
import os
import sys
from datetime import timedelta
import radar as rd

REPORT_FILE = rd.BASE_DIR / "backfill_report.csv"
REPORT_FIELDS = ["類型", "代號", "名稱", "市場", "訊號日", "狀態", "結束日", "原因", "訊號收盤", "備註"]

def truthy(name):
  return os.environ.get(name, "").strip().lower() in ("1", "true", "yes", "y")

def trade_calendar(series):
  counts = {}
  for s in series.values():
      for d in s["dates"]:
          counts[d] = counts.get(d, 0) + 1
  threshold = len(series) / 2
  return sorted(d for d, n in counts.items() if n >= threshold)

def replay_a(series, calendar):
  """Daily-bar A approximation. No look-ahead; 5-day volume is yesterday's five closes.
  Exit from MA10 only; no breakout-low or six-day rules.
  The intraday A alert cannot be reconstructed exactly and is explicitly an estimate.
  """
  rows, surviving = [], {}
  for code, s in sorted(series.items()):
      dates, c, o, v, val = (s[k] for k in ("dates", "c", "o", "v", "val"))
      if len(c) < max(30, rd.MA_WINDOW + 2):
          continue
      current = None
      for i in range(20, len(c)):
          day = dates[i]
          ma10 = sum(c[i-9:i+1]) / 10
          if current is not None and c[i] < ma10:
              current.update({"status": "ended", "end_day": day.isoformat(), "reason": "收盤跌破MA10"})
              current = None
          if current is not None:
              continue
          if i < 21:
              continue
          avg5 = sum(v[i-5:i]) / 5
          if avg5 < rd.MIN_VOL5_LOTS or c[i-1] <= 0 or not v[i]:
              continue
          above = rd.consecutive_above(c, i-1)
          if above >= rd.A_LATE_DAYS:
              continue
          ma5 = sum(c[i-4:i+1]) / 5
          ma20 = sum(c[i-19:i+1]) / 20
          if not (c[i] > ma5 and c[i] > ma10 and c[i] > ma20 and
                  c[i] > o[i] and (c[i] / c[i-1] - 1) * 100 > rd.A_CHG_MIN):
              continue
          if not val[i] or c[i] <= rd.vwap_of(v[i], val[i]):
              continue
          if v[i] < max(rd.A_MIN_EST_LOTS, avg5 * rd.A_VOL_RATIO) or val[i] < rd.A_MIN_EST_TURNOVER:
              continue
          # These conditions are bar-only proxies; no historical realtime market regime can be proved here.
          current = {"code": code, "name": s["name"], "market": s["market"],
                     "entry_date": day.isoformat(), "entry_price": c[i], "status": "alive",
                     "end_day": "", "reason": "", "last_close": c[i], "last_date": day.isoformat()}
          rows.append(current)
      if current is not None:
          current["last_close"] = c[-1]
          current["last_date"] = dates[-1].isoformat()
          surviving[code] = current
  return rows, surviving

def write_report(rows, asof):
  with REPORT_FILE.open("w", encoding="utf-8-sig", newline="") as fh:
      writer = csv.DictWriter(fh, fieldnames=REPORT_FIELDS)
      writer.writeheader()
      for r in rows:
          writer.writerow({"類型": "A（日K近似）", "代號": r["code"], "名稱": r["name"], "市場": r["market"],
                           "訊號日": r["entry_date"], "狀態": r["status"], "結束日": r["end_day"],
                           "原因": r["reason"], "訊號收盤": r["entry_price"],
                           "備註": "日K近似，不含盤中同期量比、兩輪確認、逐市場即時月線；非實際訊號或績效"})

def main():
  rescan, force, do_scan = truthy("BACKFILL_RESCAN_ONLY"), truthy("BACKFILL_FORCE"), not truthy("BACKFILL_NO_SCAN")
  if rescan and (force or not do_scan):
      print("rescan_only 不可同時勾 force 或 no_scan", flush=True)
      return 1
  pools, note = rd.load_pools()
  print("[v71 歷史補資料]", note, flush=True)
  if pools["a"] and not (force or rescan):
      print("signal_history.json 已有 A 追蹤：請先清空並提交，或勾 force（只新增）", flush=True)
      return 1
  feed = rd.FubonFeed()
  try:
      feed.login()
      snap = feed.snapshot_all()
      universe = rd.build_universe(snap, pools)
      today = rd.now_tw().date()
      series, failures = rd.fetch_series(feed, universe, today - timedelta(days=rd.LOOKBACK_CALENDAR_DAYS), today)
      if not universe or len(series) / len(universe) < rd.FETCH_MIN_COVERAGE:
          raise rd.ScanError(f"富邦歷史日K不足：{len(series)}/{len(universe)}，失敗 {failures}")
      last_dates = {}
      for s in series.values():
          last_dates[s["dates"][-1]] = last_dates.get(s["dates"][-1], 0) + 1
      asof = max(last_dates, key=lambda d: (last_dates[d], d))
      now = rd.now_tw()
      if rd._is_weekday(now) and now >= rd._close_confirm_today(now) and asof < today:
          late_snap = feed.snapshot_all()
          if today.strftime("%Y%m%d") in {str(m.get("date", "")).replace("-", "") for m in late_snap["meta"].values()}:
              bars = rd.bars_from_snapshot(late_snap, today)
              rd.unit_sanity(feed, series, bars, today)
              n = rd.merge_today_bar(series, bars, today)
              print(f"[補歷史] 最終快照合成今天日K：{n} 檔", flush=True)
              asof, snap = today, late_snap
      series = {c: s for c, s in series.items() if s["dates"] and s["dates"][-1] == asof}
      if not series:
          raise rd.ScanError("沒有基準日完整日K")
      if asof < today:
          print("[補歷史] 歷史基準日：", asof, flush=True)
          rd.normalize_units(feed, series, snap, asof)
      calendar = trade_calendar(series)
      if len(calendar) < 35:
          raise rd.ScanError(f"有效交易日只有 {len(calendar)}（需要至少35天）")
      asof_str = asof.isoformat()
      if rescan:
          if pools.get("asof") != asof_str:
              raise rd.ScanError(f"僅重掃要求追蹤 asof={asof_str}，實際 {pools.get('asof')}")
      else:
          all_rows, living = replay_a(series, calendar)
          added = 0
          for code, e in living.items():
              if code in pools["a"]:
                  continue
              pools["a"][code] = {"name": e["name"], "market": e["market"], "industry": "",
                                  "entry_date": e["entry_date"], "entry_price": e["entry_price"],
                                  "last_close": e["last_close"], "last_date": asof_str,
                                  "origin": "A_BACKFILL_APPROX", "src": "backfill", "miss_days": 0,
                                  "exit_notified": {}}
              added += 1
          pools["days"] = sorted(set(pools["days"]) | {d.isoformat() for d in calendar[-rd.DAYS_KEEP:]})
          pools["asof"] = asof_str
          # No B active or pending persisted; old rule data should have been explicitly reset.
          rd.save_pools(pools)
          write_report(all_rows, asof_str)
          print(f"[補歷史] 日K近似 A 訊號 {len(all_rows)} 筆｜存活 {len(living)} 檔｜新增追蹤 {added} 檔；B 歷史不入追蹤", flush=True)
      if do_scan:
          try:
              industry = feed.industry_map()
          except Exception:
              industry = {}
          init, bases, idx, info = rd.scan_core(feed, asof, series, universe, pools, industry=industry,
                                               snap=snap, max_new_curves=None, ic_budget=rd.SCAN_IC_BUDGET_SECONDS,
                                               notes=["v71 歷史補資料／B KD 五日有效；A 追蹤來自日K近似"])
          text = rd.build_night_message(init, bases, pools, asof_str, idx,
                                        market_total=info["market_total"], n_scanned=info["n_scanned"],
                                        n_liquid=info["n_liquid"], n_b_new=info["n_b_new"])
          rd.send_telegram(text)
      return 0
  except Exception as exc:
      print(f"[歷史補資料失敗] {type(exc).__name__}: {exc}", flush=True)
      rd.send_telegram(f"❌ <b>【v71 補歷史失敗】</b> {type(exc).__name__}: {exc}")
      return 1

if __name__ == "__main__":
  sys.exit(main())
