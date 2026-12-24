#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
paper_trade.py — 模擬單（前向模擬）  p1.3（對應備忘錄 T83）

做什麼：每天讀「明日關注」的推薦（主榜／觀察組／v2限定候選，約 15 檔），用 fetch_and_update.py 每日存的
ohlc_history.csv（開高低收），依固定規則模擬買賣，結果存本機 paper_trades.csv，並寫「模擬單」「模擬績效」兩張工作表。
不改推薦、不改 Sheets 其他工作表。同一筆（規則版本＋推薦日＋代號＋進場變體）只會有一列，已結案的不會被改。

規則（規則版本 r1；改規則請改 RULE_VERSION，舊單保留不覆寫）：
  推薦日＝「明日關注」區塊的資料日期（18:00 產生）；T+N＝推薦日之後第 N 個交易日。
  進場（3 種變體並行）
    E1 隔日開盤價買進。
    E2 隔日掛「買進區間高」限價單：隔日最低價 ≤ 區間高才成交，成交價＝min(開盤, 區間高)；碰不到記「未成交」。
    E3 隔日收盤價買進。
    共通：隔日一字漲停（買不到）→ 未成交；進場價已 ≥ 目標價或 ≤ 停損價（三種變體都檢查）→ 未成交（不追過目標、不接刀）。
  出場（持有到 T+3，另外同時記 T+5 對照）
    用當日開高低判斷：開盤跳空越過停損／目標 → 以開盤價出；否則最低 ≤ 停損 → 停損價出；最高 ≥ 目標 → 目標價出。
    同一天停損與目標都碰到 → 保守當停損，並記「雙觸」。進場當天（E1／E2）順序不明：E2 非開盤成交時，當天不計目標。
    一字跌停當天賣不出去 → 順延到下一個可成交日（記「順延」）。到期（第 N 個交易日）以收盤價出。
  成本：手續費 0.1425% × 折扣（預設 6 折）買賣各一次；證交稅 0.3%（ETF 0.1%）賣出一次。不計最低手續費。
  大盤超額：個股淨報酬 − 同期加權指數漲跌（E1／E2 以推薦日收盤為起點、E3 以進場日收盤為起點；到出場日收盤；近似值）。
績效統計只計「T+N 已到期的推薦批」（推薦日的第 N 個交易日已有 OHLC）：未到期批裡提前出場的多半是達標單，
  單看會高估，所以另列「未到期批-已出場／持有中」兩欄，不進勝率與平均。
