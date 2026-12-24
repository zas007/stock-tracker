import sys, os, io, csv, tempfile, contextlib, copy
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import paper_trade as pt
from fetch_and_update import RECOMMEND_HEADERS, REC_IDX, _make_rec_row

ok = fail = 0
def check(name, cond, extra=""):
    global ok, fail
    if cond: ok += 1; print("PASS", name)
    else: fail += 1; print("FAIL", name, extra)

tmp = tempfile.mkdtemp()
pt.OHLC_FILE = os.path.join(tmp, "ohlc_history.csv")
pt.TRADES_FILE = os.path.join(tmp, "paper_trades.csv")
N = len(RECOMMEND_HEADERS)
pad = lambda s: [s] + [""] * (N - 1)

def rec(rank, code, name, score, px, bl, bh, tg, sp, ver="v1", risk=""):
    return _make_rec_row({"排名": rank, "代號": code, "股票名稱": name, "評分": score, "現價": px, "買進區間低": bl,
                          "買進區間高": bh, "目標價": tg, "停損價": sp, "評分公式版本": ver, "風險提示": risk})

def block(date, alert, main, watch, v2):
    b = [pad(f"資料日期：{date} ｜ 明日關注推薦（綜合評分前5名）"), pad("外資大台指淨部位：-100,000 口"), pad(f"⚠️ 大盤警訊：{alert} 測試"), RECOMMEND_HEADERS] + main
    if watch: b += [pad("── ⚠️ 高風險觀察組（條件放寬，僅供參考）")] + watch
    if v2: b += [pad("── 🆕 v2評分限定候選（新公式選中但v1未入榜，僅供追蹤比較，非正式推薦）")] + v2
    return b

sheet = (block("2026/12/28", "🟡", [rec(1, "2330", "台積電", 80, 99, 98, 100, 110, 95)], [], [])
         + block("2026/12/18", "🔴",
                 [rec(1, "2330", "台積電", 80, 99, 98, 100, 110, 95), rec(2, "0050", "元大台灣50", 70, 99, 98, 100, 110, 95)],
                 [rec(1, "3037", "欣興", 60, 99, 98, 100, 110, 95, risk="⚡事件窗")],
                 [rec(1, "6488", "環球晶", 55, 99, 98, 100, 110, 95, ver="v2")]))

# ── OHLC：12/21 12/22 12/23 12/24 12/28（12/25 為 config 內的假日）──
days = ["20261221", "20261222", "20261223", "20261224", "20261228"]
good = [(100,102,99,101), (101,103,100,102), (102,104,101,103), (103,105,102,104), (104,106,103,105)]
stop1 = [(100,102,94,96), (96,97,95.5,96), (96,97,95.5,96), (96,97,95.5,96), (96,97,95.5,96)]
nofill = [(102,103,100.5,102), (102,103,100.5,102), (102,104,101,103), (103,105,102,104), (104,106,103,105)]
data = {"2330": good, "0050": good, "3037": stop1, "6488": nofill}
with open(pt.OHLC_FILE, "w", encoding="utf-8", newline="") as f:
    w = csv.writer(f); w.writerow(pt.__dict__.get("OHLC_HDR", ["日期","代號","市場","開盤","最高","最低","收盤","漲跌","成交股數"]))
    for code, bars in data.items():
        for d, (o, h, l, c) in zip(days, bars):
            w.writerow([d, code, "TWSE", o, h, l, c, "", 1000])
    w.writerow(["20261228", "9999", "TWSE", 1, 1, 1, 1, "", 1])   # 無關代號，不該被讀進來

# 1 解析
sigs = pt.parse_recommend_sheet(sheet)
check("解析：兩個區塊共 5 檔", len(sigs) == 5, len(sigs))
s = {(x["rec_disp"], x["code"]): x for x in sigs}
check("解析：組別／版本／警訊／風險提示", s[("2026/12/18", "3037")]["group"] == "觀察組" and s[("2026/12/18", "6488")]["group"] == "v2限定候選"
      and s[("2026/12/18", "6488")]["version"] == "v2" and s[("2026/12/18", "2330")]["alert"] == "red"
      and s[("2026/12/28", "2330")]["alert"] == "yellow" and s[("2026/12/18", "3037")]["risk_tag"] == "⚡事件窗")
