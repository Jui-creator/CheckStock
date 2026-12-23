"""一次性補歷史 backfill_history.py（v6.0，對應 radar v72）：用富邦日 K 往回重播，替 signal_history.json 補上「今天以前」已經存在的追蹤名單；
最後順便做一次「收盤後選池」，直接產生明天要用的 initial_pools.json。
這是上線時只跑一次的作業（或規則改了、想讓明天就生效時用 BACKFILL_RESCAN_ONLY=1），不放在 baseline.py / radar.py 裡；需要同資料夾的 radar.py（v72）。

v6.0（跟著 radar v72）：
  ① 拿掉 A2（二次加碼）與 B（跌深低接）：不重播、不選池、不進報表；signal_history.json 只有 pending / tracking / closed（rule q3）。
  ② 月線下不掃描：重播時若「該市場指數當天收盤 < 月線（含當天的 20 日均線）」就不算訊號（上市看加權、上櫃看櫃買；櫃買沒資料時用加權）。
     （radar 的 SCAN_IN_BEAR = True 時不做這個過濾：大盤在月線下也照常重播，下面說明只在 SCAN_IN_BEAR = False 時適用。）
     這是用指數「日收盤」近似盤中的即時月線，盤中進出月線的那一天會有誤差；沒有指數資料的日子不過濾。被略過的訊號列在報表裡（類型「月線下略過」），不會進追蹤名單。
  ③ 追蹤名單只有兩個移出條件（與 radar 13:35 結算一致）：收盤跌破 MA10、收盤跌破突破日低點；沒有固定追蹤期限，也沒有 MA5 拉回的規則。

【首發突破（收盤確認）：日 K 近似重播（只是推估）】
  盤中的通知 + 收盤確認，用日 K 近似成：
    「站上三均線 N 日內」：到前一日為止連續站上 MA5/10/20 不超過 BREAKOUT_LATE_DAYS - 1 天（前一日收盤 ≤ 前一日 max(MA5/10/20) 是 0 天）；
    收盤 > MA5/10/20（含當日收盤）；漲幅 > 2%；收盤 > 開盤；收盤 > 當日均價（成交額/成交量，當 VWAP 近似）；
    當日成交量 ≥ 前 5 日均量 × 1.5 且 ≥ 1,000 張；當日成交額 ≥ radar 的 BREAKOUT_MIN_EST_TURNOVER。（5 日均量 ≥ 1,000 張才納入）
    同一波已經在追蹤的（前一筆還沒移出）不會在第 2 天重複記一筆（與 radar 的 late_blocked 一致）。
  之後逐日套用追蹤規則：收盤跌破 MA10 → 移出；收盤跌破突破日低點（= 當日最低價）→ 移出；仍存活的放進追蹤名單。
  限制：日 K 看不到盤中，成交量用「實際全日量」而不是盤中預估量，所以會比實盤寬鬆（偏樂觀）；沒有真正的「連續 2 輪」二次確認；通知價用收盤價近似。
  補進去的標的 src = "backfill"、origin = "CLOSE_CONFIRMED"。
安全：signal_history.json 已有內容時預設中止；BACKFILL_FORCE=1 才會執行，且只「新增」不存在的代號，不覆蓋既有資料。
      舊版（q2＝v70.7）的檔案會被 radar.load_pools 自動轉成 q3（A1 追蹤＋A2 池併入追蹤名單、B 池丟掉），所以也算「已有內容」。
      想完整重建：先刪掉 signal_history.json 再跑（不用勾 force）。
環境變數：FUBON_ID、FUBON_API_KEY、FUBON_CERT_PASS、TELEGRAM_TOKEN、TELEGRAM_CHAT_ID、BACKFILL_RESCAN_ONLY=1、BACKFILL_FORCE=1、BACKFILL_NO_SCAN=1（只補 signal_history.json，不做收盤後選池）
  BACKFILL_RESCAN_ONLY=1：不重播、不補任何標的、不碰追蹤名單的內容；只用「現在的 signal_history.json」重新做一次收盤後選池，覆寫 initial_pools.json。
    前提：signal_history.json 已經結算到基準日（asof）——radar 當天 13:35 結算過就符合；沒結算過會中止，避免用過期的追蹤名單選池。耗時約 50～60 分鐘。
輸出：signal_history.json（補好歷史）、initial_pools.json（選池，明天盤中用）、backfill_report.csv（每筆重播結果，供你檢查合不合理）
跑完請確認 history_backfill.yml 會把 signal_history.json、initial_pools.json、backfill_report.csv 一起 commit。
"""
import os
import sys
import csv
from datetime import timedelta
import radar as rd