資料不足時不猜：缺 OHLC 的日子記「資料缺漏」（若為休市日請確認 config.HOLIDAYS）；還沒到的日子記「待進場／持有中」。
"""
import os, sys, csv, re, time, argparse, statistics
from datetime import datetime, timedelta

PT_VERSION   = "p1.3"
RULE_VERSION = "r1"
HERE         = os.path.dirname(os.path.abspath(__file__))
OHLC_FILE    = os.path.join(HERE, "ohlc_history.csv")
TRADES_FILE  = os.path.join(HERE, "paper_trades.csv")
HOLDS        = (3, 5)        # 主要持有天數、對照持有天數（T+N，自推薦日起算）
VARIANTS     = ("E1", "E2", "E3")
MIN_SAMPLE   = 100           # 績效統計低於此筆數標「樣本不足」
LIMIT_UP     = 1.094         # 一字漲停判斷：高＝低 且 ≥ 前收 × 此值（含檔位進位誤差）
LIMIT_DOWN   = 0.906         # 一字跌停判斷：高＝低 且 ≤ 前收 × 此值
DEFER_MAX    = 5             # 到期後因跌停鎖死最多順延幾個交易日

try:
    import config as _cfg
except ImportError:
    _cfg = None


def _cg(name, default):
    return getattr(_cfg, name, default) if _cfg else default


SPREADSHEET_ID   = _cg("SPREADSHEET_ID", "")
HOLIDAYS         = set(_cg("HOLIDAYS", set()))
FEE_RATE         = _cg("PAPER_FEE_RATE", 0.001425)
FEE_DISCOUNT     = _cg("PAPER_FEE_DISCOUNT", 0.6)      # 10b：預設 6 折
TAX_STOCK        = _cg("PAPER_TAX_STOCK", 0.003)
TAX_ETF          = _cg("PAPER_TAX_ETF", 0.001)
SHEET_KEEP_DAYS  = _cg("PAPER_SHEET_KEEP_DAYS", 31)    # 「模擬單」工作表保留天數（CSV 全保留）
_cf              = _cg("CREDENTIALS_FILE", "")
CREDENTIALS_FILE = _cf if _cf else os.path.join(HERE, "credentials.json")


# ── 小工具 ─────────────────────────────────────────────────────
def _num(v):
    """字串轉 float；空、'--'、無法解析回傳 None。容許 ▲▼ 與千分位。"""
    s = str(v).strip().replace(",", "").replace("▲", "").replace("▼", "").replace("+", "")
    if s in ("", "--", "-", "－", "None"):
        return None
    try:
        return float(s)
    except ValueError:
        return None


def is_etf(code):
    return str(code).startswith("00")


def ymd(disp):          # 2026/12/18 → 20261218
    return str(disp).replace("/", "")


def disp(d):            # 20261218 → 2026/12/18
    return f"{d[:4]}/{d[4:6]}/{d[6:]}"


def is_trading_day(d):
    dt = datetime.strptime(d, "%Y%m%d")
    return dt.weekday() < 5 and d not in HOLIDAYS


def trading_days_after(d, n):
    """d（YYYYMMDD）之後的 n 個交易日（依週末與 HOLIDAYS）。"""
    out, dt = [], datetime.strptime(d, "%Y%m%d")
    while len(out) < n:
        dt += timedelta(days=1)
        s = dt.strftime("%Y%m%d")
        if is_trading_day(s):
            out.append(s)
    return out


# ── OHLC 讀取（只讀需要的代號，避免整檔進記憶體）──────────────────
def load_ohlc(codes, path=None):
    """回傳 ({代號: {YYYYMMDD: (開,高,低,收)}}, 檔內最新日期, 檔內最早日期)；沒有檔案時日期為 ""。"""
    path = path or OHLC_FILE
    codes = set(codes)
    bars, latest, earliest = {}, "", ""
    if not os.path.exists(path):
        return bars, latest, earliest
    with open(path, "r", encoding="utf-8", newline="") as f:
        rd = csv.reader(f)
        next(rd, None)
        for p in rd:
            if len(p) < 9:
                continue
            if p[0] > latest:
                latest = p[0]
            if not earliest or p[0] < earliest:
                earliest = p[0]
            if p[1] not in codes:
                continue
            o, h, l, c = _num(p[3]), _num(p[4]), _num(p[5]), _num(p[6])
            if None in (o, h, l, c):
                continue
            bars.setdefault(p[1], {})[p[0]] = (o, h, l, c)
    return bars, latest, earliest


# ── 成本與報酬 ─────────────────────────────────────────────────
def net_return_pct(buy, sell, etf):
    """淨報酬%：買進付手續費、賣出付手續費與證交稅（折扣見 FEE_DISCOUNT）。"""
    fee = FEE_RATE * FEE_DISCOUNT
    tax = TAX_ETF if etf else TAX_STOCK
    return ((sell * (1 - fee - tax)) / (buy * (1 + fee)) - 1) * 100


def gross_return_pct(buy, sell):
    return (sell / buy - 1) * 100


# ── 模擬引擎 ───────────────────────────────────────────────────
def _lock_up(bar, prev):
    return bar[1] == bar[2] and prev and bar[1] >= prev * LIMIT_UP


def _lock_down(bar, prev):
    return bar[1] == bar[2] and prev and bar[1] <= prev * LIMIT_DOWN


def simulate(variant, sig, bars, latest, horizon):
    """
    模擬一筆。sig：dict(rec_date=YYYYMMDD, rec_close, buy_high, target, stop, etf)；
    bars：{YYYYMMDD: (開,高,低,收)}（該股）；latest：ohlc_history.csv 內最新日期；horizon：T+N。
    回傳 dict：status(待進場／持有中／已結／未成交／資料缺漏)、note、entry_date、entry、exit_date、exit、reason、
    gross、net、dual（同日雙觸）、deferred（順延）。只有 status 為「已結」「未成交」才算定案。
    """
    res = dict(status="待進場", note="", entry_date="", entry=None, exit_date="", exit=None,
               reason="", gross=None, net=None, dual=False, deferred=False, base_date="")
    days = trading_days_after(sig["rec_date"], horizon + DEFER_MAX)
    tgt, stp, bh = sig.get("target"), sig.get("stop"), sig.get("buy_high")

    def get(k):          # 第 k 個交易日（1 起算）的 (日期, bar, 前收)；回傳 (d, bar|None, prev, status)
        d = days[k - 1]
        if d > latest:
            return d, None, None, "future"
        bar = bars.get(d)
        if bar is None:
            return d, None, None, "gap"
        if k == 1:
            prev = sig.get("rec_close")
        else:
            pb = bars.get(days[k - 2])
            prev = pb[3] if pb else None
        return d, bar, prev, "ok"

    # ── 進場（第 1 個交易日）──
    d1, b1, prev1, st = get(1)
    if st == "future":
        return res
    if st == "gap":
        res.update(status="資料缺漏", note=f"缺 {d1} OHLC")
        return res
    if prev1 is None:
        prev1 = b1[3]
    o1, h1, l1, c1 = b1
    entry_close_day = False          # E3：進場當天沒有盤中判斷
    filled_at_open = True
    if _lock_up(b1, prev1):
        res.update(status="未成交", note="一字漲停買不到")
        return res
    if variant == "E1":
        entry = o1
        if stp is not None and o1 <= stp:
            res.update(status="未成交", note="開盤已破停損")
            return res
        if tgt is not None and o1 >= tgt:
            res.update(status="未成交", note="開盤已達目標")
            return res
    elif variant == "E2":
        if bh is None:
            res.update(status="未成交", note="無買進區間")
            return res
        if l1 > bh:
            res.update(status="未成交", note="未回到買進區間")
            return res
        entry = min(o1, bh)
        filled_at_open = o1 <= bh
        if stp is not None and entry <= stp:
            res.update(status="未成交", note="進場價已破停損")
            return res
    else:   # E3
        entry, entry_close_day = c1, True
    # p1.2：進場價已越過目標或停損 → 不進場（p1.1 以前只有 E1 檢查，E2／E3 會產生「買在目標價之上」的虛假單）
    if tgt is not None and entry >= tgt:
        res.update(status="未成交", note="進場價已達目標")
        return res
    if stp is not None and entry <= stp:
        res.update(status="未成交", note="進場價已破停損")
        return res
    res.update(entry_date=d1, entry=entry, status="持有中")
    res["base_date"] = sig["rec_date"] if variant in ("E1", "E2") else d1

    def close_out(d, px, reason):
        res.update(status="已結", exit_date=d, exit=px, reason=reason,
                   gross=round(gross_return_pct(entry, px), 3),
                   net=round(net_return_pct(entry, px, sig["etf"]), 3))
        return res

    def check_day(d, bar, prev, entry_day):
        """盤中規則；回傳 (價, 原因) 或 None。entry_day 為 E1/E2 進場當天。"""
        o, h, l, c = bar
        if not entry_day:
            if stp is not None and o <= stp:
                return o, "停損-跳空"
            if tgt is not None and o >= tgt:
                return o, "目標-跳空"
        s_hit = stp is not None and l <= stp
        t_hit = tgt is not None and h >= tgt
        if entry_day and variant == "E2" and not filled_at_open:
            t_hit = False       # 先下影線成交、再拉高：目標與成交的先後不明，當天不計目標
        if s_hit and t_hit:
            res["dual"] = True
        if s_hit:
            return stp, "停損"
        if t_hit:
            return tgt, "目標"
        return None

    # ── 進場當天（E1／E2）──
    if not entry_close_day:
        hit = check_day(d1, b1, prev1, True)
        if hit:
            return close_out(d1, hit[0], hit[1])

    # ── 之後每天 ──
    for k in range(2, horizon + DEFER_MAX + 1):
        d, bar, prev, st = get(k)
        if st == "future":
            return res
        if st == "gap":
            res.update(status="資料缺漏", note=f"缺 {d} OHLC")
            return res
        if prev is None:
            prev = bar[3]
        if _lock_down(bar, prev):
            res["deferred"] = True       # 一字跌停賣不掉，順延
            continue
        if k > horizon:                  # 到期日因跌停順延：下一個可成交日開盤出
            return close_out(d, bar[0], "到期-順延")
        hit = check_day(d, bar, prev, False)
        if hit:
            return close_out(d, hit[0], hit[1])
        if k == horizon:
            return close_out(d, bar[3], "到期")
    res.update(status="持有中", note="跌停順延超過上限")
    return res


# ═══════════════════════════════════════════════════════════════
# 讀「明日關注」→ 訊號
# ═══════════════════════════════════════════════════════════════
def _alert_level(text):
    for emo, lv in (("🔴", "red"), ("🟡", "yellow"), ("🟢", "green")):
        if emo in text:
            return lv
    return "未知"


def parse_recommend_sheet(all_vals):
    """
    解析「明日關注」整張表（多個「資料日期：」區塊）。回傳 list of dict：
    rec_disp／rec_date／code／name／group（主榜／觀察組／v2限定候選）／score／version／rec_close／
    buy_low／buy_high／target／stop／risk_tag／alert（red／yellow／green／未知）。
    欄位位置一律依區塊內「排名」表頭列的欄名對照，不寫死 index。
    """
    sigs, i, n = [], 0, len(all_vals)
    while i < n:
        c0 = str(all_vals[i][0] if all_vals[i] else "").strip()
        if not c0.startswith("資料日期："):
            i += 1
            continue
        rec_disp = c0.replace("資料日期：", "").split("｜")[0].strip()
        if not re.match(r"^\d{4}/\d{2}/\d{2}$", rec_disp):
            i += 1
            continue
        level, hdr, j = "未知", None, i + 1
        while j < n and j <= i + 8:
            cj = str(all_vals[j][0] if all_vals[j] else "").strip()
            if "大盤警訊：" in cj:
                level = _alert_level(cj)
            if cj == "排名":
                hdr = {str(name).strip(): k for k, name in enumerate(all_vals[j])}
                j += 1
                break
            j += 1
        if hdr is None:
            i += 1
            continue
        group = "主榜"
        while j < n:
            r = all_vals[j]
            cj = str(r[0] if r else "").strip()
            if cj.startswith("資料日期："):
                break
            if cj.startswith("── ⚠️"):
                group = "觀察組"
            elif cj.startswith("── 🆕"):
                group = "v2限定候選"
            elif cj.isdigit():
                def g(name):
                    k = hdr.get(name)
                    return r[k] if k is not None and k < len(r) else ""
                code = str(g("代號")).strip()
                if code:
                    sigs.append(dict(
                        rec_disp=rec_disp, rec_date=ymd(rec_disp), code=code, name=str(g("股票名稱")).strip(),
                        group=group, score=_num(g("評分")), version=(str(g("評分公式版本")).strip() or "v1"),
                        rec_close=_num(g("現價")), buy_low=_num(g("買進區間低")), buy_high=_num(g("買進區間高")),
                        target=_num(g("目標價")), stop=_num(g("停損價")),
                        risk_tag=str(g("風險提示")).strip(), alert=level))
            j += 1
        i = j
    return sigs


# ═══════════════════════════════════════════════════════════════
# 模擬單儲存（paper_trades.csv，utf-8-sig 方便 Mac Excel 直接開）
# ═══════════════════════════════════════════════════════════════
_HZ_FIELDS = ["狀態", "出場日", "出場價", "出場原因", "毛報酬%", "淨報酬%", "大盤%", "超額pp", "雙觸", "順延"]
COLS = (["規則版本", "推薦日", "代號", "名稱", "組別", "評分公式版本", "評分", "警訊等級", "風險提示", "推薦收盤",
         "買進區間低", "買進區間高", "目標價", "停損價", "進場變體", "進場狀態", "進場日", "進場價"]
        + [f"T{n}{f}" for n in HOLDS for f in _HZ_FIELDS] + ["備註", "更新時間"])
FINAL = ("已結", "未成交")


def _fmt(v):
    if v is None:
        return ""
    if isinstance(v, bool):
        return "是" if v else ""
    if isinstance(v, float):
        return f"{v:.4f}".rstrip("0").rstrip(".")
    return str(v)


def row_key(r):
    return (r["規則版本"], r["推薦日"], r["代號"], r["進場變體"])


def is_final(r):
    return all(r.get(f"T{n}狀態") in FINAL for n in HOLDS)


def load_store(path=None):
    path = path or TRADES_FILE
    store = {}
    if not os.path.exists(path):
        return store
    with open(path, "r", encoding="utf-8-sig", newline="") as f:
        for d in csv.DictReader(f):
            r = {c: d.get(c, "") or "" for c in COLS}
            store[row_key(r)] = r
    return store


def save_store(store, path=None):
    path = path or TRADES_FILE
    tmp = path + ".tmp"
    rows = sorted(store.values(), key=lambda r: (r["推薦日"], r["代號"], r["進場變體"]))
    rows.sort(key=lambda r: r["推薦日"], reverse=True)   # 新的在最上面（專案預設排序）
    with open(tmp, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(COLS)
        for r in rows:
            w.writerow([r.get(c, "") for c in COLS])
    os.replace(tmp, path)


def make_row(sig, variant, results, now_s):
    r = {c: "" for c in COLS}
    r.update({"規則版本": RULE_VERSION, "推薦日": sig["rec_disp"], "代號": sig["code"], "名稱": sig["name"],
              "組別": sig["group"], "評分公式版本": sig["version"], "評分": _fmt(sig["score"]),
              "警訊等級": sig["alert"], "風險提示": sig["risk_tag"], "推薦收盤": _fmt(sig["rec_close"]),
              "買進區間低": _fmt(sig["buy_low"]), "買進區間高": _fmt(sig["buy_high"]),
              "目標價": _fmt(sig["target"]), "停損價": _fmt(sig["stop"]), "進場變體": variant,
              "更新時間": now_s})
    main = results[HOLDS[0]]
    r["進場狀態"] = {"待進場": "待進場", "未成交": "未成交", "資料缺漏": "資料缺漏"}.get(main["status"], "已成交")
    if main["entry_date"]:
        r["進場日"], r["進場價"] = disp(main["entry_date"]), _fmt(main["entry"])
    r["備註"] = main["note"]
    for n, res in results.items():
        r[f"T{n}狀態"] = res["status"]
        if res["exit_date"]:
            r[f"T{n}出場日"] = disp(res["exit_date"])
            r[f"T{n}出場價"] = _fmt(res["exit"])
            r[f"T{n}出場原因"] = res["reason"]
            r[f"T{n}毛報酬%"] = _fmt(res["gross"])
            r[f"T{n}淨報酬%"] = _fmt(res["net"])
        r[f"T{n}雙觸"] = _fmt(res["dual"])
        r[f"T{n}順延"] = _fmt(res["deferred"])
        if res["note"] and not r["備註"]:
            r["備註"] = res["note"]
    return r


def merge_signals(signals, store, bars, latest, earliest="", rebuild=False):
    """依訊號建立／更新 store；回傳 (新增, 更新, 刪除, 略過)。已定案的列不動（除非 rebuild）。
    第一個進場日早於 OHLC 起點（earliest）的推薦永遠無法模擬，直接略過、不建單。"""
    now_s = datetime.now().strftime("%Y/%m/%d %H:%M")
    added = updated = removed = skipped = 0
    cur_keys, present = set(), {s["rec_disp"] for s in signals}
    for s in signals:
        if earliest and trading_days_after(s["rec_date"], 1)[0] < earliest:
            skipped += 1
            continue
        etf = is_etf(s["code"])
        sg = dict(rec_date=s["rec_date"], rec_close=s["rec_close"], buy_high=s["buy_high"],
                  target=s["target"], stop=s["stop"], etf=etf)
        for v in VARIANTS:
            key = (RULE_VERSION, s["rec_disp"], s["code"], v)
            if key in cur_keys:
                continue                      # 同一區塊同一代號重複列只取第一筆
            cur_keys.add(key)
            old = store.get(key)
            if old and is_final(old) and not rebuild:
                continue
            res = {n: simulate(v, sg, bars.get(s["code"], {}), latest, n) for n in HOLDS}
            row = make_row(s, v, res, now_s)
            if old:
                # 大盤欄位保留舊值（之後 fill_market 會補或重算）
                updated += 1
            else:
                added += 1
            store[key] = row
    # 同日重跑後名單變了：這個推薦日已不在「明日關注」的列，若還沒定案就移除（已定案的保留）
    for key in list(store):
        if key[0] == RULE_VERSION and key[1] in present and key not in cur_keys and not is_final(store[key]):
            del store[key]
            removed += 1
    return added, updated, removed, skipped


def fill_market(store, idx):
    """補「大盤%」「超額pp」：E1／E2 以推薦日收盤、E3 以進場日收盤為起點，到出場日收盤。"""
    filled = 0
    for r in store.values():
        for n in HOLDS:
            if r.get(f"T{n}狀態") != "已結" or r.get(f"T{n}大盤%"):
                continue
            base = r["推薦日"] if r["進場變體"] in ("E1", "E2") else r["進場日"]
            ex, net = r.get(f"T{n}出場日"), _num(r.get(f"T{n}淨報酬%"))
            if base in idx and ex in idx and net is not None:
                m = (idx[ex] / idx[base] - 1) * 100
                r[f"T{n}大盤%"] = _fmt(round(m, 3))
                r[f"T{n}超額pp"] = _fmt(round(net - m, 3))
                filled += 1
    return filled


def load_index(store):
    """用 backtest.py 的 load_index_closes 取加權指數（含本機快取）；失敗回傳空 dict。"""
    need = [r for r in store.values() if any(r.get(f"T{n}狀態") == "已結" and not r.get(f"T{n}大盤%") for n in HOLDS)]
    if not need:
        return {}
    try:
        import backtest as _bt
        lo = min(r["推薦日"] for r in need)
        hi = max(max(r.get(f"T{n}出場日", "") or "0" for n in HOLDS) for r in need)
        return _bt.load_index_closes(lo, hi, extra_months=0)
    except BaseException as e:      # backtest 載入失敗會 sys.exit，一併攔下
        print(f"  ⚠️ 大盤指數取得失敗（超額欄位留空，不影響模擬單）：{type(e).__name__}: {e}")
        return {}


# ═══════════════════════════════════════════════════════════════
# 績效統計
# ═══════════════════════════════════════════════════════════════
STAT_HEADERS = ["切面", "分組", "進場", "持有", "訊號數", "成交數", "成交率", "已結數", "持有中", "勝率(淨>0)",
                "平均淨報酬%", "中位淨報酬%", "平均毛報酬%", "平均超額pp", "超額樣本", "目標%", "停損%", "到期%", "雙觸", "順延", "未到期批-已出場", "未到期批-持有中", "樣本"]


def _pct(a, b):
    return f"{a / b * 100:.1f}%" if b else ""


def split_matured(rows, n, latest):
    """依「推薦日的第 n 個交易日是否已有 OHLC（<= latest）」分成 (到期批, 未到期批)。"""
    cache, mat, imm = {}, [], []
    for r in rows:
        k = r["推薦日"]
        if k not in cache:
            cache[k] = bool(latest) and trading_days_after(ymd(k), n)[-1] <= latest
        (mat if cache[k] else imm).append(r)
    return mat, imm


def matured_cohorts(rows, n, latest):
    return len({r["推薦日"] for r in split_matured(rows, n, latest)[0]})


def summarize(rows, variant, n, latest):
    """統計只計到期批；未到期批的已出場／持有中筆數另列（最後三欄：未到期批已出場、持有中、樣本標註）。"""
    mat, imm = split_matured(rows, n, latest)
    sel = [r for r in mat if r["進場變體"] == variant and r.get(f"T{n}狀態") in ("已結", "持有中", "未成交")]
    filled = [r for r in sel if r["進場狀態"] == "已成交"]
    closed = [r for r in filled if r.get(f"T{n}狀態") == "已結"]
    net = [_num(r[f"T{n}淨報酬%"]) for r in closed if _num(r[f"T{n}淨報酬%"]) is not None]
    gross = [_num(r[f"T{n}毛報酬%"]) for r in closed if _num(r[f"T{n}毛報酬%"]) is not None]
    ex = [_num(r[f"T{n}超額pp"]) for r in closed if _num(r[f"T{n}超額pp"]) is not None]
    reasons = [r[f"T{n}出場原因"] for r in closed]
    imm_f = [r for r in imm if r["進場變體"] == variant and r["進場狀態"] == "已成交"]
    imm_closed = sum(1 for r in imm_f if r.get(f"T{n}狀態") == "已結")
    f = lambda xs: f"{statistics.mean(xs):.2f}" if xs else ""
    return [len(sel), len(filled), _pct(len(filled), len([r for r in sel if r["進場狀態"] in ("已成交", "未成交")])),
            len(closed), len(filled) - len(closed), _pct(sum(1 for x in net if x > 0), len(net)), f(net),
            f"{statistics.median(net):.2f}" if net else "", f(gross), f(ex), len(ex),
            _pct(sum(1 for x in reasons if x.startswith("目標")), len(reasons)),
            _pct(sum(1 for x in reasons if x.startswith("停損")), len(reasons)),
            _pct(sum(1 for x in reasons if x.startswith("到期")), len(reasons)),
            sum(1 for r in closed if r[f"T{n}雙觸"]), sum(1 for r in closed if r[f"T{n}順延"]),
            imm_closed, len(imm_f) - imm_closed,
            ("尚無到期批" if not sel else ("樣本不足" if len(net) < MIN_SAMPLE else ""))]


def build_stats(rows, latest):
    """回傳 list of list（含表頭與切面標題列）。只計到期批，見 summarize。"""
    slices = [("全部", lambda r: "全部"), ("組別", lambda r: r["組別"]), ("評分公式版本", lambda r: r["評分公式版本"] or "未知"),
              ("警訊等級", lambda r: r["警訊等級"] or "未知"), ("風險提示", lambda r: "有提示" if r["風險提示"] else "無")]
    out = [STAT_HEADERS]
    for rule in sorted({r["規則版本"] for r in rows}):
        rr = [r for r in rows if r["規則版本"] == rule]
        out.append([f"══ 規則版本 {rule}（{len(rr)} 筆）══"] + [""] * (len(STAT_HEADERS) - 1))
        for sname, fn in slices:
            for grp in sorted({fn(r) for r in rr}):
                sub = [r for r in rr if fn(r) == grp]
                for v in VARIANTS:
                    for n in HOLDS:
                        out.append([sname, grp, v, f"T+{n}"] + summarize(sub, v, n, latest))
    return out


# ═══════════════════════════════════════════════════════════════
# Google Sheets
# ═══════════════════════════════════════════════════════════════
def connect_sheets():
    import gspread
    from google.oauth2.service_account import Credentials
    creds = Credentials.from_service_account_file(
        CREDENTIALS_FILE, scopes=["https://www.googleapis.com/auth/spreadsheets", "https://www.googleapis.com/auth/drive"])
    return gspread.authorize(creds).open_by_key(SPREADSHEET_ID)


def write_sheet(ss, name, data):
    try:
        ws = ss.worksheet(name)
    except Exception:
        ws = ss.add_worksheet(title=name, rows=max(len(data) + 50, 200), cols=max(len(data[0]), 10))
    ws.clear()
    try:
        ws.resize(rows=max(len(data) + 50, 200), cols=max(max(len(r) for r in data), 10))
    except Exception:
        pass
    ws.update(range_name="A1", values=data)


_NUM_COLS = ({"評分", "推薦收盤", "買進區間低", "買進區間高", "目標價", "停損價", "進場價"}
             | {f"T{n}{f}" for n in HOLDS for f in ("出場價", "毛報酬%", "淨報酬%", "大盤%", "超額pp")})


def _cell(col, v):
    """寫入 Sheets 前：數字欄轉 float（可排序、可計算），其餘維持文字（代號保留前導 0）。"""
    if col in _NUM_COLS and _num(v) is not None:
        return float(_num(v))
    return v


def _stat_cell(j, v):
    if j >= 4 and isinstance(v, str) and not v.endswith("%") and _num(v) is not None:
        return float(_num(v))
    return v


def sheet_trade_rows(store):
    rows = sorted(store.values(), key=lambda r: (r["推薦日"], r["代號"], r["進場變體"]))
    rows.sort(key=lambda r: r["推薦日"], reverse=True)
    if not rows:
        return []
    last = datetime.strptime(rows[0]["推薦日"], "%Y/%m/%d")
    cutoff = (last - timedelta(days=SHEET_KEEP_DAYS)).strftime("%Y/%m/%d")
    return [r for r in rows if r["推薦日"] >= cutoff]


# ═══════════════════════════════════════════════════════════════
# 主流程
# ═══════════════════════════════════════════════════════════════
def read_rec_csv(path):
    with open(path, "r", encoding="utf-8-sig", newline="") as f:
        return [row for row in csv.reader(f)]


def counts_line(store):
    rows = [r for r in store.values() if r["規則版本"] == RULE_VERSION]
    c = {}
    for r in rows:
        k = r["進場狀態"] if r["進場狀態"] in ("待進場", "未成交", "資料缺漏") else (
            "已結" if r["T3狀態"] == "已結" else "持有中")
        c[k] = c.get(k, 0) + 1
    return f"共 {len(rows)} 筆：" + "／".join(f"{k} {c[k]}" for k in ("已結", "持有中", "待進場", "未成交", "資料缺漏") if c.get(k))


def main():
    ap = argparse.ArgumentParser(description=f"模擬單（前向模擬）{PT_VERSION}，規則版本 {RULE_VERSION}")
    ap.add_argument("--dry-run", action="store_true", help="只印結果，不寫 CSV、不寫 Sheets")
    ap.add_argument("--no-sheet", action="store_true", help="只寫本機 CSV，不寫 Sheets")
    ap.add_argument("--rebuild", action="store_true", help="重算目前規則版本的所有列（含已定案；不會動其他規則版本）")
    ap.add_argument("--since", default="", help="只處理此日（YYYY/MM/DD）之後的推薦")
    ap.add_argument("--no-index", action="store_true", help="不取大盤指數（超額欄位留空）")
    ap.add_argument("--rec-csv", default="", help="改讀匯出的「明日關注」CSV（不連線 Sheets，隱含 --no-sheet）")
    a = ap.parse_args()
    t0 = time.time()
    print(f"📒 模擬單 {PT_VERSION}（規則 {RULE_VERSION}）｜手續費折扣 {FEE_DISCOUNT}｜持有 T+{HOLDS[0]}（對照 T+{HOLDS[1]}）")

    ss = None
    if a.rec_csv:
        vals = read_rec_csv(a.rec_csv)
        a.no_sheet = True
    else:
        try:
            ss = connect_sheets()
            vals = ss.worksheet("明日關注").get_all_values()
        except Exception as e:
            print(f"❌ 讀取「明日關注」失敗：{type(e).__name__}: {e}")
            sys.exit(1)
    sigs = parse_recommend_sheet(vals)
    if a.since:
        sigs = [s for s in sigs if s["rec_disp"] >= a.since]
    dates = sorted({s["rec_disp"] for s in sigs})
    print(f"  ✅ 明日關注：{len(dates)} 個推薦日、{len(sigs)} 檔推薦" + (f"（{dates[0]}～{dates[-1]}）" if dates else ""))
    if not sigs:
        print("  ℹ️ 沒有可模擬的推薦，結束")
        return

    store = load_store()
    if a.rebuild:
        for k in [k for k in store if k[0] == RULE_VERSION]:
            if not a.since or k[1] >= a.since:
                del store[k]
    bars, latest, earliest = load_ohlc({s["code"] for s in sigs})
    if not latest:
        print(f"  ⚠️ 找不到或讀不到 {os.path.basename(OHLC_FILE)}，沒有開高低收就無法模擬：先跑 fetch_and_update.py（v12.44.82 起每天存），本次不建單")
        return
    print(f"  ✅ OHLC 範圍 {disp(earliest)}～{disp(latest)}")
    added, updated, removed, skipped = merge_signals(sigs, store, bars, latest, earliest, rebuild=a.rebuild)
    if skipped:
        print(f"  ⏭ 略過 {skipped} 檔：第一個進場日早於 OHLC 起點 {disp(earliest)}，無法模擬（不建單）")
    print(f"  🔄 新增 {added}、更新 {updated}、移除 {removed}（移除＝同日重跑名單變動）")
    gaps = sorted({r["備註"] for r in store.values() if r["進場狀態"] == "資料缺漏" or any(
        r.get(f"T{n}狀態") == "資料缺漏" for n in HOLDS)})
    if gaps:
        print(f"  ⚠️ 資料缺漏：{'；'.join(g for g in gaps if g)[:200]}（若為休市日請確認 config.HOLIDAYS；缺 OHLC 的日子無法補算）")
    if not a.no_index:
        n_ex = fill_market(store, load_index(store))
        if n_ex:
            print(f"  📈 補大盤／超額欄位 {n_ex} 格")
    print(f"  📋 {counts_line(store)}")

    rows = list(store.values())
    stats = build_stats(rows, latest)
    cur = [r for r in rows if r["規則版本"] == RULE_VERSION]
    for v in VARIANTS:       # 在 log 印主要持有期的摘要（只計到期批），方便每天核對
        s = summarize(cur, v, HOLDS[0], latest)
        print(f"  ▸ {v} T+{HOLDS[0]}：到期 {matured_cohorts(cur, HOLDS[0], latest)} 批｜成交 {s[1]}／已結 {s[3]}／勝率 {s[5] or '-'}／"
              f"平均淨 {s[6] or '-'}%／平均超額 {s[9] or '-'}pp（n={s[10]}）{s[-1]}｜未到期批：已出場 {s[-3]}／持有中 {s[-2]}")

    if a.dry_run:
        print("  🧪 dry-run：未寫入任何檔案或工作表")
        return
    save_store(store)
    print(f"  💾 {os.path.basename(TRADES_FILE)} 已存（{len(store)} 筆）")
    if a.no_sheet:
        print(f"  ⏱ 完成，耗時 {time.time() - t0:.1f}s")
        return
    try:
        win = sheet_trade_rows(store)
        now = datetime.now().strftime("%Y/%m/%d %H:%M")
        data = [[f"模擬單（規則 {RULE_VERSION}｜{PT_VERSION}｜產出 {now}｜近 {SHEET_KEEP_DAYS} 天共 {len(win)} 筆；完整紀錄在本機 paper_trades.csv）"] + [""] * (len(COLS) - 1),
                COLS] + [[_cell(c, r.get(c, "")) for c in COLS] for r in win]
        write_sheet(ss, "模擬單", data)
        notes = [[""] * len(STAT_HEADERS),
                 ["說明：勝率＝淨報酬>0；淨報酬已扣手續費（折扣 %s）與證交稅；超額＝淨報酬−同期加權指數漲跌（近似）；"
                  "績效只計 T+N 已到期的推薦批（未到期批提前出場的多為達標，單看會高估，另列最後兩欄）；樣本不足＝已結樣本<%d；E1 隔日開盤／E2 掛區間高限價／E3 隔日收盤；持有 T+N 自推薦日起算。" % (FEE_DISCOUNT, MIN_SAMPLE)] + [""] * (len(STAT_HEADERS) - 1)]
        write_sheet(ss, "模擬績效", [[f"模擬績效（產出 {now}｜資料含本機 CSV 全部歷史）"] + [""] * (len(STAT_HEADERS) - 1)] + [[_stat_cell(j, v) for j, v in enumerate(row)] for row in stats] + notes)
        print(f"  ✅ 模擬單 {len(win)} 筆、模擬績效 {len(stats) - 1} 列 寫入完成")
        print(f"  🔎 對照：paper_trades.csv {len(store)} 筆／「模擬單」工作表 {len(win)} 筆（近 {SHEET_KEEP_DAYS} 天）")
    except Exception as e:
        print(f"  ⚠️ Sheets 寫入失敗（本機 CSV 已存好，可稍後重跑）：{type(e).__name__}: {e}")
    print(f"  ⏱ 完成，耗時 {time.time() - t0:.1f}s")


if __name__ == "__main__":
    main()