check("解析：數值欄", s[("2026/12/18", "2330")]["target"] == 110 and s[("2026/12/18", "2330")]["stop"] == 95 and s[("2026/12/18", "2330")]["buy_high"] == 100)
check("解析：代號保留前導 0", ("2026/12/18", "0050") in s)

# 2 OHLC 讀取只取需要的代號
bars, latest, earliest = pt.load_ohlc({x["code"] for x in sigs})
check("OHLC：最新／最早日期含無關代號、但不載入無關代號", latest == "20261228" and earliest == "20261221" and "9999" not in bars and len(bars["2330"]) == 5)

# 3 全流程（用 --rec-csv，不連線 Sheets）
rec_csv = os.path.join(tmp, "rec.csv")
with open(rec_csv, "w", encoding="utf-8-sig", newline="") as f:
    csv.writer(f).writerows(sheet)
def run(argv):
    sys.argv = ["paper_trade.py"] + argv
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        pt.main()
    return buf.getvalue()
out = run(["--rec-csv", rec_csv, "--no-index"])
check("主流程輸出摘要", "新增 15" in out and "paper_trades.csv 已存" in out, out)
st = pt.load_store()
check("共 5 檔 × 3 變體 = 15 列（含 12/28 批待進場）", len(st) == 15, len(st))
k = lambda d, c, v: st[("r1", d, c, v)]
r = k("2026/12/18", "2330", "E1")
check("2330 E1：進場 100／T+3 收 103 到期", r["進場價"] == "100" and r["T3出場價"] == "103" and r["T3出場原因"] == "到期" and r["T3出場日"] == "2026/12/23", r)
check("2330 E1 T+5：收 105（第 5 個交易日為 12/28，跳過 12/25 假日）", r["T5出場價"] == "105" and r["T5出場日"] == "2026/12/28", r)
check("2330 E1 淨報酬 2.5152%", abs(float(r["T3淨報酬%"]) - 2.5152) < 0.001, r["T3淨報酬%"])
r0 = k("2026/12/18", "0050", "E1")
check("ETF 淨報酬較高（稅 0.1%）", float(r0["T3淨報酬%"]) > float(r["T3淨報酬%"]), (r0["T3淨報酬%"], r["T3淨報酬%"]))
check("3037 E1 進場日停損", k("2026/12/18", "3037", "E1")["T3出場原因"] == "停損" and k("2026/12/18", "3037", "E1")["T3出場價"] == "95")
check("6488 E2 未回到買進區間 → 未成交", k("2026/12/18", "6488", "E2")["進場狀態"] == "未成交" and k("2026/12/18", "6488", "E2")["T3狀態"] == "未成交")
check("6488 E1 仍成交（開盤 102）", k("2026/12/18", "6488", "E1")["進場價"] == "102")
check("12/28 批 → 待進場", k("2026/12/28", "2330", "E1")["進場狀態"] == "待進場" and k("2026/12/28", "2330", "E1")["T3狀態"] == "待進場")
check("警訊等級與風險提示帶入", k("2026/12/18", "3037", "E1")["警訊等級"] == "red" and k("2026/12/18", "3037", "E1")["風險提示"] == "⚡事件窗")

# 4 冪等：再跑一次，已定案的列不變；待進場列會更新
before = copy.deepcopy(st)
out2 = run(["--rec-csv", rec_csv, "--no-index"])
st2 = pt.load_store()
final_same = all(st2[key] == before[key] for key in before if pt.is_final(before[key]))
check("再跑一次：已定案列完全不變", final_same)
check("再跑一次：列數不變、無新增", len(st2) == 15 and "新增 0" in out2, out2)

# 5 同日重跑名單變動：12/28 批移除 2330、改推 3037（未定案的舊列應移除）
sheet2 = (block("2026/12/28", "🟡", [rec(1, "3037", "欣興", 80, 99, 98, 100, 110, 95)], [], [])
          + sheet[len(block("2026/12/28", "🟡", [rec(1, "2330", "台積電", 80, 99, 98, 100, 110, 95)], [], [])):])
with open(rec_csv, "w", encoding="utf-8-sig", newline="") as f:
    csv.writer(f).writerows(sheet2)