REPORT_WINDOW = 10                      # 每日統計顯示最近 10 個交易日；重播是全區間
REPORT_FILE = rd.BASE_DIR / "backfill_report.csv"
TYPE_MEMBER = "首發突破收盤確認→進追蹤（日K推估）"
TYPE_BEAR = "月線下略過（v72 不掃描、不通知）"


def _truthy(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in ("1", "true", "yes", "y")


def _mean(xs):
    return sum(xs) / len(xs)


def trading_calendar(series: dict) -> list:
    """交易日曆：至少一半股票有那天日 K 的日期。"""
    counts = {}
    for s in series.values():
        for d in s["dates"]:
            counts[d] = counts.get(d, 0) + 1
    need = 0.5 * len(series)
    return sorted(d for d, n in counts.items() if n >= need)


# =========================
# 月線狀態（指數日收盤近似）
# =========================
def regime_by_day(feed, asof, merged_today: bool, cal: list):
    """回傳 ({市場: {日期: 'BEAR'|'NORMAL'}}, 說明)。BEAR = 指數當天收盤 < 前 19 日收盤平均（與 radar 的「現價 < 即時月線」同一條式子：現價 < (前 19 日合計 + 現價)/20）。
    取不到指數的市場不放（那個市場不過濾）。merged_today = 今天的個股 K 棒是用最終快照合成的（富邦歷史日 K 16:30 才有今天）→ 指數也用即時指數補上基準日。"""
    out, notes, got = {}, [], []
    try:
        syms = feed.index_symbols()
    except Exception as exc:
        return {}, f"查詢指數代號失敗（{type(exc).__name__}: {exc}），不做月線過濾"
    span = max(135, (asof - cal[0]).days + 45)                  # 要涵蓋重播起點之前的 19 個交易日
    for mk, label in (("tse", "加權"), ("otc", "櫃買")):
        if not syms.get(mk):
            notes.append(f"{label}沒有指數代號")
            continue
        try:
            rows = feed.index_closes(mk, asof, span)
        except Exception as exc:
            notes.append(f"{label}日 K 查詢失敗（{type(exc).__name__}: {exc}）")
            continue
        hist = sorted((d, float(v)) for d, v in rows if d <= asof)
        if merged_today and hist and hist[-1][0] < asof:
            live = feed.index_price(mk)
            if live and abs(live / hist[-1][1] - 1) <= 0.25:
                hist.append((asof, float(live)))
        if len(hist) < 20:
            notes.append(f"{label}指數日 K 只有 {len(hist)} 天（至少要 20 天）")
            continue
        days = {}
        for k in range(19, len(hist)):
            d, c = hist[k]
            days[d] = "BEAR" if c < sum(v for _, v in hist[k - 19:k]) / 19.0 else "NORMAL"
        out[mk] = days
        got.append(f"{label}（{hist[0][0]} ～ {hist[-1][0]}）")
    note = "指數取得：" + "、".join(got) if got else "沒有取得任何指數，不做月線過濾"
    if notes:
        note += "｜" + "；".join(notes)
    return out, note


def regime_of(regime: dict, market: str, day) -> str:
    """該市場該日的狀態；該市場沒有指數資料時用加權（與 radar 一致），都沒有或那天沒資料 → NORMAL（不過濾）。"""
    days = regime.get(market) or regime.get("tse") or {}
    return days.get(day, "NORMAL")


# =========================
# 首發突破（收盤確認）近似 → 追蹤名單重播
# =========================
def replay_breakout(series: dict, cal: list, regime: dict):
    """回傳 (記錄列表, 月線下略過的列表, {日期: 新出現檔數}, {日期: 月線下略過檔數})。無固定追蹤期限，從有足夠 MA20 歷史的第一個可判斷日開始重播。"""
    win = cal[21:]
    out, skipped = [], []
    per_day = {d: 0 for d in cal[-REPORT_WINDOW:]}
    bear_day = {d: 0 for d in cal[-REPORT_WINDOW:]}
    for code, s in series.items():
        pos = {d: i for i, d in enumerate(s["dates"])}
        c, o, l, v, val = s["c"], s["o"], s["l"], s["v"], s["val"]
        code_recs = []                                                      # 這檔已經重播出來的記錄（判斷「這一波有沒有發過」）
        for sd in win:
            i = pos.get(sd)
            if i is None or i < 21:
                continue
            avg5 = _mean(v[i - 5:i])                                        # 前 5 個交易日均量（早上看到的 5 日均量）
            if avg5 < rd.MIN_VOL5_LOTS:
                continue
            pc = c[i - 1]
            above = rd.consecutive_above(c, i - 1)                          # 到前一日為止連續站上三均線幾天（0 = 前一日收盤 ≤ 前一日最高均線）
            if above > rd.BREAKOUT_LATE_DAYS - 1:
                continue
            if above >= 1 and any(r["signal_day"] < sd and (r["end_day"] is None or r["end_day"] >= sd) for r in code_recs):
                continue                                                    # 同一波已經發過、還在追蹤：不重複（與 radar 的 late_blocked 一致）
            ma5, ma10, ma20 = _mean(c[i - 4:i + 1]), _mean(c[i - 9:i + 1]), _mean(c[i - 19:i + 1])
            if not (c[i] > ma5 and c[i] > ma10 and c[i] > ma20):
                continue
            if (c[i] / pc - 1) * 100.0 <= rd.BREAKOUT_CHG_MIN or c[i] <= o[i]:
                continue
            vw = rd.vwap_of(v[i], val[i])
            if vw is None or c[i] <= vw:
                continue
            if v[i] < rd.BREAKOUT_VOL_RATIO * avg5 or v[i] < rd.BREAKOUT_MIN_EST_LOTS or val[i] < rd.BREAKOUT_MIN_EST_TURNOVER:
                continue
            if regime_of(regime, s["market"], sd) == "BEAR":                # 月線下不掃描：v72 不會有這個訊號
                skipped.append({"code": code, "name": s["name"], "market": s["market"], "signal_day": sd, "price": c[i], "low": l[i]})
                if sd in bear_day:
                    bear_day[sd] += 1
                continue
            if sd in per_day:
                per_day[sd] += 1
            later = [d for d in cal if d > sd]
            status, end_day, why = "alive", None, ""
            for t in later:
                j = pos.get(t)
                if j is None:
                    continue
                if c[j] < _mean(c[j - 9:j + 1]):
                    status, end_day, why = "dead", t, "收盤跌破MA10"
                    break
                if c[j] < l[i]:
                    status, end_day, why = "dead", t, "收盤跌破突破日低點"
                    break
            last = pos.get(cal[-1])
            rec = {"code": code, "name": s["name"], "market": s["market"], "signal_day": sd, "entry_price": c[i], "breakout_low": l[i],
                   "status": status, "end_day": end_day, "why": why, "age": len(later), "above_days": above,
                   "last_close": c[last] if last is not None else None,
                   "end_close": c[pos[end_day]] if end_day in pos else None}
            out.append(rec)
            code_recs.append(rec)
    return out, skipped, per_day, bear_day


def main() -> int:
    print("=" * 55, flush=True)
    print("一次性補歷史 backfill_history.py v6.0（日 K 重播 → signal_history.json → 收盤後選池 → initial_pools.json）", flush=True)
    print("=" * 55, flush=True)
    force = _truthy("BACKFILL_FORCE")
    do_scan = not _truthy("BACKFILL_NO_SCAN")
    rescan = _truthy("BACKFILL_RESCAN_ONLY")
    pools, pool_note = rd.load_pools()
    print(f"[追蹤清單] {pool_note}", flush=True)
    if rescan:
        print("[重跑選池] BACKFILL_RESCAN_ONLY=1：不重播、不補標的，只用現在的 signal_history.json 重新選池並覆寫 initial_pools.json", flush=True)
    if any(pools[k] for k in ("tracking", "pending")) and not force and not rescan:
        msg = ("signal_history.json 已經有內容，補歷史會中止（避免覆蓋）。要完整重建請先刪掉 signal_history.json 再跑；"
               "確定要保留現有內容、只補不存在的代號，請設 BACKFILL_FORCE=1。")
        print(msg, flush=True)
        rd.send_telegram(f"⚠️ <b>【補歷史】</b> {msg}")
        return 1
    feed = rd.FubonFeed()
    try:
        feed.login()
    except Exception as exc:
        rd.send_telegram(f"❌ <b>【補歷史】</b> 富邦登入失敗：{type(exc).__name__}: {exc}")
        return 1
    snap = feed.snapshot_all()
    universe = rd.build_universe(snap, pools)                # FULL_MARKET_SCAN = True → 全市場
    today = rd.now_tw().date()
    start = today - timedelta(days=rd.LOOKBACK_CALENDAR_DAYS)
    print(f"[補歷史] 範圍：{len(universe):,} 檔（全市場快照 {len(snap['rows']):,} 檔），抓日 K {start} ～ {today}，約 {len(universe) * rd.BASELINE_CALL_INTERVAL / 60:.0f} 分鐘", flush=True)
    series, fail = rd.fetch_series(feed, universe, start, today)
    if not universe or len(series) / len(universe) < rd.FETCH_MIN_COVERAGE:
        msg = f"日 K 成功率過低（{len(series)}/{len(universe)}，失敗 {fail}），中止"
        print(msg, flush=True)
        rd.send_telegram(f"❌ <b>【補歷史】</b> {msg}。富邦歷史資料盤後 16:30 才更新，請稍後重跑。")
        return 1
    last_dates = {}
    for s in series.values():
        last_dates[s["dates"][-1]] = last_dates.get(s["dates"][-1], 0) + 1
    asof = max(last_dates, key=lambda d: (last_dates[d], d))
    merged_today = False
    now = rd.now_tw()
    if rd._is_weekday(now) and now >= rd._close_confirm_today(now) and asof < today:      # 收盤後但富邦歷史還沒有今天（16:30 才更新）→ 用最終快照合成今天的 K 棒
        snap2 = feed.snapshot_all()
        dates = {str(m.get("date", "")).replace("-", "") for m in snap2["meta"].values()}
        if today.strftime("%Y%m%d") in dates:
            bars = rd.bars_from_snapshot(snap2, today)
            note = rd.unit_sanity(feed, series, bars, today)
            n_merged = rd.merge_today_bar(series, bars, today)
            asof, merged_today, snap = today, True, snap2
            print(f"[補歷史] 富邦歷史日 K 還沒有 {today}，用最終快照合成 {n_merged} 檔的今天 K 棒" + (f"｜{note}" if note else ""), flush=True)
    series = {c: s for c, s in series.items() if s["dates"][-1] == asof}
    if not merged_today:
        print(f"[補歷史] 基準日 {asof}；{rd.normalize_units(feed, series, snap, asof)}", flush=True)
    if rescan:
        asof_str = asof.isoformat()
        if (pools.get("asof") or "") != asof_str:
            msg = (f"追蹤名單的結算日是 {pools.get('asof') or '（空）'}，和選池基準日 {asof_str} 不同：signal_history.json 還沒結算到基準日，"
                   f"直接選池會用到過期的追蹤名單。請先讓 radar 當天 13:35 結算（或改用完整補歷史），再重跑。")
            print(msg, flush=True)
            rd.send_telegram(f"❌ <b>【重跑選池】</b> {msg}")
            return 1
        try:
            industry = feed.industry_map()
        except Exception as exc:
            print(f"[重跑選池] 產業別查詢失敗：{type(exc).__name__}: {exc}", flush=True)
            industry = {}
        try:
            init, bases, index_ctx, info = rd.scan_core(feed, asof, series, universe, pools, industry=industry, snap=snap,
                                                        notes=["重跑選池（規則更新後）"], ic_budget=rd.SCAN_IC_BUDGET_SECONDS,
                                                        max_new_curves=None)
        except rd.ScanError as exc:
            rd.send_telegram(f"❌ <b>【重跑選池】失敗</b>：{exc}。initial_pools.json 沒有被覆寫（維持原本的版本）。")
            return 1
        rd.send_telegram(rd.build_night_message(init, bases, pools, asof_str, index_ctx, market_total=info["market_total"], n_scanned=info["n_scanned"],
                                                n_liquid=info["n_liquid"],
                                                warns=["這是規則更新後手動重跑的選池，覆寫了 13:35 radar 產生的 initial_pools.json"]))
        return 0
    cal = [d for d in trading_calendar(series) if d <= asof]
    if len(cal) < 35:
        msg = f"交易日曆只有 {len(cal)} 天，不夠重播（需要至少 35 天：MA20 暖機＋近期報表）"
        print(msg, flush=True)
        rd.send_telegram(f"❌ <b>【補歷史】</b> {msg}")
        return 1
    asof_str = asof.isoformat()
    if rd.SCAN_IN_BEAR:                                      # radar 的 SCAN_IN_BEAR = True：大盤在月線下也照常通知 → 重播不做月線過濾（不用抓指數）
        regime, regime_note = {}, "月線過濾關閉（radar SCAN_IN_BEAR = True：大盤在月線下也照常掃描、通知）"
    else:
        regime, regime_note = regime_by_day(feed, asof, merged_today, cal)
    print(f"[補歷史] 月線過濾：{regime_note}", flush=True)
    print(f"[補歷史] 交易日曆 {len(cal)} 天；首發突破從 {cal[21].isoformat()} 起全區間重播（無追蹤期限）到 {asof_str}", flush=True)
    # ---- 重播 ----
    all_recs, skipped, per_day, bear_day = replay_breakout(series, cal, regime)
    win = cal[-REPORT_WINDOW:]
    fmt_days = lambda m: "｜".join(f"{d.strftime('%m/%d')} {m.get(d, 0)}" for d in win)
    print("[首發突破 近似] 每天出現檔數：" + fmt_days(per_day), flush=True)
    if not rd.SCAN_IN_BEAR:
        print("[月線下略過] 每天略過檔數：" + fmt_days(bear_day), flush=True)
    # ---- 寫進追蹤清單 ----
    pools["days"] = sorted(set(pools.get("days") or []) | {d.isoformat() for d in cal[-40:]})
    pools["asof"] = asof_str
    added = 0
    latest = {}
    for r in all_recs:
        if r["status"] == "alive":
            if r["code"] not in latest or r["signal_day"] > latest[r["code"]]["signal_day"]:
                latest[r["code"]] = r
    for r in all_recs:                                       # 已移出的：寫進 closed（報表用）
        if r["status"] != "alive":
            rd.close_record(pools, "追蹤名單", r["code"], {"name": r["name"], "entry_date": r["signal_day"].isoformat(), "entry_price": r["entry_price"],
                                                        "origin": "CLOSE_CONFIRMED(backfill)"},
                            r["end_day"].isoformat(), f"{r['why']}（補歷史）", r["end_close"])
    for code, r in sorted(latest.items()):
        if code in pools["tracking"]:
            continue
        pools["tracking"][code] = {"name": r["name"], "industry": "", "market": r["market"], "entry_date": r["signal_day"].isoformat(), "entry_time": "",
                                   "entry_price": r["entry_price"], "breakout_low": r["breakout_low"], "status": "Active",
                                   "origin": "CLOSE_CONFIRMED", "last_close": r["last_close"], "last_date": asof_str, "miss_days": 0,
                                   "close_src": "backfill_daily", "close_provisional": False, "src": "backfill"}
        added += 1
    rd.save_pools(pools)
    # ---- 報表 ----
    rows = []
    for r in sorted(all_recs, key=lambda x: (x["signal_day"], x["code"])):
        rows.append({"類型": TYPE_MEMBER, "代號": r["code"], "名稱": r["name"], "市場": r["market"], "訊號日": r["signal_day"].isoformat(),
                     "狀態": r["status"], "結束日": r["end_day"].isoformat() if r["end_day"] else "", "原因": r["why"],
                     "突破日低點": round(r["breakout_low"], 2), "價格": round(r["entry_price"], 2),
                     "備註": "當日收盤確認（收盤價當通知價）；這一列是進入追蹤名單"
                             + ("｜站上三均線第 %d 天首次放量" % (r["above_days"] + 1) if r.get("above_days") else "")})
    for r in sorted(skipped, key=lambda x: (x["signal_day"], x["code"])):
        rows.append({"類型": TYPE_BEAR, "代號": r["code"], "名稱": r["name"], "市場": r["market"], "訊號日": r["signal_day"].isoformat(),
                     "狀態": "skipped", "結束日": "", "原因": "該市場指數當天收盤在月線下",
                     "突破日低點": round(r["low"], 2), "價格": round(r["price"], 2),
                     "備註": "其他條件都符合，但 v72 月線下不掃描、不通知；沒有進追蹤名單（指數日收盤近似，盤中進出月線的日子有誤差）"})
    fields = ["類型", "代號", "名稱", "市場", "訊號日", "狀態", "結束日", "原因", "突破日低點", "價格", "備註"]
    with REPORT_FILE.open("w", newline="", encoding="utf-8-sig") as fh:
        w = csv.DictWriter(fh, fieldnames=fields)
        w.writeheader()
        w.writerows(rows)
    lines = [f"🧾 <b>【補歷史完成】</b> 基準日 {asof_str}｜首發突破全區間重播（無追蹤期限）｜每日統計最近 {REPORT_WINDOW} 日｜全市場 {len(series):,} 檔"
             + ("｜今天 K 棒由最終快照合成" if merged_today else ""),
             f"🟢 首發突破收盤確認（日K推估）：期間共 {len(all_recs)} 次 → 仍在追蹤 {len(latest)} 檔，新增進追蹤名單 {added} 檔",
             "　每天新出現：" + fmt_days(per_day),
             (f"🌡️ {regime_note}" if rd.SCAN_IN_BEAR else f"🌡️ 月線下略過：期間共 {len(skipped)} 次（v72 不掃描、不通知）；{regime_note}"),
             *([] if rd.SCAN_IN_BEAR else ["　每天略過：" + fmt_days(bear_day)]),
             "以上都是日 K 推估，不是實際盤中通知；成交量用實際全日量，比實盤寬鬆。明細見 backfill_report.csv。"]
    rd.send_telegram("\n".join(lines))
    print("\n".join(l.replace("<b>", "").replace("</b>", "") for l in lines), flush=True)
    if not do_scan:
        print("[補歷史] BACKFILL_NO_SCAN=1：不做收盤後選池，明天盤中沒有 initial_pools.json 可用（請自己補跑 radar 收盤後選池）", flush=True)
        return 0
    # ---- 收盤後選池：直接產生明天要用的 initial_pools.json ----
    try:
        industry = feed.industry_map()
    except Exception as exc:
        print(f"[補歷史] 產業別查詢失敗：{type(exc).__name__}: {exc}", flush=True)
        industry = {}
    try:
        init, bases, index_ctx, info = rd.scan_core(feed, asof, series, universe, pools, industry=industry, snap=snap,
                                                    notes=["補歷史後選池"], ic_budget=rd.SCAN_IC_BUDGET_SECONDS,
                                                    max_new_curves=None)         # 補歷史沒有背景預抓：所有候選股的 1 分 K 都要現場抓（約 9 分鐘），不能套 150 檔上限
    except rd.ScanError as exc:
        rd.send_telegram(f"❌ <b>【補歷史】選池失敗</b>：{exc}。signal_history.json 已補好，請稍後重跑一次（BACKFILL_FORCE=1 只會新增不存在的代號）。")
        return 1
    rd.send_telegram(rd.build_night_message(init, bases, pools, asof_str, index_ctx, market_total=info["market_total"], n_scanned=info["n_scanned"],
                                            n_liquid=info["n_liquid"]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