out3 = run(["--rec-csv", rec_csv, "--no-index"])
st3 = pt.load_store()
check("名單變動：舊的未定案列移除、新的加入", ("r1", "2026/12/28", "2330", "E1") not in st3 and ("r1", "2026/12/28", "3037", "E1") in st3 and "移除 3" in out3, out3)

# 6 明日關注已過 31 天被清掉：store 中已定案的列保留
with open(rec_csv, "w", encoding="utf-8-sig", newline="") as f:
    csv.writer(f).writerows(block("2026/12/28", "🟡", [rec(1, "3037", "欣興", 80, 99, 98, 100, 110, 95)], [], []))
run(["--rec-csv", rec_csv, "--no-index"])
st4 = pt.load_store()
check("推薦日已不在 Sheets：已定案列保留", ("r1", "2026/12/18", "2330", "E1") in st4 and len(st4) == 15, len(st4))

# 7 統計
rows = list(st4.values())
sm = pt.summarize([x for x in rows if x["推薦日"] == "2026/12/18"], "E1", 3, latest)
# 12/18 批 E1：2330(+3.0 毛)、0050(+3.0)、3037(停損 95/100=-5)、6488(進場102、收盤 103)
check("統計：E1 T+3 訊號數 4／成交 4／已結 4", sm[0] == 4 and sm[1] == 4 and sm[3] == 4, sm)
check("統計：E1 T+3 平均毛報酬 = (3+3-5+(103/102-1)*100)/4", abs(float(sm[8]) - ((3 + 3 - 5 + (103 / 102 - 1) * 100) / 4)) < 0.01, sm)
sm2 = pt.summarize([x for x in rows if x["推薦日"] == "2026/12/18"], "E2", 3, latest)
check("統計：E2 成交率 3/4 = 75.0%", sm2[2] == "75.0%" and sm2[1] == 3, sm2)
check("統計：樣本不足標記", sm[-1] == "樣本不足")
# 7b 未到期批不進統計、另列（12/18 批的 T+3 是 12/23；latest 設為 12/21 時尚未到期）
b18 = [x for x in rows if x["推薦日"] == "2026/12/18"]
sm_im = pt.summarize(b18, "E1", 3, "20261221")
check("未到期批：不進統計、另列已出場數、標「尚無到期批」", sm_im[0] == 0 and sm_im[1] == 0 and sm_im[-3] == 4 and sm_im[-1] == "尚無到期批", sm_im)
check("到期批數：latest=12/28 → 12/18 批已到期；latest=12/21 → 0", pt.matured_cohorts(b18, 3, latest) == 1 and pt.matured_cohorts(b18, 3, "20261221") == 0)
check("T+5：12/18 批的第 5 個交易日是 12/28（跳過 12/25 假日）", pt.matured_cohorts(b18, 5, "20261228") == 1 and pt.matured_cohorts(b18, 5, "20261224") == 0)
check("沒有 OHLC（latest 空）→ 全部視為未到期", pt.matured_cohorts(b18, 3, "") == 0)
stats = pt.build_stats(rows, latest)
check("統計表：含表頭、規則標題與各切面", stats[0] == pt.STAT_HEADERS and any(str(x[0]).startswith("══ 規則版本 r1") for x in stats)
      and {x[0] for x in stats[2:]} >= {"全部", "組別", "評分公式版本", "警訊等級", "風險提示"}
      and len(stats[0]) == len(stats[2]) == 23)

# 8 大盤超額
idx = {"2026/12/18": 1000.0, "2026/12/21": 1010.0, "2026/12/23": 1030.0, "2026/12/28": 1050.0}
st5 = pt.load_store()
filled = pt.fill_market(st5, idx)
r = st5[("r1", "2026/12/18", "2330", "E1")]
check("大盤超額：E1 以推薦日收盤起算", r["T3大盤%"] == "3" and abs(float(r["T3超額pp"]) - (2.5152 - 3.0)) < 0.002 and filled > 0, r)
r = st5[("r1", "2026/12/18", "2330", "E3")]
check("大盤超額：E3 以進場日收盤起算（12/21→12/23）", abs(float(r["T3大盤%"]) - (1030 / 1010 - 1) * 100) < 0.001, r["T3大盤%"])

# 9 Sheets 寫入（假的 gspread 物件）＋對照行
class WS:
    def __init__(s, vals=None): s.vals, s.cleared = vals, False; s.data = None
    def get_all_values(s): return s.vals
    def clear(s): s.cleared = True
    def resize(s, **k): pass
    def update(s, range_name, values): s.data = values
class SS:
    def __init__(s): s.ws = {"明日關注": WS(sheet2[:0] + sheet)}
    def worksheet(s, n):
        if n not in s.ws: raise Exception("no sheet")
        return s.ws[n]
    def add_worksheet(s, title, rows, cols): s.ws[title] = WS(); return s.ws[title]
ss = SS()
pt.connect_sheets = lambda: ss
out = run(["--no-index"])
check("Sheets：模擬單與模擬績效寫入", ss.ws["模擬單"].data and ss.ws["模擬績效"].data and ss.ws["模擬單"].cleared, out)
check("Sheets：模擬單表頭與資料列數", ss.ws["模擬單"].data[1] == pt.COLS and len(ss.ws["模擬單"].data) == 2 + len(pt.sheet_trade_rows(pt.load_store())))
d_ = ss.ws["模擬單"].data; hi = {c: i for i, c in enumerate(d_[1])}
r_ = next(x for x in d_[2:] if x[hi["代號"]] == "0050" and x[hi["進場變體"]] == "E1")
check("Sheets：數字欄為數字、代號保留前導 0", isinstance(r_[hi["T3淨報酬%"]], float) and isinstance(r_[hi["目標價"]], float) and r_[hi["代號"]] == "0050", r_)
sp_ = ss.ws["模擬績效"].data
check("Sheets：績效表數字欄為數字、百分比維持文字", any(isinstance(x[10], float) for x in sp_[2:] if len(x) > 10 and x[2] in pt.VARIANTS) and any(str(x[6]).endswith("%") for x in sp_[2:] if len(x) > 6 and x[2] in pt.VARIANTS))
check("Sheets：輸出對照行", "🔎 對照：paper_trades.csv" in out, out)
# Sheets 寫入失敗 → CSV 已存、只印警告
class BadSS(SS):
    def add_worksheet(s, *a, **k): raise RuntimeError("quota")
pt.connect_sheets = lambda: BadSS()
out = run(["--no-index"])
check("Sheets 寫入失敗：印警告、CSV 仍已存", "Sheets 寫入失敗" in out and "已存" in out, out)
# 讀「明日關注」失敗 → 結束碼 1
def boom(): raise RuntimeError("auth")
pt.connect_sheets = boom
try:
    run(["--no-index"]); code = 0
except SystemExit as e:
    code = e.code
check("讀不到明日關注：結束碼 1", code == 1)

# 10 dry-run 不寫檔
os.remove(pt.TRADES_FILE)
out = run(["--rec-csv", rec_csv, "--no-index", "--dry-run"])
check("dry-run 不寫 CSV", not os.path.exists(pt.TRADES_FILE) and "dry-run" in out)

# 10b OHLC 起點之前的推薦：略過、不建單
old_blk = block("2026/12/10", "🟢", [rec(1, "2330", "台積電", 80, 99, 98, 100, 110, 95)], [rec(1, "3037", "欣興", 60, 99, 98, 100, 110, 95)], [])
with open(rec_csv, "w", encoding="utf-8-sig", newline="") as f:
    csv.writer(f).writerows(sheet + old_blk)
out = run(["--rec-csv", rec_csv, "--no-index"])
st7 = pt.load_store()
check("OHLC 起點之前的推薦：略過且不建單", "略過 2 檔" in out and not any(k[1] == "2026/12/10" for k in st7) and len(st7) == 15, out)
os.remove(pt.TRADES_FILE)

# 11 OHLC 檔不存在 → 全部待進場、不當掉
os.remove(pt.OHLC_FILE)
out = run(["--rec-csv", rec_csv, "--no-index"])
st6 = pt.load_store()
check("沒有 OHLC 檔：不建單、不寫檔、有警告", not st6 and not os.path.exists(pt.TRADES_FILE) and "找不到或讀不到" in out, out)

# 12 CSV 來回一致、BOM
pt.save_store(st7)
raw = open(pt.TRADES_FILE, "rb").read(3)
check("paper_trades.csv 含 BOM（Mac Excel 可直接開）", raw == b"\xef\xbb\xbf")
print(f"\n{ok} passed, {fail} failed"); sys.exit(1 if fail else 0)
