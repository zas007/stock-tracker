"""
台灣股市三大法人買超/賣超追蹤（版本見 VERSION 常數）
優化重點：
1. 修正版本標題（v8 → v10）
2. 合併 fetch_stock_quote / fetch_stock_day → fetch_stock_day_full
3. 族群聯動優先使用 current_prices 快取，不重複打 API
4. build_row 獨立為模組層函式（不再是 inner function）
5. update_analysis 拆分為 _build_history_maps / _build_analysis_rows / update_analysis
6. 分模式執行（--fetch-only / --sheet-only / --debug-margin）
7. 雲端快取（Google Sheets「快取」工作表）
8. 買超/賣超榜上限從 10 改 50，enrich_with_prices 改兩段式（STOCK_DAY_ALL batch 查表 → 查不到才逐支補抓）
9. 保底補抓三段式（batch→OTC→skip）、賣超移出 enrich_with_prices、Step 1.5 快取命中跳過 Step 2/3
"""

import warnings
warnings.filterwarnings("ignore")

import subprocess, json, gspread, sys, os, time, re
from google.oauth2.service_account import Credentials
from datetime import datetime, timedelta

VERSION = "v14.44.82.202612291827"  # ← 格式 v{N}.{x}.{o}.{年月日時分}，規則見備忘錄「版本號規則」

# ★ v10：從獨立設定檔載入所有參數
try:
    import config as _cfg
    SPREADSHEET_ID  = _cfg.SPREADSHEET_ID
    _cf             = _cfg.CREDENTIALS_FILE
    CREDENTIALS_FILE = _cf if _cf else os.path.join(os.path.dirname(os.path.abspath(__file__)), "credentials.json")
    RISK_LOW    = _cfg.RISK_LOW
    RISK_MID    = _cfg.RISK_MID
    CHIP_HIGH   = _cfg.CHIP_HIGH
    CHIP_MID    = _cfg.CHIP_MID
    TRUST_STAR  = _cfg.TRUST_STAR
    TRUST_FIRE  = _cfg.TRUST_FIRE
    MARGIN_WARN = _cfg.MARGIN_WARN
    LARGE_BUY_DAYS  = getattr(_cfg, "LARGE_BUY_DAYS",  3)
    LARGE_BUY_RATIO = getattr(_cfg, "LARGE_BUY_RATIO", 1.5)
    SECTOR_MAP  = _cfg.SECTOR_MAP
    CODE_NAME_MAP = _cfg.CODE_NAME_MAP
    HOLIDAYS    = getattr(_cfg, "HOLIDAYS", set())
    TEMP_CLOSURES = getattr(_cfg, "TEMP_CLOSURES", set())  # ★ v11.33 颱風假等臨時休市（人工維護，不受 _HOLIDAYS_ATTEMPTED 限制）
    NEWS_KEYWORDS = getattr(_cfg, "NEWS_KEYWORDS", {"利多": [], "利空": []})
    MARKET_EVENTS = getattr(_cfg, "MARKET_EVENTS", {})   # ★ v11.63 大盤事件日曆（人工維護）
    NEWS_IGNORE   = getattr(_cfg, "NEWS_IGNORE", [])      # ★ v11.63 例行性公告排除字串
    _HOLIDAYS_ATTEMPTED = set()  # ★ v11.25 已嘗試查詢的年度（不重試）
    # ★ v11.34 大盤警訊門檻
    ALERT_FUTURES_DELTA_YELLOW   = getattr(_cfg, "ALERT_FUTURES_DELTA_YELLOW", 3000)
    ALERT_FUTURES_DELTA_RED      = getattr(_cfg, "ALERT_FUTURES_DELTA_RED", 5000)
    FUTURES_LEVEL_PER_DOT        = getattr(_cfg, "FUTURES_LEVEL_PER_DOT", 20000)  # ★ v11.64 未平倉淨口數每幾口一顆燈
    FUTURES_DELTA_PER_DOT        = getattr(_cfg, "FUTURES_DELTA_PER_DOT", 3000)   # ★ v11.64 較前日變化每幾口一顆燈
    MARKET_FLOW_KEEP_DAYS        = getattr(_cfg, "MARKET_FLOW_KEEP_DAYS", 50)     # ★ v11.65 大盤法人保留天數（v11.66：45→50，容納 31 個交易日）
    MARKET_FLOW_MIN_DAYS         = getattr(_cfg, "MARKET_FLOW_MIN_DAYS", 31)      # ★ v11.66 大盤法人歷史補抓目標（交易日，原 21）
    OTC_FETCH_MAX_TIME           = getattr(_cfg, "OTC_FETCH_MAX_TIME", 60)        # ★ v11.69 T54 上櫃行情下載時限（秒，原 20）
    OTC_FETCH_ATTEMPTS           = getattr(_cfg, "OTC_FETCH_ATTEMPTS", 5)         # ★ v11.78 T81 上櫃行情最多嘗試次數（原固定 3 次；重試間隔 3／6／10／15 秒）
    OTC_FETCH_HARD_LIMIT         = getattr(_cfg, "OTC_FETCH_HARD_LIMIT", 120)   # ★ v13 T81 啟用停滯偵測時，單次下載的時限（秒）；OTC_STALL_TIME=0 時改用 OTC_FETCH_MAX_TIME
    OTC_STALL_LIMIT_BPS          = getattr(_cfg, "OTC_STALL_LIMIT_BPS", 1000)   # ★ v13 T81 停滯門檻（線上壓縮後位元組／秒）；先設得很保守，只中止近乎斷線的連線，待 ⏱ 診斷行累積資料再校準
    OTC_STALL_TIME               = getattr(_cfg, "OTC_STALL_TIME", 30)          # ★ v13 T81 連續低於門檻幾秒就中止並重試（含等待第一個位元組的時間；12/24 實測首位元組 12.2 秒，故由 15 改 30）；0＝關閉停滯偵測
    OTC_FETCH_TOTAL_BUDGET       = getattr(_cfg, "OTC_FETCH_TOTAL_BUDGET", 300) # ★ v13 T81 單次呼叫的總時限（秒）：超過就不再開始新的重試（時限拉長後避免 18:00 流程被拖太久）
    INDEX_MA_MONTHS              = getattr(_cfg, "INDEX_MA_MONTHS", 14)           # ★ v11.65 加權指數均線往前抓幾個月 FMTQIK（v11.68：6→14，年線需 240 日）
    ALERT_MARGIN_HEALTH_ABS      = getattr(_cfg, "ALERT_MARGIN_HEALTH_ABS", 1500)
    ALERT_MARGIN_COUNT_YELLOW    = getattr(_cfg, "ALERT_MARGIN_COUNT_YELLOW", 5)   # ★ v11.67 原 2（排除 ETF 後依 16 日分布重估）
    ALERT_MARGIN_COUNT_RED       = getattr(_cfg, "ALERT_MARGIN_COUNT_RED", 8)      # ★ v11.67 原 4
    ALERT_MARGIN_EXCLUDE_ETF     = getattr(_cfg, "ALERT_MARGIN_EXCLUDE_ETF", True) # ★ v11.67 融資計數排除 ETF
    ALERT_SHIP_RISK_COUNT_YELLOW = getattr(_cfg, "ALERT_SHIP_RISK_COUNT_YELLOW", 2)
    ALERT_SHIP_RISK_COUNT_RED    = getattr(_cfg, "ALERT_SHIP_RISK_COUNT_RED", 4)
    # ★ v11.72 T73：大盤單日跌幅（%）與三大法人合計買賣超（億）納入警訊
    ALERT_INDEX_DROP_YELLOW      = getattr(_cfg, "ALERT_INDEX_DROP_YELLOW", -3.0)
    ALERT_INDEX_DROP_RED         = getattr(_cfg, "ALERT_INDEX_DROP_RED", -5.0)
    ALERT_INST_SELL_YELLOW       = getattr(_cfg, "ALERT_INST_SELL_YELLOW", -1000.0)
    ALERT_INST_SELL_RED          = getattr(_cfg, "ALERT_INST_SELL_RED", None)   # None＝法人合計不單獨升 🔴
    ALERT_COLOR = getattr(_cfg, "ALERT_COLOR", {
        "red":    {"red": 0.96, "green": 0.80, "blue": 0.80},
        "yellow": {"red": 1.00, "green": 0.95, "blue": 0.70},
        "green":  None,
    })
    # ★ v11.35 情境式降權係數
    ALERT_DAMPEN_FACTOR = getattr(_cfg, "ALERT_DAMPEN_FACTOR", {"red": 0.5, "yellow": 0.75, "green": 1.0})
    # ★ v11.47 佔股本比重評分門檻（K21：連續買超累計張數 佔 集保總股數 比重，單位：%）
    SHARES_PCT_HIGH = getattr(_cfg, "SHARES_PCT_HIGH", 3.0)
    SHARES_PCT_MID  = getattr(_cfg, "SHARES_PCT_MID", 1.5)
    SHARES_PCT_LOW  = getattr(_cfg, "SHARES_PCT_LOW", 0.5)
    # ★ v11.56 目標價/停損價參數（盤中盯盤 intraday_monitor.py 直接讀「明日關注」算好的值）
    TARGET_GAIN_MIN_PCT      = getattr(_cfg, "TARGET_GAIN_MIN_PCT", 2.0)
    TARGET_GAIN_MAX_PCT      = getattr(_cfg, "TARGET_GAIN_MAX_PCT", 8.0)
    TARGET_GAIN_DEFAULT_PCT  = getattr(_cfg, "TARGET_GAIN_DEFAULT_PCT", 3.0)
    TARGET_MIN_SAMPLE        = getattr(_cfg, "TARGET_MIN_SAMPLE", 20)
    TARGET_HIGH_LOOKBACK     = getattr(_cfg, "TARGET_HIGH_LOOKBACK", 20)
    TARGET_HIGH_MIN_UPSIDE_PCT = getattr(_cfg, "TARGET_HIGH_MIN_UPSIDE_PCT", 2.0)
    STOP_BELOW_PCT           = getattr(_cfg, "STOP_BELOW_PCT", 3.0)
    # ★ v11.75 推薦股風險提示（只顯示、不計分）／大盤趨勢橫幅／個股 β 與壓力測試
    RISK_TAG_MA_PCT          = getattr(_cfg, "RISK_TAG_MA_PCT", -15.0)    # 距月線 ≤ 此值 → 🔻弱勢
    RISK_TAG_AMP_PCT         = getattr(_cfg, "RISK_TAG_AMP_PCT", 10.0)    # 當日振幅 ≥ 此值 → 🌪高波動
    RISK_TAG_EVENT_ENABLED   = getattr(_cfg, "RISK_TAG_EVENT_ENABLED", True)  # ★ v11.77 近 EVENT_WINDOW_DAYS+1 日有個股單日 ≥ EVENT_STOCK_MOVE_PCT → ⚡事件窗
    TREND_BANNER_ENABLED     = getattr(_cfg, "TREND_BANNER_ENABLED", True)  # 警訊列尾端附加大盤均線趨勢文字
    BETA_WINDOW              = getattr(_cfg, "BETA_WINDOW", 60)           # 個股 β／最大單日跌幅取最近幾筆日報酬
    BETA_MIN_PAIRS           = getattr(_cfg, "BETA_MIN_PAIRS", 30)        # 對齊後日報酬少於此數則不算 β
    BETA_STRESS_PCT          = getattr(_cfg, "BETA_STRESS_PCT", -3.0)     # 壓力測試：假設大盤單日漲跌幅（%）
    # ★ v11.76 「技術面」事件註記（突發消息造成跳空時，標示「指標受事件扭曲」；只記錄、不進評分）
    EVENT_WINDOW_DAYS        = getattr(_cfg, "EVENT_WINDOW_DAYS", 3)         # 事件日之後仍標註的交易日數（事件日＋後 N 個交易日）
    EVENT_MARKET_MOVE_PCT    = getattr(_cfg, "EVENT_MARKET_MOVE_PCT", 3.0)    # 加權指數單日漲跌幅絕對值 ≥ 此值 → 自動事件日
    EVENT_STOCK_MOVE_PCT     = getattr(_cfg, "EVENT_STOCK_MOVE_PCT", 7.0)     # 個股單日（收盤對收盤）漲跌幅絕對值 ≥ 此值 → 個股事件日
    print("✅ 已載入 config.py")
except ImportError:
    print("⚠️ 找不到 config.py，使用主程式內建預設值")
    CODE_NAME_MAP   = {}
    LARGE_BUY_DAYS  = 3
    LARGE_BUY_RATIO = 1.5
    HOLIDAYS        = set()
    TEMP_CLOSURES   = set()
    NEWS_KEYWORDS   = {"利多": [], "利空": []}
    MARKET_EVENTS   = {}
    NEWS_IGNORE     = []
    _HOLIDAYS_ATTEMPTED = set()
    ALERT_FUTURES_DELTA_YELLOW   = 3000
    ALERT_FUTURES_DELTA_RED      = 5000
    FUTURES_LEVEL_PER_DOT        = 20000
    FUTURES_DELTA_PER_DOT        = 3000
    MARKET_FLOW_KEEP_DAYS        = 50
    MARKET_FLOW_MIN_DAYS         = 31
    INDEX_MA_MONTHS              = 14
    OTC_FETCH_MAX_TIME           = 60
    OTC_FETCH_ATTEMPTS           = 5
    OTC_FETCH_HARD_LIMIT         = 120
    OTC_STALL_LIMIT_BPS          = 1000
    OTC_STALL_TIME               = 30
    OTC_FETCH_TOTAL_BUDGET       = 300
    ALERT_MARGIN_HEALTH_ABS      = 1500
    ALERT_MARGIN_COUNT_YELLOW    = 5
    ALERT_MARGIN_COUNT_RED       = 8
    ALERT_MARGIN_EXCLUDE_ETF     = True
    ALERT_SHIP_RISK_COUNT_YELLOW = 2
    ALERT_SHIP_RISK_COUNT_RED    = 4
    ALERT_INDEX_DROP_YELLOW      = -3.0
    ALERT_INDEX_DROP_RED         = -5.0
    ALERT_INST_SELL_YELLOW       = -1000.0
    ALERT_INST_SELL_RED          = None
    ALERT_COLOR = {
        "red":    {"red": 0.96, "green": 0.80, "blue": 0.80},
        "yellow": {"red": 1.00, "green": 0.95, "blue": 0.70},
        "green":  None,
    }
    ALERT_DAMPEN_FACTOR = {"red": 0.5, "yellow": 0.75, "green": 1.0}
    SHARES_PCT_HIGH = 3.0
    SHARES_PCT_MID  = 1.5
    SHARES_PCT_LOW  = 0.5
    TARGET_GAIN_MIN_PCT      = 2.0
    TARGET_GAIN_MAX_PCT      = 8.0
    TARGET_GAIN_DEFAULT_PCT  = 3.0
    TARGET_MIN_SAMPLE        = 20
    TARGET_HIGH_LOOKBACK     = 20
    TARGET_HIGH_MIN_UPSIDE_PCT = 2.0
    STOP_BELOW_PCT           = 3.0
    RISK_TAG_MA_PCT          = -15.0
    RISK_TAG_AMP_PCT         = 10.0
    RISK_TAG_EVENT_ENABLED   = True
    TREND_BANNER_ENABLED     = True
    BETA_WINDOW              = 60
    BETA_MIN_PAIRS           = 30
    BETA_STRESS_PCT          = -3.0
    EVENT_WINDOW_DAYS        = 3
    EVENT_MARKET_MOVE_PCT    = 3.0
    EVENT_STOCK_MOVE_PCT     = 7.0

# ═══════════════════════════════════════════════
# ★ 固定系統設定
# ═══════════════════════════════════════════════
COOKIE_FILE = "/tmp/twse_cookie.txt"

# 啟動時從 SECTOR_MAP 建立「代號 → 族群」反查表（程式內自動維護，不需手動）
def _build_code_to_sector():
    return {
        code: sector
        for sector, members in SECTOR_MAP.items()
        for code in members
    }
CODE_TO_SECTOR = {}   # 在 main() 初始化後重建


# ═══════════════════════════════════════════════
# curl 工具
# ═══════════════════════════════════════════════

def curl_get(url, max_time=20):
    """
    ★ v11.69 T54：①加 --compressed，降低大型回應（上櫃行情約 5～6 MB）被時限切斷的機率
                  ②改以位元組取回再寬鬆解碼：回應斷在多位元組字元中間時不再丟 UnicodeDecodeError
                    （2026/11/13 該例外衝出 Step 2 的 try，使當天所有股票價格空白）
                  ③時限可由呼叫端調高（上櫃用 OTC_FETCH_MAX_TIME）
    """
    result = subprocess.run([
        "curl", "-s", "--compressed", "--max-time", str(max_time),
        "-c", COOKIE_FILE, "-b", COOKIE_FILE,
        "-H", "User-Agent: Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
        "-H", "Referer: https://www.twse.com.tw/zh/trading/foreign/t86.html",
        "-H", "Accept: application/json, text/plain, */*",
        url
    ], capture_output=True)
    return result.stdout.decode("utf-8", errors="replace").strip()

_CURL_META_MARK = b"\n@@CURLMETA@@"
_LAST_CURL_META = {}    # ★ v13 T81：最近一次 curl_get_ex 的線上統計 {"wire": 壓縮後線上位元組, "ttfb": 首位元組秒數, "speed": 線上平均 B/s}


def curl_get_ex(url, max_time=20, speed_limit=None, speed_time=None):
    """
    ★ v11.78 T81：與 curl_get 相同的請求（標頭保持一致），另外回傳 curl 結束碼與收到的位元組數，
    讓呼叫端在失敗時能記錄原因（28＝逾時、18＝傳輸中斷、56＝連線被重設…）。curl_get 本身不動。
    回傳 (text, returncode, nbytes)。nbytes 是解壓後的內容位元組數（與 v11.78 相同）。
    ★ v13 T81：speed_limit／speed_time 同時給時啟用停滯偵測（線上速度連續 speed_time 秒低於 speed_limit B/s 就中止，
      curl 結束碼 28；等待第一個位元組的時間也算）。另用 -w 取回線上壓縮後位元組、首位元組時間、線上平均速度，
      存在 _LAST_CURL_META（回傳值形狀不變）。
    """
    _extra = []
    if speed_limit and speed_time:
        _extra = ["--speed-limit", str(int(speed_limit)), "--speed-time", str(int(speed_time))]
    result = subprocess.run([
        "curl", "-s", "--compressed", "--max-time", str(max_time), *_extra,
        "-w", "\n@@CURLMETA@@%{size_download} %{time_starttransfer} %{speed_download}",
        "-c", COOKIE_FILE, "-b", COOKIE_FILE,
        "-H", "User-Agent: Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
        "-H", "Referer: https://www.twse.com.tw/zh/trading/foreign/t86.html",
        "-H", "Accept: application/json, text/plain, */*",
        url
    ], capture_output=True)
    raw, meta = result.stdout, {}
    k = raw.rfind(_CURL_META_MARK)
    if k >= 0:
        try:
            a, b, c = raw[k + len(_CURL_META_MARK):].decode("ascii", errors="replace").split()
            meta = {"wire": int(float(a)), "ttfb": float(b), "speed": float(c)}
        except Exception:
            meta = {}
        raw = raw[:k]
    _LAST_CURL_META.clear()
    _LAST_CURL_META.update(meta)
    return (raw.decode("utf-8", errors="replace").strip(), result.returncode, len(raw))

def warm_up_cookie():
    subprocess.run([
        "curl", "-s", "-c", COOKIE_FILE, "-b", COOKIE_FILE,
        "-H", "User-Agent: Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36",
        "https://www.twse.com.tw/zh/trading/foreign/t86.html",
        "-o", "/dev/null"
    ], capture_output=True)

def to_int(s):
    """支援空字串、dash(-)、全形破折號、逗號數字"""
    s = str(s).replace(",", "").strip()
    if s in ("", "-", "--", "－"):
        return 0
    try: return int(s)
    except: return 0

def fmt_date(date_str):
    return f"{date_str[:4]}/{date_str[4:6]}/{date_str[6:]}"


# ═══════════════════════════════════════════════
# 抓三大法人買超 + 賣超
# ═══════════════════════════════════════════════

def fetch_institutional(date_str):
    url = f"https://www.twse.com.tw/rwd/zh/fund/T86?date={date_str}&selectType=ALLBUT0999&response=json"
    text = curl_get(url)
    if not text or text.startswith("<"):
        raise ValueError("TWSE 回傳非 JSON")
    data = json.loads(text)
    if data.get("stat") != "OK":
        raise ValueError(f"無資料：{data.get('stat','')}")

    # 診斷：印出實際欄位數，方便日後排查
    sample_len = len(data["data"][0]) if data.get("data") else 0
    print(f"  T86 欄位數：{sample_len}，資料筆數：{len(data.get('data', []))}")
    if sample_len < 19:
        raise ValueError(
            f"T86 欄位數不足（{sample_len} 欄，需要 ≥19）。"
            "可能尚未收盤，三大法人資料通常 16:30 後才有。"
        )
    # ★ v10.8 過濾欄位數不足的列，避免 list index out of range
    data["data"] = [r for r in data["data"] if len(r) >= 19]

    # 實際欄位（19欄）：
    # [2][3][4]   外陸資(不含外資自營商) 買進/賣出/買超
    # [5][6][7]   外資自營商             買進/賣出/買超
    # [8][9][10]  投信                   買進/賣出/買超
    # [11]        自營商合計買超（直接用）
    # [12][13][14] 自營商自行買賣        買進/賣出/買超
    # [15][16][17] 自營商避險            買進/賣出/買超
    # [18]        三大法人合計買超

    def make_stock(r, buy, sell, net):
        """單位：股 → 張（//1000）"""
        return {
            "code": r[0].strip(), "name": r[1].strip(),
            "buy":  buy  // 1000,
            "sell": sell // 1000,
            "net":  net  // 1000,
            "avg_price": 0.0
        }

    def foreign_buy():
        # 外資 = 外陸資 + 外資自營商
        result = [
            make_stock(r,
                to_int(r[2]) + to_int(r[5]),
                to_int(r[3]) + to_int(r[6]),
                to_int(r[4]) + to_int(r[7]))
            for r in data["data"]
            if (to_int(r[4]) + to_int(r[7])) > 0
        ]
        return sorted(result, key=lambda x: x["net"], reverse=True)[:50]

    def foreign_sell():
        result = [
            make_stock(r,
                to_int(r[2]) + to_int(r[5]),
                to_int(r[3]) + to_int(r[6]),
                to_int(r[4]) + to_int(r[7]))
            for r in data["data"]
            if (to_int(r[4]) + to_int(r[7])) < 0
        ]
        return sorted(result, key=lambda x: x["net"])[:50]

    def trust_buy():
        result = [
            make_stock(r, to_int(r[8]), to_int(r[9]), to_int(r[10]))
            for r in data["data"] if to_int(r[10]) > 0
        ]
        return sorted(result, key=lambda x: x["net"], reverse=True)[:50]

    def trust_sell():
        result = [
            make_stock(r, to_int(r[8]), to_int(r[9]), to_int(r[10]))
            for r in data["data"] if to_int(r[10]) < 0
        ]
        return sorted(result, key=lambda x: x["net"])[:50]

    def dealer_buy():
        # 自營商合計買超 = [11]，買進/賣出用自行+避險
        result = [
            make_stock(r,
                to_int(r[12]) + to_int(r[15]),
                to_int(r[13]) + to_int(r[16]),
                to_int(r[11]))
            for r in data["data"] if to_int(r[11]) > 0
        ]
        return sorted(result, key=lambda x: x["net"], reverse=True)[:50]

    def dealer_sell():
        result = [
            make_stock(r,
                to_int(r[12]) + to_int(r[15]),
                to_int(r[13]) + to_int(r[16]),
                to_int(r[11]))
            for r in data["data"] if to_int(r[11]) < 0
        ]
        return sorted(result, key=lambda x: x["net"])[:50]

    return (
        foreign_buy(), trust_buy(), dealer_buy(),
        foreign_sell(), trust_sell(), dealer_sell()
    )


# ═══════════════════════════════════════════════
# ★ 優化：合併 fetch_stock_day + fetch_stock_quote
#   回傳 (avg_price, close, volume_lots, change_pct_str)
#   change_pct_str: "+3.52%" / "-1.20%" / "N/A"
# ═══════════════════════════════════════════════

def fetch_stock_day_full(code, date_str):
    """
    單一函式取得個股當日完整資料：
    - avg_price    : 當日均價（成交金額÷成交股數）
    - close        : 收盤價
    - volume_lots  : 成交量（張）
    - change_pct   : 漲跌幅字串，如 "+3.52%" / "N/A"
    - volume_ratio : 今日量 ÷ 前10日均量（無法計算時為 None）
    """
    url = (f"https://www.twse.com.tw/rwd/zh/afterTrading/STOCK_DAY"
           f"?date={date_str}&stockNo={code}&response=json")
    text = curl_get(url)
    if not text or text.startswith("<"):
        return 0.0, 0.0, 0, "N/A", None
    try:
        data = json.loads(text)
        if data.get("stat") != "OK" or not data.get("data"):
            return 0.0, 0.0, 0, "N/A", None
        year   = int(date_str[:4]) - 1911
        target = f"{year}/{date_str[4:6]}/{date_str[6:]}"
        rows   = data["data"]
        for idx, row in enumerate(rows):
            if row[0].strip() != target:
                continue
            shares = float(str(row[1]).replace(",", ""))
            amount = float(str(row[2]).replace(",", ""))
            close  = float(str(row[6]).replace(",", ""))
            volume_lots = int(shares / 1000)
            avg    = round(amount / shares, 2) if shares > 0 else 0.0
            if idx > 0:
                prev = float(str(rows[idx-1][6]).replace(",", ""))
                pct  = (close - prev) / prev * 100 if prev > 0 else 0.0
                sign = "+" if pct >= 0 else ""
                change_pct = f"{sign}{pct:.2f}%"
            else:
                change_pct = "N/A"
            # ★ v10.7 量比：今日量 ÷ 前10日均量
            prev_rows = rows[max(0, idx-10):idx]
            if prev_rows:
                prev_vols = []
                for pr in prev_rows:
                    try:
                        prev_vols.append(int(float(str(pr[1]).replace(",", "")) / 1000))
                    except Exception:
                        pass
                avg_vol = sum(prev_vols) / len(prev_vols) if prev_vols else 0
                volume_ratio = round(volume_lots / avg_vol, 2) if avg_vol > 0 else None
            else:
                volume_ratio = None
            return avg, close, volume_lots, change_pct, volume_ratio
    except Exception:
        pass
    return 0.0, 0.0, 0, "N/A", None


# ═══════════════════════════════════════════════
# ★ v10.8 STOCK_DAY_ALL 一次抓全市場行情
# ═══════════════════════════════════════════════

def fetch_price_map_batch(date_str):
    """
    用 STOCK_DAY_ALL 一次抓全市場當日行情，回傳查表：
    { code: (avg_price, close, volume_lots, change_pct_str, None) }
    量比固定回傳 None（無前10日資料，只有當日）。
    失敗時最多 retry 2 次（間隔 60 秒），仍失敗才回傳空 dict。

    ★ v11.28：TWSE API 格式已從 JSON 改為 CSV，自動偵測兩種格式。
    CSV 欄位：日期[0] 代號[1] 名稱[2] 成交股數[3] 成交金額[4]
              開盤[5] 最高[6] 最低[7] 收盤[8] 漲跌價差[9] 成交筆數[10]
    """
    url = "https://www.twse.com.tw/rwd/zh/afterTrading/STOCK_DAY_ALL?response=json"

    for attempt in range(1, 4):   # 最多 3 次（1 + retry 2）
        if attempt > 1:
            print(f"  [batch] ⏳ 等待 3 秒後重試（{attempt - 1}/2）...")
            time.sleep(3)

        print(f"  [batch] STOCK_DAY_ALL {date_str}{'（重試）' if attempt > 1 else ''}...")
        text = curl_get(url)

        if not text:
            print(f"  [batch] ❌ 無回應（空字串）")
            continue
        text = text.strip().lstrip("\ufeff")   # 去掉 BOM / 前後空白
        if text.startswith("<"):
            print(f"  [batch] ❌ HTML 回應，略過")
            continue

        price_map = {}
        amp_map   = {}
        _ohlc_buf = {}   # ★ v12 OHLC 旁路收集（只記錄，不影響 price_map／amp_map）

        # ── 偵測 CSV 格式 ──────────────────────────────────────────
        if text.startswith("日期,"):
            import csv, io
            reader = csv.reader(io.StringIO(text))
            header = next(reader, None)   # 跳過標題列
            api_date_seen = None
            for row in reader:
                if len(row) < 10:
                    continue
                try:
                    # 驗證日期欄：CSV 回傳民國年 "1150625"，需轉西元再比對
                    if api_date_seen is None:
                        api_date_seen = row[0].strip()
                        if api_date_seen:
                            # 民國年轉西元：前3碼+1911，後4碼不變
                            try:
                                roc_y = int(api_date_seen[:3])
                                western = str(roc_y + 1911) + api_date_seen[3:]
                            except Exception:
                                western = api_date_seen
                            if western != date_str:
                                print(f"  [batch] ⚠️ CSV 回傳日期 {api_date_seen}（西元{western}）≠ 目標 {date_str}，batch 不適用")
                                return {}, {}

                    code   = str(row[1]).strip()
                    _ohlc_collect(_ohlc_buf, code, "TWSE", row[5], row[6], row[7], row[8], row[9], row[3])   # ★ v12
                    shares = float(row[3].replace(",", ""))
                    amount = float(row[4].replace(",", ""))
                    high   = float(row[6].replace(",", ""))
                    low    = float(row[7].replace(",", ""))
                    close  = float(row[8].replace(",", ""))
                    diff_s = row[9].replace(",", "").strip()
                    diff   = float(diff_s) if diff_s not in ("", "--", "X0.00") else 0.0
                    vol    = int(shares / 1000)
                    avg    = round(amount / shares, 2) if shares > 0 else 0.0
                    prev_close = close - diff
                    pct = (close - prev_close) / prev_close * 100 if prev_close > 0 else 0.0
                    sign = "+" if pct >= 0 else ""
                    pct_str = f"{sign}{pct:.2f}%"
                    price_map[code] = (avg, close, vol, pct_str, None)
                    if low > 0:
                        amp_map[code] = round((high - low) / low * 100, 2)
                except Exception:
                    continue
            if price_map:
                _OHLC_CACHE.setdefault(date_str, {}).update(_ohlc_buf)   # ★ v12
                print(f"  [batch] ✅ CSV 格式，{len(price_map)} 支")
                return price_map, amp_map
            print(f"  [batch] ❌ CSV 解析成功但結果為空")
            continue

        # ── 偵測 JSON 格式（舊版相容）──────────────────────────────
        if text.startswith("{"):
            try:
                data = json.loads(text)
            except Exception as e:
                print(f"  [batch] ❌ JSON 解析失敗：{e}")
                print(f"  [batch]    原始回應前100字：{text[:100]!r}")
                continue

            if data.get("stat") != "OK":
                print(f"  [batch] ❌ stat={data.get('stat')}")
                continue

            api_date = str(data.get("date", ""))
            if api_date and api_date != date_str:
                print(f"  [batch] ⚠️ 回傳日期 {api_date} ≠ 目標 {date_str}，batch 不適用")
                return {}, {}

            for row in data.get("data", []):
                try:
                    code   = str(row[0]).strip()
                    _ohlc_collect(_ohlc_buf, code, "TWSE", row[4], row[5], row[6], row[7], row[8], row[2])   # ★ v12
                    shares = float(str(row[2]).replace(",", ""))
                    amount = float(str(row[3]).replace(",", ""))
                    high   = float(str(row[5]).replace(",", ""))
                    low    = float(str(row[6]).replace(",", ""))
                    close  = float(str(row[7]).replace(",", ""))
                    diff_s = str(row[8]).replace(",", "").strip()
                    diff   = float(diff_s) if diff_s not in ("", "--", "X0.00") else 0.0
                    vol    = int(shares / 1000)
                    avg    = round(amount / shares, 2) if shares > 0 else 0.0
                    prev_close = close - diff
                    pct = (close - prev_close) / prev_close * 100 if prev_close > 0 else 0.0
                    sign = "+" if pct >= 0 else ""
                    pct_str = f"{sign}{pct:.2f}%"
                    price_map[code] = (avg, close, vol, pct_str, None)
                    if low > 0:
                        amp_map[code] = round((high - low) / low * 100, 2)
                except Exception:
                    continue

            _OHLC_CACHE.setdefault(date_str, {}).update(_ohlc_buf)   # ★ v12
            print(f"  [batch] ✅ JSON 格式，{len(price_map)} 支")
            return price_map, amp_map

        # ── 無法識別的格式 ─────────────────────────────────────────
        print(f"  [batch] ❌ 無法識別的格式（前80字）：{text[:80]!r}")
        continue

    print("  [batch] ❌ 重試 2 次仍失敗，改逐支抓取")
    return {}, {}



# ★ v12 OHLC 旁路收集與本機存檔（供模擬單 paper_trade.py 使用）
#   做法：fetch_price_map_batch／fetch_price_map_otc 解析每一列時順便把開高低收記到 _OHLC_CACHE（只記錄，
#   不改 price_map 的 5 元素 tuple、不改函式回傳值、不多打任何 API）；執行時由 save_ohlc_history() 存到
#   同資料夾的 ohlc_history.csv（本機檔、不進 Sheets、不受 31 天清理；請加入 .gitignore）。
#   只存 4 位數代號（個股）與 00 開頭（ETF），排除權證等。同一天重跑會合併（新抓到的覆蓋同代號）。
_OHLC_CACHE = {}      # {date_str: {code: (市場, 開, 高, 低, 收, 漲跌, 成交股數)}}
_OHLC_SAVED_N = {}    # {date_str: 上次存檔時的檔數}，沒有新增就不重複存、不重複印
OHLC_FILE   = os.path.join(os.path.dirname(os.path.abspath(__file__)), "ohlc_history.csv")
OHLC_HEADER = ["日期", "代號", "市場", "開盤", "最高", "最低", "收盤", "漲跌", "成交股數"]


def _ohlc_num(x):
    return float(str(x).replace(",", "").replace("+", "").strip())


def _ohlc_collect(store, code, market, o, h, l, c, diff, shares):
    """把一列行情的開高低收記進 store；任何解析失敗（無成交的 "--" 等）直接略過，不丟例外。"""
    try:
        o, h, l, c = _ohlc_num(o), _ohlc_num(h), _ohlc_num(l), _ohlc_num(c)
        if min(o, h, l, c) <= 0:
            return
        try:
            d = _ohlc_num(diff)
        except Exception:
            d = ""
        try:
            sh = int(_ohlc_num(shares))
        except Exception:
            sh = ""
        store[str(code).strip()] = (market, o, h, l, c, d, sh)
    except Exception:
        return


def _ohlc_wanted(code):
    return bool(re.fullmatch(r"\d{4}", code)) or code.startswith("00")


def save_ohlc_history(date_str, final=False):
    """
    ★ v12 把 _OHLC_CACHE[date_str] 合併寫入 ohlc_history.csv（日期,代號,市場,開盤,最高,最低,收盤,漲跌,成交股數）。
    final=True（結尾再存一次，補入保底補抓才抓到的上櫃行情）：沒有資料或沒有新增時不印訊息。
    任何錯誤只印警告，不影響主流程。
    """
    tmp = OHLC_FILE + ".tmp"
    try:
        new_rows = {c: v for c, v in (_OHLC_CACHE.get(date_str) or {}).items() if _ohlc_wanted(c)}
        if not new_rows:
            if not final:
                print("  ℹ️ OHLC：本次執行沒有抓到全市場行情（--sheet-only／快取模式不抓行情），今日未存 OHLC")
            return
        if _OHLC_SAVED_N.get(date_str) == len(new_rows):
            return
        prefix, old_today, days = date_str + ",", {}, set()
        with open(tmp, "w", encoding="utf-8", newline="") as out:
            out.write(",".join(OHLC_HEADER) + "\n")
            if os.path.exists(OHLC_FILE):
                with open(OHLC_FILE, "r", encoding="utf-8", newline="") as f:
                    next(f, None)                                  # 表頭
                    for line in f:
                        line = line.rstrip("\r\n")
                        if not line:
                            continue
                        if line.startswith(prefix):
                            p = line.split(",")
                            if len(p) >= 9:
                                old_today[p[1]] = line             # 今天舊資料先留著，下面用新抓到的覆蓋
                        else:
                            out.write(line + "\n")
                            days.add(line.split(",", 1)[0])
            merged = dict(old_today)
            for c, (mk, o, h, l, cl, df, sh) in new_rows.items():
                merged[c] = f"{date_str},{c},{mk},{o},{h},{l},{cl},{df},{sh}"
            for c in sorted(merged):
                out.write(merged[c] + "\n")
        os.replace(tmp, OHLC_FILE)
        _OHLC_SAVED_N[date_str] = len(new_rows)
        n_tw  = sum(1 for v in merged.values() if v.split(",")[2] == "TWSE")
        n_otc = sum(1 for v in merged.values() if v.split(",")[2] == "TPEX")
        disp  = f"{date_str[:4]}/{date_str[4:6]}/{date_str[6:]}"
        print(f"  📦 OHLC 存檔 {disp}：上市 {n_tw}／上櫃 {n_otc} 支 → {os.path.basename(OHLC_FILE)}（累計 {len(days | {date_str})} 天）")
        if n_otc == 0 or n_tw == 0:
            print(f"  ⚠️ OHLC：{'上櫃' if n_otc == 0 else '上市'}今日 0 筆（該行情本次沒抓到），"
                  f"模擬單會缺這部分的開高低；若之後補抓成功，結尾會再存一次")
    except Exception as e:
        print(f"  ⚠️ OHLC 存檔失敗（不影響主流程）：{type(e).__name__}: {e}")
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except Exception:
            pass


# ★ v11.73 T54（61a）：同一次執行內，上櫃行情（約 1 MB 以上）原本在 Step 2、保底補抓、族群補抓、
#   賣超補價等處各下載一次（每次執行約 3～4 次），18:00 時段每次下載都可能被截斷。
#   改為同一次執行、同一日期只要成功抓過一次，之後共用；失敗（空表）不快取，後面的步驟仍會再試。
_OTC_MAP_CACHE = {}


def fetch_price_map_otc(date_str):
    """
    ★ v10.8 上櫃股行情（OTC/櫃買中心）
    一次抓全上櫃，回傳 { code: (avg, close, vol, pct_str, None) }
    API: tpex.org.tw daily_close_quotes
    欄位：[0]代號 [1]名稱 [2]收盤 [3]漲跌 [7]均價 [8]成交股數

    ★ v11.39 比照 fetch_price_map_batch，失敗時最多 retry 2 次（間隔 3 秒），
      解決 OTC API 偶發無回應/逾時導致命中率隨網路狀況浮動的問題（#30）。
    """
    if _OTC_MAP_CACHE.get(date_str):
        print(f"  [otc] ♻️ 共用本次執行已抓的上櫃行情（{len(_OTC_MAP_CACHE[date_str])} 支）")
        return dict(_OTC_MAP_CACHE[date_str])   # 回傳複本，避免呼叫端修改到快取

    year = int(date_str[:4]) - 1911
    d    = f"{year}/{date_str[4:6]}/{date_str[6:]}"
    url  = (f"https://www.tpex.org.tw/web/stock/aftertrading/daily_close_quotes"
            f"/stk_quote_result.php?d={d}&output=json")

    waits = [3, 6, 10, 15, 20]    # ★ v11.78 T81 重試間隔（秒）；次數由 OTC_FETCH_ATTEMPTS 決定
    _start, _tries = time.time(), 0
    for attempt in range(1, OTC_FETCH_ATTEMPTS + 1):
        if attempt > 1:
            if time.time() - _start >= OTC_FETCH_TOTAL_BUDGET:      # ★ v13 T81：總時限
                print(f"  [otc] ⚠️ 本次呼叫已耗時 {time.time() - _start:.0f} 秒（總時限 {OTC_FETCH_TOTAL_BUDGET} 秒），不再重試")
                break
            w = waits[min(attempt - 2, len(waits) - 1)]
            print(f"  [otc] ⏳ 等待 {w} 秒後重試（{attempt - 1}/{OTC_FETCH_ATTEMPTS - 1}）...")
            time.sleep(w)

        print(f"  [otc] 抓取上櫃行情（{date_str}）{'（重試）' if attempt > 1 else ''}...")
        _tries += 1
        # ★ v13 T81：停滯偵測＋較長時限，取代 12/22 的 20／20／30 秒階梯。
        #   依據（12/23 全失敗日的 ⏱ 診斷）：完整內容解壓後約 2.03 MB；好日子數秒完成，慢日子平均只有 2～84 KB/s
        #   （解壓後速度），其中 22～46 KB/s 是「慢但在前進」、給足時間可完成，階梯 20／20／30 秒對它們太短；
        #   2～8 KB/s 的則是近乎卡死。門檻先設得很保守（線上 1000 B/s×30 秒＝幾乎沒有資料進來才中止；12/24 實測首位元組要 12.2 秒、壓縮比 1.0×，
        #   停滯偵測連等待首位元組也算，15 秒餘裕太小，故用 30 秒），
        #   時限拉到 120 秒；之後用 ⏱ 診斷行的線上位元組與壓縮比再校準。
        _stall = OTC_STALL_TIME > 0
        _mt = OTC_FETCH_HARD_LIMIT if _stall else OTC_FETCH_MAX_TIME
        _t0 = time.time()
        try:
            # ★ v11.69 T54：納入 try；★ v11.78 T81：改用 curl_get_ex，失敗時一併記錄 curl 結束碼與收到的位元組數
            text, rc, nbytes = curl_get_ex(url, max_time=_mt,
                                           speed_limit=OTC_STALL_LIMIT_BPS if _stall else None,
                                           speed_time=OTC_STALL_TIME if _stall else None)
        except Exception as e:
            print(f"  [otc] ❌ 下載失敗：{e}")
            continue
        # ★ v13 T81 診斷：每次嘗試（成功也印）的耗時、首位元組時間、線上（壓縮後）位元組與壓縮比、線上平均速度
        _el = time.time() - _t0
        _m = dict(_LAST_CURL_META)
        _tail = (f"；時限 {_mt}s" + (f"、停滯偵測 <{OTC_STALL_LIMIT_BPS} B/s×{OTC_STALL_TIME}s" if _stall else "")
                 + f"；curl 結束碼 {rc}" + ("（停滯偵測中止）" if (rc == 28 and _stall and _el < _mt - 2) else ""))
        if _m and _m.get("wire"):
            print(f"  [otc] ⏱ 第 {attempt} 次：耗時 {_el:.1f}s、首位元組 {_m.get('ttfb', 0):.1f}s、"
                  f"線上 {_m['wire']:,} B／解壓後 {nbytes:,} B（{nbytes / _m['wire']:.1f}×）、"
                  f"線上平均 {_m.get('speed', 0) / 1024:,.0f} KB/s{_tail}")
        else:
            print(f"  [otc] ⏱ 第 {attempt} 次：耗時 {_el:.1f}s、解壓後 {nbytes:,} B（無線上統計；"
                  f"約 {nbytes / 1024 / max(_el, 0.001):,.0f} KB/s）{_tail}")
        if not text or text.startswith("<") or text.startswith("Host"):
            print(f"  [otc] ❌ 無回應（curl 結束碼 {rc}、收到 {nbytes} bytes）")
            continue
        try:
            data  = json.loads(text)
            rows  = data["tables"][0].get("data", data["tables"][0].get("aaData", []))
        except Exception as e:
            print(f"  [otc] ❌ 解析失敗：{e}（curl 結束碼 {rc}、收到 {nbytes} bytes；開頭 {text[:60]!r}）")
            continue

        otc_map = {}
        _ohlc_buf_otc = {}   # ★ v12 OHLC 旁路收集（只記錄，不影響 otc_map）
        for row in rows:
            try:
                code    = str(row[0]).strip()
                _ohlc_collect(_ohlc_buf_otc, code, "TPEX", row[4], row[5], row[6], row[2], row[3], row[8])   # ★ v12
                close   = float(str(row[2]).replace(",", "").strip())
                diff    = float(str(row[3]).replace(",", "").strip().replace("+", ""))
                avg     = float(str(row[7]).replace(",", "").strip())
                shares  = float(str(row[8]).replace(",", "").strip())
                vol     = int(shares / 1000)
                prev_close = close - diff
                pct    = (close - prev_close) / prev_close * 100 if prev_close > 0 else 0.0
                sign   = "+" if pct >= 0 else ""
                pct_str = f"{sign}{pct:.2f}%"
                otc_map[code] = (avg, close, vol, pct_str, None)
            except Exception:
                continue

        if otc_map:
            print(f"  [otc] ✅ {len(otc_map)} 支")
            _OHLC_CACHE.setdefault(date_str, {}).update(_ohlc_buf_otc)   # ★ v12
            _OTC_MAP_CACHE[date_str] = otc_map
            return dict(otc_map)
        print("  [otc] ❌ 解析結果為空")

    print(f"  [otc] ❌ {_tries} 次嘗試仍失敗，回傳空表（今天「收盤價歷史」會缺上櫃股，推薦股由補抓保底）")
    return {}


# ═══════════════════════════════════════════════
# ★ v11.6 外資期貨未平倉燈號（期交所）
# ═══════════════════════════════════════════════

def _futures_dots(value, per_dot, max_dots=5):
    """
    依絕對值換算燈號顆數（最多 max_dots 顆，無條件捨去）。
    正值 → 🟢，負值 → 🔴，未滿一顆 → 🟡
    ★ v11.64：口數（未平倉淨口數）預設每 20,000 口一顆；變化量預設每 3,000 口一顆
      （見 config.py 的 FUTURES_LEVEL_PER_DOT / FUTURES_DELTA_PER_DOT）
    """
    dots = min(int(abs(value) // per_dot), max_dots)
    if dots == 0:
        return "🟡"
    emoji = "🟢" if value > 0 else "🔴"
    return emoji * dots


def fetch_futures_signal(date_str):
    """
    從期交所抓外資大台指未平倉淨口數，回傳 (口數, 燈號) 或 None（失敗時）。
    API: https://www.taifex.com.tw/cht/3/futContractsDateDown（CSV 格式，Big5 編碼）

    ★ v11.64 修正：原本誤取 cols[7]（多空「交易」口數淨額＝當日買賣差），
      現改取「多空未平倉口數淨額」（累計部位；2026/11/06 實測 −99,930，與新聞「空單破 10 萬口」吻合）。
      以表頭名稱定位欄位，找不到才退回 cols[13]（期交所 CSV 共 15 欄）。
    燈號邏輯（每 FUTURES_LEVEL_PER_DOT 口一顆，最多 5 顆；預設 20,000）：
      🟢🟢🟢🟢🟢 ≥ +100,000 口
      🟡          -20,000 ~ +20,000（未達一顆）
      🔴🔴🔴🔴🔴 ≤ -100,000 口
    """
    d = f"{date_str[:4]}/{date_str[4:6]}/{date_str[6:]}"
    url = (f"https://www.taifex.com.tw/cht/3/futContractsDateDown"
           f"?queryStartDate={d}&queryEndDate={d}&commodityId=TXF")

    # ★ 期交所回傳 Big5 編碼，需用 bytes 模式讀取再 decode
    # ★ v11.73（60a）：無回應（空內容）時最多重試 2 次、間隔 3 秒（11/18 18:00 曾偶發無回應）；
    #   回傳 HTML（無當日資料）屬正常情況，不重試
    result = None
    for attempt in range(1, 4):
        if attempt > 1:
            print(f"  ⏳ 期交所 API 無回應，3 秒後重試（{attempt - 1}/2）...")
            time.sleep(3)
        try:
            result = subprocess.run([
                "curl", "-s", "--max-time", "20",
                "-H", "User-Agent: Mozilla/5.0",
                "-H", "Referer: https://www.taifex.com.tw/",
                url
            ], capture_output=True)   # 不帶 text=True，取 bytes
        except Exception as e:
            print(f"  ⚠️ 期交所下載失敗：{e}")
            result = None
            continue
        if result.stdout:
            break

    if result is None or not result.stdout:
        print("  ⚠️ 期交所 API 無回應")
        return None

    try:
        text = result.stdout.decode("big5", errors="replace")
    except Exception as e:
        print(f"  ⚠️ 期交所編碼解析失敗：{e}")
        return None

    if text.startswith("<"):
        print("  ⚠️ 期交所 API 回傳 HTML（可能無當日資料）")
        return None

    try:
        # CSV 格式：日期,商品名稱,身份別,多方口數,多方契約金額,空方口數,空方契約金額,多空淨額口數,...
        lines = [l for l in text.strip().splitlines() if l.strip()]
        # ★ v11.64 以表頭名稱定位「多空未平倉口數淨額」，避免期交所調整欄位順序又取錯
        oi_idx = 13   # 備援：2026/11 實測表頭共 15 欄，第 14 欄（index 13）為多空未平倉口數淨額
        for line in lines:
            cols = line.split(",")
            if len(cols) >= 8 and "身份別" in cols:
                for i, name in enumerate(cols):
                    if "多空未平倉口數淨額" in name:
                        oi_idx = i
                        break
                break
        for line in lines:
            cols = line.split(",")
            # 找外資那列（身份別欄含「外資」）
            if len(cols) > oi_idx and "外資" in cols[2]:
                net    = to_int(cols[oi_idx])   # 多空未平倉口數淨額
                signal = _futures_dots(net, per_dot=FUTURES_LEVEL_PER_DOT)
                return net, signal
        print("  ⚠️ 期交所資料找不到外資欄位")
        return None
    except Exception as e:
        print(f"  ⚠️ 期交所資料解析失敗：{e}")
        return None


def fetch_futures_two_days(date_str):
    """
    抓今日和前一交易日的期貨資料，計算增減。
    回傳 (net: int, signal: str, delta_str: str) 或 None。
    delta 燈號：每 FUTURES_DELTA_PER_DOT 口（預設 3,000）一顆，最多 5 顆。
    """
    today_result = fetch_futures_signal(date_str)
    if today_result is None:
        return None
    net, signal = today_result

    prev_str = prev_trading_date(date_str)
    prev_result = fetch_futures_signal(prev_str)

    if prev_result is not None:
        prev_net, _ = prev_result
        delta = net - prev_net
        delta_signal = _futures_dots(delta, per_dot=FUTURES_DELTA_PER_DOT)
        sign = "+" if delta >= 0 else ""
        delta_str = f"較前日 {delta_signal} {sign}{delta:,}"
    else:
        delta_str = ""

    return net, signal, delta_str


# ═══════════════════════════════════════════════
# ★ v11.15 集保庫存變化（TDCC）
# ═══════════════════════════════════════════════

def fetch_tdcc_data(codes):
    """
    批次下載集保股東結構（大戶持股%）。
    來源：opendata.tdcc.com.tw/getOD.ashx?id=1-5（全市場 CSV，每週五更新）
    CSV 欄位：資料日期, 證券代號, 持股分級(1~15), 人數, 股數, 占集保庫存數比例%
    大戶定義：持股分級 >= 13（持股 50,000 股 / 50 張以上）
    weekly_chg：與快取舊值比較（呼叫端計算），此函式回傳 weekly_chg=0.0 佔位。
    ★ v11.47 額外回傳 total_shares：該股集保庫存總股數（全部級距加總），
      台股絕大多數股票幾乎全數集中保管，可直接當作「股本」的估計值，
      供「佔股本比重%」計算使用，不需另外打股本 API。
    回傳 dict：{code: (big_pct: float, weekly_chg: float, tdcc_date: str, total_shares: int)}
    """
    import urllib.request
    import csv
    import io

    url = "https://opendata.tdcc.com.tw/getOD.ashx?id=1-5"
    headers = {
        "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36",
        "Referer": "https://www.tdcc.com.tw/portal/zh/smWeb/qryStock",
    }
    try:
        req = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(req, timeout=30) as resp:
            raw = resp.read().decode("utf-8-sig")  # 處理 BOM
    except Exception as e:
        print(f"  ⚠️ 集保 CSV 下載失敗：{e}")
        return {}

    # 解析 CSV：{code: {level: shares}}
    stock_shares = {}   # {code: {level(int): shares(int)}}
    tdcc_date = ""
    reader = csv.reader(io.StringIO(raw))
    next(reader, None)  # 跳過 header
    for row in reader:
        if len(row) < 6:
            continue
        date_str, code, level_str, _, shares_str, _ = row[0], row[1], row[2], row[3], row[4], row[5]
        code = code.strip()
        if not tdcc_date and date_str.strip():
            tdcc_date = date_str.strip()
        try:
            level = int(level_str.strip())
            shares = int(shares_str.strip().replace(",", ""))
        except ValueError:
            continue
        if code not in stock_shares:
            stock_shares[code] = {}
        stock_shares[code][level] = shares

    if not tdcc_date:
        print("  ⚠️ 集保 CSV 解析失敗（無日期）")
        return {}

    # 計算大戶% (分級 >= 13 = 持股 50 張以上)
    BIG_LEVEL = 13
    code_set = set(codes)
    result = {}
    for code, level_map in stock_shares.items():
        if code not in code_set:
            continue
        total = sum(level_map.values())
        if total <= 0:
            continue
        big = sum(v for k, v in level_map.items() if k >= BIG_LEVEL)
        big_pct = round(big / total * 100, 2)
        result[code] = (big_pct, 0.0, tdcc_date, total)  # weekly_chg 由 fetch_tdcc_if_needed 補算，total=股本估計值(股)

    print(f"  📊 集保 CSV 解析完成（日期：{tdcc_date}，命中 {len(result)}/{len(codes)} 支）")
    return result


def load_tdcc_cache(ss):
    """
    讀取「集保快取」工作表，回傳 dict：{code: (big_pct, weekly_chg, tdcc_date, total_shares)}
    ★ v11.47 新增第5欄「總股數」（股本估計值，供佔股本比重使用）。
      相容舊快取（只有4欄、沒有總股數）：total_shares 補 0（代表未知，呼叫端會跳過該欄計算）。
    """
    try:
        ws = ss.worksheet("集保快取")
        rows = ws.get_all_values()
        result = {}
        for row in rows[1:]:
            if len(row) < 4:
                continue
            code, big_pct, weekly_chg, tdcc_date = row[0], row[1], row[2], row[3]
            total_shares_str = row[4] if len(row) >= 5 else ""
            if not code:
                continue
            try:
                total_shares = int(float(total_shares_str)) if total_shares_str else 0
                result[code] = (float(big_pct), float(weekly_chg), tdcc_date, total_shares)
            except (ValueError, TypeError):
                continue
        return result
    except gspread.exceptions.WorksheetNotFound:
        return {}
    except Exception as e:
        print(f"  ⚠️ 集保快取讀取失敗：{e}")
        return {}


def update_tdcc_cache(ss, codes, new_data):
    """
    更新「集保快取」工作表，合併現有快取後整批寫入。
    """
    existing = load_tdcc_cache(ss)
    merged = dict(existing)
    merged.update(new_data)
    rows = [["代號", "大戶%", "週變化", "集保日期", "總股數"]]   # ★ v11.47 新增總股數欄
    for code, (big_pct, weekly_chg, tdcc_date, total_shares) in sorted(merged.items()):
        rows.append([code, big_pct, weekly_chg, tdcc_date, total_shares])
    ws = get_or_create(ss, "集保快取", cols=5)
    if safe_rewrite(ws, rows, label="集保快取"):
        print(f"  💾 集保快取 更新 {len(new_data)} 筆（共 {len(merged)} 筆）")
    return merged


def fetch_tdcc_if_needed(ss, codes):
    """
    比對快取最新集保日期，有新資料才下載 CSV。
    weekly_chg 由本函式計算（新 big_pct - 快取舊 big_pct）。
    回傳 dict：{code: (big_pct, weekly_chg, tdcc_date, total_shares)}（含快取舊值，★v11.47 新增 total_shares）
    """
    existing = load_tdcc_cache(ss)
    cached_dates = [v[2] for v in existing.values() if v[2]]
    latest_cached = max(cached_dates) if cached_dates else ""

    # 直接下載 CSV 取得最新日期（CSV 本身很輕，不需要 probe）
    new_data = fetch_tdcc_data(codes)

    if not new_data:
        print(f"  ℹ️ 集保 CSV 無法取得，使用快取")
        return existing

    latest_tdcc = list(new_data.values())[0][2]

    if latest_tdcc == latest_cached:
        print(f"  ℹ️ 集保日期未更新（{latest_cached}），使用快取")
        return existing

    # 補算 weekly_chg：新 big_pct - 快取舊 big_pct
    for code in new_data:
        new_pct, _, date, total_shares = new_data[code]
        old_pct = existing[code][0] if code in existing else new_pct
        weekly_chg = round(new_pct - old_pct, 2)
        new_data[code] = (new_pct, weekly_chg, date, total_shares)

    print(f"  📡 集保有新資料（{latest_tdcc}），更新快取...")
    merged = update_tdcc_cache(ss, codes, new_data)
    return merged


# ═══════════════════════════════════════════════
# ★ v11.9 大盤指數（MI_INDEX）
# ═══════════════════════════════════════════════

def fetch_market_index(date_str):
    """
    從 TWSE 抓加權指數當日漲跌幅。
    ★ v11.14 重寫：
      1. MI_INDEX（tables 有資料時優先用）
      2. Fallback：FMTQIK（每月指數統計，取當日收盤與前日比較）
    回傳 float（如 1.23 或 -0.45），失敗時回傳 None。
    """
    # ── 方法一：MI_INDEX ──
    url = (f"https://www.twse.com.tw/rwd/zh/afterTrading/MI_INDEX"
           f"?date={date_str}&response=json")
    text = curl_get(url)
    if text and not text.startswith("<"):
        try:
            data = json.loads(text)
            if data.get("stat") == "OK":
                tables = data.get("tables", [])
                for table in tables:
                    rows = table.get("data") or table.get("aaData") or []
                    for row in rows:
                        if not row:
                            continue
                        name = str(row[0]).strip()
                        if "加權" not in name or "不含金融" in name or "電子" in name:
                            continue
                        for col in range(2, min(6, len(row))):
                            pct_raw = str(row[col]).replace("%","").replace("+","").replace(",","").strip()
                            try:
                                pct = float(pct_raw)
                                if abs(pct) > 20:   # 漲跌幅不可能超過 20%，過濾成交金額等大數字
                                    continue
                                diff_raw = str(row[col-1]).strip() if col > 0 else ""
                                if "▼" in diff_raw or (pct > 0 and diff_raw.startswith("-")):
                                    pct = -abs(pct)
                                print(f"  加權指數（MI_INDEX）：{'+'if pct>=0 else ''}{pct}%")
                                return round(pct, 2)
                            except ValueError:
                                continue
        except Exception:
            pass

    # ── 方法二：FMTQIK（月指數統計，算當日 vs 前日漲跌幅）──
    url2 = (f"https://www.twse.com.tw/rwd/zh/afterTrading/FMTQIK"
            f"?date={date_str}&response=json")
    text2 = curl_get(url2)
    if text2 and not text2.startswith("<"):
        try:
            data2 = json.loads(text2)
            if data2.get("stat") == "OK":
                rows2 = data2.get("data") or data2.get("aaData") or []
                year  = int(date_str[:4]) - 1911
                target = f"{year}/{date_str[4:6]}/{date_str[6:]}"
                closes = {}
                for row in rows2:
                    d = str(row[0]).strip()
                    try:
                        closes[d] = float(str(row[4]).replace(",", ""))  # [4]=加權指數收盤
                    except Exception:
                        pass
                if target in closes:
                    dates_sorted = sorted(closes.keys())
                    idx = dates_sorted.index(target)
                    if idx > 0:
                        prev = dates_sorted[idx - 1]
                        pct = round((closes[target] - closes[prev]) / closes[prev] * 100, 2)
                        print(f"  加權指數（FMTQIK）：{'+'if pct>=0 else ''}{pct}%")
                        return pct
        except Exception:
            pass

    print("  ⚠️ 大盤指數取得失敗，相對強弱欄留空")
    return None


def _fetch_stock_day_rows(code, date_str):
    """
    抓個股月歷史資料，回傳 (rows, is_otc) tuple。
    先嘗試 TWSE STOCK_DAY；失敗或無資料時改試 TPEX。
    rows 格式：[日期, *, *, *, *, *, 收盤價, ...]
      TWSE: row[0]=民國日期 "115/06/10"，row[6]=收盤
      TPEX: row[0]=民國日期 "115/06/10"，row[2]=收盤
    回傳 (rows, source)：source = "twse" | "tpex" | None
    """
    # ── TWSE ──
    url = (f"https://www.twse.com.tw/rwd/zh/afterTrading/STOCK_DAY"
           f"?date={date_str}&stockNo={code}&response=json")
    text = curl_get(url)
    if text and not text.startswith("<"):
        try:
            data = json.loads(text)
            if data.get("stat") == "OK" and data.get("data"):
                return data["data"], "twse"
        except Exception:
            pass

    # ── TPEX fallback ──
    year = int(date_str[:4]) - 1911
    ym   = f"{year}/{date_str[4:6]}"
    url2 = (f"https://www.tpex.org.tw/web/stock/aftertrading/daily_trading_info"
            f"/st43_result.php?d={ym}&s={code}_ASC&o=json")
    text2 = curl_get(url2)
    if text2 and not text2.startswith("<"):
        try:
            data2 = json.loads(text2)
            rows2 = data2.get("aaData") or data2.get("data") or []
            if rows2:
                return rows2, "tpex"
        except Exception:
            pass

    return [], None


# ═══════════════════════════════════════════════
# ★ v11.65 均線位置：加權指數（FMTQIK）與個股月線（STOCK_DAY）
#   位置標籤（大盤、個股共用）：
#     收盤 ≥ 月線(20日)                         → ✅ 站上月線
#     收盤 < 月線，但 ≥ 5日線（已反彈到5日線上）→ 🟡 反彈未達月線
#     收盤 < 月線，且 < 5日線                    → 🔴 跌破月線
# ═══════════════════════════════════════════════

def _sma(vals, n):
    """最後 n 筆的簡單平均（四捨五入 2 位）；不足 n 筆回傳 None。"""
    return round(sum(vals[-n:]) / n, 2) if len(vals) >= n else None


def ma_position_label(close, ma5, ma20, short=False):
    """依收盤、5日線、月線回傳位置標籤；缺月線回傳空字串。"""
    if not close or not ma20:
        return ""
    if close >= ma20:
        return "站上月線" if short else "✅ 站上月線"
    if ma5 and close >= ma5:
        return "反彈未達月線" if short else "🟡 反彈未達月線（已站上5日線）"
    return "跌破月線" if short else "🔴 跌破月線（5日線下）"


def _fmtqik_month_closes(ymd):
    """抓 ymd 所在月份的 FMTQIK，回傳 {YYYY/MM/DD: 加權指數收盤}；失敗回傳 {}。"""
    url = f"https://www.twse.com.tw/rwd/zh/afterTrading/FMTQIK?date={ymd}&response=json"
    text = curl_get(url)
    out = {}
    if not text or text.startswith("<"):
        return out
    try:
        data = json.loads(text)
    except Exception:
        return out
    if data.get("stat") != "OK":
        return out
    for row in data.get("data") or data.get("aaData") or []:
        try:
            y, m, d = str(row[0]).strip().split("/")
            out[f"{int(y) + 1911:04d}/{int(m):02d}/{int(d):02d}"] = float(str(row[4]).replace(",", ""))
        except Exception:
            continue
    return out


_INDEX_FETCH_CACHE = {}   # ★ v11.75 date_str → (已抓月數, closes)；同一次執行內「明日關注」大盤趨勢、大盤法人、技術面共用，不重複打 FMTQIK


def fetch_index_closes(date_str, months=None):
    """往前抓 months 個月的 FMTQIK，回傳 {YYYY/MM/DD: 收盤}（每月之間停 1.5 秒）。
    ★ v11.75 同一次執行內已抓過且月數足夠就直接用快取（多出的舊資料不影響均線計算）。"""
    months = months or INDEX_MA_MONTHS
    hit = _INDEX_FETCH_CACHE.get(date_str)
    if hit and hit[0] >= months and hit[1]:
        return dict(hit[1])
    d = datetime.strptime(date_str, "%Y%m%d").replace(day=1)
    closes = {}
    for i in range(months):
        closes.update(_fmtqik_month_closes(d.strftime("%Y%m%d")))
        d = (d - timedelta(days=1)).replace(day=1)
        if i < months - 1:
            time.sleep(1.5)
    if closes:
        _INDEX_FETCH_CACHE[date_str] = (months, dict(closes))
    return closes


def build_index_ma_map(date_str, dates_disp):
    """
    為「大盤法人」每個日期算加權指數均線。
    回傳 {disp: (加權收盤, 5日線, 月線(20日), 季線(60日), 距月線%, 距季線%, 均線狀態, 年線(240日), 距年線%)}；
    （★ v11.68 新增最後兩項：年線與距年線%；前 7 項順序不變）
    該日沒有指數資料或歷史不足的欄位留空字串。完全抓不到時回傳 {}。
    """
    closes = fetch_index_closes(date_str)
    if not closes:
        print("  ⚠️ 加權指數均線：FMTQIK 取不到，本次均線欄留空")
        return {}
    _INDEX_CLOSES[date_str] = closes      # ★ v11.69 技術面共用
    ks = sorted(closes)
    out = {}
    for k in dates_disp:
        if k not in closes:
            continue
        vals = [closes[x] for x in ks if x <= k]
        c = vals[-1]
        ma5, ma20, ma60, ma240 = _sma(vals, 5), _sma(vals, 20), _sma(vals, 60), _sma(vals, 240)
        pct20 = round((c / ma20 - 1) * 100, 2) if ma20 else ""
        pct60 = round((c / ma60 - 1) * 100, 2) if ma60 else ""
        pct240 = round((c / ma240 - 1) * 100, 2) if ma240 else ""
        out[k] = (c, ma5 if ma5 else "", ma20 if ma20 else "", ma60 if ma60 else "",
                  pct20, pct60, ma_position_label(c, ma5, ma20),
                  ma240 if ma240 else "", pct240)
    return out


_STOCK_CLOSE_CACHE = {}   # (code, date_str, months) → [(date, close), ...]；同一次執行內月線與 MACD 共用，免重複打 API
_TECH_QUEUE = []          # 本次入選推薦股的技術面資料（attach_ma20_suffix 填，update_technical_sheet 讀）
_INDEX_CLOSES = {}        # date_str → {YYYY/MM/DD: 加權收盤}（build_index_ma_map 填，技術面共用）
STOCK_CLOSE_MONTHS = 4    # ★ v11.71 個股收盤抓 4 個月（約 70 個交易日；v11.69 抓 3 個月實際只有約 49 個交易日，個股季線與 60 日均線排列為空）


def fetch_stock_closes(code, date_str, months=STOCK_CLOSE_MONTHS):
    """近 months 個月個股收盤（舊→新）的 [(YYYY/MM/DD, close), ...]，只含 date_str（含）以前；失敗回傳 []。"""
    key = (code, date_str, months)
    if key in _STOCK_CLOSE_CACHE:
        return _STOCK_CLOSE_CACHE[key]
    d0 = datetime.strptime(date_str, "%Y%m%d")
    target = d0.strftime("%Y/%m/%d")
    closes = {}
    dd = d0
    for _ in range(months):
        rows, src = _fetch_stock_day_rows(code, dd.strftime("%Y%m%d"))
        if rows:
            ci = 2 if src == "tpex" else 6
            for row in rows:
                try:
                    y, m, d = str(row[0]).strip().split("/")
                    closes[f"{int(y) + 1911:04d}/{int(m):02d}/{int(d):02d}"] = float(str(row[ci]).replace(",", ""))
                except Exception:
                    continue
        dd = dd.replace(day=1) - timedelta(days=1)     # 上一個月（取該月最後一天，API 以月份為單位）
    out = [(k, closes[k]) for k in sorted(closes) if k <= target]
    if out:
        _STOCK_CLOSE_CACHE[key] = out
    return out


def _stock_vals(code, date_str, price):
    """個股近 3 個月收盤序列（舊→新）；現價 price 當作今日收盤，STOCK_DAY 尚未含今日時補在最後。"""
    series = fetch_stock_closes(code, date_str)
    vals = [c for _, c in series]
    target = datetime.strptime(date_str, "%Y%m%d").strftime("%Y/%m/%d")
    if price and (not series or series[-1][0] != target):
        vals.append(price)
    elif price and series and series[-1][0] == target:
        vals[-1] = price
    return vals


def _stock_series(code, date_str, price):
    """★ v11.75 同 _stock_vals，但回傳 [(YYYY/MM/DD, close), ...]（今日現價補在最後），供 β 對齊大盤日期用。"""
    series = list(fetch_stock_closes(code, date_str))
    target = datetime.strptime(date_str, "%Y%m%d").strftime("%Y/%m/%d")
    if price and (not series or series[-1][0] != target):
        series.append((target, price))
    elif price and series and series[-1][0] == target:
        series[-1] = (target, price)
    return series


def risk_tag_text(price, vals, amp, series=None):
    """
    ★ v11.75 推薦股風險提示（只顯示、不計分）。
      🔻弱勢：現價距月線(20日) ≤ RISK_TAG_MA_PCT（預設 -15%）
      🌪高波動：當日振幅 ≥ RISK_TAG_AMP_PCT（預設 10%）
      ⚡事件窗（★ v11.77）：最近 EVENT_WINDOW_DAYS+1 個交易日（含今日）內，該股有單日（收盤對收盤）
        漲跌幅絕對值 ≥ EVENT_STOCK_MOVE_PCT（預設 7%）→ 均線／月線位置參考性低；最多列最近 2 次。
        需傳 series（[(YYYY/MM/DD, close)…] 舊→新）；沒傳或 RISK_TAG_EVENT_ENABLED=False 就不判斷。
    都符合就都顯示（以「｜」連接）；都沒符合或資料不足回傳空字串。
    """
    tags = []
    ma20 = _sma(vals, 20) if vals else None
    if ma20 and price:
        pct = (price / ma20 - 1) * 100
        if pct <= RISK_TAG_MA_PCT:
            tags.append(f"🔻弱勢（距月線 {pct:+.1f}%）")
    if amp is not None and amp >= RISK_TAG_AMP_PCT:
        tags.append(f"🌪高波動（振幅 {amp:.1f}%）")
    if RISK_TAG_EVENT_ENABLED and series and len(series) >= 2:
        _hits = event_window_triggers(series, EVENT_STOCK_MOVE_PCT)[:2]       # 新→舊
        if _hits:
            tags.append("⚡事件窗（" + "、".join(f"{d[5:]} {r:+.1f}%" for _off, d, r in _hits) + "）")
    return "｜".join(tags)


def _parse_pct_cell(v):
    """把「⚡14.5%」「4.6%」「-3.2」之類儲存格轉成 float；空值或無法解析回傳 None。"""
    m = re.search(r"-?\d+(?:\.\d+)?", str(v or "").replace(",", ""))
    return float(m.group()) if m else None


def calc_beta_stats(series, idx_closes, window=None, min_pairs=None, stress_pct=None):
    """
    ★ v11.75 個股近 window 筆日報酬對加權指數的 β、最大單日跌幅、壓力測試預估。
    series：[(YYYY/MM/DD, close), ...]（舊→新）；idx_closes：{YYYY/MM/DD: 加權收盤}。
    日報酬以「該股相鄰兩個有資料的交易日」計算；大盤取同兩個日期的收盤算同區間報酬（個股停牌跨日也對得齊）。
    回傳 (beta, 最大單日跌幅%, 壓力測試預估%)；對不齊的筆數 < min_pairs 時 β 與壓力測試為 ""；
    最大單日跌幅只需個股本身（至少 5 筆報酬）。完全不足回傳 ("", "", "")。
    """
    window = window or BETA_WINDOW
    min_pairs = BETA_MIN_PAIRS if min_pairs is None else min_pairs
    stress_pct = BETA_STRESS_PCT if stress_pct is None else stress_pct
    pairs = []      # (個股報酬, 大盤報酬 or None)
    for (d0, c0), (d1, c1) in zip(series, series[1:]):
        if not c0 or not c1:
            continue
        r_s = c1 / c0 - 1
        i0, i1 = (idx_closes or {}).get(d0), (idx_closes or {}).get(d1)
        r_i = (i1 / i0 - 1) if (i0 and i1) else None
        pairs.append((r_s, r_i))
    pairs = pairs[-window:]
    if len(pairs) < 5:
        return "", "", ""
    max_drop = round(min(p[0] for p in pairs) * 100, 2)
    aligned = [(a, b) for a, b in pairs if b is not None]
    if len(aligned) < min_pairs:
        return "", max_drop, ""
    n = len(aligned)
    ma = sum(a for a, _ in aligned) / n
    mb = sum(b for _, b in aligned) / n
    var = sum((b - mb) ** 2 for _, b in aligned)
    if var <= 0:
        return "", max_drop, ""
    beta = sum((a - ma) * (b - mb) for a, b in aligned) / var
    return round(beta, 2), max_drop, round(beta * stress_pct, 2)


def index_trend_text(date_str):
    """
    ★ v11.75 大盤趨勢文字（附加在「明日關注」警訊橫幅尾端，不進警訊等級、不影響降權）。
    收盤在月線(20日)或年線(240日)之下才回傳文字，否則（或資料不足、抓不到）回傳空字串。
    文字刻意不含 🔴🟡（_apply_alert_colors 以這兩個符號判斷警訊底色）。
    """
    if not TREND_BANNER_ENABLED:
        return ""
    closes = fetch_index_closes(date_str)
    target = datetime.strptime(date_str, "%Y%m%d").strftime("%Y/%m/%d")
    if not closes or target not in closes:
        return ""
    vals = [closes[k] for k in sorted(closes) if k <= target]
    c = vals[-1]
    mas = [("5日線", _sma(vals, 5)), ("月線", _sma(vals, 20)), ("季線", _sma(vals, 60)), ("年線", _sma(vals, 240))]
    ma20, ma240 = mas[1][1], mas[3][1]
    below_20 = bool(ma20) and c < ma20
    below_240 = bool(ma240) and c < ma240
    if not (below_20 or below_240):
        return ""
    below = [name for name, v in mas if v and c < v]
    parts = []
    if ma20:
        parts.append(f"距月線 {(c / ma20 - 1) * 100:+.1f}%")
    if ma240:
        parts.append(f"距年線 {(c / ma240 - 1) * 100:+.1f}%")
    head = "全面破位：收盤在 5日／月／季／年線之下" if len(below) == 4 else f"收盤在 {'／'.join(below)}之下"
    return f"📉 大盤趨勢：{head}（{'、'.join(parts)}）"


def stock_ma20_suffix(code, date_str, price):
    """
    個股月線說明文字，例：「｜月線 52.3（-4.1%）反彈未達月線」；資料不足 20 日或失敗回傳空字串。
    現價（price）當作今日收盤；若 STOCK_DAY 尚未含今日，補在最後。
    """
    vals = _stock_vals(code, date_str, price)
    ma20, ma5 = _sma(vals, 20), _sma(vals, 5)
    if not ma20 or not price:
        return ""
    pct = (price / ma20 - 1) * 100
    return f"｜月線 {ma20:.1f}（{pct:+.1f}%）{ma_position_label(price, ma5, ma20, short=True)}"


def attach_ma20_suffix(rec_rows, date_str, labels=None):
    """
    替推薦列（主榜、觀察組、v2限定候選）的「推薦買進價位」文字尾端加月線說明；只改顯示文字，數字欄不動。
    ★ v11.69：同時把每檔的近 3 個月收盤放進 _TECH_QUEUE，供「技術面」工作表（MACD）使用；
      labels 為各列對應的組別名稱（與 rec_rows 等長）。
    """
    _TECH_QUEUE.clear()
    ok = 0
    risk_hits = []   # ★ v11.75 有風險提示的個股
    for n, r in enumerate(rec_rows):
        try:
            code = str(r[REC_IDX["代號"]])
            price = _to_pos_float(r[REC_IDX["現價"]])
            series = _stock_series(code, date_str, price)     # ★ v11.75 帶日期（β 對齊大盤用）
            vals = [c for _, c in series]
            if vals:
                _TECH_QUEUE.append({"date": date_str, "group": labels[n] if labels else "",
                                    "code": code, "name": r[REC_IDX["股票名稱"]], "vals": vals,
                                    "dates": [d for d, _ in series]})
            # ★ v11.75 風險提示（資料不足或沒符合條件就留空；任何錯誤都不影響後面的月線附加）
            try:
                _rt = risk_tag_text(price, vals, _parse_pct_cell(r[REC_IDX["振幅%"]]), series)
                r[REC_IDX["風險提示"]] = _rt
                if _rt:
                    risk_hits.append(f"{r[REC_IDX['股票名稱']]}")
            except Exception as _e:
                print(f"  ⚠️ 風險提示計算失敗（{r[REC_IDX['代號']]}）：{_e}")
            label = r[REC_IDX["推薦買進價位"]]
            if label in ("", "-", None):
                continue
            suf = stock_ma20_suffix(code, date_str, price)
            if suf:
                r[REC_IDX["推薦買進價位"]] = f"{label} {suf}"
                ok += 1
        except Exception as e:
            print(f"  ⚠️ 月線計算失敗（{r[REC_IDX['代號']]}）：{e}")
    print(f"  📏 個股月線：{ok}/{len(rec_rows)} 檔已附加月線位置")
    print(f"  🚩 風險提示：{len(risk_hits)}/{len(rec_rows)} 檔有標記"
          f"（距月線 ≤ {RISK_TAG_MA_PCT:g}% 或 振幅 ≥ {RISK_TAG_AMP_PCT:g}%"
          + (f" 或 近 {EVENT_WINDOW_DAYS + 1} 日單日 ±{EVENT_STOCK_MOVE_PCT:g}%" if RISK_TAG_EVENT_ENABLED else "") + "）"
          + (f"：{'、'.join(risk_hits)}" if risk_hits else ""))


# ═══════════════════════════════════════════════
# ★ v11.69 技術面（獨立工作表「技術面」）：MACD(12,26,9)
#   EMA 以第一筆為種子、遞迴 ema = x·k + ema·(1−k)，k = 2/(n+1)（與 pandas ewm(span=n, adjust=False) 相同）
#   DIF = EMA12 − EMA26；訊號線 MACD = DIF 的 9 日 EMA；柱狀體 = DIF − MACD
#   至少 35 筆收盤（26 + 9）才計算，不足留空
# ═══════════════════════════════════════════════

def _ema(xs, n):
    k = 2.0 / (n + 1)
    e = xs[0]
    out = [e]
    for x in xs[1:]:
        e = x * k + e * (1 - k)
        out.append(e)
    return out


def calc_macd(vals, fast=12, slow=26, sig=9):
    """回傳 (dif, macd, osc) 三個等長序列；筆數不足 slow+sig 回傳 None。"""
    if len(vals) < slow + sig:
        return None
    e_f, e_s = _ema(vals, fast), _ema(vals, slow)
    dif = [a - b for a, b in zip(e_f, e_s)]
    macd = _ema(dif, sig)
    osc = [d - m for d, m in zip(dif, macd)]
    return dif, macd, osc


def macd_signals(dif, macd, osc):
    """回傳 (零軸, 交叉訊號, 柱狀體趨勢) 三個說明文字。"""
    zero = "零軸上" if dif[-1] > 0 else "零軸下"
    cross = "無"
    n = len(osc)
    for j in range(n - 1, max(n - 4, 0), -1):          # 最近 3 根內是否發生過交叉
        if osc[j - 1] <= 0 < osc[j]:
            cross = "黃金交叉（今日）" if j == n - 1 else f"黃金交叉（{n - 1 - j}日前）"
            break
        if osc[j - 1] >= 0 > osc[j]:
            cross = "死亡交叉（今日）" if j == n - 1 else f"死亡交叉（{n - 1 - j}日前）"
            break
    cur, prev = osc[-1], osc[-2]
    if cur > 0:
        trend = "紅柱放大" if cur > prev else "紅柱縮短"
    else:
        trend = "綠柱縮短" if cur > prev else "綠柱放大"
    return zero, cross, trend


# ── ★ v11.70 布林通道、均線排列、RSI（只用收盤，零額外 API）──────────────────
#   布林通道(20,2)：中軌＝20 日均線（月線）、標準差用母體（除以 N），%b＝(收盤−下軌)/(上軌−下軌)；
#     通道位置：%b>1 突破上軌｜≥0.8 靠近上軌｜<0 跌破下軌｜≤0.2 靠近下軌｜其餘通道中段；
#     通道趨勢：通道寬度%（(上−下)/中×100）與 5 個交易日前相比，>+10% 擴張、<−10% 收斂、其餘持平
#   均線排列：以 5/10/20/60 日均線（收盤不足 60 日時只用 5/10/20）；
#     最高與最低均線差距 ≤ 收盤 3% → 均線糾結；5>10>20(>60) → 多頭排列；5<10<20(<60) → 空頭排列；其餘均線交錯
#   RSI(14)：Wilder 平滑（前 14 根變動取簡單平均當種子，之後 (前值×13+今值)/14）；
#     ≥70 超買｜≤30 超賣｜50~70 偏多｜30~50 偏弱

def calc_bollinger(vals, n=20, k=2):
    """回傳 (中軌, 上軌, 下軌, %b, 通道寬度%, 5日前通道寬度%)；收盤不足 n 筆回傳 None。"""
    if len(vals) < n:
        return None

    def _at(end):
        w = vals[end - n:end]
        mid = sum(w) / n
        sd = (sum((x - mid) ** 2 for x in w) / n) ** 0.5
        return mid, mid + k * sd, mid - k * sd

    mid, up, lo = _at(len(vals))
    price = vals[-1]
    pb = (price - lo) / (up - lo) if up > lo else None
    bw = (up - lo) / mid * 100 if mid else None
    bw_prev = None
    if len(vals) >= n + 5:
        m2, u2, l2 = _at(len(vals) - 5)
        bw_prev = (u2 - l2) / m2 * 100 if m2 else None
    return mid, up, lo, pb, bw, bw_prev


def bollinger_labels(pb, bw, bw_prev):
    """回傳 (通道位置, 通道趨勢) 說明文字。"""
    if pb is None:
        pos = ""
    elif pb > 1:
        pos = "突破上軌"
    elif pb >= 0.8:
        pos = "靠近上軌"
    elif pb < 0:
        pos = "跌破下軌"
    elif pb <= 0.2:
        pos = "靠近下軌"
    else:
        pos = "通道中段"
    trend = ""
    if bw and bw_prev:
        ratio = bw / bw_prev
        trend = "擴張" if ratio > 1.1 else ("收斂" if ratio < 0.9 else "持平")
    return pos, trend


def ma_alignment(vals):
    """回傳 (均線排列說明, 10日線, 60日線)；收盤不足 20 筆時說明為空字串。"""
    ma5, ma10, ma20, ma60 = _sma(vals, 5), _sma(vals, 10), _sma(vals, 20), _sma(vals, 60)
    if not (ma5 and ma10 and ma20):
        return "", ma10, ma60
    mas = [ma5, ma10, ma20] + ([ma60] if ma60 else [])
    tag = "5/10/20/60" if ma60 else "5/10/20"
    spread = (max(mas) - min(mas)) / vals[-1] * 100
    if spread <= 3:
        label = "均線糾結"
    elif all(a > b for a, b in zip(mas, mas[1:])):
        label = "多頭排列"
    elif all(a < b for a, b in zip(mas, mas[1:])):
        label = "空頭排列"
    else:
        label = "均線交錯"
    return f"{label}（{tag}）", ma10, ma60


def calc_rsi(vals, n=14):
    """RSI(n)，Wilder 平滑；收盤不足 n+1 筆回傳 None。"""
    if len(vals) < n + 1:
        return None
    ch = [vals[i] - vals[i - 1] for i in range(1, len(vals))]
    gains = [max(c, 0.0) for c in ch]
    losses = [max(-c, 0.0) for c in ch]
    ag, al = sum(gains[:n]) / n, sum(losses[:n]) / n
    for g, l in zip(gains[n:], losses[n:]):
        ag = (ag * (n - 1) + g) / n
        al = (al * (n - 1) + l) / n
    if al == 0:
        return 100.0
    return 100.0 - 100.0 / (1.0 + ag / al)


def rsi_label(r):
    if r is None:
        return ""
    if r >= 70:
        return "超買"
    if r <= 30:
        return "超賣"
    return "偏多" if r >= 50 else "偏弱"


TECH_HEADERS = ["日期", "組別", "代號", "名稱", "現價", "5日線", "月線(20日)", "距月線%", "均線位置",
                "DIF", "MACD(訊號)", "柱狀體", "零軸", "交叉訊號", "柱狀體趨勢", "資料天數",
                # ★ v11.70 新增（放最右側，不動既有欄位順序）
                "10日線", "季線(60日)", "均線排列", "布林上軌", "布林下軌", "%b", "通道寬度%", "通道位置", "通道趨勢",
                "RSI(14)", "RSI狀態",
                # ★ v11.75 個股 β 與壓力測試（放最右側；β 取近 BETA_WINDOW 筆日報酬對加權指數，只記錄不進評分）
                "Beta(60日)", "60日最大單日跌幅%", f"大盤{BETA_STRESS_PCT:g}%預估跌幅%",
                # ★ v11.76 事件註記（放最右側；大盤／個股單日大漲跌或人工事件日曆，事件日＋後 EVENT_WINDOW_DAYS 個交易日標「指標受事件扭曲」，只記錄不進評分）
                "事件註記"]


EVENT_FORCE_PREFIX = "⚡"      # MARKET_EVENTS 文字以此開頭 → 即使大盤漲跌未達門檻也開事件窗


def event_window_triggers(series, move_pct, window=None):
    """
    ★ v11.76 在最近 window+1 個交易日（含今日）內，找「收盤對前一交易日收盤」漲跌幅絕對值 ≥ move_pct 的日子。
    series：[(YYYY/MM/DD, close), ...]（舊→新，最後一筆為今日）。
    回傳 [(offset, 日期, 漲跌幅%)]；offset＝今日距該日的交易日數（0＝事件日當天）。
    """
    window = EVENT_WINDOW_DAYS if window is None else window
    out = []
    n = len(series)
    for off in range(window + 1):
        i = n - 1 - off
        if i < 1:
            break
        (_d0, c0), (d1, c1) = series[i - 1], series[i]
        if not c0 or not c1:
            continue
        r = (c1 / c0 - 1) * 100
        if abs(r) >= move_pct:
            out.append((off, d1, round(r, 1)))
    return out


def event_manual_hits(market_dates, events=None, window=None):
    """
    ★ v11.76 人工事件日曆（MARKET_EVENTS）落在最近 window+1 個交易日內的事件。
    market_dates：加權指數交易日（YYYY/MM/DD，舊→新，最後一筆為今日）。
    事件日不是交易日（週末、假日）時順延到其後第一個交易日；今日之後的事件不算。
    回傳 [(offset, 交易日, 是否強制開窗, 文字)]；強制＝文字以 ⚡ 開頭。
    """
    events = MARKET_EVENTS if events is None else events
    window = EVENT_WINDOW_DAYS if window is None else window
    n = len(market_dates)
    if n < 2 or not events:
        return []
    lo = market_dates[max(n - window - 2, 0)]        # 窗口前一個交易日（事件日需晚於它）
    out = []
    for k, txt in events.items():
        try:
            e = datetime.strptime(str(k), "%Y%m%d").strftime("%Y/%m/%d")
        except ValueError:
            continue
        if e <= lo:
            continue
        anchor = next((d for d in market_dates if d >= e), None)
        if anchor is None:
            continue
        off = n - 1 - market_dates.index(anchor)
        if off > window:
            continue
        txt = str(txt).strip()
        out.append((off, anchor, txt.startswith(EVENT_FORCE_PREFIX), re.sub(r"^[⚡\ufe0f\s]+", "", txt)))
    return out


def build_event_note(mk_series, stock_series=None):
    """
    ★ v11.76 「技術面」事件註記欄文字；沒有事件回傳空字串。
    觸發：①大盤單日漲跌 ≥ EVENT_MARKET_MOVE_PCT ②人工事件日曆文字以 ⚡ 開頭 ③個股單日漲跌 ≥ EVENT_STOCK_MOVE_PCT（僅該股那一列）。
    事件日起算，至事件後第 EVENT_WINDOW_DAYS 個交易日止都標「⚠️指標受事件扭曲」。
    人工事件日曆有寫、但未達門檻也沒加 ⚡ 的，只在事件日當天以「📢原因」註記，不標失真。
    """
    def _lab(off):
        return "事件日" if off == 0 else f"事件後第{off}天"
    mk_series = mk_series or []
    mk_dates = [d for d, _ in mk_series]
    auto = event_window_triggers(mk_series, EVENT_MARKET_MOVE_PCT) if len(mk_series) >= 2 else []
    manual = event_manual_hits(mk_dates)
    reasons = {}
    for _off, d, _force, txt in manual:
        if txt:
            reasons.setdefault(d, []).append(txt)
    flagged = {d: (off, r) for off, d, r in auto}
    for off, d, force, _txt in manual:
        if force and d not in flagged:
            flagged[d] = (off, None)
    details = []
    for d in sorted(flagged, reverse=True):
        off, r = flagged[d]
        s_ = f"大盤 {d[5:]}" + (f" {r:+.1f}%" if r is not None else "") + f"（{_lab(off)}）"
        if reasons.get(d):
            s_ += "：" + "、".join(reasons[d])
        details.append(s_)
    plain = [f"📢{txt}" for off, d, _f, txt in manual if d not in flagged and off == 0 and txt]
    if stock_series and len(stock_series) >= 2:
        for off, d, r in event_window_triggers(stock_series, EVENT_STOCK_MOVE_PCT):
            details.append(f"個股 {d[5:]} {r:+.1f}%（{_lab(off)}）")
    parts = []
    if details:
        parts.append("⚠️指標受事件扭曲｜" + "｜".join(details))
    parts += plain
    return "｜".join(parts)


def _tech_row(date_disp, group, code, name, vals, beta_cells=None, event_note=""):
    price = vals[-1]
    ma5, ma20 = _sma(vals, 5), _sma(vals, 20)
    pct = round((price / ma20 - 1) * 100, 2) if ma20 else ""
    md = calc_macd(vals)
    if md:
        dif, macd, osc = md
        zero, cross, trend = macd_signals(dif, macd, osc)
        tail = [round(dif[-1], 3), round(macd[-1], 3), round(osc[-1], 3), zero, cross, trend]
    else:
        tail = ["", "", "", "", "資料不足(<35日)", ""]
    align, ma10, ma60 = ma_alignment(vals)
    bb = calc_bollinger(vals)
    if bb:
        _, up, lo, pb, bw, bw_prev = bb
        pos, btrend = bollinger_labels(pb, bw, bw_prev)
        bb_cells = [round(up, 2), round(lo, 2), round(pb, 2) if pb is not None else "",
                    round(bw, 2) if bw is not None else "", pos, btrend]
    else:
        bb_cells = ["", "", "", "", "", ""]
    rsi = calc_rsi(vals)
    return ([date_disp, group, code, name, price, ma5 or "", ma20 or "", pct,
             ma_position_label(price, ma5, ma20)] + tail + [len(vals)]
            + [ma10 or "", ma60 or "", align] + bb_cells
            + [round(rsi, 1) if rsi is not None else "", rsi_label(rsi)]
            + list(beta_cells if beta_cells is not None else ["", "", ""])
            + [event_note or ""])


def update_technical_sheet(ss, date_str):
    """
    寫入「技術面」工作表：大盤（加權指數）＋本次入選的推薦股（主榜、觀察組、v2限定候選）。
    每個日期保留一份（重跑當日覆蓋），保留 MARKET_FLOW_KEEP_DAYS 天，最新在最上面。
    需先跑過「明日關注推薦」（填 _TECH_QUEUE）與「大盤法人」（填 _INDEX_CLOSES）；缺哪一邊就略過那一邊。
    """
    import re as _re
    date_disp = fmt_date(date_str)
    rows = []

    closes = _INDEX_CLOSES.get(date_str)
    if not closes:
        try:
            closes = fetch_index_closes(date_str, months=5)
        except Exception as e:
            print(f"  ⚠️ 技術面：加權指數取不到（{e}），略過大盤列")
            closes = {}
    # ★ v11.76 大盤收盤序列（事件註記共用）；取不到則為空，事件註記只剩個股那一半
    _mk_series = [(k, closes[k]) for k in sorted(closes) if k <= date_disp] if (closes and date_disp in closes) else []
    if closes and date_disp in closes:
        vals = [closes[k] for k in sorted(closes) if k <= date_disp]
        # ★ v11.75 大盤列只填「最大單日跌幅」（β 對自己無意義，留空）
        _mk_beta = ["", "", ""]
        try:
            _ks = sorted(k for k in closes if k <= date_disp)
            _, _mk_drop, _ = calc_beta_stats([(k, closes[k]) for k in _ks], {})
            _mk_beta = ["", _mk_drop, ""]
        except Exception as e:
            print(f"  ⚠️ 技術面：大盤最大單日跌幅計算失敗（{e}）")
        try:
            _mk_ev = build_event_note(_mk_series)
        except Exception as e:
            print(f"  ⚠️ 技術面：大盤事件註記失敗（不影響寫入）：{e}")
            _mk_ev = ""
        rows.append(_tech_row(date_disp, "大盤", "TAIEX", "加權指數", vals, _mk_beta, _mk_ev))

    def _beta_cells(q):
        try:
            if q.get("dates"):
                # 大盤取不到（closes 為空）時 β／壓力測試留空，最大單日跌幅只需個股本身，照算
                b, d, st = calc_beta_stats(list(zip(q["dates"], q["vals"])), closes or {})
                return [b, d, st]
        except Exception as e:
            print(f"  ⚠️ 技術面：β 計算失敗（{q.get('code')}）：{e}")
        return ["", "", ""]

    def _event_note(q):
        try:
            return build_event_note(_mk_series, list(zip(q["dates"], q["vals"])) if q.get("dates") else None)
        except Exception as e:
            print(f"  ⚠️ 技術面：事件註記失敗（{q.get('code')}）：{e}")
            return ""

    stock_rows = [_tech_row(date_disp, q["group"], q["code"], q["name"], q["vals"], _beta_cells(q), _event_note(q))
                  for q in _TECH_QUEUE if q["date"] == date_str]
    rows += stock_rows
    if not rows:
        print("  ⚠️ 技術面：沒有可寫入的資料（今天尚未產生推薦、也取不到大盤），略過")
        return

    ws = get_or_create(ss, "技術面", len(TECH_HEADERS))
    _cutoff = (datetime.strptime(date_str, "%Y%m%d") - timedelta(days=MARKET_FLOW_KEEP_DAYS)).strftime("%Y/%m/%d")
    purge_old_rows(ws, _cutoff)
    old = [r for r in ws.get_all_values() if r and _re.match(r"\d{4}/\d{2}/\d{2}$", str(r[0]).strip())]
    keep = [list(r) + [""] * (len(TECH_HEADERS) - len(r)) for r in old if r[0].strip() != date_disp]   # ★ v11.70 舊 16 欄列補空欄
    if not safe_rewrite(ws, [TECH_HEADERS] + rows + keep, label="技術面"):
        return
    gold = [r[3] for r in stock_rows if str(r[13]).startswith("黃金交叉")]
    dead = [r[3] for r in stock_rows if str(r[13]).startswith("死亡交叉")]
    _i_pos, _i_rsi = TECH_HEADERS.index("通道位置"), TECH_HEADERS.index("RSI狀態")
    up_names = [r[3] for r in stock_rows if r[_i_pos] in ("突破上軌", "靠近上軌")]
    dn_names = [r[3] for r in stock_rows if r[_i_pos] in ("跌破下軌", "靠近下軌")]
    ob_names = [r[3] for r in stock_rows if r[_i_rsi] == "超買"]
    os_names = [r[3] for r in stock_rows if r[_i_rsi] == "超賣"]
    mk = rows[0] if rows[0][1] == "大盤" else None
    mk_txt = f"大盤 {mk[12]}、{mk[13]}、{mk[14]}" if mk and mk[9] != "" else "大盤 資料不足"
    print(f"  ✅ 技術面 {date_disp}：{mk_txt}｜推薦股 {len(stock_rows)} 檔"
          f"｜黃金交叉：{('、'.join(gold)) or '無'}｜死亡交叉：{('、'.join(dead)) or '無'}")
    print(f"     布林上軌附近：{('、'.join(up_names)) or '無'}｜下軌附近：{('、'.join(dn_names)) or '無'}"
          f"｜RSI 超買：{('、'.join(ob_names)) or '無'}｜超賣：{('、'.join(os_names)) or '無'}")
    # ★ v11.75 β 摘要：β 由高到低前 3 檔，與近 BETA_WINDOW 日單日跌幅 ≤ -7% 的個股
    try:
        _ib, _id = TECH_HEADERS.index("Beta(60日)"), TECH_HEADERS.index("60日最大單日跌幅%")
        _bs = sorted([r for r in stock_rows if isinstance(r[_ib], (int, float))], key=lambda r: -r[_ib])[:3]
        _hd = [f"{r[3]}({r[_id]:+.1f}%)" for r in stock_rows if isinstance(r[_id], (int, float)) and r[_id] <= -7.0]
        print(f"     β 最高：{('、'.join(f'{r[3]} {r[_ib]:.2f}' for r in _bs)) or '無資料'}"
              f"｜近{BETA_WINDOW}日單日跌幅 ≤ -7%：{('、'.join(_hd)) or '無'}")
    except Exception as e:
        print(f"  ⚠️ 技術面：β 摘要失敗（不影響寫入）：{e}")
    # ★ v11.76 事件註記摘要：大盤是否在事件窗內，與個股自身單日大漲跌的檔數
    try:
        _ie = TECH_HEADERS.index("事件註記")
        _mk_note = rows[0][_ie] if rows[0][1] == "大盤" else ""
        _own = [r[3] for r in stock_rows if "個股 " in str(r[_ie])]
        print(f"     事件註記：大盤 {_mk_note or '無'}｜個股單日 ±{EVENT_STOCK_MOVE_PCT:g}% 以上：{('、'.join(_own)) or '無'}")
    except Exception as e:
        print(f"  ⚠️ 技術面：事件註記摘要失敗（不影響寫入）：{e}")


# ═══════════════════════════════════════════════
# ★ v11.66 台指期夜盤（期交所「期貨每日交易行情」，近月 TX）
#   期交所「盤後」列的交易日期＝夜盤結束後的那個營業日（例：11/6 的盤後列是 11/5 15:00～11/6 05:00），
#   所以 18:00 的紀錄取到的是「昨夜夜盤」，不是今晚；用來事後累積「夜盤能否預告日盤」的統計。
#   三個數值皆以「前一營業日日盤收盤」為基準（不是期交所的漲跌價，那是對結算價）：
#     夜盤漲跌 ＝ 夜盤收盤 − 前日日盤收盤
#     日盤開盤缺口 ＝ 日盤開盤 − 前日日盤收盤
#     日盤漲跌 ＝ 日盤收盤 − 前日日盤收盤
# ═══════════════════════════════════════════════

def _fetch_txf_csv(start_disp, end_disp):
    """下載期交所期貨每日交易行情（TX）一段區間，回傳 UTF-8 文字；失敗回傳 None。"""
    url = (f"https://www.taifex.com.tw/cht/3/futDataDown?down_type=1&commodity_id=TX"
           f"&queryStartDate={start_disp}&queryEndDate={end_disp}")
    result = subprocess.run([
        "curl", "-s", "--max-time", "30",
        "-H", "User-Agent: Mozilla/5.0",
        "-H", "Referer: https://www.taifex.com.tw/",
        url
    ], capture_output=True)
    if not result.stdout:
        return None
    try:
        text = result.stdout.decode("big5", errors="replace")
    except Exception:
        return None
    if text.startswith("<"):
        return None
    return text


def build_txf_night_map(date_str, dates_disp):
    """
    為「大盤法人」每個日期算夜盤對照。
    回傳 {disp: (夜盤漲跌, 日盤開盤缺口, 日盤漲跌, 近月)}；缺資料的值為空字串；完全取不到回傳 {}。
    期交所單次查詢區間保守切成 28 天（每段間隔 1.5 秒）。
    """
    import csv as _csv, io as _io, re as _re
    if not dates_disp:
        return {}
    start = datetime.strptime(min(dates_disp), "%Y/%m/%d") - timedelta(days=10)   # 多取前幾天，才有前日收盤
    end = datetime.strptime(date_str, "%Y%m%d")
    tables = {}   # (disp, 時段, 月份) → {open, close}
    cur = start
    first = True
    while cur <= end:
        seg_end = min(cur + timedelta(days=27), end)
        if not first:
            time.sleep(1.5)
        first = False
        text = _fetch_txf_csv(cur.strftime("%Y/%m/%d"), seg_end.strftime("%Y/%m/%d"))
        cur = seg_end + timedelta(days=1)
        if not text:
            continue
        rows = list(_csv.reader(_io.StringIO(text)))
        hdr_i = next((i for i, r in enumerate(rows) if "交易日期" in r and any("交易時段" in c for c in r)), None)
        if hdr_i is None:
            continue
        hdr = [c.strip() for c in rows[hdr_i]]
        def _ix(key):
            return next((i for i, c in enumerate(hdr) if key in c), None)
        i_d, i_c, i_m = _ix("交易日期"), _ix("契約"), _ix("到期月份")
        i_o, i_cl, i_s = _ix("開盤價"), _ix("收盤價"), _ix("交易時段")
        if None in (i_d, i_c, i_m, i_o, i_cl, i_s):
            continue
        for r in rows[hdr_i + 1:]:
            if len(r) <= max(i_d, i_c, i_m, i_o, i_cl, i_s):
                continue
            if r[i_c].strip() != "TX" or not _re.fullmatch(r"\d{6}", r[i_m].strip()):
                continue    # 只取單一月份的 TX（排除價差、週選等）
            def _num(x):
                try:
                    return float(str(x).replace(",", ""))
                except ValueError:
                    return None
            tables[(r[i_d].strip(), r[i_s].strip(), r[i_m].strip())] = {"open": _num(r[i_o]), "close": _num(r[i_cl])}
    if not tables:
        print("  ⚠️ 台指期夜盤：期交所取不到資料，本次夜盤欄留空")
        return {}
    day_dates = sorted({d for (d, s_, m) in tables if s_ == "一般"})
    out = {}
    for k in dates_disp:
        if k not in day_dates:
            continue
        months = sorted(m for (d, s_, m) in tables if d == k and s_ == "一般")
        if not months:
            continue
        m = months[0]                                   # 近月＝當日日盤有交易的最小月份
        prev_days = [d for d in day_dates if d < k]
        if not prev_days:
            continue
        prev = tables.get((prev_days[-1], "一般", m))
        if not prev or prev["close"] is None:
            continue
        pc = prev["close"]
        night = tables.get((k, "盤後", m))
        day = tables.get((k, "一般", m))
        def _d(v):
            if v is None:
                return ""
            v = v - pc
            return int(v) if float(v).is_integer() else round(v, 1)
        out[k] = (_d(night["close"]) if night else "",
                  _d(day["open"]) if day else "",
                  _d(day["close"]) if day else "",
                  m)
    return out


def fetch_ma5_batch(codes, date_str, price_hist=None, current_prices=None, ss=None):
    """
    ★ v11.39 批次計算5日均線。
    策略：
      1. 「收盤價歷史」表（price_hist，近 31 天，不含今日）取前 8 個交易日收盤
      2. 今日收盤直接用 current_prices（本次執行已抓到的現價，不必再查一次）
      3. 合計仍不足 5 天的股票，才用 _fetch_stock_day_rows 逐支補底
    ★ 取代 v11.19 解析「每日快照」展示表的做法：該表格式脆弱（依賴區塊標題），
      且若當天批次/OTC 抓價本身失敗，快照裡當天的資料就是缺的、後續也補不回來，
      逐支補抓命中率因而隨網路狀況浮動（#29）。改用專用的「收盤價歷史」表後，
      累積約 2 週資料即可讓大多數股票不再需要逐支補底。
    price_hist：load_price_history(ss) 的回傳值，{code: [(disp日期, close), ...]}。
    current_prices：本次執行的現價字典，{code: (avg, close, vol, chg, vr)}。
    回傳 dict：{code: (close, ma5, label)}
    """

    def _prev_trading_dates(base_date_str, n=9):
        # ★ v14 T85：原本只排除週末，休市日（例：12/25）會被當成「缺資料的一天」，視窗裡每檔都少 1 天
        #   （12/28、12/29 命中率 99.8% → 87.4%）；春節等連假時視窗內有效天數可能 <5，造成大量逐支補底。
        #   改用 _is_trading_day()（HOLIDAYS＋TEMP_CLOSURES）；今日（base）一律保留，維持「最後一筆是今日」。
        base = datetime.strptime(base_date_str, "%Y%m%d")
        dates = []
        cur = base
        while len(dates) < n:
            if cur.weekday() < 5 and (cur == base or _is_trading_day(cur)):
                dates.append(cur.strftime("%Y%m%d"))
            cur -= timedelta(days=1)
        return list(reversed(dates))  # 舊 → 新

    trading_days = _prev_trading_dates(date_str, n=9)  # 含今日，最後一筆是今日
    hist_days = trading_days[:-1]                       # 不含今日的前8個交易日
    code_set = set(codes)
    price_hist = price_hist or {}
    current_prices = current_prices or {}

    # ── Step 1：組合每支股票的 closes（歷史表 + 今日現價）──
    code_closes = {}  # {code: [close, ...]}（按 trading_days 順序，None=缺）
    hist_hit_days = 0
    for code in code_set:
        # 「收盤價歷史」的日期是 disp 格式（YYYY/MM/DD），轉成 YYYYMMDD 比對
        hist_map = {d_str.replace("/", ""): c for d_str, c in price_hist.get(code, [])}
        closes = [hist_map.get(d) for d in hist_days]
        hist_hit_days += sum(1 for c in closes if c is not None)

        today_close = None
        if code in current_prices:
            _avg, _close, _vol, _chg, _vr = current_prices[code]
            if _close and _close > 0:
                today_close = _close
        closes.append(today_close)

        code_closes[code] = closes

    print(f"  [ma5-batch] 收盤價歷史命中 {hist_hit_days}/{len(code_set) * len(hist_days)} 天格，今日現價 "
          f"{sum(1 for c in code_closes.values() if c[-1] is not None)}/{len(code_set)} 支")

    # 需要補底：有效天數 < 5
    need_fallback = [
        code for code, closes in code_closes.items()
        if sum(1 for c in closes if c is not None) < 5
    ]
    print(f"  [ma5-batch] 歷史+現價不足5天，補底 {len(need_fallback)} 支...")

    # ── Step 2：逐支 API 補底（只補不足的股票）──
    for code in need_fallback:
        try:
            rows, source = _fetch_stock_day_rows(code, date_str)
            if not rows:
                continue
            close_idx = 2 if source == "tpex" else 6
            year = int(date_str[:4]) - 1911
            target_fmt = f"{year}/{date_str[4:6]}/{date_str[6:]}"

            target_idx = None
            for idx2, row in enumerate(rows):
                if str(row[0]).strip() == target_fmt:
                    target_idx = idx2
                    break
            if target_idx is None:
                continue

            start = max(0, target_idx - 8)
            window = rows[start: target_idx + 1]
            # 月初補抓上個月
            if target_idx < 5:
                d_prev = datetime.strptime(date_str, "%Y%m%d").replace(day=1) - timedelta(days=1)
                prev_rows, _ = _fetch_stock_day_rows(code, d_prev.strftime("%Y%m%d"))
                need = 5 - target_idx
                supplement = prev_rows[-need:] if len(prev_rows) >= need else prev_rows
                window = supplement + window

            api_closes = []
            for row in window:
                try:
                    api_closes.append(float(str(row[close_idx]).replace(",", "")))
                except Exception:
                    pass
            if api_closes:
                # 用 API 結果覆蓋（比歷史表+現價更完整）
                # 轉成 trading_days 對齊格式：最後一筆對齊今日，往前填
                aligned = [None] * len(trading_days)
                for i, c in enumerate(reversed(api_closes)):
                    pos = len(trading_days) - 1 - i
                    if pos >= 0:
                        aligned[pos] = c
                code_closes[code] = aligned
        except Exception:
            pass

    # ── Step 3：計算 ma5 ──
    result = {}
    valid = 0
    for code in code_set:
        closes_raw = code_closes.get(code, [])
        closes = [c for c in closes_raw if c is not None]
        if len(closes) < 5:
            continue
        today_close = closes[-1]
        ma5 = round(sum(closes[-5:]) / 5, 2)
        if today_close >= ma5:
            if len(closes) >= 6:
                prev_close = closes[-2]
                prev_ma5 = round(sum(closes[-6:-1]) / 5, 2)
                label = "⬆ 突破5日線" if prev_close < prev_ma5 else "➡ 站穩5日線"
            else:
                label = "➡ 站穩5日線"
        else:
            label = "⬇ 跌破5日線"
        result[code] = (today_close, ma5, label)
        valid += 1

    print(f"  [ma5-batch] 5日線計算完成（{valid}/{len(code_set)} 支有效）")
    return result

def fetch_ma5(code, date_str):
    """
    ★ v11.11 取得個股5日均線並判斷是否突破。
    ★ v11.12 修正：補上 TPEX 上櫃路徑，月初自動補抓上個月。
    回傳 (close, ma5, label)：
      label = "⬆ 突破5日線" / "➡ 站穩5日線" / "⬇ 跌破5日線" / ""（資料不足）
    """
    try:
        year   = int(date_str[:4]) - 1911
        target = f"{year}/{date_str[4:6]}/{date_str[6:]}"
        rows, source = _fetch_stock_day_rows(code, date_str)
        if not rows:
            return None, None, ""

        # 收盤欄位：TWSE=row[6]，TPEX=row[2]
        close_idx = 2 if source == "tpex" else 6

        # 找目標日 index
        target_idx = None
        for idx, row in enumerate(rows):
            if row[0].strip() == target:
                target_idx = idx
                break
        if target_idx is None:
            return None, None, ""

        # 月初資料不足 → 補抓上個月
        start  = max(0, target_idx - 5)
        window = rows[start: target_idx + 1]
        if target_idx < 5:
            d = datetime.strptime(date_str, "%Y%m%d").replace(day=1) - timedelta(days=1)
            prev_rows, _ = _fetch_stock_day_rows(code, d.strftime("%Y%m%d"))
            need       = 5 - target_idx
            supplement = prev_rows[-need:] if len(prev_rows) >= need else prev_rows
            window     = supplement + window

        closes = []
        for row in window:
            try:
                closes.append(float(str(row[close_idx]).replace(",", "")))
            except Exception:
                closes.append(None)
        closes = [c for c in closes if c is not None]
        if len(closes) < 5:
            return None, None, ""

        today_close = closes[-1]
        ma5 = round(sum(closes[-5:]) / 5, 2)

        if today_close >= ma5:
            if len(closes) >= 6:
                prev_close = closes[-2]
                prev_ma5   = round(sum(closes[-6:-1]) / 5, 2)
                label = "⬆ 突破5日線" if prev_close < prev_ma5 else "➡ 站穩5日線"
            else:
                label = "➡ 站穩5日線"
        else:
            label = "⬇ 跌破5日線"
        return today_close, ma5, label
    except Exception:
        return None, None, ""


def calc_relative_strength(change_pct_str, market_pct):
    """
    計算個股相對大盤強弱。
    change_pct_str: 個股當日漲跌幅字串，如 "+2.30%" 或 "-1.20%"
    market_pct: 大盤漲跌幅 float，如 1.23 或 -0.45
    回傳字串，如 "+1.07%" / "-0.45%" / ""（無法計算）
    """
    if market_pct is None:
        return ""
    try:
        stock_pct = float(str(change_pct_str).replace("%", "").replace("+", "").strip())
    except (ValueError, TypeError):
        return ""
    diff = round(stock_pct - market_pct, 2)
    sign = "+" if diff >= 0 else ""
    return f"{sign}{diff}%"


# ═══════════════════════════════════════════════
# 批次抓均價、收盤、成交量（寫入 stock dict）
# ═══════════════════════════════════════════════

def enrich_with_prices(groups, date_str, prefetched_map=None):
    """
    ★ v10.8 兩段式：
    1. STOCK_DAY_ALL batch 查表（0.3 秒抓全市場）
    2. batch 查不到的代號才逐支打 STOCK_DAY（保留量比計算）
    prefetched_map: 外部已抓好的 batch map，避免重複打 API
    """
    all_codes = {}
    for group in groups:
        for stock in group:
            all_codes[stock["code"]] = (0.0, 0.0, 0, "N/A", None)

    total = len(all_codes)

    # 第一段：TWSE batch（若外部已抓則直接用）
    if prefetched_map is not None:
        batch_map = prefetched_map
    else:
        batch_map, _ = fetch_price_map_batch(date_str)
    hit, miss_codes = 0, []
    for code in all_codes:
        if code in batch_map:
            all_codes[code] = batch_map[code]
            hit += 1
        else:
            miss_codes.append(code)

    print(f"  [batch] 命中 {hit}/{total}，剩餘 {len(miss_codes)} 支...")

    # 第二段：OTC batch（上櫃股）
    if miss_codes:
        otc_map = fetch_price_map_otc(date_str)
        otc_hit, still_miss = 0, []
        for code in miss_codes:
            if code in otc_map:
                all_codes[code] = otc_map[code]
                otc_hit += 1
            else:
                still_miss.append(code)
        print(f"  [otc] 命中 {otc_hit}/{len(miss_codes)}，補抓 {len(still_miss)} 支...")
        miss_codes = still_miss

    # 第三段：逐支補抓（仍未命中者，保留量比計算）
    for i, code in enumerate(miss_codes):
        avg, close, vol, chg, vr = fetch_stock_day_full(code, date_str)
        if close > 0:
            all_codes[code] = (avg, close, vol, chg, vr)
            print(f"  [補抓 {i+1}/{len(miss_codes)}] {code}: 均價={avg:.2f} 收盤={close:.2f} 量比={vr}")
        else:
            print(f"  [補抓 {i+1}/{len(miss_codes)}] {code}: 收盤=0，跳過（資料未就緒）")
        if i < len(miss_codes) - 1:
            time.sleep(0.5)

    for group in groups:
        for stock in group:
            avg, close, vol, chg, vr = all_codes.get(stock["code"], (0.0, 0.0, 0, "N/A", None))
            stock["avg_price"]     = avg
            stock["close"]         = close
            stock["volume"]        = vol
            stock["change_pct"]    = chg
            stock["volume_ratio"]  = vr

    # 回傳快取供族群聯動直接使用（含漲跌幅）
    return all_codes


# ═══════════════════════════════════════════════
# 批次抓融資融券（一次全市場）
# ═══════════════════════════════════════════════

def prev_trading_date(date_str):
    """回傳 date_str 的前一個交易日（跳過週末）"""
    d = datetime.strptime(date_str, "%Y%m%d") - timedelta(days=1)
    while d.weekday() >= 5:
        d -= timedelta(days=1)
    return d.strftime("%Y%m%d")

def _fetch_margin_map(date_str):
    """
    往前最多找 7 個交易日，回傳第一個有資料的融資融券 dict。
    MI_MARGN 為 T+1，需查前一個交易日。
    API 結構：tables[1] 為個股資料
    欄位：[0]代號 [5]融資前日餘額 [6]融資今日餘額 [12]融券今日餘額
    """
    d = datetime.strptime(prev_trading_date(date_str), "%Y%m%d")
    for _ in range(7):
        margin_date = d.strftime("%Y%m%d")
        url = (f"https://www.twse.com.tw/rwd/zh/marginTrading/MI_MARGN"
               f"?date={margin_date}&selectType=ALL&response=json")
        text = curl_get(url)
        if text and not text.startswith("<"):
            try:
                data = json.loads(text)
                tables = data.get("tables", [])
                if data.get("stat") == "OK" and len(tables) >= 2:
                    result = {}
                    for row in tables[1].get("data", []):
                        if len(row) < 13:
                            continue
                        rc  = str(row[0]).strip()
                        mb  = to_int(row[6])   # 融資今日餘額
                        mp  = to_int(row[5])   # 融資前日餘額
                        sb  = to_int(row[12])  # 融券今日餘額
                        result[rc] = (mb, mb - mp, sb)
                    if result:
                        print(f"  融資融券日期：{margin_date}（全市場 {len(result)} 支）")
                        return result
            except Exception as e:
                print(f"  ⚠️ 融資融券解析失敗：{e}")
        d -= timedelta(days=1)
        while d.weekday() >= 5:
            d -= timedelta(days=1)
    print("  ⚠️ 往前 7 天都找不到融資融券資料")
    return {}

def enrich_with_margin(groups, date_str):
    """批次抓融資融券資料（MI_MARGN 一次抓全市場，使用前一個交易日）"""
    all_codes = {stock["code"] for group in groups for stock in group}
    total = len(all_codes)

    margin_map = _fetch_margin_map(date_str)

    for group in groups:
        for stock in group:
            code = stock["code"]
            mb, mc, sb = margin_map.get(code, (0, 0, 0))
            stock["margin_balance"] = mb
            stock["margin_change"]  = mc
            stock["short_balance"]  = sb

    found = sum(1 for c in all_codes if c in margin_map)
    print(f"  ✅ 融資融券 找到 {found}/{total} 支")
    return margin_map


# ═══════════════════════════════════════════════
# ★ v11.6 融券歷史工作表（獨立工作表，方案B）
# ═══════════════════════════════════════════════


# ─────────────────────────────────────────────
# ★ v11.63 重大訊息改走 OpenAPI（JSON），MOPS HTML 退為備援
#   緣起：v11.26 的 MOPS ajax_t51sb10（HTML 解析）在 10/14～11/04 連續 14 次執行都「命中 0 筆」，
#   log 又沒印抓到幾列，無法分辨是端點失效、解析失敗還是關鍵字太窄。
#   新版：①優先用證交所/櫃買 OpenAPI 的「每日重大訊息」JSON（欄位固定、不用解析 HTML）
#         ②每次都印「取得總筆數／目標日筆數／命中數／中性略過數」，下次 0 筆時能立刻看出原因
#         ③OpenAPI 兩邊都沒資料才退回 MOPS HTML
# ─────────────────────────────────────────────
NEWS_OPENAPI_URLS = [
    ("上市", "https://openapi.twse.com.tw/v1/opendata/t187ap04_L"),
    ("上櫃", "https://www.tpex.org.tw/openapi/v1/mopsfin_t187ap04_O"),
]


def _kw_hit(kw, text):
    """關鍵字比對；「A+B」表示 A 與 B 都要出現（例：減資+彌補虧損）。text 已去除空白。"""
    parts = [x for x in str(kw).split("+") if x]
    return bool(parts) and all(x in text for x in parts)


def _classify_news_kw(subject):
    """回傳 (標籤, 命中詞)。比對前先去掉所有空白／換行（主旨常在詞中間斷行，如「限制員工\n權利新股」）。
    順序：先排除例行公告(NEWS_IGNORE)→利多→利空（利多/利空順序沿用 v11.26）。"""
    text = re.sub(r"\s+", "", str(subject))
    for x in NEWS_IGNORE:
        if x in text:
            return "中性", ""
    for tag in ("利多", "利空"):
        for kw in NEWS_KEYWORDS.get(tag, []):
            if _kw_hit(kw, text):
                return tag, kw
    return "中性", ""


def _classify_news(subject):
    """主旨關鍵字比對，回傳 利多／利空／中性。"""
    return _classify_news_kw(subject)[0]


def _curl_json(url, timeout=30):
    """用 curl 取 JSON，失敗或非 JSON 回傳 None 並印出原因。"""
    try:
        r = subprocess.run([
            "curl", "-s", "--max-time", str(timeout),
            "-H", "User-Agent: Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36",
            "-H", "Accept: application/json, text/plain, */*",
            url,
        ], capture_output=True)
        raw = r.stdout.decode("utf-8", errors="replace").strip()
    except Exception as e:
        print(f"  ⚠️ 取得失敗（{url}）：{e}")
        return None
    if not raw:
        print(f"  ⚠️ 無回應（{url}）")
        return None
    try:
        return json.loads(raw)
    except Exception as e:
        print(f"  ⚠️ JSON 解析失敗（{url}）：{e}；開頭：{raw[:60]!r}")
        return None


def _rec_get(rec, name):
    """OpenAPI 欄位名稱偶爾帶空白，用 strip 後比對。"""
    for k, v in rec.items():
        if str(k).strip() == name:
            return v
    return ""


def _to_ymd(s):
    """民國 7 碼（1141104）或西元 8 碼（20261104）→ 'YYYYMMDD'，失敗回傳空字串。"""
    s = re.sub(r"\D", "", str(s))
    try:
        if len(s) == 7:
            return f"{int(s[:3]) + 1911}{s[3:]}"
        if len(s) == 6:   # 民國兩位數年（極少見）
            return f"{int(s[:2]) + 1911}{s[2:]}"
        if len(s) == 8:
            return s
    except ValueError:
        pass
    return ""


def _find_field(rec, cn_names, en_hints, exclude=()):
    """先用中文欄位名（strip 後完全相符），找不到再用英文關鍵字（不分大小寫、包含即可）比對。"""
    for k, v in rec.items():
        if str(k).strip() in cn_names:
            return v
    for h in en_hints:                      # 提示詞依序優先（先找 speak/announce，最後才退到 date）
        for k, v in rec.items():
            kl = str(k).strip().lower()
            if h in kl and not any(x in kl for x in exclude):
                return v
    return ""


def _news_rows_from_openapi(data, label=""):
    """OpenAPI 回傳 list[dict] → [{code,name,date(YYYYMMDD),subject}]，去重。
    ★ v11.63 實測：上市（t187ap04_L）正常；上櫃資料集欄位名稱可能不同，所以加英文別名，
      並在「有資料卻解析不出任何列」時印出型別與第一筆欄位名，方便對照修正。"""
    out, seen = [], set()
    if data is None:          # _curl_json 已印出失敗原因
        return out
    if not isinstance(data, list):
        print(f"  ⚠️ [news-openapi] {label} 回傳不是 list（型別 {type(data).__name__}）；開頭：{str(data)[:80]!r}")
        return out
    if not data:
        print(f"  ℹ️ [news-openapi] {label} 回傳空陣列")
        return out
    for rec in data:
        if not isinstance(rec, dict):
            continue
        code = str(_find_field(rec, ("公司代號", "證券代號"), ("companycode", "securitiescompanycode", "stockcode", "code"))).strip()
        if not code:
            continue
        subject = " ".join(str(_find_field(rec, ("主旨",), ("subject",))).split())   # 主旨常含換行，壓成單行
        ymd = _to_ymd(_find_field(rec, ("發言日期",), ("announce", "speak", "date"), exclude=("report", "出表", "fact")))
        key = (code, ymd, subject)
        if key in seen:
            continue
        seen.add(key)
        out.append({"code": code, "name": str(_find_field(rec, ("公司名稱",), ("companyname", "name"))).strip(),
                    "date": ymd, "subject": subject})
    if not out:
        first = next((r for r in data if isinstance(r, dict)), {})
        print(f"  ⚠️ [news-openapi] {label} 有 {len(data)} 筆但解析不出公告；第一筆欄位：{list(first.keys())}")
    return out


def fetch_news_announcements(date_str):
    """
    重大訊息（利多/利空標記）。回傳 [{code, name, date, subject, tag}, ...]，date 為 YYYY/MM/DD。
    同時涵蓋目標日與前一交易日（與 v11.26 相同）。
    """
    dt      = datetime.strptime(date_str, "%Y%m%d")
    prev_dt = dt - timedelta(days=1)
    for _ in range(7):
        if _is_trading_day(prev_dt):
            break
        prev_dt -= timedelta(days=1)
    targets = {prev_dt.strftime("%Y%m%d"), dt.strftime("%Y%m%d")}

    all_rows, got_any = [], False
    for label, url in NEWS_OPENAPI_URLS:
        rows = _news_rows_from_openapi(_curl_json(url), label)
        print(f"  [news-openapi] {label} 取得 {len(rows)} 則")
        if rows:
            got_any = True
            all_rows.extend(rows)

    if not got_any:
        print("  ⚠️ OpenAPI 兩邊都沒有資料，改用 MOPS HTML 備援")
        return _fetch_news_announcements_mops(date_str)

    seen_dates = sorted({r["date"] for r in all_rows if r["date"]})
    # ★ v14 T84 診斷：每次印 API 內各日期的則數（最近 5 個），用來查「每個週一目標日命中 0 則」是不是 API 只放前一日資料
    _dcnt = {}
    for r in all_rows:
        if r["date"]:
            _dcnt[r["date"]] = _dcnt.get(r["date"], 0) + 1
    print("  [news-openapi] API 日期分佈（最近 5 個）：" + ("、".join(f"{d}×{_dcnt[d]}" for d in sorted(_dcnt)[-5:]) or "（日期欄解析不出來）"))
    in_target  = [r for r in all_rows if r["date"] in targets]
    results, neutral = [], 0
    for r in in_target:
        tag, kw = _classify_news_kw(r["subject"])
        if tag == "中性":
            neutral += 1
            continue
        results.append({"code": r["code"], "name": r["name"], "date": fmt_date(r["date"]),
                        "subject": r["subject"], "tag": tag, "kw": kw})
    n_up = sum(1 for x in results if x["tag"] == "利多")
    n_dn = len(results) - n_up
    print(f"  📢 重大訊息（OpenAPI）：目標日（{'、'.join(sorted(targets))}）共 {len(in_target)} 則，"
          f"命中 {len(results)} 筆（利多 {n_up}／利空 {n_dn}），中性略過 {neutral}")
    for x in results[:20]:
        print(f"     {'🟢' if x['tag'] == '利多' else '🔴'} {x['code']} {x['name']}｜[{x['kw']}] {x['subject'][:40]}")
    if len(results) > 20:
        print(f"     …另有 {len(results) - 20} 筆")
    if not in_target:
        shown = "、".join(seen_dates[-3:]) if seen_dates else "（日期欄解析不出來）"
        print(f"  ⚠️ OpenAPI 有資料但沒有目標日的公告；API 內日期（最近3個）：{shown}")
    return results


# ─────────────────────────────────────────────
# ★ v11.26 重大訊息公告（#27）
# ─────────────────────────────────────────────

def _fetch_news_announcements_mops(date_str):
    """
    【備援】從 MOPS ajax_t51sb10 一次撈全市場重大訊息公告（v11.63 起只在 OpenAPI 無資料時使用）。
    同時抓今日與前一交易日，避免 16:30 前今日資料尚未釋出時漏抓。
    回傳 list of dict：[{code, name, date, subject, tag}, ...]
    tag = "利多" / "利空" / "中性"
    """
    import urllib.request, urllib.parse

    dt      = datetime.strptime(date_str, "%Y%m%d")
    # 計算前一交易日
    prev_dt = dt - timedelta(days=1)
    for _ in range(7):
        if _is_trading_day(prev_dt):
            break
        prev_dt -= timedelta(days=1)

    results = []
    for target_dt in [prev_dt, dt]:
        disp = fmt_date(target_dt.strftime("%Y%m%d"))
        body = urllib.parse.urlencode({
            "encodeURIComponent": "1",
            "step":      "1",
            "firstin":   "true",
            "KIND":      "C",
            "TYPEK":     "",
            "year":      str(target_dt.year - 1911),
            "month1":    str(target_dt.month).zfill(2),
            "begin_day": str(target_dt.day).zfill(2),
            "end_day":   str(target_dt.day).zfill(2),
            "Orderby":   "1",
            "go":        "false",
        }).encode("utf-8")

        url = "https://mops.twse.com.tw/mops/web/ajax_t51sb10"
        try:
            req = urllib.request.Request(
                url, data=body,
                headers={
                    "Content-Type": "application/x-www-form-urlencoded",
                    "User-Agent":   "Mozilla/5.0",
                    "Referer":      "https://mops.twse.com.tw/mops/web/t51sb10",
                }
            )
            with urllib.request.urlopen(req, timeout=30) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
        except Exception as e:
            print(f"  ⚠️ 重大訊息抓取失敗（{disp}）：{e}")
            continue

        # 解析 HTML table（不依賴 pandas，用內建 html.parser）
        from html.parser import HTMLParser

        class TableParser(HTMLParser):
            def __init__(self):
                super().__init__()
                self.in_table = False
                self.in_cell  = False
                self.rows, self.cur_row, self.cur_cell = [], [], []

            def handle_starttag(self, tag, attrs):
                if tag == "table": self.in_table = True
                if self.in_table and tag in ("td", "th"):
                    self.in_cell = True; self.cur_cell = []
                if self.in_table and tag == "tr" and self.cur_row:
                    self.rows.append(self.cur_row); self.cur_row = []

            def handle_endtag(self, tag):
                if tag == "table": self.in_table = False
                if tag in ("td", "th"):
                    self.cur_row.append("".join(self.cur_cell).strip())
                    self.in_cell = False
                if tag == "tr" and self.cur_row:
                    self.rows.append(self.cur_row); self.cur_row = []

            def handle_data(self, data):
                if self.in_cell: self.cur_cell.append(data)

        parser = TableParser()
        parser.feed(raw)

        day_count = 0
        valid_rows = 0
        for row in parser.rows:
            if len(row) < 5:
                continue
            if row[0] in ("序號", "編號", "") or not row[1].strip().isdigit():
                continue
            valid_rows += 1
            code    = row[1].strip()
            name    = row[2].strip()
            subject = " ".join(row[4].split()) if len(row) > 4 else ""

            tag = _classify_news(subject)
            if tag == "中性":
                continue

            results.append({
                "code": code, "name": name,
                "date": disp, "subject": subject, "tag": tag
            })
            day_count += 1

        print(f"  📢 重大訊息（{disp}，MOPS備援）：解析表格 {len(parser.rows)} 列、有效公告 {valid_rows} 則，命中 {day_count} 筆（利多/利空）")

    return results


def update_news_history(ss, date_str, news_items):
    """
    將當日命中的重大訊息寫入「重大訊息歷史」工作表。
    格式：日期 | 代號 | 名稱 | 標籤 | 主旨
    保留 31 天，超過自動清除。重跑當日時自動覆蓋。
    """
    ws   = get_or_create(ss, "重大訊息歷史", 5)
    disp = fmt_date(date_str)

    _cutoff = (datetime.strptime(date_str, "%Y%m%d") - timedelta(days=31)).strftime("%Y/%m/%d")
    purge_old_rows(ws, _cutoff)

    headers  = ["日期", "代號", "名稱", "標籤", "主旨"]
    existing = ws.get_all_values()
    if not existing:
        existing = [headers]

    # 重跑保護：過濾掉今天已寫入的列
    if existing and existing[0] == headers:
        kept = [existing[0]] + [r for r in existing[1:] if not (r and r[0] == disp)]
    else:
        kept = [r for r in existing if not (r and r[0] == disp)]
        kept = [headers] + kept

    new_rows = [
        [item["date"], item["code"], item["name"], item["tag"], item["subject"]]
        for item in news_items
    ]
    # ★ v11.63 每次執行會同時抓「前一交易日」，前一天已寫入過的公告會再抓到一次；
    #   以（日期,代號,主旨）去重，新抓到的覆蓋舊列（舊版 0 筆命中所以一直沒顯現）
    _new_keys = {(r[0], r[1], r[4]) for r in new_rows}
    kept = [r for i, r in enumerate(kept)
            if i == 0 or len(r) < 5 or (r[0], r[1], r[4]) not in _new_keys]

    full = kept + new_rows
    if safe_rewrite(ws, full, label="重大訊息歷史"):
        print(f"  ✅ 重大訊息歷史 寫入 {len(new_rows)} 筆（{disp}）")


def load_news_for_codes(ss, codes, date_str, days=3):
    """
    讀取近 N 天的重大訊息，回傳 {code: [tag, ...]} 供明日關注標記用。
    """
    try:
        ws   = ss.worksheet("重大訊息歷史")
        rows = ws.get_all_values()
    except Exception:
        return {}

    from datetime import datetime, timedelta
    cutoff = (datetime.strptime(date_str, "%Y%m%d") - timedelta(days=days)).strftime("%Y/%m/%d")

    result = {}
    for row in rows[1:]:
        if len(row) < 5 or not row[1]:
            continue
        d, code, name, tag, subject = row[0], row[1].strip(), row[2], row[3], row[4]
        if d < cutoff:
            continue
        if code in codes:
            result.setdefault(code, []).append(tag)
    return result


# ─────────────────────────────────────────────
# ★ v11.63 大盤法人買賣超（「大盤法人」工作表）
#   來源：證交所 BFI82U「三大法人買賣金額統計表」（單位：元，這裡換算成億）。
#   用途：補上個股買超追蹤缺少的「大盤層」背景——外資現貨買賣超金額、投信買賣超、
#   連續買/賣天數（「土洋對作」一眼看出）、以及人工維護的事件日曆（MARKET_EVENTS）。
#   只記錄與顯示，不進評分、不改明日關注版面（T42 觀察期不動選股邏輯）。
# ─────────────────────────────────────────────
MARKET_FLOW_HEADERS = ["日期", "外資買賣超(億)", "投信買賣超(億)", "自營商買賣超(億)",
                       "三大法人合計(億)", "外資連續", "投信連續", "事件",
                       # ★ v11.65 加權指數均線（右側新增欄，不影響前 8 欄的既有讀取）
                       "加權收盤", "5日線", "月線(20日)", "季線(60日)", "距月線%", "距季線%", "均線狀態",
                       # ★ v11.66 台指期夜盤（近月；皆相對前一營業日日盤收盤；夜盤＝該日之前那一晚）
                       "夜盤漲跌(點)", "日盤開盤缺口(點)", "日盤漲跌(點)",
                       # ★ v11.68 年線（240 日；放最右側，不動前面既有欄位順序）
                       "年線(240日)", "距年線%"]


def fetch_market_institutional(date_str):
    """
    抓指定交易日的三大法人買賣差額，回傳 dict（單位：億，四捨五入到小數 2 位）：
    {"外資": x, "投信": x, "自營商": x, "合計": x}；無資料或失敗回傳 None。
    「外資」＝外資及陸資（不含外資自營商），與新聞常說的「外資賣超」同口徑；自營商＝自行買賣＋避險。
    """
    url = f"https://www.twse.com.tw/rwd/zh/fund/BFI82U?type=day&dayDate={date_str}&response=json"
    raw = curl_get(url)
    if not raw:
        print(f"  ⚠️ BFI82U 無回應（{date_str}）")
        return None
    try:
        data = json.loads(raw)
    except Exception as e:
        print(f"  ⚠️ BFI82U JSON 解析失敗（{date_str}）：{e}；開頭：{raw[:60]!r}")
        return None
    if str(data.get("stat", "")).upper() != "OK":
        print(f"  ⚠️ BFI82U 狀態非 OK（{date_str}）：{str(data.get('stat', ''))[:40]}")
        return None

    f_net = f_all = t_net = tot = None
    d_sum, d_found = 0, False
    for r in data.get("data") or []:
        if not isinstance(r, (list, tuple)) or len(r) < 4:
            continue
        name = str(r[0]).strip()
        diff = to_int(r[3])           # 買賣差額（元）
        if name.startswith("外資及陸資"):
            if "不含" in name:
                f_net = diff
            else:
                f_all = diff          # 若 API 只給合併口徑，退而使用
        elif name.startswith("外資自營商"):
            continue                  # 已含在「外資及陸資」合併口徑，不單獨計
        elif name.startswith("投信"):
            t_net = diff
        elif name.startswith("自營商"):
            d_sum += diff; d_found = True
        elif name.startswith("合計"):
            tot = diff
    if f_net is None:
        f_net = f_all
    if f_net is None and t_net is None and not d_found:
        print(f"  ⚠️ BFI82U 找不到外資/投信/自營商列（{date_str}），欄位名稱可能改版")
        return None

    def _yi(v):
        return None if v is None else round(v / 1e8, 2)
    return {"外資": _yi(f_net), "投信": _yi(t_net),
            "自營商": _yi(d_sum) if d_found else None, "合計": _yi(tot)}


def _flow_streak_label(values):
    """values 為「由舊到新」的買賣超數值（None 視為中斷）；回傳最後一天的連買/連賣文字，如「連賣5」。"""
    if not values or values[-1] is None or values[-1] == 0:
        return ""
    sign = 1 if values[-1] > 0 else -1
    n = 0
    for v in reversed(values):
        if v is None or v == 0 or (v > 0) != (sign > 0):
            break
        n += 1
    # n 等於可用歷史全長 → 真實連續天數可能更長（歷史還在累積），加「+」提示
    return f"{'連買' if sign > 0 else '連賣'}{n}{'+' if n == len(values) else ''}"


def _flow_num(x):
    try:
        return float(str(x).replace(",", "").strip())
    except (ValueError, TypeError):
        return None


def update_market_flow(ss, date_str):
    """
    寫入「大盤法人」工作表（最新在最上面、保留 MARKET_FLOW_KEEP_DAYS 天（預設 45）、重跑當日自動覆蓋）。
    連續天數由工作表內的歷史重算；歷史不足 MARKET_FLOW_MIN_DAYS（預設 31）個交易日時，每次執行自動往前補抓最多 10 個交易日（每次間隔 2 秒）。
    """
    disp = fmt_date(date_str)
    ws   = get_or_create(ss, "大盤法人", len(MARKET_FLOW_HEADERS))

    today = fetch_market_institutional(date_str)
    if today is None:
        print("  ⚠️ 大盤法人：今日資料取不到，本次不更新工作表（不影響其他工作表）")
        return

    # ★ v11.65 T64：保留期 31→45 天。原 31 天在含假日的月份不到 21 個交易日，
    #   且補抓只往前找 30 個日曆天，兩者互相抵消（補抓 0 個），連買/連賣天數被截斷
    _cutoff = (datetime.strptime(date_str, "%Y%m%d") - timedelta(days=MARKET_FLOW_KEEP_DAYS)).strftime("%Y/%m/%d")
    purge_old_rows(ws, _cutoff)

    hist = {}   # disp → (外資, 投信, 自營商, 合計)
    for r in ws.get_all_values()[1:]:
        if not r or not r[0] or r[0] == disp:
            continue
        try:
            datetime.strptime(r[0], "%Y/%m/%d")
        except ValueError:
            continue
        r = list(r) + [""] * (5 - len(r))
        hist[r[0]] = tuple(_flow_num(x) for x in r[1:5])
    hist[disp] = (today["外資"], today["投信"], today["自營商"], today["合計"])

    # ★ v11.71 T71（45a）：重抓前一個交易日，修正證交所事後更正的數字
    #   （例：11/13 投信 18:00 為 +82.4 億，之後 BFI82U 更正為 +95.4 億，合計 439.7→452.7 億）
    _prev = max((k for k in hist if k < disp), default=None)
    if _prev:
        time.sleep(1.5)
        _got = fetch_market_institutional(_prev.replace("/", ""))
        if _got:
            _new = (_got["外資"], _got["投信"], _got["自營商"], _got["合計"])
            _old = hist[_prev]
            _chg = [(n, o, v) for n, o, v in zip(("外資", "投信", "自營商", "合計"), _old, _new)
                    if v is not None and (o is None or abs(o - v) >= 0.005)]
            if _chg:
                hist[_prev] = tuple(v if v is not None else o for o, v in zip(_old, _new))
                print(f"  ↻ 大盤法人：前一交易日 {_prev} 已被證交所更正，已改寫："
                      + "、".join(f"{n} {o if o is not None else 'n/a'}→{v}億" for n, o, v in _chg))
            else:
                print(f"  ✓ 大盤法人：前一交易日 {_prev} 重抓核對，數字未變")
        else:
            print(f"  ⚠️ 大盤法人：前一交易日 {_prev} 重抓失敗，沿用原值")

    # 首次累積：往前補抓
    if len(hist) < MARKET_FLOW_MIN_DAYS:   # ★ v11.66 27a：補抓目標 21→31 個交易日
        d = datetime.strptime(date_str, "%Y%m%d")
        filled, tried = 0, 0
        while filled < 10 and tried < MARKET_FLOW_KEEP_DAYS:   # ★ v11.65 T64 與保留期一致
            d -= timedelta(days=1)
            tried += 1
            if not _is_trading_day(d):
                continue
            k = fmt_date(d.strftime("%Y%m%d"))
            if k in hist:
                continue
            time.sleep(2)
            got = fetch_market_institutional(d.strftime("%Y%m%d"))
            if got:
                hist[k] = (got["外資"], got["投信"], got["自營商"], got["合計"])
                filled += 1
        print(f"  ℹ️ 大盤法人：歷史不足 {MARKET_FLOW_MIN_DAYS} 個交易日，本次補抓 {filled} 個（每次最多 10 個，補到 {MARKET_FLOW_MIN_DAYS} 日為止）")

    dates_asc = sorted(hist)
    f_series  = [hist[k][0] for k in dates_asc]
    t_series  = [hist[k][1] for k in dates_asc]

    def _cell(v):
        return "" if v is None else v

    # ★ v11.65 加權指數均線（失敗不影響法人資料，均線欄留空）
    try:
        idx_map = build_index_ma_map(date_str, dates_asc)
    except Exception as e:
        print(f"  ⚠️ 加權指數均線計算失敗（不影響其他欄位）：{e}")
        idx_map = {}
    _blank_idx = ("",) * 9

    # ★ v11.66 台指期夜盤（失敗不影響其他欄位，夜盤欄留空）
    try:
        night_map = build_txf_night_map(date_str, dates_asc)
    except Exception as e:
        print(f"  ⚠️ 台指期夜盤計算失敗（不影響其他欄位）：{e}")
        night_map = {}

    rows = []
    for i, k in enumerate(dates_asc):
        ymd = k.replace("/", "")
        rows.append([k, _cell(hist[k][0]), _cell(hist[k][1]), _cell(hist[k][2]), _cell(hist[k][3]),
                     _flow_streak_label(f_series[:i + 1]), _flow_streak_label(t_series[:i + 1]),
                     MARKET_EVENTS.get(ymd, "")] + list(idx_map.get(k, _blank_idx)[:7])
                    + list(night_map.get(k, ("", "", "", ""))[:3])
                    + list(idx_map.get(k, _blank_idx)[7:9]))
    rows.sort(key=lambda r: r[0], reverse=True)

    if not safe_rewrite(ws, [MARKET_FLOW_HEADERS] + rows, label="大盤法人"):
        return

    _ix = idx_map.get(disp)
    if _ix:
        _c, _m5, _m20, _m60, _p20, _p60, _st, _m240, _p240 = _ix
        print(f"  📏 加權指數均線 {disp}：收盤 {_c:,.2f}｜5日線 {_m5 or 'n/a'}｜"
              f"月線 {_m20 or 'n/a'}（距 {_p20 if _p20 != '' else 'n/a'}%）｜"
              f"季線 {_m60 or 'n/a'}（距 {_p60 if _p60 != '' else 'n/a'}%）｜"
              f"年線 {_m240 or 'n/a'}（距 {_p240 if _p240 != '' else 'n/a'}%）｜{_st or 'n/a'}")

    _nt = night_map.get(disp)
    if _nt:
        def _pt(v):
            return "n/a" if v == "" else f"{v:+,}"
        print(f"  📏 台指期夜盤 {disp}（指前一晚，近月 {_nt[3]}）：夜盤 {_pt(_nt[0])}｜日盤開盤缺口 {_pt(_nt[1])}｜日盤漲跌 {_pt(_nt[2])}（點，皆相對前日日盤收盤）")

    cur = rows[0]
    def _fmt(v):
        return "n/a" if v == "" else f"{v:+,.1f}億"
    print(f"  ✅ 大盤法人 {disp}：外資 {_fmt(cur[1])}（{cur[5] or '—'}）｜投信 {_fmt(cur[2])}（{cur[6] or '—'}）"
          f"｜自營商 {_fmt(cur[3])}｜合計 {_fmt(cur[4])}（共 {len(rows)} 日）")
    if cur[5].startswith("連賣") and cur[6].startswith("連買"):
        print("  🔁 土洋對作：外資連賣、投信連買（內資承接外資賣壓）")

    # 近期事件提示（今天起 7 個日曆天內）
    base = datetime.strptime(date_str, "%Y%m%d")
    upcoming = []
    for ymd, label in sorted(MARKET_EVENTS.items()):
        try:
            ed = datetime.strptime(str(ymd), "%Y%m%d")
        except ValueError:
            continue
        if 0 <= (ed - base).days <= 7:
            upcoming.append(f"{fmt_date(str(ymd))} {label}")
    if upcoming:
        print("  📅 近期事件：" + "；".join(upcoming))


def update_short_history(ss, date_str, current_margin):
    """
    將本次執行中的融券餘額寫入「融券歷史」工作表（每日一批）。
    格式：日期, 代號, 融券餘額(張)
    保留 31 天，超過自動清除。
    只寫 current_margin 中有融券資料的股票（sb > 0）。
    """
    disp = fmt_date(date_str)
    ws   = get_or_create(ss, "融券歷史", 3)

    from datetime import datetime, timedelta
    _cutoff = (datetime.strptime(date_str, "%Y%m%d") - timedelta(days=31)).strftime("%Y/%m/%d")
    purge_old_rows(ws, _cutoff)

    existing = ws.get_all_values()
    headers  = ["日期", "代號", "融券餘額(張)"]
    if not existing:
        existing = [headers]

    # 過濾掉今天已寫入的列（重跑時覆蓋）
    if existing and existing[0] == headers:
        kept = [existing[0]] + [r for r in existing[1:] if not (r and r[0] == disp)]
    else:
        kept = [r for r in existing if not (r and r[0] == disp)]
        kept = [headers] + kept

    new_rows = [
        [disp, code, sb]
        for code, (mb, mc, sb) in current_margin.items()
        if sb > 0
    ]
    new_rows.sort(key=lambda r: r[1])   # 依代號排序

    full = kept + new_rows
    if safe_rewrite(ws, full, label="融券歷史"):
        print(f"  ✅ 融券歷史 寫入 {len(new_rows)} 筆（{disp}）")


# ★ v11.29 融資歷史工作表
def update_margin_history(ss, date_str, current_margin):
    """
    將本次執行中的融資餘額寫入「融資歷史」工作表（每日一批）。
    格式：日期, 代號, 融資餘額(張)
    保留 31 天，超過自動清除。
    只寫 current_margin 中有融資資料的股票（mb > 0）。
    """
    disp = fmt_date(date_str)
    ws   = get_or_create(ss, "融資歷史", 3)

    from datetime import datetime, timedelta
    _cutoff = (datetime.strptime(date_str, "%Y%m%d") - timedelta(days=31)).strftime("%Y/%m/%d")
    purge_old_rows(ws, _cutoff)

    existing = ws.get_all_values()
    headers  = ["日期", "代號", "融資餘額(張)"]
    if not existing:
        existing = [headers]

    # 過濾掉今天已寫入的列（重跑時覆蓋）
    if existing and existing[0] == headers:
        kept = [existing[0]] + [r for r in existing[1:] if not (r and r[0] == disp)]
    else:
        kept = [r for r in existing if not (r and r[0] == disp)]
        kept = [headers] + kept

    new_rows = [
        [disp, code, mb]
        for code, (mb, mc, sb) in current_margin.items()
        if mb > 0
    ]
    new_rows.sort(key=lambda r: r[1])   # 依代號排序

    full = kept + new_rows
    if safe_rewrite(ws, full, label="融資歷史"):
        print(f"  ✅ 融資歷史 寫入 {len(new_rows)} 筆（{disp}）")


def load_margin_history(ss):
    """
    從「融資歷史」工作表讀取近期資料，建立趨勢查表。
    回傳 {code: [(disp, mb), ...]}，按日期升序。
    """
    try:
        ws   = ss.worksheet("融資歷史")
        rows = ws.get_all_values()
    except Exception:
        return {}

    result = {}
    for row in rows[1:]:   # 跳標題
        if len(row) < 3 or not row[1]:
            continue
        d_str, code = row[0].strip(), row[1].strip()
        try:
            mb = int(str(row[2]).replace(",", ""))
        except ValueError:
            continue
        result.setdefault(code, []).append((d_str, mb))

    # 每支股票按日期升序
    for code in result:
        result[code].sort(key=lambda x: x[0])
    return result


# ★ v11.34 大盤警訊 獨立歷史工作表
def update_alert_log(ss, date_str, level, alert_line, margin_codes, ship_codes):
    """
    將當日大盤警訊寫入「警訊」工作表（每日一列，累積保留，方便日後回顧/回測警訊準確度）。
    格式：日期, 等級, 警訊摘要, 融資異常放大股票, 出貨風險紅燈股票
    重跑當日會覆蓋當日那一列。
    """
    disp = fmt_date(date_str)
    ws   = get_or_create(ss, "警訊", 5)

    headers = ["日期", "等級", "警訊摘要", "融資異常放大股票", "出貨風險紅燈股票"]
    existing = ws.get_all_values()
    if not existing:
        existing = [headers]

    margin_str = "、".join(f"{name}({code}) {health:+,}" for code, name, health in margin_codes) or "—"
    ship_str   = "、".join(f"{name}({code})" for code, name in ship_codes) or "—"

    if existing and existing[0] == headers:
        kept = [existing[0]] + [r for r in existing[1:] if not (r and r[0] == disp)]
    else:
        kept = [headers] + [r for r in existing if not (r and r[0] == disp)]

    new_row = [disp, level, alert_line, margin_str, ship_str]
    full = kept + [new_row]
    # ★ v11.36 依日期降序排列（新資料在最上面）
    header_row, body_rows = full[0], full[1:]
    body_rows.sort(key=lambda r: r[0] if r else "", reverse=True)
    full = [header_row] + body_rows

    safe_rewrite(ws, full, label="警訊")

    # 視覺強化：依等級為新寫入的這一列上底色（紅底/黃底，正常則清除底色）
    # ★ v11.36：改降序後不假設固定在第2列，直接找出 disp 對應的實際列號
    row_num = next((i for i, r in enumerate(full, start=1) if r and r[0] == disp), 2)
    color = ALERT_COLOR.get(level)
    try:
        if color:
            ws.format(f"A{row_num}:E{row_num}", {"backgroundColor": color})
        else:
            ws.format(f"A{row_num}:E{row_num}", {"backgroundColor": {"red": 1, "green": 1, "blue": 1}})
    except Exception as e:
        print(f"  ⚠️ 警訊底色設定失敗（不影響資料寫入）：{e}")

    print(f"  ✅ 警訊 寫入完成（{disp} → {level}）")


def calc_margin_trend(margin_hist, code, days=5):
    """
    計算近 days 天融資餘額增減趨勢。
    回傳 (增減張數, 趨勢標記)。
    趨勢標記：「↗ 大增N張」/ 「↗ 增N張」/ 「↘ 大減N張」/ 「↘ 減N張」/ 「➡ 持平」/ 「」（資料不足）
    """
    entries = margin_hist.get(code, [])
    if len(entries) < 2:
        return 0, ""

    # 取最近 days 天
    recent = entries[-days:]
    delta = recent[-1][1] - recent[0][1]   # 最新 - 最舊

    if delta == 0:
        return 0, "➡ 持平"
    elif delta > 0:
        label = f"↗ 大增{delta}張" if delta >= 500 else f"↗ 增{delta}張"
    else:
        label = f"↘ 大減{abs(delta)}張" if abs(delta) >= 500 else f"↘ 減{abs(delta)}張"
    return delta, label


def _prices_with_late_otc(date_str, current_prices, label):
    """
    ★ v13 T81：上櫃行情在 Step 2 抓取失敗、同一次執行稍後（保底／族群補抓）才抓成功時，整份上櫃行情已在
    _OTC_MAP_CACHE，但 current_prices 仍缺上櫃股，「成交量歷史」「收盤價歷史」就只寫約 1,3xx 筆（12/23 實例：
    1,380／1,383 筆，正常日約 5,300～6,600；11/30、12/01 同樣）。這裡回傳「current_prices ＋ 缺的上櫃股」的複本，
    不修改傳入的 current_prices，其他步驟行為不變。正常日 current_prices 已含整份上櫃，併入量為 0、不印訊息、回傳原物件。
    """
    late = _OTC_MAP_CACHE.get(date_str) or {}
    add = {c: v for c, v in late.items() if c not in current_prices}
    if not add:
        return current_prices
    merged = dict(current_prices)
    merged.update(add)
    print(f"  🔧 {label}：併入本次執行稍後補抓成功的上櫃行情 {len(add)} 支（Step 2 當時上櫃抓取失敗）")
    return merged


def update_volume_history(ss, date_str, current_prices):
    """
    ★ v11.31 將本次執行中的個股成交量寫入「成交量歷史」工作表（每日一批）。
    格式：日期, 代號, 成交量(張)
    保留 31 天，超過自動清除。
    只寫 current_prices 中有成交量資料的股票（volume > 0）。
    ★ 涵蓋範圍為 current_prices（買超+賣超共約300檔），
      不受「對照分析」5天過濾規則限制，累積10天後可算完整量比。
    """
    disp = fmt_date(date_str)
    ws   = get_or_create(ss, "成交量歷史", 3)

    from datetime import datetime, timedelta
    _cutoff = (datetime.strptime(date_str, "%Y%m%d") - timedelta(days=31)).strftime("%Y/%m/%d")
    purge_old_rows(ws, _cutoff)

    existing = ws.get_all_values()
    headers  = ["日期", "代號", "成交量(張)"]
    if not existing:
        existing = [headers]

    # 過濾掉今天已寫入的列（重跑時覆蓋）
    if existing and existing[0] == headers:
        kept = [existing[0]] + [r for r in existing[1:] if not (r and r[0] == disp)]
    else:
        kept = [r for r in existing if not (r and r[0] == disp)]
        kept = [headers] + kept

    current_prices = _prices_with_late_otc(date_str, current_prices, "成交量歷史")   # ★ v13 T81
    new_rows = [
        [disp, code, vol]
        for code, (avg, close, vol, chg, vr) in current_prices.items()
        if vol and vol > 0
    ]
    new_rows.sort(key=lambda r: r[1])   # 依代號排序

    full = kept + new_rows
    if safe_rewrite(ws, full, label="成交量歷史"):
        print(f"  ✅ 成交量歷史 寫入 {len(new_rows)} 筆（{disp}）")


def load_volume_history(ss):
    """
    從「成交量歷史」工作表讀取近期資料，建立量比查表。
    回傳 {code: [(disp, vol), ...]}，按日期升序。
    """
    try:
        ws   = ss.worksheet("成交量歷史")
        rows = ws.get_all_values()
    except Exception:
        return {}

    result = {}
    for row in rows[1:]:   # 跳標題
        if len(row) < 3 or not row[1]:
            continue
        d_str, code = row[0].strip(), row[1].strip()
        try:
            vol = int(str(row[2]).replace(",", ""))
        except ValueError:
            continue
        result.setdefault(code, []).append((d_str, vol))

    # 每支股票按日期升序
    for code in result:
        result[code].sort(key=lambda x: x[0])
    return result


def update_price_history(ss, date_str, current_prices):
    """
    ★ v11.39 將本次執行中的個股收盤價寫入「收盤價歷史」工作表（每日一批）。
    格式：日期, 代號, 收盤價
    保留 31 天，超過自動清除。
    只寫 current_prices 中有收盤價資料的股票（close > 0）。
    ★ 涵蓋範圍為 current_prices（買超+賣超共約300檔），跟成交量歷史一致。

    緣起（#29）：舊版 fetch_ma5_batch 解析「每日快照」展示表湊歷史收盤價，
    格式脆弱（依賴「統計截至：」區塊標題），且當天若批次/OTC 抓價失敗，
    快照裡當天資料就是缺的，之後無法補回，逐支補抓命中率因而隨網路狀況浮動。
    改用專用的「收盤價歷史」表後，MA5 批次計算不再依賴快照解析。
    """
    disp = fmt_date(date_str)
    ws   = get_or_create(ss, "收盤價歷史", 3)

    from datetime import datetime, timedelta
    _cutoff = (datetime.strptime(date_str, "%Y%m%d") - timedelta(days=31)).strftime("%Y/%m/%d")
    purge_old_rows(ws, _cutoff)

    existing = ws.get_all_values()
    headers  = ["日期", "代號", "收盤價"]
    if not existing:
        existing = [headers]

    # 過濾掉今天已寫入的列（重跑時覆蓋）
    if existing and existing[0] == headers:
        kept = [existing[0]] + [r for r in existing[1:] if not (r and r[0] == disp)]
    else:
        kept = [r for r in existing if not (r and r[0] == disp)]
        kept = [headers] + kept

    current_prices = _prices_with_late_otc(date_str, current_prices, "收盤價歷史")   # ★ v13 T81
    new_rows = [
        [disp, code, close]
        for code, (avg, close, vol, chg, vr) in current_prices.items()
        if close and close > 0
    ]
    new_rows.sort(key=lambda r: r[1])   # 依代號排序

    full = kept + new_rows
    if safe_rewrite(ws, full, label="收盤價歷史"):
        print(f"  ✅ 收盤價歷史 寫入 {len(new_rows)} 筆（{disp}）")


def load_price_history(ss):
    """
    從「收盤價歷史」工作表讀取近期資料，建立 MA5 批次查表。
    回傳 {code: [(disp, close), ...]}，按日期升序。
    """
    try:
        ws   = ss.worksheet("收盤價歷史")
        rows = ws.get_all_values()
    except Exception:
        return {}

    result = {}
    for row in rows[1:]:   # 跳標題
        if len(row) < 3 or not row[1]:
            continue
        d_str, code = row[0].strip(), row[1].strip()
        try:
            close = float(str(row[2]).replace(",", ""))
        except ValueError:
            continue
        result.setdefault(code, []).append((d_str, close))

    # 每支股票按日期升序
    for code in result:
        result[code].sort(key=lambda x: x[0])
    return result


def calc_volume_ratio_from_history(volume_hist, code, today_vol, disp, days=10):
    """
    ★ v11.31 用「成交量歷史」計算量比：今日成交量 ÷ 近N天平均成交量。
    取「今日之前」的資料（排除今日自己，避免重跑時把今日算進平均），
    資料不足 N 天時就用現有天數平均（1~9天皆可，越多天越準）。
    完全沒有歷史（新股票第一次出現）或今日成交量為0時回傳 None，
    交由呼叫端 fallback（沿用逐支補抓當下算出的即時量比，若有的話）。
    """
    if not today_vol or today_vol <= 0:
        return None
    entries = [(d, v) for d, v in volume_hist.get(code, []) if d != disp and v > 0]
    if not entries:
        return None
    recent  = entries[-days:]
    avg_vol = sum(v for _, v in recent) / len(recent)
    return round(today_vol / avg_vol, 2) if avg_vol > 0 else None


def load_short_history(ss, date_str):
    """
    從「融券歷史」工作表讀取近期資料，建立趨勢查表。
    回傳 {code: [(disp, sb), ...]}，按日期升序。
    """
    try:
        ws   = ss.worksheet("融券歷史")
        rows = ws.get_all_values()
    except Exception:
        return {}

    result = {}
    for row in rows[1:]:   # 跳標題
        if len(row) < 3 or not row[1]:
            continue
        d_str, code = row[0].strip(), row[1].strip()
        try:
            sb = int(str(row[2]).replace(",", ""))
        except ValueError:
            continue
        result.setdefault(code, []).append((d_str, sb))

    # 每支股票按日期升序
    for code in result:
        result[code].sort(key=lambda x: x[0])
    return result


def calc_short_trend(short_hist, code):
    """
    計算融券連增/連減天數。
    回傳 (連增天數, 連減天數, 趨勢標記)。
    趨勢標記：「↗ 連增N天」/ 「↘ 連減N天」/ 「➡ 持平」/ 「」（資料不足）
    """
    entries = short_hist.get(code, [])
    if len(entries) < 2:
        return 0, 0, ""

    # 從最新往回看
    vals = [sb for _, sb in entries]
    up_count   = 0
    down_count = 0

    # 連增：從最後一天往前，每天都比前一天多
    for i in range(len(vals) - 1, 0, -1):
        if vals[i] > vals[i - 1]:
            up_count += 1
        else:
            break

    # 連減：從最後一天往前，每天都比前一天少
    if up_count == 0:
        for i in range(len(vals) - 1, 0, -1):
            if vals[i] < vals[i - 1]:
                down_count += 1
            else:
                break

    if up_count >= 2:
        label = f"↗ 連增{up_count}天"
    elif down_count >= 2:
        label = f"↘ 連減{down_count}天"
    elif up_count == 1:
        label = "↗ 增"
    elif down_count == 1:
        label = "↘ 減"
    else:
        label = "➡ 持平"

    return up_count, down_count, label


# ═══════════════════════════════════════════════
# 分析工具
# ═══════════════════════════════════════════════

def weighted_avg(entries):
    """純買超加權均價（向下相容，不含賣超扣減）"""
    total_net  = sum(e[1] for e in entries if e[2] > 0)
    total_cost = sum(e[1] * e[2] for e in entries if e[2] > 0)
    return round(total_cost / total_net, 2) if total_net > 0 else 0.0

def calc_position_fifo(buy_entries, sell_entries):
    """
    以價格升序 FIFO 扣減賣超，計算剩餘持倉加權均價。
    - buy_entries : [(date, net張數, avg_price), ...]
    - sell_entries: [(date, net張數), ...]
    - 優先扣掉成本最低的買入批次（模擬實際出場行為）
    - avg_price = 0 的 entry：張數仍參與扣減，但不列入成本計算
    回傳 (remaining_lots, weighted_avg_price)
    """
    # 按價格升序建立 queue，price=0 排最後（先扣有價格的低價部位）
    queue = sorted(
        [[net, price] for _, net, price in buy_entries if net > 0],
        key=lambda x: (x[1] == 0, x[1])   # price=0 排最後
    )

    total_sell = sum(net for _, net in sell_entries)
    remaining_sell = total_sell
    while remaining_sell > 0 and queue:
        if queue[0][0] <= remaining_sell:
            remaining_sell -= queue[0][0]
            queue.pop(0)
        else:
            queue[0][0] -= remaining_sell
            remaining_sell = 0

    # 剩餘持倉（排除 price=0 的部位只算張數，不算入成本）
    remaining_lots = sum(q[0] for q in queue)
    priced         = [(q[0], q[1]) for q in queue if q[1] > 0]
    total_cost     = sum(lots * price for lots, price in priced)
    total_priced   = sum(lots for lots, _ in priced)
    w_avg = round(total_cost / total_priced, 2) if total_priced > 0 else 0.0
    return remaining_lots, w_avg

def unique_days(entries):
    return len(set(e[0] for e in entries))

def calc_risk(current_price, w_avg):
    if current_price <= 0 or w_avg <= 0:
        return "", ""
    pct = (current_price - w_avg) / w_avg
    pct_str = f"{pct*100:.1f}%"
    if pct < RISK_LOW:
        return pct_str, "🟢 低"
    elif pct < RISK_MID:
        return pct_str, "🟡 中"
    else:
        return pct_str, "🔴 高"

def calc_trend(entries, n=3):
    sorted_entries = sorted(entries, key=lambda e: e[0], reverse=True)
    recent = [e[1] for e in sorted_entries[:n]]
    if len(recent) < 2:
        return "-"
    if all(recent[i] >= recent[i+1] for i in range(len(recent)-1)):
        return "📈 遞增中"
    elif all(recent[i] <= recent[i+1] for i in range(len(recent)-1)):
        return "📉 遞減中"
    else:
        return "➡️ 持平"

def calc_signal(code, buy_entries, sell_hist, disp,
                f_entries=None, t_entries=None, d_entries=None,
                all_dates=None, net_by_date=None):
    """
    訊號判斷（v11.1）：
    第一層：今日買賣狀態
      🔴 今日賣超   — 三法人合計今日為賣超
      🔥 大量買超   — 今日買超 ≥ 近3日平均 × 1.5（且近3日有資料）
      ✅ 持續買入   — 今日有買超，量正常
      ⚠️ 已停止買入 — 歷史有買超但今日未出現

    第二層：各法人今日狀態（附加在後）
      外資/投信/自營商各自顯示：
        🟢 今日買超  🔴 今日賣超  ⚪ 未出現
    """
    sells   = sell_hist.get(code, {})
    f_sells = sells.get("f", []) if isinstance(sells, dict) else sells
    t_sells = sells.get("t", []) if isinstance(sells, dict) else []
    d_sells = sells.get("d", []) if isinstance(sells, dict) else []

    f_entries = f_entries or []
    t_entries = t_entries or []
    d_entries = d_entries or []

    # ── 第一層：今日整體狀態 ──
    today_f_buy  = sum(e[1] for e in f_entries if e[0] == disp)
    today_t_buy  = sum(e[1] for e in t_entries if e[0] == disp)
    today_d_buy  = sum(e[1] for e in d_entries if e[0] == disp)
    today_f_sell = sum(e[1] for e in f_sells   if e[0] == disp)
    today_t_sell = sum(e[1] for e in t_sells   if e[0] == disp)
    today_d_sell = sum(e[1] for e in d_sells   if e[0] == disp)
    today_net    = today_f_buy + today_t_buy + today_d_buy \
                 - today_f_sell - today_t_sell - today_d_sell

    buy_dates = sorted(set(e[0] for e in buy_entries), reverse=True)
    active_today = buy_dates and buy_dates[0] == disp

    if today_net < 0:
        main_signal = "🔴 今日賣超"
    elif not active_today:
        main_signal = "⚠️ 已停止買入"
    else:
        # 大量判斷：今日買超 ≥ 近3日均量 × 1.5
        if all_dates and net_by_date and today_net > 0:
            daily_net = net_by_date.get(code, {})
            # 找今天以前的最近3個交易日（只計買超 > 0 的天）
            past_dates = [d for d in reversed(all_dates) if d < disp][:LARGE_BUY_DAYS]
            past_nets  = [max(daily_net.get(d, 0), 0) for d in past_dates]
            if past_nets and sum(past_nets) > 0:
                avg_n = sum(past_nets) / len(past_nets)
                main_signal = "🔥 大量買超" if today_net >= avg_n * LARGE_BUY_RATIO else "✅ 持續買入"
            else:
                main_signal = "✅ 持續買入"
        else:
            main_signal = "✅ 持續買入"

    # ── 第二層：各法人今日標記 ──
    def inst_label(buy_today, sell_today):
        if buy_today > 0 and sell_today == 0:
            return "🟢"
        if sell_today > 0 and buy_today == 0:
            return "🔴"
        if buy_today > 0 and sell_today > 0:
            return "🟡"   # 同日既買又賣（少見）
        return "⚪"

    f_lbl = inst_label(today_f_buy, today_f_sell)
    t_lbl = inst_label(today_t_buy, today_t_sell)
    d_lbl = inst_label(today_d_buy, today_d_sell)

    inst_part = f"外{f_lbl}投{t_lbl}自{d_lbl}"
    return f"{main_signal} {inst_part}"

def is_etf_code(code):
    """
    ETF 判斷：
    1. 代號含字母（如 00631L、00403A）
    2. 純數字但以 '00' 開頭（如 00891、009819、00919）
    """
    s = str(code).strip()
    if any(c.isalpha() for c in s):
        return True
    if s.startswith("00"):
        return True
    return False

def calc_chip_concentration(total_net_lots, volume_lots, code=""):
    if is_etf_code(code):
        return "", ""   # ETF 單位不同，不計算
    if volume_lots <= 0 or total_net_lots <= 0:
        return "", ""
    pct = total_net_lots / volume_lots
    pct_str = f"{pct*100:.1f}%"
    if pct >= CHIP_HIGH:
        return pct_str, "🔵 高度集中"
    elif pct >= CHIP_MID:
        return pct_str, "🟦 中度集中"
    else:
        return pct_str, "⬜ 偏低"

def calc_trust_label(t_consec):
    if t_consec >= TRUST_FIRE:
        return f"🔥 連續{t_consec}天"
    elif t_consec >= TRUST_STAR:
        return f"⭐ 連續{t_consec}天"
    elif t_consec > 0:
        return f"{t_consec}天"
    return ""

def calc_margin_health(margin_change, total_net_lots):
    if margin_change == 0 and total_net_lots == 0:
        return ""
    if total_net_lots > 0 and margin_change <= 0:
        return "✅ 籌碼乾淨"
    elif total_net_lots > 0 and 0 < margin_change < MARGIN_WARN:
        return "🟡 小幅跟進"
    elif total_net_lots > 0 and margin_change >= MARGIN_WARN:
        return "⚠️ 散戶大量跟進"
    elif total_net_lots <= 0 and margin_change > 0:
        return "🔴 法人不買散戶買"
    return ""


# ═══════════════════════════════════════════════
# ★ v11.34 大盤警訊彙總
# ═══════════════════════════════════════════════

def _extract_futures_delta(futures_line):
    """
    從 futures_line（例如「外資大台指淨部位：🔴🔴🔴🔴 -2,544 口　較前日 🔴 -1,298」）
    擷取「較前日」後面的數值。找不到就回傳 None。
    無論是本次現抓、或從快取字串讀回，都能用同一套邏輯解析，不需另外傳原始數字。
    """
    if not futures_line:
        return None
    m = re.search(r"較前日[^\-\+\d]*([-+]?[\d,]+)", futures_line)
    if not m:
        return None
    try:
        return int(m.group(1).replace(",", "").replace("+", ""))
    except ValueError:
        return None


def calc_market_alert(all_rows, futures_line, index_pct=None, inst_total=None):
    """
    彙總三項訊號，判斷當日大盤警戒等級。
    all_rows: build_row 產出的原始列（尚未經過 update_recommendation 的評分過濾）
      出貨風險 = 🟢 低 / 🟡 中 / 🔴 高
      這裡的「融資健康度異常放大」實際讀的是「融資增減(張)」這個原始數字（ANALYSIS_IDX["融資增減(張)"]），
      不是 calc_margin_health() 算出來的 ✅/🟡/⚠️/🔴 文字標籤（那個沒辦法拿來跟 ALERT_MARGIN_HEALTH_ABS
      這種數字門檻比大小）。★ v11.46 改用具名 index 讀取，行為與改之前完全相同，只是把
      原本寫死的 row[28]（正好對到「融資增減(張)」）換成 ANALYSIS_IDX["融資增減(張)"]，
      避免以後改 ANALYSIS_HEADERS 順序時又對錯欄位。
    futures_line: 外資期貨燈號文字（含「較前日 ±N」）
    index_pct: ★ v11.72 T73 加權指數當日漲跌幅（%，float）；None＝取不到，略過此項
    inst_total: ★ v11.72 T73 三大法人合計買賣超（億，float）；None＝取不到，略過此項

    回傳 (level, alert_line, margin_codes, ship_codes)
      level: "red" / "yellow" / "green"
      margin_codes: [(代號, 名稱, 融資增減張數), ...] 融資異常增減的股票（先增加後減少，含正負號；v11.65 起只有增加者計分）
      ship_codes:   [(代號, 名稱), ...] 出貨風險🔴高 的股票
    """
    level = "green"
    reasons = []

    # 0. ★ v11.72 T73：大盤單日跌幅（只看下跌；漲幅不計）。依據：11/16 加權 −6.03%（史上第二大跌點）、
    #    三大法人合計 −1,140.5 億，警訊卻只有 🟡。近 9 個交易日分布：≤−3% 共 3 天、≤−5% 僅 11/16。
    if index_pct is not None:
        if index_pct <= ALERT_INDEX_DROP_RED:
            level = "red"
            reasons.append(f"大盤單日 {index_pct:+.2f}%")
        elif index_pct <= ALERT_INDEX_DROP_YELLOW:
            level = "yellow" if level != "red" else level
            reasons.append(f"大盤單日 {index_pct:+.2f}%")

    # 0b. ★ v11.72 T73：三大法人合計賣超。門檻 −1,000 億只升 🟡（近 9 個交易日 4 天觸發，
    #     −800 億會 5/9 天觸發，過敏）；預設不單獨升 🔴（ALERT_INST_SELL_RED=None）
    if inst_total is not None:
        if ALERT_INST_SELL_RED is not None and inst_total <= ALERT_INST_SELL_RED:
            level = "red"
            reasons.append(f"三大法人合計 {inst_total:+,.1f} 億")
        elif inst_total <= ALERT_INST_SELL_YELLOW:
            level = "yellow" if level != "red" else level
            reasons.append(f"三大法人合計 {inst_total:+,.1f} 億")

    # 1. 外資期貨單日變化
    delta = _extract_futures_delta(futures_line)
    if delta is not None:
        abs_delta = abs(delta)
        direction = "轉多" if delta > 0 else "轉空"
        if abs_delta >= ALERT_FUTURES_DELTA_RED:
            level = "red"
            reasons.append(f"外資期貨單日{direction} {abs_delta:,} 口")
        elif abs_delta >= ALERT_FUTURES_DELTA_YELLOW:
            level = "yellow" if level != "red" else level
            reasons.append(f"外資期貨單日變動 {abs_delta:,} 口")

    # 2. 融資增減(張) 異常放大
    # ★ v11.65 T65：增、減分開計。只有「增加」（槓桿累積）計入警戒等級；
    #   「大減」（斷頭/減肥＝去槓桿）只在警訊文字註記、不計分。
    #   緣起：11/6 資料重算，「異常放大」36 檔中 33 檔是減少，過去等同判為風險並不合理
    margin_up, margin_down = [], []
    # ★ v11.67 T43（30a）：槓桿／反向 ETF 的融資增減不代表個股槓桿（如 00685L +32,643、00632R −48,662），
    #   預設排除 ETF（is_etf_code）；門檻依「融資歷史」16 個全樣本日重估（不含 ETF：增加檔數中位 4.5、P90 8）
    for row in all_rows:
        if ALERT_MARGIN_EXCLUDE_ETF and is_etf_code(_ana_cell(row, "代號")):
            continue
        _mc_raw = _ana_cell(row, "融資增減(張)")
        try:
            health = int(_mc_raw) if str(_mc_raw).strip().lstrip("-").isdigit() else 0
        except (ValueError, TypeError):
            health = 0
        if health >= ALERT_MARGIN_HEALTH_ABS:
            margin_up.append((_ana_cell(row, "代號"), _ana_cell(row, "股票名稱"), health))
        elif health <= -ALERT_MARGIN_HEALTH_ABS:
            margin_down.append((_ana_cell(row, "代號"), _ana_cell(row, "股票名稱"), health))
    margin_codes = margin_up + margin_down      # 給「警訊」工作表：含正負號，可看出增減
    n_margin = len(margin_up)
    if n_margin >= ALERT_MARGIN_COUNT_RED:
        level = "red"
        reasons.append(f"融資異常放大 {n_margin} 檔（增加）")
    elif n_margin >= ALERT_MARGIN_COUNT_YELLOW:
        level = "yellow" if level != "red" else level
        reasons.append(f"融資異常放大 {n_margin} 檔（增加）")
    if len(margin_down) >= ALERT_MARGIN_COUNT_YELLOW:
        reasons.append(f"融資大減 {len(margin_down)} 檔（去槓桿，不計分）")

    # 3. 出貨風險🔴高 檔數
    ship_codes = [(_ana_cell(row, "代號"), _ana_cell(row, "股票名稱")) for row in all_rows
                  if _ana_cell(row, "出貨風險") == "🔴 高"]
    n_ship = len(ship_codes)
    if n_ship >= ALERT_SHIP_RISK_COUNT_RED:
        level = "red"
        reasons.append(f"出貨風險紅燈 {n_ship} 檔")
    elif n_ship >= ALERT_SHIP_RISK_COUNT_YELLOW:
        level = "yellow" if level != "red" else level
        reasons.append(f"出貨風險紅燈 {n_ship} 檔")

    emoji = {"red": "🔴", "yellow": "🟡", "green": "🟢"}[level]
    label = {"red": "高風險", "yellow": "觀察", "green": "正常"}[level]
    if reasons:
        alert_line = f"⚠️ 大盤警訊：{emoji} {label}　" + "、".join(reasons)
    else:
        alert_line = f"⚠️ 大盤警訊：{emoji} {label}"

    return level, alert_line, margin_codes, ship_codes


# ═══════════════════════════════════════════════
# Google Sheets 工具
# ═══════════════════════════════════════════════

def connect_sheets():
    creds = Credentials.from_service_account_file(
        CREDENTIALS_FILE,
        scopes=["https://www.googleapis.com/auth/spreadsheets",
                "https://www.googleapis.com/auth/drive"]
    )
    return gspread.authorize(creds).open_by_key(SPREADSHEET_ID)

def get_or_create(ss, name, cols=15):
    try: return ss.worksheet(name)
    except: return ss.add_worksheet(title=name, rows=300, cols=cols)

def safe_rewrite(ws, values, label=None, max_retries=5, base_wait=20):
    """
    ★ v11.51 新增：「整表清空再寫回」的安全版本，取代散落各處的
        ws.clear(); ws.update(range_name="A1", values=full)
    寫法。

    緣起（本次事故根因）：舊寫法若在 clear() 成功、update() 尚未成功前
    卡到 429，外層 write_with_retry() 會整個業務函式重跑——但重跑時
    會重新從 Sheets 讀「既有資料」，這時讀到的已經是被 clear() 清空的
    空表，等於把清空前的舊資料（例如「推薦歷史」的長期累積）永久覆蓋掉。

    這裡改成：重試只針對「清空 + 寫回」這一組動作本身，並且完全不重新
    讀取 Sheets——固定沿用呼叫端已經在記憶體裡組好、包含「舊+新」完整
    內容的 values，反覆嘗試寫回，直到成功或用盡重試次數。因此即使中途
    連續撞到 429，最多只是「這次跑比較久」，資料本身不會消失。

    - ws: 目標工作表
    - values: 要整表寫回的完整內容（含標題列），呼叫端必須先在記憶體算好
    - label: 只用於印訊息（預設用 ws.title）
    - 回傳 True/False；若最終仍失敗會印出明確警告並回傳 False（不拋例外，
      讓外層自行決定要不要中止，但不會再誤刪資料——因為 values 是同一份）
    """
    label = label or ws.title
    for attempt in range(1, max_retries + 1):
        try:
            ws.clear()
            if ws.row_count < len(values) + 10:
                ws.add_rows(len(values) + 10 - ws.row_count)
            # ★ v11.65 欄數也要夠：「大盤法人」由 8 欄擴為 15 欄，舊工作表欄數不足會被 Sheets 拒絕（exceeds grid limits）
            _need_cols = max((len(r) for r in values), default=0)
            if _need_cols and ws.col_count < _need_cols:
                ws.add_cols(_need_cols - ws.col_count)
            ws.update(range_name="A1", values=values)
            return True
        except Exception as e:
            err = str(e)
            if "429" in err and attempt < max_retries:
                wait = base_wait * attempt
                print(f"  ⏳ {label}：429 Quota，{wait} 秒後重試寫回"
                      f"（沿用同一份資料重試，不重新讀取 Sheets，避免資料遺失）"
                      f"...（{attempt}/{max_retries}）")
                time.sleep(wait)
            else:
                print(f"  ❌ {label} 寫入最終失敗：{e}"
                      f"\n     ⚠️ 工作表可能已被清空但尚未寫回，請儘快重新執行本程式，"
                      f"或到 Google Sheets「檔案 → 版本記錄」復原。")
                return False
    return False


def purge_old_rows(ws, cutoff_date_str, date_col=0, header_rows=1):
    """
    清除工作表中日期超過保留期限的列。
    - cutoff_date_str: 截止日期字串，格式 YYYY/MM/DD，早於此日期的列會被刪除
    - date_col: 日期欄位的索引（預設0，即A欄）
    - header_rows: 要保留的標題列數（預設1）
    只處理格式為 YYYY/MM/DD 的日期欄位，分隔線列（空列或標記列）一律保留。
    回傳刪除筆數。
    """
    from datetime import datetime
    try:
        cutoff = datetime.strptime(cutoff_date_str, "%Y/%m/%d")
    except ValueError:
        return 0

    all_rows = ws.get_all_values()
    if not all_rows:
        return 0

    kept = all_rows[:header_rows]
    removed = 0
    for row in all_rows[header_rows:]:
        date_val = row[date_col].strip() if len(row) > date_col else ""
        # 嘗試解析日期，無法解析（分隔線/標記列）一律保留
        try:
            row_date = datetime.strptime(date_val, "%Y/%m/%d")
            if row_date < cutoff:
                removed += 1
                continue
        except ValueError:
            pass  # 非日期列，保留
        kept.append(row)

    if removed > 0:
        if safe_rewrite(ws, kept, label=f"{ws.title}（清除舊資料）"):
            print(f"  🗑️  {ws.title}：清除 {removed} 筆超過1個月的舊資料")
    return removed

def prepend_block(ws, new_block, disp, date_marker_prefix, sep_cols):
    """
    ★ v10.8 batch 寫入：
    舊邏輯：delete_rows → get_all_values → clear → add_rows → update（4~5次呼叫）
    新邏輯：get_all_values → Python切片過濾 → clear → update（2次呼叫，add_rows 只在必要時）
    """
    existing = ws.get_all_values()
    # 今天已有資料 → 在 Python 裡直接切掉，不用 delete_rows
    if existing and existing[0] and existing[0][0].startswith(f"{date_marker_prefix}{disp}"):
        end_row = len(existing)
        for i in range(1, len(existing)):
            cell = existing[i][0] if existing[i] else ""
            if cell.startswith(date_marker_prefix) and disp not in cell:
                end_row = i
                break
            if cell.startswith("─") and disp in (existing[i][1] if len(existing[i]) > 1 else ""):
                end_row = i + 1
                break
        existing = existing[end_row:]   # ★ Python 切片，不打 API

    if existing and any(any(c for c in row) for row in existing):
        sep       = [["─" * 20, f"以上為 {disp}"] + [""] * (sep_cols - 2)]
        full_data = new_block + sep + existing
    else:
        full_data = new_block

    safe_rewrite(ws, full_data, label=ws.title)


def _unmerge_all_before_write(ws, n_cols, max_retries=3):
    """
    ★ v11.61 寫入「明日關注」之前，先解除整張表的所有合併儲存格。
    根因：prepend_block() 是先 safe_rewrite 寫入新資料、之後 _apply_banner_merges() 才解除舊合併。
    此表每天 prepend、列位置會位移，上一次合併的橫幅列（A:Y 整列）會留在「舊的列號」上；
    新資料寫入時若剛好落在那些列，Sheets 會把合併範圍內非左上角的值丟掉，之後才解除合併也回不來
    （症狀：排名 2~4 整列只剩 A 欄的排名數字，見 2026/10/13 v2 候選與 10/14 主榜）。
    解除失敗（例如 429）會重試；仍失敗只印警示、不中斷執行（維持舊行為）。
    回傳 True＝已解除；False＝未解除。
    """
    col_letter_end = chr(ord("A") + n_cols - 1)
    last_err = None
    for attempt in range(1, max_retries + 1):
        try:
            ws.unmerge_cells(f"A1:{col_letter_end}{ws.row_count}")
            return True
        except Exception as e:
            last_err = e
            if attempt < max_retries:
                print(f"  ⚠️ 寫入前解除合併失敗（{attempt}/{max_retries}），5 秒後重試：{e}")
                time.sleep(5)
    print(f"  ❌ 寫入前解除合併失敗（已重試 {max_retries} 次）：{last_err}")
    print("     ⚠️ 舊合併可能吃掉這次新寫入的列（排名 2~4 空白），請檢查「明日關注」，必要時手動取消合併後重跑選單 3")
    return False


def _apply_banner_merges(ws, n_cols, max_merge_days=2):
    """
    ★ v11.39 手機版寬度有限，「資料日期」「外資大台指淨部位」「⚠️ 大盤警訊：」
    這幾條橫幅列的文字目前只塞在 A 欄，右側被截斷看不到完整內容。
    改為把這幾列的儲存格合併成一整列（A:{n_cols}），文字才能完整顯示、自動換行。
    因為此表用 prepend 方式每天把舊資料往下推，列位置每天都會位移，
    所以跟 _apply_alert_colors 一樣，每次寫入後都要重新掃描全表：
      1. 先解除目前範圍內所有舊合併（避免殘留在錯位的列上）
      2. 重新比對目前內容，只合併「現在」符合橫幅格式的列

    ★ v11.49 修正兩個問題（使用者回報：明日關注表格排名2~4整列看起來空白，
      實際是被殘留的舊合併儲存格吃掉，只有沒被舊合併涵蓋到的欄位還看得到值）：
    1. 「解除舊合併」若失敗（例如 429），過去仍會繼續往下嘗試合併「現在」的橫幅列，
       但殘留的舊合併範圍還卡在原本（錯位的）列位置上，這次新寫入的資料剛好位移到
       那個殘留範圍時就會被合併吃掉、顯示空白（資料其實有寫入，只是被合併蓋住）。
       改成：解除失敗就直接跳過本次重新合併，並印出明顯警示，避免疊加在殘留合併上。
    2. 只合併「最近 max_merge_days 天」的橫幅列，更舊的歷史區塊不合併
       （減少每次全表重算/合併的 API 呼叫量，連帶降低觸發 429 的機率）。
    """
    try:
        rows = ws.get_all_values()
    except Exception as e:
        print(f"  ⚠️ 讀取列失敗，略過橫幅合併：{e}")
        return
    if not rows:
        return

    col_letter_end = chr(ord("A") + n_cols - 1)
    last_row = len(rows)

    try:
        ws.unmerge_cells(f"A1:{col_letter_end}{last_row}")
    except Exception as e:
        print(f"  ❌ 解除舊合併失敗，本次跳過重新合併（避免新資料位移到殘留合併範圍上而顯示空白）：{e}")
        print(f"     ⚠️ 請人工檢查「明日關注」工作表是否有殘留的合併儲存格！")
        return

    # ★ v11.49 只合併最近 max_merge_days 天：找第 (max_merge_days+1) 個「資料日期：」列，
    #   在它之前（不含）的範圍才合併，更舊的區塊維持不合併
    date_row_indices = [
        i for i, row in enumerate(rows, start=1)
        if row and str(row[0]).startswith("資料日期：")
    ]
    if len(date_row_indices) > max_merge_days:
        merge_limit_row = date_row_indices[max_merge_days] - 1
    else:
        merge_limit_row = last_row

    banner_prefixes = ("資料日期：", "外資大台指淨部位：", "⚠️ 大盤警訊：")
    merges = [
        {"range": f"A{i}:{col_letter_end}{i}"}
        for i, row in enumerate(rows, start=1)
        if i <= merge_limit_row and row and str(row[0]).startswith(banner_prefixes)
    ]
    if not merges:
        return
    try:
        ws.batch_merge(merges)
        print(f"  ✅ 橫幅列合併 {len(merges)} 列（僅最近 {max_merge_days} 天）")
    except Exception as e:
        print(f"  ⚠️ 橫幅合併失敗（不影響資料）：{e}")


# ★ v11.34 為「明日關注」表中所有「⚠️ 大盤警訊：」列上色。
# 因為此表用 prepend 方式每天把舊資料往下推，儲存格底色不會跟著內容移動，
# 所以每次寫入後都要重新掃描全表、依當時內容重新上色（等於每次都是重畫，而不是只畫最上面新增的那一列）。
# ★ v11.47 只有「最新一筆」（掃描到的第一筆，因為 prepend 最新永遠在最上面）依等級上色，
# 其餘歷史列一律清成白底 —— 避免每天新增一筆警訊列、底色跟著越堆越多，整張表越來越花。
# ★ v11.48 修正遺漏：舊版只掃描「⚠️ 大盤警訊：」開頭列，「外資大台指淨部位：」這一列
#   從未被納入清白範圍，若曾經沾到底色（例如舊版邏輯或格式殘留）就永遠不會被自動清掉，
#   導致舊資料區塊看起來「多一列底色」（見使用者回報截圖：08/25 那組外資部位列殘留粉紅底）。
#   這裡一併掃描「外資大台指淨部位：」列，一律強制清白（此列本身不代表警訊等級，不應上色）。
def _apply_alert_colors(ws, n_cols):
    try:
        rows = ws.get_all_values()
    except Exception as e:
        print(f"  ⚠️ 讀取警訊列失敗，略過底色更新：{e}")
        return

    col_letter_end = chr(ord("A") + n_cols - 1)
    white = {"red": 1, "green": 1, "blue": 1}
    found_latest = False   # ★ v11.47 只有掃到的第一筆（最新）才上色，其餘清白底
    # ★ v11.50 改用 batch_format 一次送出所有底色設定，避免逐列個別呼叫 ws.format()
    #   （舊版每列各打一次 Sheets API，明日關注表常有數十列警訊，
    #    幾十次連續 write 極易撞上 Sheets 每分鐘寫入配額，觸發 429，
    #    進而波及同一輪後續要寫入的其他工作表，如「推薦成效」）
    formats = []

    for i, row in enumerate(rows, start=1):
        cell = row[0] if row else ""
        if cell.startswith("外資大台指淨部位："):
            # ★ v11.48 這一列永遠不該帶警訊底色，一律強制清白
            formats.append({"range": f"A{i}:{col_letter_end}{i}", "format": {"backgroundColor": white}})
            continue
        if not cell.startswith("⚠️ 大盤警訊："):
            continue
        if not found_latest:
            if "🔴" in cell:
                level = "red"
            elif "🟡" in cell:
                level = "yellow"
            else:
                level = "green"
            color = ALERT_COLOR.get(level) or white
            found_latest = True
        else:
            color = white   # ★ v11.47 歷史舊警訊列一律清除底色
        formats.append({"range": f"A{i}:{col_letter_end}{i}", "format": {"backgroundColor": color}})

    if not formats:
        return

    try:
        ws.batch_format(formats)   # 單次 API 呼叫送出全部 range，取代原本逐列的迴圈
    except Exception as e:
        print(f"  ⚠️ 底色批次設定失敗（不影響資料寫入）：{e}")


# ═══════════════════════════════════════════════
# 更新各工作表
# ═══════════════════════════════════════════════

def update_buy_sheet(ss, date_str, foreign, trust, dealer):
    ws   = get_or_create(ss, "今日買超排行", 10)
    disp = fmt_date(date_str)
    hdrs = ["名次","代號","股票名稱","買進(張)","賣出(張)","買超(張)",
            "當日均價(元)","收盤價(元)","成交量(張)","籌碼集中度"]
    block = [[f"資料日期：{disp}"] + [""]*9]
    for label, data in [("外資及陸資買超前五十名", foreign),
                        ("投信買超前五十名",       trust),
                        ("自營商買超前五十名",     dealer)]:
        block += [[f"【{label}】"]+[""]*9, hdrs]
        for i, r in enumerate(data):
            vol = r.get("volume", 0)
            chip_pct, chip_lbl = calc_chip_concentration(r["net"], vol, r["code"])
            chip_str = f"{chip_pct} {chip_lbl}".strip() if chip_pct else ""
            block.append([i+1, r["code"], r["name"], r["buy"], r["sell"],
                          r["net"], r["avg_price"] or "", r.get("close") or "",
                          vol or "", chip_str])
        block += [[""]*10]
    prepend_block(ws, block, disp, "資料日期：", 10)
    print("  ✅ 今日買超排行 更新完成")


def update_sell_sheet(ss, date_str, f_sell, t_sell, d_sell):
    ws   = get_or_create(ss, "今日賣超排行", 8)
    disp = fmt_date(date_str)
    hdrs = ["名次","代號","股票名稱","買進(張)","賣出(張)","賣超(張)","當日均價(元)","收盤價(元)"]
    block = [[f"資料日期：{disp}"] + [""]*7]
    for label, data in [("外資及陸資賣超前五十名", f_sell),
                        ("投信賣超前五十名",       t_sell),
                        ("自營商賣超前五十名",     d_sell)]:
        block += [[f"【{label}】"]+[""]*7, hdrs]
        for i, r in enumerate(data):
            block.append([i+1, r["code"], r["name"], r["buy"], r["sell"],
                          abs(r["net"]), r["avg_price"] or "", r.get("close") or ""])
        block += [[""]*8]
    prepend_block(ws, block, disp, "資料日期：", 8)
    print("  ✅ 今日賣超排行 更新完成")


def append_history(ss, date_str, foreign, trust, dealer, f_sell, t_sell, d_sell):
    """
    ★ v10.8 batch 寫入：
    避免逐行 delete_rows（300次寫入），改為讀出→過濾今天→整批寫回，
    只用 2 次 API 呼叫（clear + update）。
    """
    ws   = get_or_create(ss, "歷史紀錄", 10)
    disp = fmt_date(date_str)
    headers = ["日期","名次","代號","股票名稱","法人類別","張數",
               "當日均價(元)","買/賣","成交量(張)","籌碼集中度"]

    # 清除超過1個月的舊資料
    from datetime import datetime, timedelta
    _cutoff = (datetime.strptime(date_str, "%Y%m%d") - timedelta(days=31)).strftime("%Y/%m/%d")
    purge_old_rows(ws, _cutoff)

    existing = ws.get_all_values()
    if not existing:
        existing = [headers]

    # 如果第一列是標題，保留；過濾掉今天已有的資料
    if existing and existing[0] == headers:
        kept = [existing[0]] + [r for r in existing[1:] if not (r and r[0] == disp)]
    else:
        kept = [r for r in existing if not (r and r[0] == disp)]
        kept = [headers] + kept

    new_rows = []
    for label, data in [("外資",foreign),("投信",trust),("自營商",dealer)]:
        for i, r in enumerate(data):
            vol = r.get("volume", 0)
            chip_pct, chip_lbl = calc_chip_concentration(r["net"], vol, r["code"])
            chip_str = f"{chip_pct} {chip_lbl}".strip() if chip_pct else ""
            new_rows.append([disp, i+1, r["code"], r["name"], label,
                             r["net"], r["avg_price"] or "", "買超", vol or "", chip_str])
    for label, data in [("外資",f_sell),("投信",t_sell),("自營商",d_sell)]:
        for i, r in enumerate(data):
            new_rows.append([disp, i+1, r["code"], r["name"], label,
                             abs(r["net"]), r["avg_price"] or "", "賣超", "", ""])

    full = kept + new_rows
    # ★ v11.36 依日期降序排列（新資料在最上面），header 固定在第一列
    header_row, body_rows = full[0], full[1:]
    body_rows.sort(key=lambda r: r[0] if r else "", reverse=True)
    full = [header_row] + body_rows
    if safe_rewrite(ws, full, label="歷史紀錄"):
        print(f"  ✅ 歷史紀錄 新增 {len(new_rows)} 筆（合計 {len(full)-1} 筆，日期降序）")


# ═══════════════════════════════════════════════
# ★ 優化：update_analysis 拆分為三個函式
# ═══════════════════════════════════════════════

def _build_history_maps(rows):
    """
    從歷史紀錄工作表的原始列資料，建立：
    - buy_map    : {code: {code, name, f, t, d, last}}
    - sell_hist  : {code: [(date, net), ...]}
    - net_by_date: {code: {date: 合計淨張數}}
    - all_dates  : sorted list of all trade dates
    """
    buy_map     = {}
    sell_hist   = {}
    net_by_date = {}

    for row in rows:
        if len(row) < 7 or not row[2]:
            continue
        date, code, name, type_, net_s, price_s = row[0], row[2], row[3], row[4], row[5], row[6]
        buy_sell = row[7] if len(row) > 7 else "買超"
        try:   net   = int(str(net_s).replace(",",""))
        except: net  = 0
        try:   price = float(price_s) if price_s else 0.0
        except: price = 0.0

        k = code or name
        sign = 1 if buy_sell == "買超" else -1
        net_by_date.setdefault(k, {})
        net_by_date[k][date] = net_by_date[k].get(date, 0) + sign * net

        if buy_sell == "買超":
            if k not in buy_map:
                buy_map[k] = {"code": code, "name": name, "f": [], "t": [], "d": [], "last": ""}
            entry = (date, net, price)
            if type_ == "外資":   buy_map[k]["f"].append(entry)
            if type_ == "投信":   buy_map[k]["t"].append(entry)
            if type_ == "自營商": buy_map[k]["d"].append(entry)
            if date > buy_map[k]["last"]:
                buy_map[k]["last"] = date
        else:
            # 各法人分開記錄賣超，方便 FIFO 各自扣減
            if k not in sell_hist:
                sell_hist[k] = {"f": [], "t": [], "d": []}
            entry_s = (date, net)
            if type_ == "外資":   sell_hist[k]["f"].append(entry_s)
            if type_ == "投信":   sell_hist[k]["t"].append(entry_s)
            if type_ == "自營商": sell_hist[k]["d"].append(entry_s)

    all_dates = sorted(set(row[0] for row in rows if row and row[0]))
    return buy_map, sell_hist, net_by_date, all_dates


def _consecutive_days(entries, code, all_dates, net_by_date):
    """
    v9 邏輯：以三法人合計淨買超 > 0 判斷連續天數。
    任一日合計淨 <= 0 即中斷歸零。
    """
    if not entries:
        return 0
    last_buy_date = max(e[0] for e in entries)
    if last_buy_date not in all_dates:
        return 1
    start_idx  = all_dates.index(last_buy_date)
    daily_net  = net_by_date.get(code, {})
    count      = 0
    for i in range(start_idx, -1, -1):
        d       = all_dates[i]
        day_net = daily_net.get(d, 0)
        if day_net > 0:
            count += 1
        else:
            break
    return count


def _consec_net_sum(code, all_dates, net_by_date, consec):
    """
    ★ v11.47 加總「目前連續買超天數」(consec，由 _consecutive_days 算出的三法人最大連續天數)
    這段期間內的三法人合計淨買超張數，供「佔股本比重%」的分子使用。
    做法：從 all_dates 尾端（最新一天）往回取 consec 天的 net_by_date（三法人合計）加總。
    consec 本身就是靠同一份 net_by_date 從尾端連續正值算出來的，這裡直接複用同一個窗口，
    不需要重新判斷正負號。
    """
    if consec <= 0:
        return 0
    daily_net = net_by_date.get(code, {})
    total = 0
    taken = 0
    for i in range(len(all_dates) - 1, -1, -1):
        if taken >= consec:
            break
        total += daily_net.get(all_dates[i], 0)
        taken += 1
    return total


def calc_shares_pct(consec_net_lots, total_shares):
    """
    ★ v11.47 佔股本比重% = 連續買超期間累計張數 × 1000股 / 集保總股數（股本估計值） × 100
    total_shares 來源：集保庫存總股數（TDCC，見 fetch_tdcc_data），每週更新一次。
    資料不足（total_shares 未知、或累計張數 <=0）時回傳 ""，不強行計算。
    """
    if not total_shares or total_shares <= 0:
        return ""
    if not consec_net_lots or consec_net_lots <= 0:
        return ""
    pct = consec_net_lots * 1000 / total_shares * 100
    return round(pct, 3)


ANALYSIS_HEADERS = [
    "代號","股票名稱",
    "外資累計天數","外資連續天數","外資買超(張)","外資加權均價","外資趨勢",
    "投信累計天數","投信連續天數","投信買超(張)","投信加權均價","投信趨勢","投信標記",
    "自營商累計天數","自營商連續天數","自營商買超(張)","自營商加權均價","自營商趨勢",
    "合計累計天數","現價","當日漲跌%","漲幅%","出貨風險","訊號","買超加速度",
    "籌碼集中度%","籌碼集中度評級",
    "融資餘額(張)","融資增減(張)","融券餘額(張)","融資健康度",
    "量比",         # [31]
    "集保大戶",     # ★ v11.15 [32]
    "融券趨勢",     # [33]
    "5日線",        # ★ v11.11 [34]
    "相對強弱%",    # ★ v11.9  [35]
    "最近出現日",   # [36]
    "今日買超金額", # ★ v11.18 [37]
    "振幅%",        # ★ v11.21 [38] (高-低)/低
    "融資趨勢",     # ★ v11.29 [39]
    "法人加權成本價", # ★ v11.41 [40] 三大法人合計加權成本價（FIFO扣減後剩餘部位）
    "5日均線價",      # ★ v11.41 [41] 5日均線數值
    "連續買超累計張數", # ★ v11.47 [42] 目前連續買超天數內三法人合計淨買超張數
    "佔股本比重%",      # ★ v11.47 [43] 連續買超累計張數 佔 集保總股數(股本估計值) 比重
]

# ★ v11.46 由 ANALYSIS_HEADERS 自動產生欄名→index 對照表（單一真相來源），
#   讓 build_row 的輸出、以及 score_stock / score_stock_relaxed / calc_market_alert 等
#   後續讀取都能用 ANALYSIS_IDX["融資健康度"] 取代寫死的 row[30] 這類 magic number。
#   （過去 row[25]/row[26]/row[28]/row[29]/row[30] 這幾欄的位置對照曾經搞混，
#   造成 v11.37、v11.43 的實際計分 bug，見下方 build_row/score_stock 內的修正註記）
ANALYSIS_IDX = {name: i for i, name in enumerate(ANALYSIS_HEADERS)}


def _make_ana_row(fields: dict) -> list:
    """依 ANALYSIS_IDX 把 {欄名: 值} 組成一列 build_row 資料（長度 = len(ANALYSIS_HEADERS)）。"""
    row = [""] * len(ANALYSIS_HEADERS)
    for key, val in fields.items():
        row[ANALYSIS_IDX[key]] = val
    return row


def _ana_cell(row: list, key: str, default=""):
    """安全讀取 build_row 產出的列在 key 欄的值（依 ANALYSIS_IDX 對照，越界或空值回傳 default）。"""
    idx = ANALYSIS_IDX[key]
    if len(row) > idx and row[idx] not in (None, ""):
        return row[idx]
    return default


def build_row(s, current_prices, current_margin, sell_hist, disp, all_dates, net_by_date,
              short_hist=None, market_pct=None, ma5_map=None, tdcc_map=None, amp_map=None,
              margin_hist=None, volume_hist=None):
    """
    ★ 優化：從 inner function 獨立為模組層函式。
    建立對照分析 / 每日快照 的單列資料。
    ★ v11.6：新增 short_hist 參數，輸出融券趨勢欄。
    ★ v11.9：新增 market_pct 參數，輸出相對強弱欄。
    ★ v11.11：新增 ma5_map 參數，輸出5日線欄。
    ★ v11.21：新增 amp_map 參數，輸出振幅%欄。
    ★ v11.29：新增 margin_hist 參數，輸出融資趨勢欄。
    ★ v11.31：新增 volume_hist 參數，量比改用「成交量歷史」批次計算，
      不受 batch/逐支補抓路徑影響，兩條路徑改為共用同一份資料來源。
    """
    code = s["code"]

    f_total  = unique_days(s["f"])
    t_total  = unique_days(s["t"])
    d_total  = unique_days(s["d"])
    f_consec = _consecutive_days(s["f"], code, all_dates, net_by_date)
    t_consec = _consecutive_days(s["t"], code, all_dates, net_by_date)
    d_consec = _consecutive_days(s["d"], code, all_dates, net_by_date)

    # 各法人分別取自己的賣超紀錄
    sells     = sell_hist.get(code, {"f": [], "t": [], "d": []})
    f_sells   = sells.get("f", [])
    t_sells   = sells.get("t", [])
    d_sells   = sells.get("d", [])
    all_sells = f_sells + t_sells + d_sells

    # FIFO 扣減：各法人各自優先出清低價部位
    f_remaining, f_wavg = calc_position_fifo(s["f"], f_sells)
    t_remaining, t_wavg = calc_position_fifo(s["t"], t_sells)
    d_remaining, d_wavg = calc_position_fifo(s["d"], d_sells)

    f_net   = f_remaining
    t_net   = t_remaining
    d_net   = d_remaining
    f_trend = calc_trend(s["f"])
    t_trend = calc_trend(s["t"])
    d_trend = calc_trend(s["d"])

    _, close, volume, change_pct, volume_ratio = current_prices.get(code, (0.0, 0.0, 0, "N/A", None))
    # ★ v11.31 量比優先改用「成交量歷史」批次計算（不受 batch/逐支補抓路徑影響）
    #   歷史不足（新股票剛出現）時，沿用 current_prices 內原本的即時值（可能是 None 或逐支補抓算出的值）
    _hist_vr = calc_volume_ratio_from_history(volume_hist or {}, code, volume, disp)
    if _hist_vr is not None:
        volume_ratio = _hist_vr
    all_entries = s["f"] + s["t"] + s["d"]
    all_remaining, all_wavg = calc_position_fifo(all_entries, all_sells)
    pct_str, risk = calc_risk(close, all_wavg)
    signal        = calc_signal(code, all_entries, sell_hist, disp,
                               f_entries=s["f"], t_entries=s["t"], d_entries=s["d"],
                               all_dates=all_dates, net_by_date=net_by_date)
    trust_label   = calc_trust_label(t_consec)
    accel_ratio, accel_label = _calc_buy_accel(all_entries, all_dates)

    today_net           = sum(e[1] for e in all_entries if e[0] == disp)
    # ★ v11.18 今日三法人買超金額（元）= 買超張數 × 均價 × 1000
    today_amount        = sum(e[1] * e[2] * 1000 for e in all_entries if e[0] == disp and e[2] > 0)
    chip_pct, chip_lbl  = calc_chip_concentration(today_net, volume, code)
    mb, mc, sb          = current_margin.get(code, (0, 0, 0))
    margin_health       = calc_margin_health(mc, today_net)

    # ★ v11.6 融券趨勢
    _, _, short_trend = calc_short_trend(short_hist or {}, code)

    # ★ v11.29 融資趨勢
    _, margin_trend = calc_margin_trend(margin_hist or {}, code)

    # ★ v11.9 大盤相對強弱
    relative_strength = calc_relative_strength(change_pct, market_pct)

    # ★ v11.11 5日均線突破標記
    ma5_label = (ma5_map or {}).get(code, ("", "", ""))[2] if ma5_map else ""
    # ★ v11.41 5日均線數值（[34]的5日線欄只存文字標記，這裡另外存數字供「推薦買進價位」使用）
    ma5_value = (ma5_map or {}).get(code, ("", "", ""))[1] if ma5_map else ""

    # ★ v11.15 集保大戶%（★ v11.47 tdcc_entry 第4個元素改為 total_shares，供佔股本比重使用）
    tdcc_entry    = (tdcc_map or {}).get(code)
    tdcc_big_pct  = tdcc_entry[0] if tdcc_entry else None
    tdcc_weekly   = tdcc_entry[1] if tdcc_entry else None
    tdcc_total_shares = tdcc_entry[3] if (tdcc_entry and len(tdcc_entry) >= 4) else None
    if tdcc_big_pct is not None:
        arrow = "↑" if (tdcc_weekly or 0) > 0 else ("↓" if (tdcc_weekly or 0) < 0 else "➡")
        tdcc_label = f"{tdcc_big_pct:.1f}%（{arrow}{abs(tdcc_weekly or 0):.1f}）"
    else:
        tdcc_label = ""

    # ★ v11.21 振幅%
    amplitude = (amp_map or {}).get(code, "")

    # ★ v11.47 連續買超累計張數 + 佔股本比重%（K21：佔股本比重擴充）
    max_consec       = max(f_consec, t_consec, d_consec)
    consec_net_lots  = _consec_net_sum(code, all_dates, net_by_date, max_consec)
    shares_pct       = calc_shares_pct(consec_net_lots, tdcc_total_shares)

    return _make_ana_row({
        "代號": code, "股票名稱": s["name"],
        "外資累計天數": f_total, "外資連續天數": f_consec, "外資買超(張)": f_net,
        "外資加權均價": f_wavg or "", "外資趨勢": f_trend,
        "投信累計天數": t_total, "投信連續天數": t_consec, "投信買超(張)": t_net,
        "投信加權均價": t_wavg or "", "投信趨勢": t_trend, "投信標記": trust_label,
        "自營商累計天數": d_total, "自營商連續天數": d_consec, "自營商買超(張)": d_net,
        "自營商加權均價": d_wavg or "", "自營商趨勢": d_trend,
        "合計累計天數": f_total + t_total + d_total,
        "現價": close or "", "當日漲跌%": change_pct or "", "漲幅%": pct_str,
        "出貨風險": risk, "訊號": signal, "買超加速度": accel_label,
        "籌碼集中度%": chip_pct, "籌碼集中度評級": chip_lbl,
        "融資餘額(張)": mb or "", "融資增減(張)": mc if (mb or mc) else "",
        "融券餘額(張)": sb or "", "融資健康度": margin_health,
        "量比": volume_ratio,
        "集保大戶": tdcc_label,       # ★ v11.15
        "融券趨勢": short_trend,
        "5日線": ma5_label,           # ★ v11.11
        "相對強弱%": relative_strength,
        "最近出現日": s["last"],
        "今日買超金額": today_amount,  # ★ v11.18 今日買超金額（元）
        "振幅%": amplitude,           # ★ v11.21 振幅% = (高-低)/低
        "融資趨勢": margin_trend,     # ★ v11.29
        "法人加權成本價": all_wavg or "",  # ★ v11.41 三大法人合計加權成本價（FIFO扣減後剩餘部位），供「推薦買進價位」使用
        "5日均線價": ma5_value or "",      # ★ v11.41 供「推薦買進價位」使用
        "連續買超累計張數": consec_net_lots if consec_net_lots else "",  # ★ v11.47
        "佔股本比重%": shares_pct,                                        # ★ v11.47
    })


# ═══════════════════════════════════════════════
# ★ v11.8 族群熱度排行工作表
# ═══════════════════════════════════════════════

SECTOR_HEAT_DAYS = 5   # 近幾個交易日（交易日剛好一週）

def _last_n_trading_dates(all_dates, n):
    """從 all_dates（已排序）取最後 n 個交易日"""
    return set(all_dates[-n:]) if len(all_dates) >= n else set(all_dates)


def update_sector_heatmap(ss, date_str, ss_hist_rows=None):
    """
    計算近 SECTOR_HEAT_DAYS 個交易日各族群熱度，寫入「族群熱度」工作表。
    熱度分 = 不同成員數 × 2 + 觸發天數 × 1
    趨勢：近 3 天 vs 近 5 天每日不同成員數均值比較
    主力成員：近 5 天買超張數前 3 名
    ss_hist_rows: 外部傳入歷史紀錄列表（避免重複抓 Sheets），None 時自行抓取。
    """
    disp = fmt_date(date_str)
    ws   = get_or_create(ss, "族群熱度", 7)

    # ── 取得歷史紀錄 ──
    if ss_hist_rows is None:
        hist = get_or_create(ss, "歷史紀錄")
        rows = hist.get_all_values()[1:]
    else:
        rows = ss_hist_rows

    if not rows:
        print("  ⚠️ 歷史紀錄無資料，跳過族群熱度")
        return

    # ── 取所有交易日清單，找近 5 個 ──
    all_dates = sorted(set(r[0] for r in rows if r and r[0]))
    recent_dates  = _last_n_trading_dates(all_dates, SECTOR_HEAT_DAYS)
    recent3_dates = _last_n_trading_dates(all_dates, 3)

    # ── 建立 {代號: [法人類別, 日期, 張數]} 近期資料 ──
    # 格式：code_day_map[code][date] = total_net（三法人合計，只算買超）
    code_day_map = {}   # {code: {date: net}}
    for row in rows:
        if len(row) < 8 or not row[2]: continue
        date, code, net_s, buy_sell = row[0], row[2], row[5], row[7] if len(row) > 7 else "買超"
        if date not in recent_dates: continue
        if buy_sell != "買超": continue
        try:   net = int(str(net_s).replace(",", ""))
        except: continue
        code_day_map.setdefault(code, {})
        code_day_map[code][date] = code_day_map[code].get(date, 0) + net

    # ── 計算各族群熱度 ──
    results = []
    for sector, members in SECTOR_MAP.items():
        if not members: continue
        member_set = set(members)

        # 各日出現的不同成員數
        day_members = {}   # {date: set(codes)}
        for code in member_set:
            for date in code_day_map.get(code, {}):
                if date in recent_dates:
                    day_members.setdefault(date, set()).add(code)

        if not day_members: continue   # 近 5 天完全沒出現

        trigger_days   = len(day_members)
        unique_members = len(set(c for codes in day_members.values() for c in codes))
        heat_score     = unique_members * 2 + trigger_days

        # 趨勢：近 3 天 vs 近 5 天每日成員數均值
        avg5 = sum(len(v) for v in day_members.values()) / SECTOR_HEAT_DAYS
        avg3_days = {d: v for d, v in day_members.items() if d in recent3_dates}
        avg3 = sum(len(v) for v in avg3_days.values()) / 3 if avg3_days else 0
        if avg3 > avg5 * 1.2:   trend = "↗ 升溫"
        elif avg3 < avg5 * 0.8: trend = "↘ 降溫"
        else:                   trend = "➡ 持平"

        # 主力成員：近 5 天買超張數前 3 名
        member_total = {}
        for code in member_set:
            total = sum(code_day_map.get(code, {}).values())
            if total > 0:
                name = CODE_NAME_MAP.get(code, code)
                member_total[f"{name}({code})"] = total
        top3 = sorted(member_total.items(), key=lambda x: x[1], reverse=True)[:3]
        top3_str = "  ".join(f"{n} {v:,}張" for n, v in top3)

        results.append({
            "sector":         sector,
            "trigger_days":   trigger_days,
            "unique_members": unique_members,
            "heat_score":     heat_score,
            "trend":          trend,
            "top3":           top3_str,
        })

    # 依趨勢（升溫→持平→降溫）為第一鍵，熱度分為第二鍵，均降冪
    _TREND_ORDER = {"↗ 升溫": 2, "➡ 持平": 1, "↘ 降溫": 0}
    results.sort(key=lambda x: (_TREND_ORDER.get(x["trend"], 1), x["heat_score"]), reverse=True)

    # ── 寫入工作表 ──
    headers = ["族群", f"近{SECTOR_HEAT_DAYS}天觸發天數", "不同成員數", "熱度分", "趨勢", "主力成員（近5天買超）", "統計截至"]
    data = [
        [f"族群熱度排行（近 {SECTOR_HEAT_DAYS} 個交易日，統計截至 {disp}）"] + [""] * 6,
        headers,
    ]
    for r in results:
        data.append([
            r["sector"],
            r["trigger_days"],
            r["unique_members"],
            r["heat_score"],
            r["trend"],
            r["top3"],
            disp,
        ])

    if safe_rewrite(ws, data, label="族群熱度"):
        print(f"  ✅ 族群熱度 更新完成（{len(results)} 個族群有近期活動）")



def _calc_analysis_rows(ss, date_str, current_prices, current_margin, cache_prices=None, fast_mode=False, tdcc_map=None, hist_rows=None, amp_map=None):
    """
    從歷史紀錄計算 all_rows（純計算，不寫 Sheets）。
    選4（對照分析）和選6（明日關注）共用此函式。
    cache_prices: 快取載入的原始 current_prices，batch 不適用時作為保底來源。
    fast_mode: True 時跳過保底補抓 API，只用 current_prices/current_margin 內已有的資料。
               適用於只選明日關注推薦、不需要完整歷史股票資料的情境。
    hist_rows: 外部傳入歷史紀錄列表（已去除 header），None 時自行抓取。
               ★ v11.20 避免重複打 API 讀到空值。
    """
    disp = fmt_date(date_str)
    if hist_rows is None:
        hist = get_or_create(ss, "歷史紀錄")
        rows = hist.get_all_values()[1:]
    else:
        rows = hist_rows
    if not rows:
        return []

    all_hist_codes = set(row[2] for row in rows if len(row) > 2 and row[2])

    # ── 現價保底：fast_mode 時跳過，只用快取內已有的資料 ──
    missing_price = [c for c in all_hist_codes if c not in current_prices]
    if missing_price and not fast_mode:
        print(f"  📡 保底補抓現價（{len(missing_price)} 支，快取未涵蓋）...")
        # 第一段：TWSE batch
        batch_map, amp_map = fetch_price_map_batch(date_str)
        still_missing = []
        for code in missing_price:
            if code in batch_map:
                current_prices[code] = batch_map[code]
            else:
                still_missing.append(code)
        if batch_map:
            print(f"  [batch] 保底命中 {len(missing_price)-len(still_missing)}/{len(missing_price)} 支")
        # 第二段：OTC batch
        if still_missing:
            otc_map = fetch_price_map_otc(date_str)
            remain = []
            for code in still_missing:
                if code in otc_map:
                    current_prices[code] = otc_map[code]
                else:
                    remain.append(code)
            if otc_map:
                print(f"  [otc] 保底命中 {len(still_missing)-len(remain)}/{len(still_missing)} 支")
            still_missing = remain
        # 第三段：batch/OTC 日期不吻合（補跑歷史日期），從快取 current_prices 補
        # ★ v11.3 修正：batch 不適用時改查快取，而非直接跳過
        if still_missing and cache_prices:  # cache_prices 由呼叫端傳入
            from_cache = []
            truly_missing = []
            for code in still_missing:
                if code in cache_prices:
                    current_prices[code] = cache_prices[code]
                    from_cache.append(code)
                else:
                    truly_missing.append(code)
            if from_cache:
                print(f"  [cache] 快取補底命中 {len(from_cache)}/{len(still_missing)} 支")
            still_missing = truly_missing
        # 第四段：興櫃/停牌等真正無資料，跳過
        if still_missing:
            print(f"  [skip] {len(still_missing)} 支 batch/OTC/快取均未命中，跳過（量比 None）")
        print(f"  ✅ 現價保底完成")

    # ── 融資券保底：快取缺少才補抓（fast_mode 時跳過）──
    missing_margin = [c for c in all_hist_codes if c not in current_margin]
    if missing_margin and not fast_mode:
        print(f"  📡 保底補抓融資融券（{len(missing_margin)} 支，快取未涵蓋）...")
        margin_map = _fetch_margin_map(date_str)
        for rc, val in margin_map.items():
            if rc in missing_margin:
                current_margin[rc] = val
        found_m = sum(1 for c in missing_margin if c in current_margin)
        print(f"  ✅ 融資融券保底完成（找到 {found_m}/{len(missing_margin)} 支）")

    buy_map, sell_hist, net_by_date, all_dates = _build_history_maps(rows)

    # ★ v11.6 載入融券歷史，供 build_row 計算趨勢
    short_hist = load_short_history(ss, date_str)

    # ★ v11.29 載入融資歷史，供 build_row 計算融資趨勢
    margin_hist = load_margin_history(ss)

    # ★ v11.31 載入成交量歷史，供 build_row 批次計算量比
    volume_hist = load_volume_history(ss)

    # ★ v11.39 載入收盤價歷史，供 fetch_ma5_batch 批次計算5日均線
    price_hist = load_price_history(ss)

    # ★ v11.9 抓大盤漲跌幅，供 build_row 計算相對強弱
    print("  📡 抓取大盤指數...")
    market_pct = fetch_market_index(date_str)
    if market_pct is not None:
        sign = "+" if market_pct >= 0 else ""
        print(f"  加權指數：{sign}{market_pct}%")
    else:
        print("  ⚠️ 大盤指數取得失敗，相對強弱欄留空")

    # ★ v11.16 抓5日均線（batch 版：幾次請求取代逐支打 STOCK_DAY）
    ma5_map = {}
    if not fast_mode:
        _ma5_codes = list(buy_map.keys())
        print(f"  📡 抓取5日均線（{len(_ma5_codes)} 支）...")
        ma5_map = fetch_ma5_batch(_ma5_codes, date_str, price_hist=price_hist, current_prices=current_prices)
        _hit = sum(1 for v in ma5_map.values() if v[2])
        # 命中數已在 fetch_ma5_batch 內印出，這裡不重複
    else:
        print("  ℹ️ fast_mode：跳過5日均線抓取")

    all_rows = [
        build_row(s, current_prices, current_margin, sell_hist, disp, all_dates, net_by_date,
                  short_hist=short_hist, market_pct=market_pct, ma5_map=ma5_map, tdcc_map=tdcc_map,
                  amp_map=amp_map, margin_hist=margin_hist, volume_hist=volume_hist)
        for s in buy_map.values()
    ]

    # ★ v10.7 過濾：最近出現日距今超過 5 個交易日的股票不列入
    def _trading_days_diff(disp_a, disp_b):
        """計算兩個 YYYY/MM/DD 之間的交易日天數差（跳週末）"""
        from datetime import datetime, timedelta
        try:
            d = datetime.strptime(disp_a, "%Y/%m/%d")
            end = datetime.strptime(disp_b, "%Y/%m/%d")
        except Exception:
            return 999
        count = 0
        step = timedelta(days=1)
        while d < end:
            d += step
            if d.weekday() < 5:
                count += 1
        return count

    # ★ v11.20 修正：v11.18 新增「今日買超金額」欄後，r[-1] 不再是最近出現日
    #   改用明確欄名 ANALYSIS_IDX["最近出現日"]（★ v11.46 進一步改用 _ana_cell 具名讀取）
    all_rows = [
        r for r in all_rows
        if _ana_cell(r, "最近出現日") and _trading_days_diff(_ana_cell(r, "最近出現日"), disp) <= 5
    ]

    all_rows.sort(key=lambda r: _ana_cell(r, "合計累計天數"))
    all_rows.sort(key=lambda r: _ana_cell(r, "最近出現日"), reverse=True)
    return all_rows


def update_analysis(ss, date_str, current_prices, current_margin, amp_map=None):
    """
    更新「對照分析」與「每日快照」工作表。
    計算部分委由 _calc_analysis_rows()，本函式只負責寫入 Sheets。
    ★ v11.15：加入集保查詢。
    """
    disp = fmt_date(date_str)

    # ★ v11.20 修正：歷史紀錄讀取獨立於集保 try/except 之外，
    #   避免集保 CSV 下載失敗時 exception 把 hist_rows 一起吃掉，
    #   導致 _calc_analysis_rows 讀不到歷史紀錄而跳過對照分析。
    hist_ws    = get_or_create(ss, "歷史紀錄")
    hist_rows  = hist_ws.get_all_values()[1:]
    hist_codes = {r[2] for r in hist_rows if len(r) > 2 and r[2]}
    try:
        tdcc_map = fetch_tdcc_if_needed(ss, hist_codes)
    except Exception as e:
        print(f"  ⚠️ 集保資料取得失敗，略過：{e}")
        tdcc_map = {}
    amp_map = amp_map or {}   # ★ v11.21 振幅表：由呼叫端傳入，沒傳就空 dict

    all_rows = _calc_analysis_rows(ss, date_str, current_prices, current_margin,
                                   cache_prices=current_prices, tdcc_map=tdcc_map,
                                   hist_rows=hist_rows, amp_map=amp_map)
    if not all_rows:
        print("  ⚠️ 歷史紀錄無資料，跳過對照分析")
        return []


    n_cols = len(ANALYSIS_HEADERS)

    # ── 對照分析（每次覆蓋）──
    ws_ana   = get_or_create(ss, "對照分析", n_cols)
    ana_data = [
        [f"統計截至：{disp}（每次執行自動更新至最新）"] + [""] * (n_cols - 1),
        ANALYSIS_HEADERS
    ] + all_rows
    if safe_rewrite(ws_ana, ana_data, label="對照分析"):
        print(f"  ✅ 對照分析 更新完成（{len(ana_data)-2} 支，合計累計天數由低至高）")

    # ── 每日快照（prepend 累積）──
    ws_snap    = get_or_create(ss, "每日快照", n_cols)
    from datetime import datetime, timedelta
    _cutoff = (datetime.strptime(date_str, "%Y%m%d") - timedelta(days=31)).strftime("%Y/%m/%d")
    purge_old_rows(ws_snap, _cutoff)
    snap_block = [
        [f"統計截至：{disp}"] + [""] * (n_cols - 1),
        ANALYSIS_HEADERS
    ] + all_rows
    prepend_block(ws_snap, snap_block, disp, "統計截至：", n_cols)
    print(f"  ✅ 每日快照 更新完成（最新快照插入最上方）")
    return all_rows


# ═══════════════════════════════════════════════
# ★ v10.6 明日關注推薦
# ═══════════════════════════════════════════════

RECOMMEND_HEADERS = [
    "排名", "代號", "股票名稱", "評分",
    "連續天數", "籌碼集中度%", "籌碼集中度評級",
    "出貨風險", "融資健康度",
    "現價", "當日漲跌%", "振幅%", "自營商標記",
    "推薦買進價位",  # ★ v11.41 法人加權成本價／5日均線 組成的買進參考區間（文字，含來源標註）
    "買進區間低",    # ★ v11.42 上面文字欄的數字版（低點），供「推薦成效」回測使用
    "買進區間高",    # ★ v11.42 上面文字欄的數字版（高點），供「推薦成效」回測使用
    # ★ v11.45 量比/融資趨勢/融券趨勢：三者都已經是評分公式的一部分（7分/-6~+6分/回補+8/加碼-8），
    #   但「明日關注」原本沒有顯示，backtest.py 也就沒辦法接進去驗證有沒有效（融券趨勢過去甚至誤以為
    #   要另外重打 MI_MARGN API 才能重建，其實 calc_short_trend() 早就算好了，只是沒往下傳）
    "量比",       # ANALYSIS_HEADERS[31]，今日量÷近10日均量，無燈號分級的原始數值
    "融資趨勢",   # ANALYSIS_HEADERS[39]，近5天融資增減文字標籤（↗大增/增N張／↘大減/減N張／➡持平）
    "融券趨勢",   # ANALYSIS_HEADERS[33]，近期融券餘額連續同向天數文字標籤
    "佔股本比重%", # ★ v11.47 連續買超累計張數 佔 集保總股數(股本估計值) 比重，已納入評分(0~+8分)
    # ★ v11.52 T42：新舊評分公式(v1/v2)並行比較，見 score_stock_v2() 上方說明
    "另一版本評分",     # 本列若由v1入選，這裡填v2分數；若由v2入選(見「評分公式版本」)，這裡填v1分數
    "評分公式版本",     # "v1"＝目前正式選股邏輯／"v2"＝本次改進方案，僅「🆕 v2評分限定候選」區塊會是v2
    # ★ v11.56 目標價/停損價/風報比（算法見 _target_stop_info()）。刻意加在最後面，舊歷史列欄數較少時
    #   _rec_cell() 會自動回傳空字串，不影響既有解析；盤中盯盤 intraday_monitor.py 直接讀這三欄。
    "目標價",
    "停損價",
    "風報比",
    # ★ v11.75 風險提示（只顯示、不計分；規則見 risk_tag_text()）。同樣加在最右側，不動既有欄位順序；
    #   「推薦成效／推薦歷史」不另存此欄——振幅%已在、月線距離在「建議買進價位」文字裡，backtest 可回算。
    "風險提示",
]

PERFORMANCE_HEADERS = [
    "推薦日", "代號", "股票名稱", "推薦評分",
    "推薦收盤", "T+1收盤", "T+2收盤", "T+3收盤", "T+4收盤", "T+5收盤",
    "組別",       # ★ v11.21 主榜/觀察組
    "出貨風險",   # ★ v11.23 推薦當日出貨風險
    "融資健康度", # ★ v11.23 推薦當日融資健康度
    "建議買進價位",  # ★ v11.42 推薦當日的「推薦買進價位」文字（法人成本價／5日均線）
    "建議買進低",    # ★ v11.42 上面文字欄的低點數字，回測用
    "建議買進高",    # ★ v11.42 上面文字欄的高點數字，回測用
    # ★ v11.44 以下五欄直接抄「明日關注」當時已算好的真值（RECOMMEND_HEADERS[4][5][6][11][12]），
    #   讓 backtest.py 不用再從「歷史紀錄」逆推近似值——backtest 舊邏輯重建的「連續天數」用的是
    #   三大法人合計連續天數，跟評分實際用的 max(外資/投信/自營商連續天數) 定義不同，會兜不起來；
    #   籌碼集中度%/買超加速度同樣是重算，這裡改成直接記錄當時的真值，回測切面才準確。
    "連續天數",       # 推薦當日的連續天數（= 評分實際用的 max(外資/投信/自營商連續天數)）
    "籌碼集中度%",    # 推薦當日的籌碼集中度%（= 評分實際用的 ANALYSIS_HEADERS[25]）
    "籌碼集中度評級", # 🔵高度集中／🟦中度集中／⬜偏低
    "振幅%",          # 推薦當日振幅（高-低)/低，⚡5%以上會有標記
    "自營商標記",     # 自營商連續天數標記，含📢利多/利空重大訊息標記（若有）
    # ★ v11.45 量比/融資趨勢/融券趨勢，對應 RECOMMEND_HEADERS[16][17][18]
    #   （T39：這三個都已經是評分公式的一部分，過去只算分沒往下傳，backtest.py 沒辦法驗證有沒有效）
    "量比",           # ANALYSIS_HEADERS[31] 原始數值
    "融資趨勢",       # ANALYSIS_HEADERS[39] 文字標籤
    "融券趨勢",       # ANALYSIS_HEADERS[33] 文字標籤
    "佔股本比重%",    # ★ v11.47 對應 RECOMMEND_HEADERS[19]，供 backtest.py 日後驗證評分效果
    # ★ v11.52 T42：新舊評分公式(v1/v2)並行比較，對應 RECOMMEND_HEADERS 新增的兩欄
    "另一版本評分",
    "評分公式版本",
]

# ★ v11.46 由 RECOMMEND_HEADERS / PERFORMANCE_HEADERS 自動產生欄名→index 對照表，
#   讓後續程式碼可以用 REC_IDX["現價"] 取代寫死的 row[9]。
#   單一真相來源：欄位順序只需要在上面的 *_HEADERS list 改一次，
#   下面所有存取都會自動跟著換，不必再到處找 magic number 改。
REC_IDX  = {name: i for i, name in enumerate(RECOMMEND_HEADERS)}
PERF_IDX = {name: i for i, name in enumerate(PERFORMANCE_HEADERS)}


def _make_rec_row(fields: dict) -> list:
    """
    依 REC_IDX 把 {欄名: 值} 組成一列「明日關注」資料（長度 = len(RECOMMEND_HEADERS)）。
    沒填的欄位預設空字串。「排名」通常不在 fields 裡，是排序決定名次後才另外填入
    （見 REC_IDX["排名"]）。
    """
    row = [""] * len(RECOMMEND_HEADERS)
    for key, val in fields.items():
        row[REC_IDX[key]] = val
    return row


def _rec_cell(row: list, key: str, default=""):
    """安全讀取「明日關注」工作表某一列在 key 欄的值（依 REC_IDX 對照，越界或空值回傳 default）。"""
    idx = REC_IDX[key]
    if len(row) > idx and row[idx] not in (None, ""):
        return str(row[idx]).strip()
    return default


def _make_perf_row(fields: dict) -> list:
    """依 PERF_IDX 把 {欄名: 值} 組成一列「推薦成效／推薦歷史」資料（長度 = len(PERFORMANCE_HEADERS)）。"""
    row = [""] * len(PERFORMANCE_HEADERS)
    for key, val in fields.items():
        row[PERF_IDX[key]] = val
    return row


def _perf_cell(row: list, key: str, default=""):
    """安全讀取「推薦成效／推薦歷史」工作表某一列在 key 欄的值（依 PERF_IDX 對照）。"""
    idx = PERF_IDX[key]
    if len(row) > idx and row[idx] not in (None, ""):
        return row[idx]
    return default


def _buy_price_info(cost_wavg, ma5_value, close):
    """
    ★ v11.41 推薦買進價位：結合「法人加權成本價」（三大法人FIFO扣減後剩餘部位的實際成本）
    與「5日均線」兩個既有基準，取兩者區間當作買進參考。
    ★ v11.42 改回傳 (顯示文字, 區間低點數字, 區間高點數字) 三個值——文字給「明日關注」顯示用，
    數字另外存進「推薦成效」/「推薦歷史」，供之後回測「照建議價位買 vs 照推薦日收盤買」的勝率差異。

    設計理由（見備忘錄討論）：
    - 法人成本價跟「出貨風險」燈號用的是同一份資料（calc_risk 的 w_avg），數字互相呼應不衝突
    - 5日均線是常見的技術面買點參考（拉回不破均線）
    - 兩者都有資料時取 [較低值, 較高值] 當區間，並各自標註來源方便判讀
    - 只有一個有資料時，退化成單一數字（低點=高點=該數字）
    - 兩者都沒有資料時（例如籌碼已全數出清、股票太新5日線不足）回傳 ("-", "", "")
    - 現價已經超過區間上緣時，顯示文字前面加「⚠️追高」提示；低/高點數字欄仍照實填入，
      不因為現價追高就清空，回測時才能算出「當初若照建議價位買、現在漲跌%」
    - ★ v11.62 現價低於區間下緣時（跌破 5日線/法人成本），顯示文字前面加「⚠️跌破」提示（與「追高」對稱）。
      原因：現價低於區間低點＝已跌破支撐，不是「比建議價便宜」，之前沒有任何標示容易誤讀
      （例：6505 現價 98.6、區間 104.7~118.3）。只改顯示文字，數字欄、評分、目標/停損都不變；
      下游（backtest.py／intraday_monitor.py／tg_bot.py）只原樣搬運這個文字，不解析前綴
    """
    def _to_float(v):
        try:
            v = float(v)
            return v if v > 0 else None
        except (TypeError, ValueError):
            return None

    cost  = _to_float(cost_wavg)
    ma5   = _to_float(ma5_value)
    price = _to_float(close)

    points = []
    if cost is not None:
        points.append((cost, "成本"))
    if ma5 is not None:
        points.append((ma5, "5日"))

    if not points:
        return "-", "", ""

    if len(points) == 1:
        v, lbl = points[0]
        range_str = f"{v:.1f}({lbl})"
        low, high = v, v
    else:
        points.sort(key=lambda x: x[0])
        (v1, l1), (v2, l2) = points
        range_str = f"{v1:.1f}({l1})~{v2:.1f}({l2})"
        low, high = v1, v2

    if price is not None and price > high:
        label = f"⚠️追高 {range_str}"
    elif price is not None and price < low:     # ★ v11.62 現價跌破區間下緣
        label = f"⚠️跌破 {range_str}"
    else:
        label = range_str
    return label, round(low, 2), round(high, 2)


def _to_pos_float(v):
    """★ v11.56 轉成正浮點數，失敗或 <=0 回傳 None。"""
    try:
        f = float(str(v).replace(",", ""))
        return f if f > 0 else None
    except (TypeError, ValueError):
        return None


def _to_close_float(v):
    """
    ★ v11.59 解析「推薦歷史」T+N 收盤欄的值。這些欄位由 _fmt_close() 寫入，帶漲跌符號：
    "▲72.5"（高於推薦收盤）／"▼71.3"（低於）／"－72.0"（持平）。與 backtest.py 的 _f() 同一套規則。
    取不到或 <=0 回傳 None。
    """
    # ★ v11.60：也去掉半形「-」。收盤價一定是正數；整份「推薦歷史」匯入 Sheets 時，持平的全形「－72.0」
    #   會被轉成數字 -72，若不處理會被當成負數而略過
    t = str(v).strip().replace("▲", "").replace("▼", "").replace("－", "").replace("-", "").replace(",", "")
    try:
        f = float(t)
        return f if f > 0 else None
    except ValueError:
        return None


def _calc_target_gain_pct(ss):
    """
    ★ v11.56 目標價的統計基準：「推薦歷史」主榜（含 v11.21 前無組別的舊資料）
    T+3收盤相對推薦收盤的漲跌幅「中位數」(%)。
    - 有效樣本 < TARGET_MIN_SAMPLE → 退回 TARGET_GAIN_DEFAULT_PCT
    - 結果夾在 [TARGET_GAIN_MIN_PCT, TARGET_GAIN_MAX_PCT]：中位數若貼近 0 甚至為負，
      目標價就沒有意義，所以設下限；也避免少數極端行情把目標墊得太高
    回傳 (使用的漲幅%, 有效樣本數, 來源說明)。這是統計參考值，不是預測。
    """
    try:
        ws = ss.worksheet("推薦歷史")
        rows = ws.get_all_values()
    except Exception:
        return TARGET_GAIN_DEFAULT_PCT, 0, "預設值（讀不到推薦歷史）"

    gains = []
    for row in rows[1:]:
        grp = _perf_cell(row, "組別")
        if grp not in ("", "主榜"):
            continue
        base = _to_close_float(_perf_cell(row, "推薦收盤"))
        t3   = _to_close_float(_perf_cell(row, "T+3收盤"))   # ★ v11.59 帶 ▲▼－ 符號，不能直接 float()
        if base is None or t3 is None:
            continue
        gains.append((t3 - base) / base * 100)

    if len(gains) < TARGET_MIN_SAMPLE:
        return TARGET_GAIN_DEFAULT_PCT, len(gains), f"預設值（樣本 {len(gains)} < {TARGET_MIN_SAMPLE}）"

    import statistics
    med = statistics.median(gains)
    used = max(TARGET_GAIN_MIN_PCT, min(TARGET_GAIN_MAX_PCT, med))
    note = f"T+3中位 {med:+.2f}%（{len(gains)} 筆）"
    if used != med:
        note += f"，夾限後 {used:.2f}%"
    return round(used, 2), len(gains), note


def _calc_high_n_map(price_hist, codes, lookback=None):
    """
    ★ v11.56 近 N 個交易日「收盤價」最高點（取自「收盤價歷史」，只有收盤沒有盤中最高）。
    不足 5 筆資料的股票不給值（回傳 None）。回傳 {code: high or None}
    """
    lookback = lookback or TARGET_HIGH_LOOKBACK
    out = {}
    for code in codes:
        series = (price_hist or {}).get(code, [])
        closes = [c for _, c in series][-lookback:]
        out[code] = max(closes) if len(closes) >= 5 else None
    return out


def _target_stop_info(buy_low, close, high_n, gain_pct, buy_high=None):
    """
    ★ v11.56 目標價／停損價／風報比（盤中盯盤用）。
    ★ v11.59 追高股票（現價 > 買進區間上緣）的目標價改以「現價」為基準（T53）：原本以區間低點為基準，
      追高股票的目標價常常早就低於現價，風報比留空，盯盤也會一開盤就通知「達目標價」。
    ★ v11.60 12a：不再只限追高。現價在買進區間內但高過區間低點時，目標價同樣會低於現價（例：2542），
      所以一律以「現價與區間低點兩者較高者」為基準。
    - 目標價基準 entry：max(現價, 買進區間低點)（沒有區間低點就用現價）。
    - 統計目標 = entry × (1 + gain_pct%)（gain_pct 來自 _calc_target_gain_pct）。
    - 若近 N 日收盤高點比 entry 高出 TARGET_HIGH_MIN_UPSIDE_PCT% 以上，目標價取
      「統計目標」與「近 N 日高點」兩者較近（較低）的一個；否則（已逼近/突破前高）只用統計目標。
    - 停損 = 買進區間低點 × (1 − STOP_BELOW_PCT%)（區間低點是法人成本價/5日線較低者，等於放在其下方支撐之外）；
      **追高時停損仍留在區間低點下方**，所以停損離現價較遠、風報比偏低，這是追高真實的風險，不是算錯。
    - 風報比 = (目標 − 現價) ÷ (現價 − 停損)；現價已高過目標或低於停損時留空。
    回傳 (目標價, 停損價, 風報比)；基準價取不到時回傳 ("", "", "")。
    """
    low = _to_pos_float(buy_low)
    px = _to_pos_float(close)
    high = _to_pos_float(buy_high) or low
    stop_base = low or px
    if stop_base is None:
        return "", "", ""
    # ★ v11.60 12a：目標價基準 = 現價與區間低點兩者較高者。現價 ≤ 區間低點 → 用低點；
    #   現價在區間內但已高過低點（原本目標價會低於現價）或追高 → 用現價，目標價必然高於現價。
    entry = max(px, stop_base) if px is not None else stop_base
    target = entry * (1 + gain_pct / 100)
    hn = _to_pos_float(high_n)
    if hn is not None and hn >= entry * (1 + TARGET_HIGH_MIN_UPSIDE_PCT / 100):
        target = min(target, hn)
    stop = stop_base * (1 - STOP_BELOW_PCT / 100)
    rr = ""
    if px is not None and px > stop and target > px:
        rr = round((target - px) / (px - stop), 2)
    return round(target, 2), round(stop, 2), rr


def _score_matrix(consec, chip_lbl, today_amount=0, dampen=1.0):
    """
    連續天數 × 籌碼集中度 矩陣評分（40分）
    天數越長代表法人持續買進，分數越高。
    ★ v11.22 大型股補償：籌碼偏低但買超金額 ≥1億時，偏低分 ×1.5（無條件進位）
      原因：大型股成交量大，法人買1萬張也只佔2%，籌碼集中度天生偏低
      但絕對金額大代表法人認真佈局，不應被 matrix 嚴重懲罰
    ★ v11.35 dampen：大盤警訊🟡/🔴時傳入 <1.0 的係數，對這項因子降權
      （回測顯示大跌期間籌碼集中度/連續天數這兩個訊號會反轉，不再代表法人續強）
    """
    if chip_lbl == "🔵 高度集中":
        if consec <= 3:   base = 26
        elif consec <= 7: base = 33
        else:             base = 40
    elif chip_lbl == "🟦 中度集中":
        if consec <= 3:   base = 15
        elif consec <= 7: base = 21
        else:             base = 27
    else:  # 偏低
        base = 4 if consec <= 3 else (7 if consec <= 7 else 10)
        # ★ v11.22 大型股補償：買超金額 ≥1億 → ×1.5，≥3億 → ×2（上限比照中度集中）
        try:
            amt = float(today_amount) if today_amount else 0
        except (ValueError, TypeError):
            amt = 0
        if amt >= 300_000_000:
            base = min(int(base * 2 + 0.5), 27)   # 上限比照中度集中最高分
        elif amt >= 100_000_000:
            base = min(int(base * 1.5 + 0.5), 20)
    return int(base * dampen)


def _score_margin(health):
    """融資健康度評分（25分）"""
    return {"✅ 籌碼乾淨": 25, "🟡 小幅跟進": 15,
            "⚠️ 散戶大量跟進": 5, "🔴 法人不買散戶買": 0}.get(health, 0)


def _score_risk(risk):
    """出貨風險評分（15分）：🔴高風險已在 score_stock 過濾"""
    return {"🟢 低": 15, "🟡 中": 7, "🔴 高": 0}.get(risk, 0)


def _score_volume_ratio(vr):
    """量比評分（7分）：今日量 ÷ 近10日均量"""
    if vr is None or vr == "": return 3   # ★ 無資料給中間值，避免 batch/逐支路徑差異影響排名
    try:
        vr = float(vr)
    except (ValueError, TypeError):
        return 2
    if vr >= 3.0:   return 7    # 大爆量
    if vr >= 2.0:   return 5    # 明顯放量
    if vr >= 1.5:   return 4    # 溫和放量
    if vr >= 1.0:   return 2    # 正常量
    return 1                    # 縮量


def _score_short_trend(short_trend):
    """
    融券趨勢評分（-8 ~ +8，中性 0）：
    融券回補（↘）→ 空頭退場，加分；融券增加（↗）→ 空頭加碼，扣分。
    最終 score 會在 score_stock 內 clamp 到 [0, 100]。
    """
    s = str(short_trend).strip()
    if not s:
        return 0
    # 連減/連增：取天數判斷強度
    m = re.search(r"連[增減](\d+)天", s)
    days = int(m.group(1)) if m else 0
    if "↘" in s:   # 融券減少 → 利多
        return 8 if days >= 3 else 4
    if "↗" in s:   # 融券增加 → 利空
        return -8 if days >= 2 else -4
    return 0       # 持平或資料不足


def _score_margin_trend(margin_trend):
    """
    融資趨勢評分（-6 ~ +6，中性 0）：★ v11.29
    融資大增 → 散戶追高，扣分；融資大減 → 籌碼乾淨，加分。
    """
    s = str(margin_trend).strip()
    if not s or s == "➡ 持平":
        return 0
    if "↘" in s:   # 融資減少 → 利多（籌碼乾淨）
        return 6 if "大減" in s else 3
    if "↗" in s:   # 融資增加 → 利空（散戶追高）
        return -6 if "大增" in s else -3
    return 0


def _calc_buy_accel(all_entries, all_dates):
    """
    計算三法人合計買超「加速度」：最近1日買超 vs 前2日平均的比值。
    回傳 (ratio, label)：
      ratio: float（無法計算時 None）
      label: "🚀 加速" / "📈 溫和加速" / "➡ 持平" / "📉 減速" / ""
    """
    if not all_entries or not all_dates:
        return None, ""
    # 從 all_entries 組出每日合計買超（只取買超 > 0 的日期）
    daily = {}
    for date, net, price in all_entries:
        daily[date] = daily.get(date, 0) + net
    # 取最近有買超紀錄的3個交易日（在 all_dates 裡，由新到舊）
    buy_dates = sorted([d for d in daily if daily[d] > 0], reverse=True)
    if len(buy_dates) < 2:
        return None, ""
    recent   = daily[buy_dates[0]]          # 最近1日
    prev_avg = sum(daily[d] for d in buy_dates[1:3]) / min(len(buy_dates) - 1, 2)  # 前1~2日均
    if prev_avg <= 0:
        return None, ""
    ratio = round(recent / prev_avg, 2)
    if ratio >= 1.5:   label = "🚀 加速"
    elif ratio >= 1.2: label = "📈 溫和加速"
    elif ratio >= 0.8: label = "➡ 持平"
    else:              label = "📉 減速"
    return ratio, label


def _score_accel(accel_label):
    """買超加速度評分（0~3分），輸入 _calc_buy_accel 回傳的 label 字串"""
    s = str(accel_label).strip()
    if not s:           return 1   # 資料不足給中性分
    if "🚀" in s:       return 3
    if "📈" in s:       return 2
    if "➡" in s:        return 1
    if "📉" in s:       return 0
    return 1


def _score_tdcc(big_pct, weekly_chg):
    """
    集保大戶評分（-5 ~ +5 分）。★ v11.15
    big_pct:    float，大戶持股比例（0~100）
    weekly_chg: float，本週 vs 上週變化百分點（正=增加）
    """
    if big_pct is None:
        return 0
    if big_pct >= 70:    base = 3
    elif big_pct >= 50:  base = 2
    elif big_pct >= 30:  base = 1
    else:                base = 0

    if weekly_chg is None:     delta = 0
    elif weekly_chg >= 1.0:    delta = 2
    elif weekly_chg >= 0.3:    delta = 1
    elif weekly_chg <= -1.0:   delta = -3
    elif weekly_chg <= -0.3:   delta = -2
    else:                       delta = 0

    return max(-5, min(base + delta, 5))


def _score_shares_pct(pct):
    """
    佔股本比重評分（0 ~ +8 分）。★ v11.47（K21：籌碼集中指標擴充）
    pct: float，連續買超期間累計張數 佔 該股集保總股數(股本估計值) 的比重（%）。
    用意：籌碼集中度%（買超張數/當日成交量）反映的是「當天買盤有多兇」，
    但同一天買超金額大的通常是大型股，佔股本比重天生就低；
    佔股本比重% 換一個基期（股本），衡量「這波連續買超，法人到底吃下了多少籌碼」，
    跟籌碼集中度%互補，不重複扣分/加分同一件事。
    資料不足（pct 為 "" 或 None）時回傳 0（中性，不加不扣）。
    門檻可調：SHARES_PCT_HIGH/MID/LOW（config.py，預設 3.0% / 1.5% / 0.5%）
    """
    try:
        pct = float(pct)
    except (TypeError, ValueError):
        return 0
    if pct >= SHARES_PCT_HIGH:
        return 8
    elif pct >= SHARES_PCT_MID:
        return 5
    elif pct >= SHARES_PCT_LOW:
        return 2
    return 0


def _dealer_label(d_consec):
    """自營商連續買超標記"""
    if d_consec >= 5:  return f"🔥 自營{d_consec}天"
    elif d_consec >= 3: return f"⭐ 自營{d_consec}天"
    elif d_consec > 0:  return f"自營{d_consec}天"
    return ""


def _score_net_amount(amount):
    """
    今日法人買超金額評分（0~8分）。★ v11.18
    amount: 今日三法人買超張數 × 均價 × 1000（元）
    門檻以台灣股市常見法人操作規模設定，大型/小型股皆適用。
    """
    if not amount or amount <= 0:
        return 0
    if amount >= 500_000_000:   return 8   # 5億以上
    if amount >= 200_000_000:   return 6   # 2億以上
    if amount >= 100_000_000:   return 4   # 1億以上
    if amount >= 30_000_000:    return 2   # 3千萬以上
    return 1                               # 未達3千萬


def _score_momentum(chg_pct):
    """
    當日漲跌% 動能評分（-2 ~ +5 分）。★ v11.21
    法人持續買進 + 當日股價也強 → 加分；弱勢下跌 → 小扣分。
    避免給太高分以免過度追高，上限 +5。
    """
    if chg_pct >= 5.0:  return 5   # 強勢大漲
    if chg_pct >= 3.0:  return 4
    if chg_pct >= 1.5:  return 3
    if chg_pct >= 0.5:  return 2
    if chg_pct >= 0.0:  return 1   # 小漲或平盤
    if chg_pct >= -1.5: return 0   # 小跌，中性
    if chg_pct >= -3.0: return -1
    return -2                       # 大跌


# ═══════════════════════════════════════════════
# ★ v11.52 新舊評分公式(v1舊/v2新)並行比較（T42）
# 背景：2026/09/17 用「回測勝率」矩陣分析後，發現 v1（目前正式上線）有幾個因子的
# 評分方向跟回測結果對不起來（例如爆量給最高分，但回測顯示爆量表現最差）。
# 這裡新增 v2 公式（本次改進方案①②③④⑤），並行計算但「不」取代 v1 的實際選股：
# update_recommendation() 依然用 v1 分數決定主榜/觀察組要推薦哪幾支股票，
# v2 分數只是額外記錄下來，供之後回測比較用。
#
# ★ 這樣設計解決了「用歷史資料事後重算分數比較」的先天問題：backtest.py 原本的
# 新舊公式比較只能在「v1已經選過的股票池」裡重新排序，沒辦法反映 v2 真正會選出
# 但 v1 篩掉的股票；這裡是在正式選股當下，對「v1主榜+觀察組通過篩選的整批候選股」
# 同步套用 v2 公式重新排名，找出「v2會選、但v1沒選進主榜/觀察組」的股票，
# 額外寫入「明日關注」的「🆕 v2評分限定候選」區塊並照樣追蹤 T+1~T+5 表現，
# 之後才有 v2 真正選股邏輯下的、非事後重算的勝率資料可以驗證。
#
# 改動對照（同 backtest.py v1.8 的版本，正式環境這裡改用真值算，比回測用重建近似值更準）：
#   1. 量比：v1爆量(≥3倍)給最高分 → v2改1~2倍溫和放量給最高分，爆量降分
#   2. 融資趨勢：v1「大減」比「減」分高 → v2縮小差距並反轉排序
#   3. 連續天數矩陣：v1單調遞增 → v2改倒U型（3~5天甜蜜點，6~10天回落）
#   4. 買超加速度：v1只佔0~3分 → v2加大到-2~+8分
#   5. 振幅%：v1沒有這個因子 → v2新增，範圍-5~+5分
# ═══════════════════════════════════════════════

def _score_matrix_v2(consec, chip_lbl, today_amount=0, dampen=1.0):
    """連續天數×籌碼集中度矩陣（v2：倒U型，3~5天甜蜜點，6~10天回落）。大型股補償邏輯與v1相同。"""
    if chip_lbl == "🔵 高度集中":
        if consec <= 2:    base = 20
        elif consec <= 5:  base = 40
        elif consec <= 10: base = 24
        else:              base = 33
    elif chip_lbl == "🟦 中度集中":
        if consec <= 2:    base = 12
        elif consec <= 5:  base = 27
        elif consec <= 10: base = 16
        else:              base = 22
    else:  # 偏低
        if consec <= 2:    base = 3
        elif consec <= 5:  base = 10
        elif consec <= 10: base = 5
        else:              base = 8
        try:
            amt = float(today_amount) if today_amount else 0
        except (ValueError, TypeError):
            amt = 0
        if amt >= 300_000_000:
            base = min(int(base * 2 + 0.5), 27)
        elif amt >= 100_000_000:
            base = min(int(base * 1.5 + 0.5), 20)
    return int(base * dampen)


def _score_volume_ratio_v2(vr):
    """量比評分（v2：1~2倍溫和放量給最高分，爆量降分，回測顯示爆量表現最差）"""
    if vr is None or vr == "": return 3
    try:
        vr = float(vr)
    except (ValueError, TypeError):
        return 2
    if vr >= 3.0: return 1
    if vr >= 2.0: return 4
    if vr >= 1.0: return 7
    if vr >= 0.5: return 4
    return 2


def _score_margin_trend_v2(margin_trend):
    """融資趨勢評分（v2：回測顯示「大減」勝率反而低於「減」，縮小差距並反轉排序）"""
    s = str(margin_trend).strip()
    if not s or s == "➡ 持平":
        return 0
    if "↘" in s: return 3 if "大減" in s else 6
    if "↗" in s: return -6 if "大增" in s else -3
    return 0


def _score_accel_v2(accel_label):
    """買超加速度評分（v2：加大到-2~+8分，🚀加速是回測樣本夠大、訊號最強的因子）"""
    s = str(accel_label).strip()
    if not s: return 1
    if "🚀" in s: return 8
    if "📈" in s: return 4
    if "➡" in s: return 1
    if "📉" in s: return -2
    return 1


def _score_amplitude_v2(amplitude):
    """振幅%評分（v2新增因子，v1沒有；回測顯示2~5%表現最好，≥5%表現最差）"""
    v = str(amplitude).strip()
    if not v: return 0
    try:
        a = float(v.replace("⚡", "").replace("%", ""))
    except ValueError:
        return 0
    if a < 2:   return 2
    elif a < 5: return 5
    else:       return -5


def score_stock_v2(row, dampen=1.0):
    """
    v2版綜合評分：過濾條件與 score_stock() 完全相同（本次改進方案沒有動過濾邏輯），
    差異只在矩陣/量比/融資趨勢/買超加速度四項改用新公式，並新增振幅%評分。
    融資健康度/出貨風險/融券趨勢/集保大戶/今日買超金額/當日動能/佔股本比重維持不變。
    ⚠️ 目前僅供比較用，不驅動實際選股（update_recommendation 仍用 score_stock()）。
    """
    code         = _ana_cell(row, "代號")
    signal       = _ana_cell(row, "訊號")
    risk         = _ana_cell(row, "出貨風險")
    accel_label  = _ana_cell(row, "買超加速度")
    chip_lbl     = _ana_cell(row, "籌碼集中度評級")
    health       = _ana_cell(row, "融資健康度")
    vr_raw       = _ana_cell(row, "量比", default=None)
    tdcc_raw     = _ana_cell(row, "集保大戶")
    short_trend  = _ana_cell(row, "融券趨勢")
    today_amount = _ana_cell(row, "今日買超金額", default=0)
    amplitude    = _ana_cell(row, "振幅%")
    margin_trend = _ana_cell(row, "融資趨勢")
    shares_pct   = _ana_cell(row, "佔股本比重%", default=None)
    try:
        today_amount = float(today_amount) if today_amount else 0
    except (ValueError, TypeError):
        today_amount = 0
    try:
        volume_ratio = float(vr_raw) if (vr_raw is not None and vr_raw != "") else None
    except (ValueError, TypeError):
        volume_ratio = None

    tdcc_big_pct, tdcc_weekly_chg = None, None
    if tdcc_raw:
        m_pct = re.search(r"([\d.]+)%", str(tdcc_raw))
        m_chg = re.search(r"[↑↓➡]([\d.]+)", str(tdcc_raw))
        if m_pct:
            tdcc_big_pct = float(m_pct.group(1))
        if m_chg:
            sign = 1 if "↑" in str(tdcc_raw) else (-1 if "↓" in str(tdcc_raw) else 0)
            tdcc_weekly_chg = sign * float(m_chg.group(1))

    _finance_codes = set(SECTOR_MAP.get("金融", []))
    if is_etf_code(code):               return None
    if code in _finance_codes:          return None
    if "🔴 今日賣超" in str(signal):     return None
    if not chip_lbl:                     return None
    if risk == "🔴 高":                  return None

    try:
        close_val = float(str(_ana_cell(row, "現價")).replace(",", ""))
        if close_val > 400:              return None
    except (ValueError, TypeError):
        pass

    chg_str = str(_ana_cell(row, "當日漲跌%")).replace("%", "").replace("+", "").strip()
    try:
        chg = float(chg_str)
        if chg > 8.0:                    return None
    except (ValueError, TypeError):
        pass

    consec = max(
        int(_ana_cell(row, "外資連續天數"))   if str(_ana_cell(row, "外資連續天數")).isdigit()   else 0,
        int(_ana_cell(row, "投信連續天數"))   if str(_ana_cell(row, "投信連續天數")).isdigit()   else 0,
        int(_ana_cell(row, "自營商連續天數")) if str(_ana_cell(row, "自營商連續天數")).isdigit() else 0,
    )
    if consec == 0: return None

    try:
        chg_val = float(str(_ana_cell(row, "當日漲跌%")).replace("%", "").replace("+", "").strip())
    except (ValueError, TypeError):
        chg_val = 0.0

    score = (
        _score_matrix_v2(consec, chip_lbl, today_amount, dampen) +
        _score_margin(health) +
        _score_risk(risk) +
        _score_volume_ratio_v2(volume_ratio) +
        _score_accel_v2(accel_label) +
        _score_short_trend(short_trend) +
        _score_tdcc(tdcc_big_pct, tdcc_weekly_chg) +
        _score_net_amount(today_amount) +
        _score_momentum(chg_val) +
        _score_margin_trend_v2(margin_trend) +
        _score_shares_pct(shares_pct) +
        _score_amplitude_v2(amplitude)
    )
    return max(0, min(score, 100))


def score_stock_relaxed_v2(row, dampen=1.0):
    """v2版觀察組評分：過濾條件與 score_stock_relaxed() 相同，評分公式差異同 score_stock_v2()。"""
    code         = _ana_cell(row, "代號")
    signal       = _ana_cell(row, "訊號")
    risk         = _ana_cell(row, "出貨風險")
    accel_label  = _ana_cell(row, "買超加速度")
    chip_lbl     = _ana_cell(row, "籌碼集中度評級")
    health       = _ana_cell(row, "融資健康度")
    vr_raw       = _ana_cell(row, "量比", default=None)
    tdcc_raw     = _ana_cell(row, "集保大戶")
    short_trend  = _ana_cell(row, "融券趨勢")
    today_amount = _ana_cell(row, "今日買超金額", default=0)
    amplitude    = _ana_cell(row, "振幅%")
    margin_trend = _ana_cell(row, "融資趨勢")
    shares_pct   = _ana_cell(row, "佔股本比重%", default=None)
    try:
        today_amount = float(today_amount) if today_amount else 0
    except (ValueError, TypeError):
        today_amount = 0
    try:
        volume_ratio = float(vr_raw) if (vr_raw is not None and vr_raw != "") else None
    except (ValueError, TypeError):
        volume_ratio = None

    tdcc_big_pct, tdcc_weekly_chg = None, None
    if tdcc_raw:
        m_pct = re.search(r"([\d.]+)%", str(tdcc_raw))
        m_chg = re.search(r"[↑↓➡]([\d.]+)", str(tdcc_raw))
        if m_pct:
            tdcc_big_pct = float(m_pct.group(1))
        if m_chg:
            sign = 1 if "↑" in str(tdcc_raw) else (-1 if "↓" in str(tdcc_raw) else 0)
            tdcc_weekly_chg = sign * float(m_chg.group(1))

    _finance_codes = set(SECTOR_MAP.get("金融", []))
    if is_etf_code(code):              return None
    if code in _finance_codes:         return None
    if "🔴 今日賣超" in str(signal):    return None
    if not chip_lbl:                    return None
    # 不過濾出貨風險🔴、不過濾現價>400、不過濾漲幅>8%（同 score_stock_relaxed）

    consec = max(
        int(_ana_cell(row, "外資連續天數"))   if str(_ana_cell(row, "外資連續天數")).isdigit()   else 0,
        int(_ana_cell(row, "投信連續天數"))   if str(_ana_cell(row, "投信連續天數")).isdigit()   else 0,
        int(_ana_cell(row, "自營商連續天數")) if str(_ana_cell(row, "自營商連續天數")).isdigit() else 0,
    )
    if consec == 0: return None

    try:
        chg_val = float(str(_ana_cell(row, "當日漲跌%")).replace("%", "").replace("+", "").strip())
    except (ValueError, TypeError):
        chg_val = 0.0

    score = (
        _score_matrix_v2(consec, chip_lbl, today_amount, dampen) +
        _score_margin(health) +
        _score_risk(risk) +
        _score_volume_ratio_v2(volume_ratio) +
        _score_accel_v2(accel_label) +
        _score_short_trend(short_trend) +
        _score_tdcc(tdcc_big_pct, tdcc_weekly_chg) +
        _score_net_amount(today_amount) +
        _score_momentum(chg_val) +
        _score_margin_trend_v2(margin_trend) +
        _score_shares_pct(shares_pct) +
        _score_amplitude_v2(amplitude)
    )
    return max(0, min(score, 100))


def score_stock(row, dampen=1.0):
    """
    輸入 build_row 產出的 row，回傳綜合評分（0~100）。
    ★ v11.46 全部改用 ANALYSIS_IDX/_ana_cell 具名讀取，不再靠人工對照 ANALYSIS_HEADERS 數 index
    （過去 row[25]/row[26]/row[28]/row[29]/row[30]/row[31] 的位置對照曾經搞混，
    造成 v11.37 的實際計分 bug：融資健康度誤讀成融券餘額、量比誤讀成融資健康度字串）。

    v11.2 過濾邏輯：
      移除「漲幅 ≤2%」門檻（避免錯殺法人剛開始佈局的股票）
      改為「漲幅 >8%」上限（避免追高）
      新增「出貨風險🔴」過濾

    ★ v11.35 dampen：大盤警訊🟡/🔴時由呼叫端傳入 <1.0 係數，
      對「籌碼集中度×連續天數」矩陣分數（40分）降權，其餘因子不受影響。
    """
    code         = _ana_cell(row, "代號")
    signal       = _ana_cell(row, "訊號")
    risk         = _ana_cell(row, "出貨風險")
    accel_label  = _ana_cell(row, "買超加速度")
    chip_lbl     = _ana_cell(row, "籌碼集中度評級")
    health       = _ana_cell(row, "融資健康度")
    vr_raw       = _ana_cell(row, "量比", default=None)
    tdcc_raw     = _ana_cell(row, "集保大戶")
    short_trend  = _ana_cell(row, "融券趨勢")
    today_amount = _ana_cell(row, "今日買超金額", default=0)
    amplitude    = _ana_cell(row, "振幅%")
    margin_trend = _ana_cell(row, "融資趨勢")
    shares_pct   = _ana_cell(row, "佔股本比重%", default=None)   # ★ v11.47
    try:
        today_amount = float(today_amount) if today_amount else 0
    except (ValueError, TypeError):
        today_amount = 0
    try:
        volume_ratio = float(vr_raw) if (vr_raw is not None and vr_raw != "") else None
    except (ValueError, TypeError):
        volume_ratio = None

    # ★ v11.15 解析集保大戶欄位（格式：「72.3%（↑0.8）」）
    tdcc_big_pct, tdcc_weekly_chg = None, None
    if tdcc_raw:
        m_pct = re.search(r"([\d.]+)%", str(tdcc_raw))
        m_chg = re.search(r"[↑↓➡]([\d.]+)", str(tdcc_raw))
        if m_pct:
            tdcc_big_pct = float(m_pct.group(1))
        if m_chg:
            sign = 1 if "↑" in str(tdcc_raw) else (-1 if "↓" in str(tdcc_raw) else 0)
            tdcc_weekly_chg = sign * float(m_chg.group(1))

    # ── 過濾條件 ──────────────────────────────────────
    _finance_codes = set(SECTOR_MAP.get("金融", []))
    if is_etf_code(code):               return None   # ETF 不推
    if code in _finance_codes:          return None   # 金融股不推（波動小、法人長期持有）
    if "🔴 今日賣超" in str(signal):     return None   # 今日賣超
    if not chip_lbl:                     return None   # 無集中度資料
    if risk == "🔴 高":                  return None   # 出貨風險高，不推

    # 現價上限：> 400 元不推（價格過高，散戶參與度低）
    try:
        close_val = float(str(_ana_cell(row, "現價")).replace(",", ""))
        if close_val > 400:              return None
    except (ValueError, TypeError):
        pass

    # 漲幅上限：當日已漲超過 8% 視為追高，不推
    chg_str = str(_ana_cell(row, "當日漲跌%")).replace("%", "").replace("+", "").strip()
    try:
        chg = float(chg_str)
        if chg > 8.0:                    return None
    except (ValueError, TypeError):
        pass   # 無法解析漲幅（N/A等）→ 不過濾，讓評分決定

    # 取三法人最大連續天數作為代表
    consec = max(
        int(_ana_cell(row, "外資連續天數"))   if str(_ana_cell(row, "外資連續天數")).isdigit()   else 0,
        int(_ana_cell(row, "投信連續天數"))   if str(_ana_cell(row, "投信連續天數")).isdigit()   else 0,
        int(_ana_cell(row, "自營商連續天數")) if str(_ana_cell(row, "自營商連續天數")).isdigit() else 0,
    )
    if consec == 0: return None

    # ★ v11.21 當日漲跌%→動能分
    try:
        chg_val = float(str(_ana_cell(row, "當日漲跌%")).replace("%", "").replace("+", "").strip())
    except (ValueError, TypeError):
        chg_val = 0.0

    score = (
        _score_matrix(consec, chip_lbl, today_amount, dampen) +  # 40分（★v11.22 大型股補償／★v11.35 情境降權）
        _score_margin(health) +                # 25分
        _score_risk(risk) +                    # 15分
        _score_volume_ratio(volume_ratio) +    # 7分
        _score_accel(accel_label) +            # 3分
        _score_short_trend(short_trend) +      # -8 ~ +8分
        _score_tdcc(tdcc_big_pct, tdcc_weekly_chg) +  # ★ v11.15 -5 ~ +5分
        _score_net_amount(today_amount) +      # ★ v11.18 0~8分
        _score_momentum(chg_val) +             # ★ v11.21 -2 ~ +5分
        _score_margin_trend(margin_trend) +    # ★ v11.29 -6 ~ +6分
        _score_shares_pct(shares_pct)          # ★ v11.47 0~+8分（K21：佔股本比重）
    )
    return max(0, min(score, 100))


def score_stock_relaxed(row, dampen=1.0):
    """
    ★ v11.21 觀察組用：放鬆過濾條件的評分版本。
    取消：出貨風險🔴過濾、現價>400過濾。
    保留：ETF過濾、今日賣超過濾、consec==0過濾。
    評分邏輯與 score_stock 相同（包含動能分）。
    ★ v11.35 dampen：同 score_stock，大盤警訊🟡/🔴時降權矩陣分數。
    ★ v11.46 改用 ANALYSIS_IDX/_ana_cell 具名讀取，同 score_stock。
    """
    code         = _ana_cell(row, "代號")
    signal       = _ana_cell(row, "訊號")
    risk         = _ana_cell(row, "出貨風險")
    accel_label  = _ana_cell(row, "買超加速度")
    chip_lbl     = _ana_cell(row, "籌碼集中度評級")
    health       = _ana_cell(row, "融資健康度")
    vr_raw       = _ana_cell(row, "量比", default=None)
    tdcc_raw     = _ana_cell(row, "集保大戶")
    short_trend  = _ana_cell(row, "融券趨勢")
    today_amount = _ana_cell(row, "今日買超金額", default=0)
    margin_trend = _ana_cell(row, "融資趨勢")
    shares_pct   = _ana_cell(row, "佔股本比重%", default=None)   # ★ v11.47
    try:
        today_amount = float(today_amount) if today_amount else 0
    except (ValueError, TypeError):
        today_amount = 0
    try:
        volume_ratio = float(vr_raw) if (vr_raw is not None and vr_raw != "") else None
    except (ValueError, TypeError):
        volume_ratio = None

    tdcc_big_pct, tdcc_weekly_chg = None, None
    if tdcc_raw:
        m_pct = re.search(r"([\d.]+)%", str(tdcc_raw))
        m_chg = re.search(r"[↑↓➡]([\d.]+)", str(tdcc_raw))
        if m_pct:
            tdcc_big_pct = float(m_pct.group(1))
        if m_chg:
            sign = 1 if "↑" in str(tdcc_raw) else (-1 if "↓" in str(tdcc_raw) else 0)
            tdcc_weekly_chg = sign * float(m_chg.group(1))

    # 放鬆版過濾（只過濾 ETF、今日賣超、無集中度、consec==0）
    _finance_codes = set(SECTOR_MAP.get("金融", []))
    if is_etf_code(code):              return None
    if code in _finance_codes:         return None
    if "🔴 今日賣超" in str(signal):    return None
    if not chip_lbl:                    return None
    # 不過濾出貨風險🔴、不過濾現價>400、不過濾漲幅>8%

    consec = max(
        int(_ana_cell(row, "外資連續天數"))   if str(_ana_cell(row, "外資連續天數")).isdigit()   else 0,
        int(_ana_cell(row, "投信連續天數"))   if str(_ana_cell(row, "投信連續天數")).isdigit()   else 0,
        int(_ana_cell(row, "自營商連續天數")) if str(_ana_cell(row, "自營商連續天數")).isdigit() else 0,
    )
    if consec == 0: return None

    try:
        chg_val = float(str(_ana_cell(row, "當日漲跌%")).replace("%", "").replace("+", "").strip())
    except (ValueError, TypeError):
        chg_val = 0.0

    score = (
        _score_matrix(consec, chip_lbl, today_amount, dampen) +  # ★ v11.22／★ v11.35
        _score_margin(health) +
        _score_risk(risk) +
        _score_volume_ratio(volume_ratio) +
        _score_accel(accel_label) +
        _score_short_trend(short_trend) +
        _score_tdcc(tdcc_big_pct, tdcc_weekly_chg) +
        _score_net_amount(today_amount) +
        _score_momentum(chg_val) +
        _score_margin_trend(margin_trend) +    # ★ v11.29
        _score_shares_pct(shares_pct)          # ★ v11.47 0~+8分（K21：佔股本比重）
    )
    return max(0, min(score, 100))


def update_recommendation(ss, date_str, all_rows, cached_futures=""):
    """
    從 all_rows（build_row 產出）計算評分，
    取前5名寫入「明日關注」工作表（prepend 累積）。
    ★ v11.6：區塊頂部加入外資期貨未平倉燈號。
    cached_futures: 快取內的期貨燈號字串，有值就直接用，否則重打 API。
    回傳 futures_line（供 main 存回快取）。
    """
    disp = fmt_date(date_str)

    # ★ v11.6 期貨燈號：快取有值就直接用，否則打 API
    if cached_futures:
        futures_line = cached_futures
        print(f"  {futures_line}（快取）")
    else:
        print("  📡 抓取外資期貨未平倉...")
        futures_info = fetch_futures_two_days(date_str)
        if futures_info:
            net, signal, delta_str = futures_info
            sign = "+" if net >= 0 else ""
            futures_line = f"外資大台指淨部位：{signal} {sign}{net:,} 口　{delta_str}"
        else:
            futures_line = "外資大台指淨部位：⚠️ 資料取得失敗"
        print(f"  {futures_line}")

    # ★ v11.34 大盤警訊彙總（外資期貨變化 / 融資異常放大 / 出貨風險紅燈）
    # ★ v11.72 T73：大盤單日跌幅與三大法人合計納入警訊；各抓一次，取不到就傳 None（略過，行為與 v11.71 相同）
    _alert_index_pct, _alert_inst_total = None, None
    try:
        _alert_index_pct = fetch_market_index(date_str)
    except Exception as _e:
        print(f"  ⚠️ 警訊：加權指數漲跌幅取得失敗（{_e}），略過大盤跌幅項")
    try:
        _inst = fetch_market_institutional(date_str)
        if _inst and _inst.get("合計") is not None:
            _alert_inst_total = float(_inst["合計"])
    except Exception as _e:
        print(f"  ⚠️ 警訊：三大法人合計取得失敗（{_e}），略過法人賣超項")
    alert_level, alert_line, alert_margin_codes, alert_ship_codes = calc_market_alert(
        all_rows, futures_line, index_pct=_alert_index_pct, inst_total=_alert_inst_total)
    print(f"  {alert_line}")

    # ★ v11.75 大盤趨勢：只附加在「明日關注」警訊橫幅尾端（顯示用）；警訊等級、降權、「警訊」工作表都不受影響
    banner_alert_line = alert_line
    try:
        _trend_txt = index_trend_text(date_str)
        if _trend_txt:
            banner_alert_line = f"{alert_line}　{_trend_txt}"
            print(f"  {_trend_txt}")
    except Exception as _e:
        print(f"  ⚠️ 大盤趨勢文字取得失敗（不影響推薦與警訊）：{_e}")

    # ★ v11.35 依警訊等級決定評分降權係數（只影響籌碼集中度×連續天數矩陣分數）
    _score_dampen = ALERT_DAMPEN_FACTOR.get(alert_level, 1.0)
    if _score_dampen < 1.0:
        print(f"  ⚙️ 情境降權啟動：籌碼集中度/連續天數矩陣分數 ×{_score_dampen}（依據 {alert_level} 警訊）")

    # ★ v11.21 振幅標記輔助
    def _amp_label(row):
        try:
            _amp_raw = _ana_cell(row, "振幅%")
            amp = float(_amp_raw) if _amp_raw != "" else 0.0
        except (ValueError, TypeError):
            amp = 0.0
        return f"⚡{amp:.1f}%" if amp >= 5.0 else (f"{amp:.1f}%" if amp > 0 else "")

    # ★ v11.26 重大訊息：預載近3天命中代號
    _all_codes = {_ana_cell(row, "代號") for row in all_rows}
    try:
        _news_map = load_news_for_codes(ss, _all_codes, date_str, days=3)
    except Exception:
        _news_map = {}

    # ★ v11.56 目標價前置：回測統計漲幅 + 近20日收盤高點（兩者各讀一次工作表，失敗不影響推薦）
    try:
        _gain_pct, _gain_n, _gain_note = _calc_target_gain_pct(ss)
    except Exception as e:
        _gain_pct, _gain_n, _gain_note = TARGET_GAIN_DEFAULT_PCT, 0, f"預設值（計算失敗：{e}）"
    try:
        _high_map = _calc_high_n_map(load_price_history(ss), _all_codes)
    except Exception:
        _high_map = {}
    print(f"  🎯 目標價基準：漲幅 {_gain_pct}%（{_gain_note}）／停損 −{STOP_BELOW_PCT}%／"
          f"近{TARGET_HIGH_LOOKBACK}日高點有值 {sum(1 for v in _high_map.values() if v)}/{len(_high_map)} 支")

    # 計算評分，過濾不合格
    scored = []
    watch_scored = []   # ★ v11.21 觀察組（放鬆限制）
    for row in all_rows:
        code     = _ana_cell(row, "代號")
        name     = _ana_cell(row, "股票名稱")
        consec   = max(
            int(_ana_cell(row, "外資連續天數"))   if str(_ana_cell(row, "外資連續天數")).isdigit()   else 0,
            int(_ana_cell(row, "投信連續天數"))   if str(_ana_cell(row, "投信連續天數")).isdigit()   else 0,
            int(_ana_cell(row, "自營商連續天數")) if str(_ana_cell(row, "自營商連續天數")).isdigit() else 0,
        )
        d_consec = int(_ana_cell(row, "自營商連續天數")) if str(_ana_cell(row, "自營商連續天數")).isdigit() else 0
        chip_pct = _ana_cell(row, "籌碼集中度%")
        chip_lbl = _ana_cell(row, "籌碼集中度評級")
        risk     = _ana_cell(row, "出貨風險")
        health   = _ana_cell(row, "融資健康度")
        close    = _ana_cell(row, "現價")
        chg_pct  = _ana_cell(row, "當日漲跌%")
        dealer   = _dealer_label(d_consec)
        # ★ v11.26 重大訊息標記
        news_tags = _news_map.get(code, [])
        if "利多" in news_tags:
            dealer = (dealer + " 📢利多").strip()
        elif "利空" in news_tags:
            dealer = (dealer + " 📢利空").strip()
        amp_lbl  = _amp_label(row)
        risk_disp = f"{risk} ⚠️" if risk == "🔴 高" else risk
        # ★ v11.41/v11.42 推薦買進價位：法人加權成本價 + 5日均線
        cost_wavg = _ana_cell(row, "法人加權成本價")
        ma5_value = _ana_cell(row, "5日均線價")
        buy_label, buy_low, buy_high = _buy_price_info(cost_wavg, ma5_value, close)
        # ★ v11.45 量比/融券趨勢/融資趨勢：三者都已是評分公式的一部分，
        #   過去只算分沒往下傳給「明日關注」，這裡補上，backtest.py 才有辦法接進去開切面（T39）
        vol_ratio     = _ana_cell(row, "量比")
        short_trend   = _ana_cell(row, "融券趨勢")
        margin_trend  = _ana_cell(row, "融資趨勢")
        shares_pct    = _ana_cell(row, "佔股本比重%")   # ★ v11.47
        # ★ v11.56 目標價/停損價/風報比
        tgt_price, stop_price, rr_ratio = _target_stop_info(buy_low, close, _high_map.get(code), _gain_pct, buy_high)

        s = score_stock(row, dampen=_score_dampen)
        if s is not None:
            # ★ v11.52 T42：同步算 v2 分數存進「另一版本評分」，不影響 s 決定的實際選股結果
            s2 = score_stock_v2(row, dampen=_score_dampen)
            # ★ v11.46 改用 _make_rec_row(dict) 依 REC_IDX 組列，不再靠手動排列的 list 位置
            #   （原本這裡曾因為 dealer/amp_lbl 手動排列順序對調而寫錯欄位，見 v11.37 修正）
            r = _make_rec_row({
                "代號": code, "股票名稱": name, "評分": s, "連續天數": consec,
                "籌碼集中度%": chip_pct, "籌碼集中度評級": chip_lbl,
                "出貨風險": risk_disp, "融資健康度": health,
                "現價": close, "當日漲跌%": chg_pct, "振幅%": amp_lbl, "自營商標記": dealer,
                "推薦買進價位": buy_label, "買進區間低": buy_low, "買進區間高": buy_high,
                "量比": vol_ratio, "融資趨勢": margin_trend, "融券趨勢": short_trend,
                "佔股本比重%": shares_pct,   # ★ v11.47
                "另一版本評分": s2 if s2 is not None else "", "評分公式版本": "v1",   # ★ v11.52 T42
                "目標價": tgt_price, "停損價": stop_price, "風報比": rr_ratio,        # ★ v11.56
            })
            scored.append((s, r))

        # ★ v11.21 觀察組：放鬆過濾（允許風險中/高、允許>400元、允許ETF外其他）
        # 只要 consec >= 1，有集中度資料，今日非賣超，且非ETF
        if (not is_etf_code(code) and consec >= 1 and chip_lbl and
                "🔴 今日賣超" not in str(_ana_cell(row, "訊號")) and s is None):
            # s is None 代表被主榜過濾掉的（高風險/高價等），重算放鬆版評分
            sw = score_stock_relaxed(row, dampen=_score_dampen)
            if sw is not None:
                # ★ v11.52 T42：同步算 v2 放鬆版分數
                sw2 = score_stock_relaxed_v2(row, dampen=_score_dampen)
                rw = _make_rec_row({
                    "代號": code, "股票名稱": name, "評分": sw, "連續天數": consec,
                    "籌碼集中度%": chip_pct, "籌碼集中度評級": chip_lbl,
                    "出貨風險": risk_disp, "融資健康度": health,
                    "現價": close, "當日漲跌%": chg_pct, "振幅%": amp_lbl, "自營商標記": dealer,
                    "推薦買進價位": buy_label, "買進區間低": buy_low, "買進區間高": buy_high,
                    "量比": vol_ratio, "融資趨勢": margin_trend, "融券趨勢": short_trend,
                    "佔股本比重%": shares_pct,   # ★ v11.47
                    "另一版本評分": sw2 if sw2 is not None else "", "評分公式版本": "v1",   # ★ v11.52 T42
                    "目標價": tgt_price, "停損價": stop_price, "風報比": rr_ratio,        # ★ v11.56
                })
                watch_scored.append((sw, rw))

    # 依評分降冪，取前5；觀察組另取前5（排除已在主榜的代號）
    # ★ v11.46 r 現在是完整長度的 RECOMMEND_HEADERS 列（含「排名」欄位空位），
    #   所以取代號要用 REC_IDX["代號"]，不能再假設是 r[0]（r[0] 現在是排名欄）
    scored.sort(key=lambda x: x[0], reverse=True)
    top5 = scored[:5]
    top5_codes = {r[REC_IDX["代號"]] for _, r in top5}

    watch_scored.sort(key=lambda x: x[0], reverse=True)
    watch5 = [x for x in watch_scored if x[1][REC_IDX["代號"]] not in top5_codes][:5]

    # ★ v11.52 T42：從「v1主榜+觀察組通過篩選的整批候選股」（scored ∪ watch_scored，
    # 不只是取前5後的 top5/watch5）依「另一版本評分」(v2分數) 重新排序，
    # 找出「v2會選、但v1完全沒選進主榜/觀察組」的股票——這樣後續才有 v2 真正選股邏輯下、
    # 非事後重算的勝率資料可以驗證（解決 backtest.py 事後重算只能在v1選過的池子裡排序的先天限制）。
    v1_selected_codes = top5_codes | {x[1][REC_IDX["代號"]] for x in watch5}
    _v2_pool = [(r[REC_IDX["另一版本評分"]], r) for _, r in (scored + watch_scored)
                if r[REC_IDX["另一版本評分"]] != ""]
    _v2_pool.sort(key=lambda x: x[0], reverse=True)
    # ★ v11.54 修正：原本只看「v2排名前5名」再篩掉v1已選過的，但v1/v2共用大部分評分因子
    # （融資健康度/出貨風險/融券趨勢/佔股本比重完全相同，只有矩陣/量比/融資趨勢/加速度/振幅五項不同），
    # v2的前5名本來就會跟v1名單高度重疊，篩完常常只剩1、2筆，沒辦法真正驗證v2的選股能力。
    # 改成往下掃「整個」v2排序池，直到湊滿5筆v1完全沒選過的股票，而不是只看v2排名前5名。
    v2_only = []   # v2選中、但不在v1主榜+觀察組裡的股票
    _seen_v2_only = set()
    for v2_score, r in _v2_pool:
        if len(v2_only) >= 5:
            break
        code_ = r[REC_IDX["代號"]]
        if code_ not in v1_selected_codes and code_ not in _seen_v2_only:
            # 複製一份，把「評分」換成v2分數，「另一版本評分」換成v1分數，標記評分公式版本=v2
            r2 = list(r)
            r2[REC_IDX["評分"]] = v2_score
            r2[REC_IDX["另一版本評分"]] = r[REC_IDX["評分"]]   # 原本存的是v1分數
            r2[REC_IDX["評分公式版本"]] = "v2"
            v2_only.append((v2_score, r2))
            _seen_v2_only.add(code_)

    # ★ v11.65 個股月線：只替最終入選的列（主榜、觀察組、v2限定候選，約 15 檔）附加月線位置文字
    try:
        _ma_pairs = ([("主榜", r) for _, r in top5] + [("觀察組", r) for _, r in watch5]
                     + [("v2限定候選", r2) for _, r2 in v2_only])
        attach_ma20_suffix([r for _, r in _ma_pairs], date_str, labels=[g for g, _ in _ma_pairs])
    except Exception as e:
        print(f"  ⚠️ 個股月線附加失敗（不影響推薦）：{e}")

    n_cols = len(RECOMMEND_HEADERS)
    ws = get_or_create(ss, "明日關注", n_cols)
    _unmerge_all_before_write(ws, n_cols)   # ★ v11.61 先解除舊合併，再寫入（避免新資料落在殘留合併範圍而被吃掉）
    from datetime import datetime, timedelta
    _cutoff = (datetime.strptime(date_str, "%Y%m%d") - timedelta(days=31)).strftime("%Y/%m/%d")
    purge_old_rows(ws, _cutoff)

    rec_rows = []
    for rank, (score, r) in enumerate(top5, 1):
        r[REC_IDX["排名"]] = rank
        rec_rows.append(r)

    # ★ v11.21 觀察組區塊
    watch_rows = []
    for rank, (score, r) in enumerate(watch5, 1):
        r[REC_IDX["排名"]] = rank
        watch_rows.append(r)

    block = [
        [f"資料日期：{disp} ｜ 明日關注推薦（綜合評分前5名）"] + [""] * (n_cols - 1),
        [futures_line] + [""] * (n_cols - 1),
        [banner_alert_line] + [""] * (n_cols - 1),   # ★ v11.34 大盤警訊摘要列（v11.75 尾端可附大盤趨勢）
        RECOMMEND_HEADERS,
    ] + rec_rows

    if watch_rows:
        block += [
            [f"── ⚠️ 高風險觀察組（條件放寬，僅供參考）"] + [""] * (n_cols - 1),
        ] + watch_rows

    # ★ v11.52 T42：v2評分限定候選區塊（v2公式選中但v1未選進主榜/觀察組，「評分」欄=v2分數）
    #   目的：讓這些股票也一起被「推薦成效/推薦歷史」追蹤 T+1~T+5 表現，
    #   之後才有 v2 真正選股邏輯下、非backtest.py事後重算的勝率資料可驗證
    v2_only_rows = []
    for rank, (score, r2) in enumerate(v2_only, 1):
        r2[REC_IDX["排名"]] = rank
        v2_only_rows.append(r2)
    if v2_only_rows:
        # ★ v11.53 T42 除錯：印出每一列的長度與完整內容，確認寫入 Sheets 前，
        # 記憶體裡的資料是否真的是完整欄數（n_cols）（排除「組資料當下就已經漏欄」的可能性）
        for _rank, _r2 in enumerate(v2_only_rows, 1):
            print(f"  🔍 v2限定候選 debug row{_rank}：長度={len(_r2)}（應為{n_cols}）"
                  f" 內容={_r2}")
        block += [
            [f"── 🆕 v2評分限定候選（新公式選中但v1未入榜，僅供追蹤比較，非正式推薦）"] + [""] * (n_cols - 1),
        ] + v2_only_rows

    prepend_block(ws, block, disp, "資料日期：", n_cols)

    # ★ v11.53 T42 除錯：寫入後立刻回讀，比對 v2限定候選 實際存進 Sheets 的內容
    # 跟「寫入前記憶體裡預期的內容」是否一致，藉此判斷資料到底是在
    # prepend_block()/safe_rewrite() 寫入時遺失，還是之後的 _apply_alert_colors/
    # _apply_banner_merges 造成的（兩者都只動格式/合併，理論上不該動到值，
    # 但先實測排除，不用再猜）
    if v2_only_rows:
        try:
            _after_write = ws.get_all_values()
            for _r2 in v2_only_rows:
                _code_expect = _r2[REC_IDX["代號"]]
                _found = next((row for row in _after_write
                               if len(row) > REC_IDX["代號"] and row[REC_IDX["代號"]] == _code_expect), None)
                if _found is None:
                    print(f"  ❌ v2限定候選 除錯：代號={_code_expect} 寫入後在 Sheets 裡完全找不到這一列！")
                elif _found[REC_IDX["股票名稱"]] != _r2[REC_IDX["股票名稱"]] or len(_found) < n_cols:
                    print(f"  ❌ v2限定候選 除錯：代號={_code_expect} 寫入後資料跟預期不一致"
                          f"（長度={len(_found)}／應{n_cols}，實際內容={_found}）")
                else:
                    print(f"  ✅ v2限定候選 除錯：代號={_code_expect} 寫入後核對正確")
        except Exception as e:
            print(f"  ⚠️ v2限定候選 寫入後回讀驗證失敗（不影響本次執行）：{e}")

    _apply_alert_colors(ws, n_cols)   # ★ v11.34 重新掃描全表，為每一筆「⚠️ 大盤警訊：」列上底色
    _apply_banner_merges(ws, n_cols)  # ★ v11.39 橫幅列合併儲存格，手機閱讀不被截斷

    # ★ v11.34 同步寫入獨立「警訊」工作表，累積歷史方便回顧/回測
    try:
        update_alert_log(ss, date_str, alert_level, alert_line, alert_margin_codes, alert_ship_codes)
    except Exception as e:
        print(f"  ⚠️ 警訊 工作表寫入失敗（不影響明日關注）：{e}")

    top5_names = ', '.join(r[REC_IDX["股票名稱"]] for _, r in top5)
    watch_names = ', '.join(r[REC_IDX["股票名稱"]] for _, r in watch5)
    v2_only_names = ', '.join(r2[REC_IDX["股票名稱"]] for _, r2 in v2_only)
    print(f"  ✅ 明日關注 更新完成（Top5：{top5_names}）")
    if watch_names:
        print(f"  ⚠️ 觀察組：{watch_names}")
    if v2_only_names:
        print(f"  🆕 v2限定候選：{v2_only_names}")
    return futures_line


# ═══════════════════════════════════════════════
# ★ v10.7 推薦成效追蹤
# ═══════════════════════════════════════════════

def _parse_rec_sheet(all_vals, disp_today):
    """
    解析「明日關注」工作表，回傳所有 block：
    { disp: [(代號, 名稱, 評分, 推薦收盤, 組別), ...] }
    跳過今日 block。
    ★ v11.21：識別觀察組 header，記錄 group="觀察組" / "主榜"
    """
    result = {}
    i = 0
    while i < len(all_vals):
        cell = all_vals[i][0] if all_vals[i] else ""
        if cell.startswith("資料日期：") and disp_today not in cell:
            disp = cell.replace("資料日期：", "").split("｜")[0].strip()
            stocks = []
            group = "主榜"   # ★ v11.21 預設主榜
            i += 1
            # 跳過外資期貨行
            if i < len(all_vals) and all_vals[i] and all_vals[i][0].startswith("外資大台"):
                i += 1
            if i < len(all_vals) and all_vals[i] and all_vals[i][0] == "排名":
                i += 1
            while i < len(all_vals):
                row = all_vals[i]
                c0  = row[0] if row else ""
                if c0.startswith("資料日期：") or c0.startswith("─────"):
                    break
                if "高風險觀察組" in c0:     # ★ v11.21 觀察組 header
                    group = "觀察組"
                    i += 1
                    continue
                if "v2評分限定候選" in c0:   # ★ v11.52 T42 v2限定候選 header
                    group = "v2限定候選"
                    i += 1
                    continue
                if c0.startswith("── "):     # 其他分隔行跳過
                    i += 1
                    continue
                _code_cell = _rec_cell(row, "代號")
                if len(row) >= 4 and _code_cell and _code_cell.isdigit():
                    try:
                        _close_cell = _rec_cell(row, "現價")
                        close = float(_close_cell) if _close_cell else 0.0
                    except ValueError:
                        close = 0.0
                    stocks.append((_code_cell, _rec_cell(row, "股票名稱"), _rec_cell(row, "評分"), close, group))
                i += 1
            if stocks:
                result[disp] = stocks
        else:
            i += 1
    return result


# ═══════════════════════════════════════════════
# ★ v11.58 證交所假日行事曆：共用解析 + 與 config.py 比對（只提示、不覆蓋）
# ═══════════════════════════════════════════════
HOLIDAY_CHECK_FILE      = os.path.join(os.path.dirname(os.path.abspath(__file__)), "holiday_check.json")
HOLIDAY_CHECK_OK_DAYS   = 30   # 上次比對一致 → 隔 30 天再比
HOLIDAY_CHECK_DIFF_DAYS = 7    # 上次有差異   → 隔 7 天再提醒（直到你修正為止）


def _parse_twse_date(raw):
    """
    證交所日期欄位 → "YYYYMMDD"；格式不認得回傳 None。
    支援：115/06/19、115年06月19日（民國）、2026-06-19、2026/06/19、2026年06月19日、20260619。
    """
    import re as _re
    from datetime import datetime as _dt
    t = str(raw).strip()
    y = mo = d = None
    m = _re.match(r"^(\d{4})[-/年](\d{1,2})[-/月](\d{1,2})日?$", t)
    if m:
        y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
    else:
        m = _re.match(r"^(\d{2,3})[/年](\d{1,2})[/月](\d{1,2})日?$", t)
        if m:
            y, mo, d = int(m.group(1)) + 1911, int(m.group(2)), int(m.group(3))
        else:
            m = _re.match(r"^(\d{4})(\d{2})(\d{2})$", t)
            if m:
                y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
    if y is None:
        return None
    try:
        return _dt(y, mo, d).strftime("%Y%m%d")
    except ValueError:
        return None


def _is_twse_closure_row(text: str) -> bool:
    """
    證交所行事曆表格除了休市日，還會列「國曆新年開始交易日」「農曆春節前最後交易日」
    「農曆春節後開始交易日」這種說明列——這些日子是**交易日**，不能當成休市日。
    判斷：含「開始交易日／最後交易日」且沒有休市/無交易/放假/補假/結算交割字樣 → 不是休市。
    名稱、說明都空白的列（表格合併儲存格，連續假期的後續日期）視為休市。
    """
    informational = ("開始交易日" in text) or ("最後交易日" in text)
    closed = any(k in text for k in ("休市", "無交易", "放假", "補假", "結算交割"))
    return closed or not informational


def parse_twse_holiday_rows(rows, year=None):
    """回傳 (休市日 {YYYYMMDD: 名稱}, 略過的說明列 {YYYYMMDD: 名稱})。不依賴欄位順序（日期必須在第一欄）。"""
    closures, skipped = {}, {}
    for row in rows or []:
        if not row:
            continue
        ds = _parse_twse_date(row[0])
        if not ds or (year and not ds.startswith(str(year))):
            continue
        text = "".join(str(c) for c in row[1:])
        name = next((str(c).strip() for c in row[1:] if len(str(c).strip()) > 1), "")
        if _is_twse_closure_row(text):
            closures[ds] = name
        else:
            skipped[ds] = name
    return closures, skipped


def fetch_twse_holiday_table(year: int):
    """從 TWSE 假日行事曆 API 取得並解析。失敗或解析不出任何休市日回傳 None；成功回傳 dict。"""
    url = f"https://www.twse.com.tw/rwd/zh/holidaySchedule/holidaySchedule?response=json&queryYear={year}"
    try:
        text = curl_get(url)
        if not text:
            return None
        data = json.loads(text)
    except Exception as e:
        print(f"  ⚠️ 無法查詢 TWSE 假日月曆（{year}）：{e}")
        return None
    rows = data.get("data") or []
    closures, skipped = parse_twse_holiday_rows(rows, year)
    if not closures:
        # ★ v12 T82：API 目前忽略 queryYear、固定回傳 2027 年資料（2026/12/17 實測 2026／2027／2028 回傳相同）；
        #   回傳年度與查詢年度不符時只印一行說明，不再印原始列。邏輯不變（仍回傳 None）
        _yrs = sorted({(_parse_twse_date(r[0]) or "")[:4] for r in rows if r} - {""})
        if rows and _yrs and str(year) not in _yrs:
            print(f"  ⚠️ TWSE 假日月曆（{year}）API 回傳的是 {'、'.join(_yrs)} 年資料（共 {len(rows)} 列，疑似忽略 queryYear），"
                  f"無法用於 {year} 年；不影響 HOLIDAYS（T82）")
        else:
            print(f"  ⚠️ TWSE 假日月曆（{year}）解析不出休市日（回傳 {len(rows)} 列），API 格式可能已變更。前 2 列原始內容：{rows[:2]}")
        return None
    return {"closures": closures, "skipped": skipped, "raw_n": len(rows)}


def fetch_holidays_from_twse(year: int) -> set:
    """
    ★ v11.24：從 TWSE 假日月曆 API 查詢指定年度的休市日，回傳 set of "YYYYMMDD"。查詢失敗回傳空 set。
    ★ v11.58：改用共用解析，排除「開始交易日／最後交易日」說明列（它們是交易日，舊版會被誤當成休市日）。
    """
    res = fetch_twse_holiday_table(year)
    if not res:
        return set()
    if res["skipped"]:
        print(f"  ℹ️ 略過 {len(res['skipped'])} 筆「開始/最後交易日」說明列（這些是交易日，不是休市日）")
    return set(res["closures"])


def _load_holiday_check_state() -> dict:
    try:
        with open(HOLIDAY_CHECK_FILE, "r", encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _save_holiday_check_state(state: dict) -> None:
    try:
        tmp = HOLIDAY_CHECK_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False)
        os.replace(tmp, HOLIDAY_CHECK_FILE)
    except Exception as e:
        print(f"  ⚠️ 假日比對記錄寫入失敗：{e}")


def check_holidays_vs_twse(year: int, force: bool = False, verbose: bool = False) -> None:
    """
    ★ v11.58：把 config.py 的 HOLIDAYS（+TEMP_CLOSURES）與證交所該年度行事曆比對，有差異只在 log 提示，
    **不會修改 config.py**（避免官方資料解析錯誤時把正確資料蓋掉）。
    - 只比「平日」：週末程式本來就會跳過
    - 頻率：上次一致 → 30 天後再比；上次有差異 → 7 天後再提醒；--check-holidays 可強制立即比對
    - 該年度 HOLIDAYS 完全沒資料時略過（使用到該年度時 ensure_holidays_loaded 會自動載入）
    - 任何錯誤都只印警告，不影響主流程
    """
    try:
        from datetime import datetime as _dt, date as _date
        ystr = str(year)
        local_all = {d for d in HOLIDAYS if d.startswith(ystr)}
        if not local_all:
            if verbose:
                print(f"  ℹ️ HOLIDAYS 沒有 {year} 年資料（使用到該年度時會自動從證交所載入）")
            return
        state = _load_holiday_check_state()
        rec = state.get(ystr, {})
        today = _date.today()
        if not force and rec.get("checked"):
            gap = (today - _date.fromisoformat(rec["checked"])).days
            if gap < (HOLIDAY_CHECK_DIFF_DAYS if rec.get("diff") else HOLIDAY_CHECK_OK_DAYS):
                return

        print(f"  📅 比對 HOLIDAYS 與證交所 {year} 年行事曆...")
        res = fetch_twse_holiday_table(year)
        if not res:
            print("  ⚠️ 取不到證交所行事曆，這次略過比對（下次執行會再試）")
            return

        is_wd = lambda ds: _dt.strptime(ds, "%Y%m%d").weekday() < 5
        twse = {d: n for d, n in res["closures"].items() if is_wd(d)}
        local = {d for d in local_all if is_wd(d)}
        temp = {d for d in TEMP_CLOSURES if d.startswith(ystr)}      # 颱風假等臨時休市，證交所行事曆不會事先列出
        extra   = sorted(local - set(twse) - temp)                    # config 有、證交所沒有
        missing = sorted(set(twse) - local - temp)                    # 證交所有、config 沒有

        if verbose:
            print(f"     證交所回傳 {res['raw_n']} 列：休市 {len(res['closures'])} 筆（平日 {len(twse)}）、"
                  f"略過說明列 {len(res['skipped'])} 筆；config 平日休市 {len(local)} 筆")
        if not extra and not missing:
            print(f"  ✅ HOLIDAYS 與證交所 {year} 年行事曆一致（平日休市 {len(twse)} 天）")
        else:
            print(f"  ⚠️ HOLIDAYS 與證交所 {year} 年行事曆有 {len(extra) + len(missing)} 處差異"
                  f"（config.py 不會被自動修改，請確認後手動修正）：")
            if extra:
                print(f"     • config 有、證交所沒有（這些日子程式會當成休市，疑似多填）：{'、'.join(extra)}")
            if missing:
                items = [f"{d}（{twse[d]}）" if twse[d] else d for d in missing]
                print(f"     • 證交所有、config 沒有（程式會把這些日子當成交易日，疑似漏填）：{'、'.join(items)}")
        state[ystr] = {"checked": today.isoformat(), "diff": bool(extra or missing)}
        _save_holiday_check_state(state)
    except Exception as e:
        print(f"  ⚠️ 假日比對失敗（不影響主流程）：{type(e).__name__}: {e}")


def ensure_holidays_loaded(year: int) -> None:
    """
    ★ v11.24：確認 HOLIDAYS 包含指定年度的假日資料。
    若該年度尚未載入，從 TWSE 查詢後寫回 config.py 並更新全域 HOLIDAYS。
    ★ v11.25：加入 _HOLIDAYS_ATTEMPTED 記錄，查詢失敗後不再重試。
    """
    global HOLIDAYS, _HOLIDAYS_ATTEMPTED
    year_str = str(year)
    # 已有資料或已嘗試過（無論成功失敗）→ 直接返回
    if year_str in _HOLIDAYS_ATTEMPTED:
        return
    has_year = any(d.startswith(year_str) for d in HOLIDAYS)
    if has_year:
        _HOLIDAYS_ATTEMPTED.add(year_str)
        return

    _HOLIDAYS_ATTEMPTED.add(year_str)  # 先標記，避免失敗後重試
    print(f"  📅 查詢 {year} 年 TWSE 假日月曆...")
    new_holidays = fetch_holidays_from_twse(year)
    if not new_holidays:
        print(f"  ⚠️ 查詢失敗或無資料，略過 {year} 年假日更新")
        return

    HOLIDAYS = HOLIDAYS | new_holidays
    print(f"  ✅ 新增 {len(new_holidays)} 個假日，寫回 config.py")

    # 找到 config.py 路徑並更新 HOLIDAYS
    try:
        cfg_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "config.py")
        with open(cfg_path, "r", encoding="utf-8") as f:
            content = f.read()

        sorted_days = sorted(HOLIDAYS)
        lines = [f'    "{d}",  # 自動補入\n' for d in sorted_days]
        new_block = "HOLIDAYS = {\n" + "".join(lines) + "}\n"

        import re as _re
        content = _re.sub(
            r"HOLIDAYS\s*=\s*\{[^}]*\}",
            new_block.rstrip("\n"),
            content,
            flags=_re.DOTALL
        )
        with open(cfg_path, "w", encoding="utf-8") as f:
            f.write(content)
        print(f"  ✅ config.py HOLIDAYS 已更新（共 {len(sorted_days)} 筆）")
    except Exception as e:
        print(f"  ⚠️ 寫回 config.py 失敗：{e}（HOLIDAYS 本次仍生效）")


def _is_trading_day(d: "datetime") -> bool:
    """
    回傳 d 是否為交易日（非週末且非國定假日/臨時休市）。
    ★ v11.33：HOLIDAYS（TWSE 官方年度假日行事曆，自動查詢）
              + TEMP_CLOSURES（颱風假等臨時休市，人工維護，見 config.py #31）
    """
    ds = d.strftime("%Y%m%d")
    return d.weekday() < 5 and ds not in HOLIDAYS and ds not in TEMP_CLOSURES


def _n_trading_days_after(base_disp, n):
    """
    ★ v11.24：回傳 base_disp（YYYY/MM/DD）之後第 n 個交易日的 disp 字串。
    跳過週末 + 國定假日（HOLIDAYS）。
    """
    from datetime import datetime, timedelta
    d = datetime.strptime(base_disp, "%Y/%m/%d")
    ensure_holidays_loaded(d.year)
    count = 0
    while count < n:
        d += timedelta(days=1)
        if _is_trading_day(d):
            count += 1
    return d.strftime("%Y/%m/%d")


def _fmt_close(today_close, base_close):
    """今日收盤加上漲跌符號（對比推薦收盤）。"""
    if today_close <= 0:
        return ""
    if base_close <= 0:
        return str(today_close)
    if today_close > base_close:
        return f"▲{today_close}"
    elif today_close < base_close:
        return f"▼{today_close}"
    else:
        return f"－{today_close}"


def _archive_performance(ss, expired_rows):
    """
    將 T+3 追蹤完畢的推薦成效列搬入「推薦歷史」工作表（永久保留）。
    - 已存在（同推薦日+代號）的筆不重複寫入
    - expired_rows：list of list，格式同 PERFORMANCE_HEADERS
    """
    if not expired_rows:
        return

    ws = get_or_create(ss, "推薦歷史", len(PERFORMANCE_HEADERS))

    try:
        existing = ws.get_all_values()
    except Exception:
        existing = []

    # 建立已存在的 (推薦日, 代號) set
    import re as _re
    date_pat = _re.compile(r"^\d{4}/\d{2}/\d{2}$")
    existing_keys = set()
    for row in existing:
        if row and date_pat.match(str(row[0]).strip()) and len(row) >= 2:
            existing_keys.add((row[0].strip(), row[1].strip()))

    new_rows = [
        r for r in expired_rows
        if (str(r[PERF_IDX["推薦日"]]).strip(), str(r[PERF_IDX["代號"]]).strip()) not in existing_keys
    ]

    if not new_rows:
        print(f"  ℹ️ 推薦歷史：{len(expired_rows)} 筆已存在，無需新增")
        return

    # 若工作表是空的，先寫標題列
    if not existing:
        existing = [PERFORMANCE_HEADERS]

    full = existing + new_rows
    # ★ v11.36 依推薦日降序排列（新資料在最上面），header 固定在第一列
    header_row, body_rows = full[0], full[1:]
    body_rows.sort(key=lambda r: r[PERF_IDX["推薦日"]] if r else "", reverse=True)
    full = [header_row] + body_rows
    if safe_rewrite(ws, full, label="推薦歷史"):
        print(f"  ✅ 推薦歷史 新增 {len(new_rows)} 筆（累計 {len(full)-1} 筆，日期降序）")


def update_performance(ss, date_str, current_prices):
    """
    推薦成效追蹤（v10.7 重寫）：
    1. 從「明日關注」解析各日推薦
    2. 讀取「推薦成效」現有列表（最多保留推薦日距今 ≤ T+5 的筆數）
    3. 新增今日5筆（T+1/T+2/T+3/T+4/T+5 留空）
    4. 對所有現存筆，若今日是其 T+1~T+5，填入今日收盤
    5. 移除推薦日距今超過 T+5 的筆
    6. 整表寫回（最新在最上面）
    """
    disp_today = fmt_date(date_str)
    N_COLS     = len(PERFORMANCE_HEADERS)   # 24（★v11.45 新增量比/融資趨勢/融券趨勢後）

    # ── 讀取「明日關注」工作表 ──
    try:
        ws_rec   = ss.worksheet("明日關注")
        rec_vals = ws_rec.get_all_values()
    except Exception:
        print("  ⚠️ 推薦成效：找不到「明日關注」工作表，略過")
        return

    rec_map = _parse_rec_sheet(rec_vals, disp_today)

    # ── 讀取「推薦成效」現有資料 ──
    ws_perf = get_or_create(ss, "推薦成效", N_COLS)
    from datetime import datetime, timedelta
    _cutoff = (datetime.strptime(date_str, "%Y%m%d") - timedelta(days=31)).strftime("%Y/%m/%d")
    purge_old_rows(ws_perf, _cutoff)
    try:
        existing = ws_perf.get_all_values()
    except Exception:
        existing = []

    # 解析現有列表（只保留資料行：col[0] 是 YYYY/MM/DD 格式）
    import re
    date_pat = re.compile(r"^\d{4}/\d{2}/\d{2}$")

    rows = []   # list of list，長度 N_COLS，col[0]=推薦日
    for row in existing:
        if row and date_pat.match(str(row[0]).strip()):
            # 補齊欄位至 N_COLS
            r = list(row) + [""] * N_COLS
            rows.append(r[:N_COLS])

    # ── 步驟1：新增今日5筆（若今日推薦不在列表中）──
    today_codes_in_rows = {r[PERF_IDX["代號"]] for r in rows if r[PERF_IDX["推薦日"]] == disp_today}
    today_recs = rec_map.get(disp_today, [])

    # 今日推薦在 rec_map 裡的 key 是 disp_today，
    # 但 _parse_rec_sheet 跳過今日，所以改從「明日關注」直接解析今日 block
    today_stocks = []
    for i, row in enumerate(rec_vals):
        cell = row[0] if row else ""
        if cell.startswith("資料日期：") and disp_today in cell:
            j = i + 1
            # 跳過外資期貨行
            if j < len(rec_vals) and rec_vals[j] and rec_vals[j][0].startswith("外資大台"):
                j += 1
            if j < len(rec_vals) and rec_vals[j] and rec_vals[j][0] == "排名":
                j += 1
            group = "主榜"   # ★ v11.21
            while j < len(rec_vals):
                r = rec_vals[j]
                c0 = r[0] if r else ""
                if c0.startswith("資料日期：") or c0.startswith("─────"):
                    break
                if "高風險觀察組" in c0:    # ★ v11.21
                    group = "觀察組"
                    j += 1
                    continue
                if "v2評分限定候選" in c0:  # ★ v11.52 T42
                    group = "v2限定候選"
                    j += 1
                    continue
                if c0.startswith("── "):
                    j += 1
                    continue
                _code_cell = _rec_cell(r, "代號")
                if len(r) >= 4 and _code_cell and _code_cell.isdigit():
                    try:
                        _close_cell = _rec_cell(r, "現價")
                        close = float(_close_cell) if _close_cell else 0.0
                    except ValueError:
                        close = 0.0
                    # ★ v11.46 全部改用 REC_IDX/_rec_cell 具名讀取，不再寫死 r[7]/r[9]/r[13]...等 index
                    #   （原本這裡的 index 全靠人工對照 RECOMMEND_HEADERS 數，改順序或漏改都容易出錯）
                    risk          = _rec_cell(r, "出貨風險")
                    margin_health = _rec_cell(r, "融資健康度")
                    buy_label = _rec_cell(r, "推薦買進價位")
                    buy_low   = _rec_cell(r, "買進區間低")
                    buy_high  = _rec_cell(r, "買進區間高")
                    consec   = _rec_cell(r, "連續天數")
                    chip_pct = _rec_cell(r, "籌碼集中度%")
                    chip_lbl = _rec_cell(r, "籌碼集中度評級")
                    amp      = _rec_cell(r, "振幅%")
                    dealer   = _rec_cell(r, "自營商標記")
                    vol_ratio    = _rec_cell(r, "量比")
                    margin_trend = _rec_cell(r, "融資趨勢")
                    short_trend  = _rec_cell(r, "融券趨勢")
                    shares_pct   = _rec_cell(r, "佔股本比重%")   # ★ v11.47
                    other_score  = _rec_cell(r, "另一版本評分")   # ★ v11.52 T42
                    formula_ver  = _rec_cell(r, "評分公式版本", default="v1")   # ★ v11.52 T42
                    today_stocks.append((_code_cell, _rec_cell(r, "股票名稱"), _rec_cell(r, "評分"), close, group, risk, margin_health,
                                          buy_label, buy_low, buy_high,
                                          consec, chip_pct, chip_lbl, amp, dealer,
                                          vol_ratio, margin_trend, short_trend, shares_pct,
                                          other_score, formula_ver))
                j += 1
            break

    new_rows = []
    for (code, name, score, base_close, group, risk, margin_health, buy_label, buy_low, buy_high,
         consec, chip_pct, chip_lbl, amp, dealer,
         vol_ratio, margin_trend, short_trend, shares_pct,
         other_score, formula_ver) in today_stocks:
        if code not in today_codes_in_rows:
            # ★ v11.46 改用 _make_perf_row(dict) 依 PERF_IDX 組列，T+1~T+5 欄留空，步驟2再依交易日填入
            new_rows.append(_make_perf_row({
                "推薦日": disp_today, "代號": code, "股票名稱": name, "推薦評分": score,
                "推薦收盤": base_close if base_close > 0 else "",
                "組別": group, "出貨風險": risk, "融資健康度": margin_health,
                "建議買進價位": buy_label, "建議買進低": buy_low, "建議買進高": buy_high,
                "連續天數": consec, "籌碼集中度%": chip_pct, "籌碼集中度評級": chip_lbl,
                "振幅%": amp, "自營商標記": dealer,
                "量比": vol_ratio, "融資趨勢": margin_trend, "融券趨勢": short_trend,
                "佔股本比重%": shares_pct,   # ★ v11.47
                "另一版本評分": other_score, "評分公式版本": formula_ver,   # ★ v11.52 T42
            }))

    rows = new_rows + rows

    # ── 年度假日預載（避免迴圈內重複查詢）★ v11.25 ──
    from datetime import datetime as _dt
    _years = {int(r[PERF_IDX["推薦日"]][:4]) for r in rows if r and r[PERF_IDX["推薦日"]] and r[PERF_IDX["推薦日"]][:4].isdigit()}
    for _y in _years:
        ensure_holidays_loaded(_y)

    # ── 步驟2：填入今日收盤到 T+1 / T+2 / T+3 / T+4 / T+5 欄 ──
    # ★ v11.46 欄位 index 全部改由 PERF_IDX 對照 PERFORMANCE_HEADERS 取得，不再手動寫死/註解對照
    _t_plus_headers = ["T+1收盤", "T+2收盤", "T+3收盤", "T+4收盤", "T+5收盤"]
    for r in rows:
        rec_disp   = r[PERF_IDX["推薦日"]]
        code       = r[PERF_IDX["代號"]]
        base_close_raw = r[PERF_IDX["推薦收盤"]]
        try:
            base_close = float(str(base_close_raw)) if base_close_raw != "" else 0.0
        except ValueError:
            base_close = 0.0

        _, today_close, _, _, _ = current_prices.get(code, (0.0, 0.0, 0, "N/A", None))

        for slot, t_header in enumerate(_t_plus_headers, 1):
            if _n_trading_days_after(rec_disp, slot) == disp_today:
                col_idx = PERF_IDX[t_header]
                if r[col_idx] == "":   # 尚未填入才寫
                    r[col_idx] = _fmt_close(today_close, base_close)
                break

    # ── 步驟3：T+5 已填完的筆搬入「推薦歷史」，再從追蹤清單移除 ──
    from datetime import datetime
    today_dt = datetime.strptime(disp_today, "%Y/%m/%d")
    def _is_expired(rec_disp):
        try:
            t5 = datetime.strptime(_n_trading_days_after(rec_disp, 5), "%Y/%m/%d")
            return t5 < today_dt
        except Exception:
            return False

    expired = [r for r in rows if _is_expired(r[PERF_IDX["推薦日"]])]
    rows    = [r for r in rows if not _is_expired(r[PERF_IDX["推薦日"]])]

    # T+3 填完的筆搬入歷史工作表
    if expired:
        _archive_performance(ss, expired)

    # ── 步驟4：整表寫回 ──
    header_row = [PERFORMANCE_HEADERS]
    full_data  = header_row + rows

    archived_count = len(expired)
    if safe_rewrite(ws_perf, full_data, label="推薦成效"):
        print(f"  ✅ 推薦成效 更新完成（追蹤中：{len(rows)} 筆，本次封存：{archived_count} 筆）")


# ═══════════════════════════════════════════════
# ★ v8 族群聯動工作表
# ═══════════════════════════════════════════════


def fetch_industry_map():
    """
    從 TWSE 抓所有上市股票的官方產業別。
    回傳 {代號: 產業別名稱}，失敗時回傳空 dict。
    """
    url = "https://isin.twse.com.tw/isin/C_public.jsp?strMode=2"
    result = subprocess.run([
        "curl", "-s", "--max-time", "20",
        "-H", "User-Agent: Mozilla/5.0",
        "-H", "Accept-Charset: Big5",
        url
    ], capture_output=True)
    try:
        # TWSE 這頁是 Big5 編碼
        html = result.stdout.decode("big5", errors="replace")
        rows = re.findall(r"<tr[^>]*>(.*?)</tr>", html, re.DOTALL)
        industry_map = {}
        current_industry = ""
        # ★ v10.8 官方產業別 → 族群名稱對照（避免歸入無意義的「股票」）
        INDUSTRY_TO_SECTOR = {
            "水泥工業":       "傳產",
            "食品工業":       "傳產",
            "塑膠工業":       "傳產",
            "紡織纖維":       "傳產",
            "電機機械":       "傳產",
            "電器電纜":       "傳產",
            "化學工業":       "傳產",
            "玻璃陶瓷":       "傳產",
            "造紙工業":       "傳產",
            "鋼鐵工業":       "傳產",
            "橡膠工業":       "傳產",
            "汽車工業":       "傳產",
            "建材營造":        "建設營造",
            "建材營造業":      "建設營造",
            "航運業":          "航運",
            "觀光餐旅":        "其他",
            "觀光餐旅業":      "其他",
            "金融保險":        "金融",
            "金融保險業":      "金融",
            "貿易百貨":        "貿易百貨",
            "貿易百貨業":      "貿易百貨",
            "綜合":           "其他",
            "其他":           "其他",
            "半導體業":       "半導體",
            "電腦及週邊設備業": "電子代工",
            "光電業":         "其他",
            "通信網路業":     "其他",
            "電子零組件業":   "其他",
            "電子通路業":     "電子代工",
            "資訊服務業":     "其他",
            "其他電子業":     "其他",
            "生技醫療業":     "其他",
            "文化創意業":     "其他",
            "農業科技業":     "其他",
            "電子商務":       "其他",
            "綠能環保":       "其他",
            "數位雲端":       "其他",
            "運動休閒":       "其他",
            "居家生活":       "其他",
        }
        SKIP_INDUSTRIES = {"股票", "上市認購(售)權證", "上市ETF", "上市ETN",
                           "上市受益證券", "上市資產支持證券", "特別股"}

        for i, row in enumerate(rows):
            cells = re.findall(r"<td[^>]*>(.*?)</td>", row, re.DOTALL)
            cells = [re.sub(r"<[^>]+>", "", c).strip() for c in cells]
            if not cells:
                continue
            # 股票列格式：[代號\u3000名稱, ISIN, 上市日, 市場別, 產業別, CFICode, 備註]
            # cells[0] 含 \u3000，cells[3] 是產業別
            if len(cells) >= 5 and "\u3000" in cells[0]:
                parts = cells[0].split("\u3000")
                code  = parts[0].strip()
                if not (code.isdigit() and len(code) <= 6):
                    continue
                raw_industry = cells[4].strip() if len(cells) > 4 and cells[4].strip() else ""
                if raw_industry in SKIP_INDUSTRIES:
                    continue
                sector = INDUSTRY_TO_SECTOR.get(raw_industry, raw_industry)
                industry_map[code] = sector
        print(f"  ✅ 官方產業別 載入 {len(industry_map)} 支")
        return industry_map
    except Exception as e:
        print(f"  ⚠️ 官方產業別載入失敗：{e}")
        return {}


# ★ v11.74 T75（64a）：自動補入的新股票改存獨立檔 sector_auto.json，不再改寫 config.py。
#   舊問題：自動補入直接寫進本機 config.py，之後用整份 config.py 覆蓋本機檔時，補入的內容就被清掉，
#   同一批新股票（如 1416、6112、3701）每隔幾天又重新「發現」。config.py 現在只由人工維護。
SECTOR_AUTO_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "sector_auto.json")


def _read_sector_auto():
    """讀 sector_auto.json → {代號: {"sector": 族群, "name": 名稱}}；檔案不存在回 {}；壞檔回 {} 並提示。"""
    if not os.path.exists(SECTOR_AUTO_FILE):
        return {}
    try:
        with open(SECTOR_AUTO_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception as e:
        print(f"  ⚠️ 讀取 sector_auto.json 失敗：{e}（本次略過自動補入的族群；檔案不會被改動）")
        return {}


def load_sector_auto():
    """啟動時把 sector_auto.json 的股票併入 SECTOR_MAP（已在 config.py 任一族群的代號略過）。回傳併入檔數。"""
    data = _read_sector_auto()
    if not data:
        return 0
    existing = {c for members in SECTOR_MAP.values() for c in members}
    n = 0
    for code, info in sorted(data.items()):
        sector = info.get("sector", "其他") if isinstance(info, dict) else str(info)
        if code in existing:
            continue
        SECTOR_MAP.setdefault(sector, []).append(code)
        existing.add(code)
        n += 1
    print(f"  ✅ 已載入 sector_auto.json：{len(data)} 支（併入 {n} 支，其餘已在 config.py）")
    return n


def auto_update_sector_map(new_codes, all_buy_names, industry_map):
    """
    把買超榜上不在 SECTOR_MAP 的股票，依官方產業別自動補入（★ v11.74：存到 sector_auto.json，不改 config.py）。
    回傳補入的 {代號: 族群名} dict。
    """
    if not new_codes:
        return {}

    # ★ v11.75 T76：官方產業別整份查詢失敗（載入 0 支）時，本次先暫以「其他」計入讓當天流程照常，
    #   但不寫入 sector_auto.json（否則一次網路失敗就會把真實產業永久誤存成「其他」）；下次再重查。
    lookup_ok = bool(industry_map)
    added = {}
    _existing = {c for members in SECTOR_MAP.values() for c in members}   # 已在任一族群的代號不重複補入
    for code in sorted(new_codes):
        # ★ v11.7 過濾：ETF/槓桿反向/受益憑證略過不補入族群
        # is_etf_code 涵蓋：含字母、00 開頭（如 0052、00919）、長度 > 4
        if not code.isdigit() or len(code) > 4 or is_etf_code(code) or code in _existing:
            continue
        sector = industry_map.get(code, "其他")
        SECTOR_MAP.setdefault(sector, [])
        if code not in SECTOR_MAP[sector]:
            SECTOR_MAP[sector].append(code)
            added[code] = sector

    if not added:
        return {}

    if not lookup_ok:
        print(f"  ⚠️ 官方產業別查詢失敗（0 支）：{len(added)} 支暫以「其他」計入本次執行，"
              f"未存入 sector_auto.json，下次執行會重新查詢：{sorted(added)}")
        return added

    data = _read_sector_auto()
    for code, sector in added.items():
        data[code] = {"sector": sector, "name": all_buy_names.get(code, code)}
    try:
        tmp = SECTOR_AUTO_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(dict(sorted(data.items())), f, ensure_ascii=False, indent=1)
        os.replace(tmp, SECTOR_AUTO_FILE)
        print(f"  ✅ 自動補入 SECTOR_MAP：{added}（已存入 sector_auto.json，共 {len(data)} 支）")
    except Exception as e:
        print(f"  ⚠️ 寫入 sector_auto.json 失敗：{e}（本次仍生效，下次會再補入）")
    return added

def _build_sector_triggered(all_buy_codes):
    """
    從買超榜出發查 CODE_TO_SECTOR 反查表，
    找出觸發的族群 {族群名: [觸發代號, ...]}。
    比原本從 SECTOR_MAP 遍歷更快，且新補入的代號即時生效。
    """
    triggered = {}
    for code in all_buy_codes:
        sector = CODE_TO_SECTOR.get(code)
        if sector:
            triggered.setdefault(sector, []).append(code)
    return triggered


def update_sector_sheet(ss, date_str, all_buy_codes, all_buy_names, current_prices, sheet_only=False, cache_ref=None):
    """
    ★ v10 優化：族群成員行情優先從 current_prices 快取取得，
    只對快取中沒有的股票才呼叫 API，大幅減少重複請求。
    sheet_only=True 時完全不打 API，快取沒有的股票留空。

    current_prices: {code: (avg, close, volume, change_pct)}
    """
    disp      = fmt_date(date_str)
    ws        = get_or_create(ss, "族群聯動", 8)
    from datetime import datetime, timedelta
    _cutoff = (datetime.strptime(date_str, "%Y%m%d") - timedelta(days=31)).strftime("%Y/%m/%d")
    purge_old_rows(ws, _cutoff)
    # 找出買超榜中不在 SECTOR_MAP 的新股票（ETF/受益憑證排除，sheet-only 時跳過 API 查詢）
    unknown_codes = {c for c in all_buy_codes
                     if c not in CODE_TO_SECTOR and c.isdigit() and len(c) <= 4
                     and not is_etf_code(c)}
    if unknown_codes and not sheet_only:
        print(f"  發現 {len(unknown_codes)} 支新股票不在族群表：{sorted(unknown_codes)}")
        print("  正在查詢官方產業別...")
        industry_map = fetch_industry_map()
        newly_added  = auto_update_sector_map(unknown_codes, all_buy_names, industry_map)
        if newly_added:
            # 重建反查表讓本次執行即時生效
            CODE_TO_SECTOR.update({c: s for c, s in newly_added.items()})
    elif unknown_codes and sheet_only:
        print(f"  ⚠️ {len(unknown_codes)} 支新股票不在族群表（sheet-only 模式，略過 API 查詢）")
    else:
        print(f"  所有買超股票均已在族群表中")

    triggered = _build_sector_triggered(all_buy_codes)

    if not triggered:
        no_trigger_block = [
            [f"資料日期：{disp} ｜ 族群聯動分析（有法人買超成員的族群）"] + [""]*7,
            ["今日買超榜無任何族群成員出現。"] + [""]*7,
            [""]*8,
        ]
        prepend_block(ws, no_trigger_block, disp, "資料日期：", 8)
        print("  ✅ 族群聯動 今日無觸發（已記錄）")
        return

    # 收集所有觸發族群成員
    all_member_codes = {c for sector in triggered for c in SECTOR_MAP.get(sector, [])}
    missing = [c for c in all_member_codes if c not in current_prices]

    if missing and not sheet_only:
        print(f"  補抓族群成員行情（{len(missing)} 支不在快取中）...")
        # ★ v11.0 三段式：TWSE batch → OTC batch → 逐支補抓
        batch_map, amp_map = fetch_price_map_batch(date_str)
        still_missing = []
        for code in missing:
            if code in batch_map:
                current_prices[code] = batch_map[code]
            else:
                still_missing.append(code)
        if batch_map:
            print(f"  [batch] 族群補抓命中 {len(missing)-len(still_missing)}/{len(missing)} 支")
        if still_missing:
            otc_map = fetch_price_map_otc(date_str)
            remain = []
            for code in still_missing:
                if code in otc_map:
                    avg, close, vol, chg, vr = otc_map[code]
                    if close > 0:
                        current_prices[code] = (avg, close, vol, chg, vr)
                else:
                    remain.append(code)
            if otc_map:
                otc_hits = len(still_missing) - len(remain)
                print(f"  [otc] 族群補抓命中 {otc_hits}/{len(still_missing)} 支")
            still_missing = remain
        if still_missing:
            print(f"  [skip] {len(still_missing)} 支 batch/OTC 均未命中，跳過")
        # 族群成員行情不存快取（避免超過 50000 字元限制）
    elif missing and sheet_only:
        print(f"  ℹ️ {len(missing)} 支族群成員不在快取中，行情留空（sheet-only 模式）")

    def get_quote(code):
        """從 current_prices 取得行情（補抓結果已合併）"""
        if code in current_prices:
            _, close, vol, chg, *_ = current_prices[code]
        else:
            close, vol, chg = 0.0, 0, "N/A"
        name = CODE_NAME_MAP.get(code) or all_buy_names.get(code, "")
        return name, close, chg, vol

    # 組裝今日區塊
    hdrs = ["代號","股票名稱","收盤價","漲跌幅%","成交量(張)","是否在買超榜","觸發族群","備註"]
    new_block = [
        [f"資料日期：{disp} ｜ 族群聯動分析（有法人買超成員的族群）"] + [""]*7,
        [""]*8,
    ]

    for sector, hit_codes in triggered.items():
        members      = SECTOR_MAP[sector]
        hit_set      = set(hit_codes)
        trigger_names = [CODE_NAME_MAP.get(c) or all_buy_names.get(c, c) for c in hit_codes]
        new_block.append([f"【{sector}】 觸發成員：{'、'.join(trigger_names)}"] + [""]*7)
        new_block.append(hdrs)
        for code in members:
            name, close, chg, vol = get_quote(code)
            in_buy = "✅ 買超榜" if code in hit_set else ""
            # ★ v11.3 過濾：只顯示在買超榜，或收盤價在 50~130 的成員
            if not in_buy and not (close and 50 <= close <= 130):
                continue
            new_block.append([
                code,
                name,
                close if close else "",
                chg,
                vol if vol else "",
                in_buy,
                sector,
                ""
            ])
        new_block.append([""]*8)

    prepend_block(ws, new_block, disp, "資料日期：", 8)
    print(f"  ✅ 族群聯動 更新完成（{len(triggered)} 個族群觸發，累積至工作表頂部）")


# ═══════════════════════════════════════════════
# 找最近交易日
# ═══════════════════════════════════════════════

def find_trading_day():
    """
    ★ v11.7：16:30 前自動使用前一交易日（三大法人資料 16:30 後才釋出）；
    16:30 後先嘗試今天，沒資料再往前找。執行時間顯示於 Step 1。
    ★ v11.24：跳過週末 + 國定假日（HOLIDAYS）。
    """
    warm_up_cookie()
    now = datetime.now()
    d = now
    print(f"  執行時間：{now.strftime('%Y/%m/%d %H:%M')}  [{VERSION}]")
    ensure_holidays_loaded(now.year)
    check_holidays_vs_twse(now.year)      # ★ v11.58 與證交所行事曆比對（有差異只提示，不改 config.py）
    if now.hour < 16 or (now.hour == 16 and now.minute < 30):
        print(f"  16:30 前自動使用前一交易日（三大法人資料 16:30 後才釋出）")
        d -= timedelta(days=1)
    for _ in range(10):
        if _is_trading_day(d):
            date_str = d.strftime("%Y%m%d")
            try:
                print(f"  嘗試 {date_str}...")
                result = fetch_institutional(date_str)
                return (date_str,) + result
            except ValueError as e:
                print(f"  → {e}")
        d -= timedelta(days=1)
    raise RuntimeError("找不到有效交易日")


# ═══════════════════════════════════════════════
# 雲端快取（Google Sheets「快取」工作表）
# ═══════════════════════════════════════════════

def save_cache(ss, date_str, foreign, trust, dealer, f_sell, t_sell, d_sell,
               current_prices=None, current_margin=None, sector_prices=None):
    """
    把所有資料序列化後寫入 Sheets「快取」工作表。
    ★ v10.8 修正：每個 key 獨立一列，避免單 cell 超過 50000 字元限制。
    ★ v11.3 修正：current_prices（買超/賣超榜）和 sector_prices（族群成員）分格存，
                  避免合併後超過 50000 字元上限。
    ★ v11.5 修正：foreign/trust/dealer/f_sell/t_sell/d_sell 各切成 _0/_1 兩塊（25支/塊），
                  避免單格超過 50000 字元上限。
    """
    def _split_rows(key, lst, chunk=25):
        """將 list 切成 chunk 大小的塊，產生 [key_0, ...], [key_1, ...] 等列"""
        result = []
        for i in range(0, max(1, len(lst)), chunk):
            result.append([f"{key}_{i // chunk}", json.dumps(lst[i:i+chunk], ensure_ascii=False)])
        return result

    rows = [["date_str", date_str]]
    for key, lst in [("foreign", foreign), ("trust", trust), ("dealer", dealer),
                     ("f_sell", f_sell), ("t_sell", t_sell), ("d_sell", d_sell)]:
        rows.extend(_split_rows(key, lst))
    rows += [
        ["current_prices", json.dumps({k: list(v) for k, v in (current_prices or {}).items()}, ensure_ascii=False)],
        ["sector_prices",  json.dumps({k: list(v) for k, v in (sector_prices  or {}).items()}, ensure_ascii=False)],
        ["current_margin", json.dumps({k: list(v) for k, v in (current_margin or {}).items()}, ensure_ascii=False)],
        ["futures_signal", ""],   # ★ v11.6 預留，由 update_recommendation 寫入
    ]
    ws = get_or_create(ss, "快取", cols=2)
    if safe_rewrite(ws, rows, label="快取"):
        print(f"  💾 快取已寫入 Sheets（日期：{date_str}，共 {len(rows)} 列）")

def load_cache(ss, date_str):
    """
    從 Sheets「快取」工作表讀取。
    ★ v10.8：支援新格式（每 key 一列）與舊格式（單 payload 列）。
    ★ v11.5：支援切塊格式（foreign_0/foreign_1 等），自動合併；
             同時相容舊的單格格式（foreign）。
    """
    def _load_chunks(kv, key):
        """讀取 key_0, key_1, ... 並合併；若不存在則 fallback 讀 key"""
        if f"{key}_0" in kv:
            result = []
            i = 0
            while f"{key}_{i}" in kv:
                result.extend(json.loads(kv[f"{key}_{i}"]))
                i += 1
            return result
        elif key in kv:
            return json.loads(kv[key])
        return []

    try:
        ws = ss.worksheet("快取")
        all_rows = ws.get_all_values()
        if not all_rows:
            return None

        # 建立 key→value 查表
        kv = {row[0]: row[1] for row in all_rows if len(row) >= 2}
        cached_date = kv.get("date_str", "")
        if cached_date:
            print(f"  ℹ️ 快取日期：{cached_date}")

        # 新格式：切塊或單格（各 key 獨立一列）
        if "foreign_0" in kv or "foreign" in kv:
            foreign  = _load_chunks(kv, "foreign")
            trust    = _load_chunks(kv, "trust")
            dealer   = _load_chunks(kv, "dealer")
            f_sell   = _load_chunks(kv, "f_sell")
            t_sell   = _load_chunks(kv, "t_sell")
            d_sell   = _load_chunks(kv, "d_sell")
            current_prices = {k: tuple(v) for k, v in json.loads(kv.get("current_prices", "{}")).items()}
            # sector_prices 合併進 current_prices（族群成員保底，榜上已有的不覆蓋）
            _sector = {k: tuple(v) for k, v in json.loads(kv.get("sector_prices", "{}")).items()}
            for _k, _v in _sector.items():
                if _k not in current_prices:
                    current_prices[_k] = _v
            current_margin = {k: tuple(v) for k, v in json.loads(kv.get("current_margin", "{}")).items()}
            futures_signal = kv.get("futures_signal", "")   # ★ v11.6
        # 舊格式相容：payload 在 B2
        elif "payload" in kv:
            data = json.loads(kv["payload"])
            foreign  = data["foreign"];  trust   = data["trust"];  dealer = data["dealer"]
            f_sell   = data["f_sell"];   t_sell  = data["t_sell"]; d_sell = data["d_sell"]
            current_prices = {k: tuple(v) for k, v in data.get("current_prices", {}).items()}
            current_margin = {k: tuple(v) for k, v in data.get("current_margin", {}).items()}
            futures_signal = ""
        else:
            print("  ⚠️ 快取格式無法辨識")
            return None

        print(f"  📋 {cached_date} 快取讀取完成")
        return (cached_date, foreign, trust, dealer, f_sell, t_sell, d_sell,
                current_prices, current_margin, futures_signal)
    except gspread.exceptions.WorksheetNotFound:
        print(f"  ⚠️ 快取工作表不存在，需重新抓取")
        return None
    except Exception as e:
        print(f"  ⚠️ 快取讀取失敗：{e}")
        return None

def prefetch_history_codes(ss, date_str, current_prices, current_margin):
    """
    從歷史紀錄收集所有出現過的股票代號，
    補抓 current_prices 和 current_margin 裡缺少的部分，
    讓快取完整，sheet-only 模式不需要再打 API。
    """
    hist = get_or_create(ss, "歷史紀錄")
    rows = hist.get_all_values()[1:]
    all_hist_codes = set(row[2] for row in rows if len(row) > 2 and row[2])

    # 補抓現價
    missing = [c for c in all_hist_codes if c not in current_prices]
    if missing:
        print(f"  📡 補抓歷史股票現價（{len(missing)} 支）...")
        # 三段式：TWSE batch → OTC batch → 逐支
        batch_map, amp_map = fetch_price_map_batch(date_str)
        still_missing = []
        for code in missing:
            if code in batch_map:
                current_prices[code] = batch_map[code]
            else:
                still_missing.append(code)
        if batch_map:
            print(f"  [batch] 命中 {len(missing)-len(still_missing)}/{len(missing)} 支")
        if still_missing:
            otc_map = fetch_price_map_otc(date_str)
            remain = []
            for code in still_missing:
                if code in otc_map:
                    current_prices[code] = otc_map[code]
                else:
                    remain.append(code)
            if otc_map:
                print(f"  [otc] 命中 {len(still_missing)-len(remain)}/{len(still_missing)} 支")
            still_missing = remain
        if still_missing:
            print(f"  [skip] {len(still_missing)} 支 batch/OTC 均未命中，跳過")
        print(f"  ✅ 現價補抓完成")

    # 補抓融資融券
    missing_margin = [c for c in all_hist_codes if c not in current_margin]
    if missing_margin:
        print(f"  📡 補抓歷史股票融資融券（{len(missing_margin)} 支）...")
        margin_map = _fetch_margin_map(date_str)
        for rc, val in margin_map.items():
            if rc in missing_margin:
                current_margin[rc] = val
        found_m = sum(1 for c in missing_margin if c in current_margin)
        print(f"  ✅ 融資融券補抓完成（找到 {found_m}/{len(missing_margin)} 支）")

def debug_margin(date_str):
    """往前找最近有資料的融資融券日期，並印出原始欄位"""
    d = datetime.strptime(prev_trading_date(date_str), "%Y%m%d")
    for attempt in range(7):
        margin_date = d.strftime("%Y%m%d")
        print(f"\n🔍 嘗試融資融券日期：{margin_date}")
        url = (f"https://www.twse.com.tw/rwd/zh/marginTrading/MI_MARGN"
               f"?date={margin_date}&selectType=ALL&response=json")
        text = curl_get(url)
        if not text or text.startswith("<"):
            print("  ❌ API 無回應")
        else:
            try:
                data = json.loads(text)
                stat   = data.get("stat")
                tables = data.get("tables", [])
                print(f"  stat: {stat}，tables 數量: {len(tables)}")
                if stat == "OK" and len(tables) >= 2:
                    rows = tables[1].get("data", [])
                    print(f"  ✅ 找到個股資料！筆數: {len(rows)}")
                    if rows:
                        print(f"  fields: {tables[1].get('fields')}")
                        print(f"  第1筆: {rows[0]}")
                        for target in ["2330", "2317", "2382"]:
                            found = [r for r in rows if str(r[0]).strip() == target]
                            print(f"  {target}: {found[0] if found else '找不到'}")
                    return
                else:
                    print(f"  → 無個股資料")
            except Exception as e:
                print(f"  ❌ 解析失敗：{e}")
        d -= timedelta(days=1)
        while d.weekday() >= 5:
            d -= timedelta(days=1)
    print("⚠️ 往前 7 天都找不到融資融券資料")

# ═══════════════════════════════════════════════
# ═══════════════════════════════════════════════
# 主程式
# ═══════════════════════════════════════════════

def main():
    import argparse
    global CODE_TO_SECTOR
    load_sector_auto()   # ★ v11.74 T75：先把 sector_auto.json 併入 SECTOR_MAP，再建反查表
    CODE_TO_SECTOR = _build_code_to_sector()

    parser = argparse.ArgumentParser(description="台灣股市三大法人買超/賣超追蹤")
    parser.add_argument("--fetch-only",   action="store_true", help="只抓資料，存雲端快取，不寫 Sheets")
    parser.add_argument("--sheet-only",   action="store_true", help="讀雲端快取，不打 API，直接寫 Sheets")
    parser.add_argument("--debug-margin", action="store_true", help="印出融資融券 API 原始欄位")
    parser.add_argument("--check-holidays", action="store_true",
                        help="★ v11.58 立即比對 config.py 的 HOLIDAYS 與證交所行事曆（今年與明年），只提示不修改")
    args = parser.parse_args()

    # ★ v11.40 修正 bug：amp_map（振幅%資料）只有在實際打 API 抓行情時才會賦值
    #   （Step 2 fetch_price_map_batch），sheet-only 模式全程走快取、不打 API，
    #   amp_map 完全不會被賦值。但 _run_analysis / _run_recommendation 這兩個
    #   巢狀函式把 amp_map 當成外層 main() 的變數使用，Python 判斷它是 main()
    #   的區域變數（因為 main() 內其他分支有賦值），sheet-only 模式下這些分支
    #   都沒執行到，導致「free variable 'amp_map' referenced before assignment」。
    #   在此先給預設空字典，sheet-only 模式下振幅%欄位會是空白（原本就抓不到，
    #   不影響資料正確性），但至少不會整個寫入失敗。
    amp_map = {}

    print("=" * 50)
    print(f"  台灣股市三大法人買超/賣超追蹤 {VERSION}")
    print("  config.py 獨立設定 ｜ 族群聯動累積 ｜ 分模式執行")
    print("=" * 50)
    print(f"  族群反查表：{len(CODE_TO_SECTOR)} 支股票已對應族群")

    if not os.path.exists(CREDENTIALS_FILE) and not args.debug_margin and not args.check_holidays:
        print(f"\n❌ 找不到 credentials.json")
        _wait_close(); sys.exit(1)

    # ── check-holidays 模式（★ v11.58）──
    if args.check_holidays:
        warm_up_cookie()
        _y = datetime.now().year
        for _yy in (_y, _y + 1):
            check_holidays_vs_twse(_yy, force=True, verbose=True)
        _wait_close()
        return

    # ── debug-margin 模式 ──
    if args.debug_margin:
        warm_up_cookie()
        d = datetime.now()
        for _ in range(7):
            if d.weekday() < 5:
                debug_margin(d.strftime("%Y%m%d"))
                break
            d -= timedelta(days=1)
        _wait_close()
        return

    # ── 先連上 Sheets ──
    print("\n🔌 連接 Google Sheets...")
    try:
        ss = connect_sheets()
        print("  ✅ 連接成功")
    except Exception as e:
        print(f"\n❌ 連接失敗：{e}")
        _wait_close(); sys.exit(1)

    # ── 找今日交易日字串（用來比對快取） ──
    warm_up_cookie()
    d = datetime.now()
    for _ in range(7):
        if d.weekday() < 5:
            today_str = d.strftime("%Y%m%d")
            break
        d -= timedelta(days=1)

    # ── 取得資料 ──
    if args.sheet_only:
        print("\n📂 sheet-only 模式：讀取雲端快取...")
        result = load_cache(ss, today_str)
        if not result:
            print("❌ 快取不存在或日期不符，請先執行完整模式或只抓資料")
            _wait_close(); sys.exit(1)
        date_str, foreign, trust, dealer, f_sell, t_sell, d_sell, current_prices, current_margin, _cached_futures = result
        buy_groups = [foreign, trust, dealer]
        all_buy_codes = set()
        all_buy_names = {}
        for group in buy_groups:
            for stock in group:
                all_buy_codes.add(stock["code"])
                all_buy_names[stock["code"]] = stock["name"]
        # ★ sheet-only 也需要 _CACHE_REF，供族群聯動補抓後重存快取
        _CACHE_REF = {
            "foreign": foreign, "trust": trust, "dealer": dealer,
            "f_sell":  f_sell,  "t_sell": t_sell, "d_sell": d_sell,
        }
    else:
        # Step 1: 抓法人資料
        print("\n📡 Step 1/5 抓取三大法人資料...")
        _t1 = time.time()
        try:
            date_str, foreign, trust, dealer, f_sell, t_sell, d_sell = find_trading_day()
            disp = fmt_date(date_str)
            print(f"\n  ✅ 資料日期：{disp}")
            print(f"  外資  買超 {len(foreign)} 筆 / 賣超 {len(f_sell)} 筆")
            print(f"  投信  買超 {len(trust)}   筆 / 賣超 {len(t_sell)} 筆")
            print(f"  自營商買超 {len(dealer)}  筆 / 賣超 {len(d_sell)} 筆")
            if foreign: print(f"  外資買超第1：{foreign[0]['name']} ({foreign[0]['net']:,} 張)")
            if f_sell:  print(f"  外資賣超第1：{f_sell[0]['name']} ({abs(f_sell[0]['net']):,} 張)")
            if trust:   print(f"  投信買超第1：{trust[0]['name']} ({trust[0]['net']:,} 張)")
            if dealer:  print(f"  自營商買超第1：{dealer[0]['name']} ({dealer[0]['net']:,} 張)")
        except Exception as e:
            print(f"\n❌ 抓取失敗：{e}")
            _wait_close(); sys.exit(1)

        all_groups = [foreign, trust, dealer, f_sell, t_sell, d_sell]
        buy_groups = [foreign, trust, dealer]
        _ask_continue("Step 1/5 三大法人", start_time=_t1)

        # Step 1.5: 快取命中則跳過 Step 2/3，直接用快取的 prices/margin
        _cache_result = load_cache(ss, date_str)
        _cache_is_stale_price = False   # ★ v11.37
        if _cache_result and _cache_result[0] == date_str:
            _, _cf, _ct, _cd, _cfs, _cts, _cds, current_prices, current_margin, _cached_futures = _cache_result
            sell_price_map = current_prices
            # 將快取 stock 欄位回填給 group 物件（供 Sheets 寫入用）
            for live_group, cached_group in zip(all_groups, [_cf,_ct,_cd,_cfs,_cts,_cds]):
                cached_by_code = {s["code"]: s for s in cached_group}
                for stock in live_group:
                    cached = cached_by_code.get(stock["code"], {})
                    for key in ("avg_price","close","volume","change_pct","volume_ratio",
                                "margin_balance","margin_change","short_balance"):
                        if key in cached:
                            stock[key] = cached[key]

            # ★ v11.37 快取有效性檢查：若快取存的收盤價大多是0（例如快取存檔當下
            #   TWSE 資料還沒公布，STOCK_DAY_ALL 打不到），視為快取不完整，
            #   強制當作快取沒命中、走下面完整重新抓取，避免每次都沿用空白舊快取
            _valid_close = sum(1 for g in buy_groups for s in g if float(s.get("close") or 0) > 0)
            _total_buy = sum(len(g) for g in buy_groups)
            if _total_buy > 0 and _valid_close / _total_buy < 0.5:
                print(f"  ⚠️ 快取價格異常（僅 {_valid_close}/{_total_buy} 支有效收盤價），"
                      f"視為快取不完整，改為重新抓取")
                _cache_is_stale_price = True
            else:
                print("  ✅ 快取命中（日期吻合），跳過 Step 2/3 API 抓取")

        if not _cache_result or _cache_result[0] != date_str or _cache_is_stale_price:
            if _cache_result and _cache_result[0] != date_str:
                print(f"  ⚠️ 快取日期不符（{_cache_result[0]} ≠ {date_str}），重新抓取")
            _cached_futures = "" if not (_cache_result and _cache_result[0] == date_str) else _cached_futures   # ★ v11.6 完整執行時由 update_recommendation 填入並存快取
            # Step 2: 抓個股價格
            print(f"\n💹 Step 2/5 抓取個股價格與成交量...")
            _t2 = time.time()
            try:
                # 先抓全市場 batch，賣超和買超共用，不重打 API
                sell_price_map = {}
                # ★ v11.69 T54：上市、上櫃各自 try，任一失敗不中止後面的 enrich_with_prices()
                #   （上櫃缺的由 Step 4 保底補抓；2026/11/13 曾因上櫃例外使所有股票價格空白）
                try:
                    _step2_batch, amp_map = fetch_price_map_batch(date_str)  # ★ v11.21
                except Exception as e:
                    print(f"  ⚠️ 上市行情抓取失敗，已略過：{e}")
                    _step2_batch, amp_map = {}, {}
                sell_price_map.update(_step2_batch)
                try:
                    sell_price_map.update(fetch_price_map_otc(date_str))
                except Exception as e:
                    print(f"  ⚠️ 上櫃行情抓取失敗，已略過（上櫃股票由 Step 4 保底補抓；上市股票不受影響）：{e}")
                # 買超：完整三段式（含量比），直接傳入已抓好的 batch，不重打
                enrich_with_prices([foreign, trust, dealer], date_str, prefetched_map=sell_price_map)
                # 賣超：只需收盤價，從 batch 直接填，量比 None
                for group in [f_sell, t_sell, d_sell]:
                    for stock in group:
                        code = stock["code"]
                        if code in sell_price_map:
                            avg, close, vol, chg, _ = sell_price_map[code]
                            stock["avg_price"] = avg
                            stock["close"] = close
                            stock["volume"] = vol
                            stock["change_pct"] = chg
                            stock["volume_ratio"] = None
            except Exception as e:
                print(f"  ⚠️ 價格抓取部分失敗：{e}")
            _ask_continue("Step 2/5 個股價格", start_time=_t2)
            print(f"\n📋 Step 3/5 抓取融資融券資料...")
            _t3 = time.time()
            try:
                enrich_with_margin(buy_groups, date_str)
            except Exception as e:
                print(f"  ⚠️ 融資融券抓取部分失敗：{e}")
            _ask_continue("Step 3/5 融資融券", start_time=_t3)
            current_prices = {}
            current_margin = {}
            for group in all_groups:
                for stock in group:
                    current_prices[stock["code"]] = (
                        stock.get("avg_price",     0.0),
                        stock.get("close",         0.0),
                        stock.get("volume",        0),
                        stock.get("change_pct",    "N/A"),
                        stock.get("volume_ratio",  None),
                    )
            for group in buy_groups:
                for stock in group:
                    current_margin[stock["code"]] = (
                        stock.get("margin_balance", 0),
                        stock.get("margin_change",  0),
                        stock.get("short_balance",  0),
                    )

            # ★ v11.3 修正：current_prices（買超/賣超榜）和 sector_prices（族群成員）分開存
            #   避免合併後超過 Google Sheets 單格 50000 字元上限
            # ★ v11.5 修正：sector_prices 只存族群成員（不存全市場，否則 ~7000支超限）
            all_sector_codes = {c for members in SECTOR_MAP.values() for c in members}
            sector_prices = {}
            for code in all_sector_codes:
                if code not in current_prices and code in sell_price_map:
                    sector_prices[code] = sell_price_map[code]

            # 存快取（買超/賣超榜存 current_prices，族群成員存 sector_prices，分格避免超限）
            save_cache(ss, date_str, foreign, trust, dealer, f_sell, t_sell, d_sell,
                       current_prices, current_margin, sector_prices=sector_prices)

        all_buy_codes = set()
        all_buy_names = {}
        for group in buy_groups:
            for stock in group:
                all_buy_codes.add(stock["code"])
                all_buy_names[stock["code"]] = stock["name"]

        # sell_price_map 補入 current_prices（族群聯動等榜外股票用）
        # 快取命中時 sell_price_map = current_prices（僅 300 支），需重新抓全市場
        if sell_price_map is current_prices:
            print(f"\n💹 Step 2/5 抓取全市場行情（快取命中，補抓全市場）...")
            _t2 = time.time()
            _full_map = {}
            _full_batch, amp_map = fetch_price_map_batch(date_str)  # ★ v11.21
            _full_map.update(_full_batch)
            _full_map.update(fetch_price_map_otc(date_str))
            sell_price_map = _full_map
            _ask_continue("Step 2~3/5 行情補抓（快取）", start_time=_t2)
        for code, val in sell_price_map.items():
            if code not in current_prices:
                current_prices[code] = val

        # ★ v12 存今日 OHLC（模擬單用；fetch-only 也會走到這裡）
        save_ohlc_history(date_str)

    # ★ 供 update_sector_sheet 補抓後重存快取用
    _CACHE_REF = {
        "foreign": foreign, "trust": trust, "dealer": dealer,
        "f_sell":  f_sell,  "t_sell": t_sell, "d_sell": d_sell,
    }

    disp = fmt_date(date_str)

    # ── fetch-only：存完就結束 ──
    if args.fetch_only:
        # ★ v11.17 集保 CSV 也在 fetch-only 階段更新快取
        try:
            hist_ws    = get_or_create(ss, "歷史紀錄")
            hist_rows  = hist_ws.get_all_values()[1:]
            hist_codes = {r[2] for r in hist_rows if len(r) > 2 and r[2]}
            if hist_codes:
                fetch_tdcc_if_needed(ss, hist_codes)
        except Exception as e:
            print(f"  ⚠️ 集保快取更新失敗（不影響快取儲存）：{e}")
        print(f"\n✅ fetch-only 完成，快取已儲存至 Sheets（含價格與融資券與集保）。")
        print(f"   執行 --sheet-only 可直接寫入 Sheets，不重打 API。")
        _wait_close()
        return

    # ── 選擇要寫入的工作表 ──
    _analysis_rows = []   # 暫存 update_analysis 回傳的 all_rows
    _cached_futures = ""  # ★ v11.6 期貨燈號快取

    def _run_analysis():
        nonlocal _analysis_rows
        _analysis_rows = update_analysis(ss, date_str, current_prices, current_margin, amp_map=amp_map)

    def _run_recommendation():
        nonlocal _analysis_rows, _cached_futures
        if not _analysis_rows:
            print("  ℹ️ 自動計算分析資料（不更新對照分析工作表）...")
            _rec_hist_ws   = get_or_create(ss, "歷史紀錄")
            _rec_hist_rows = _rec_hist_ws.get_all_values()[1:]
            _rec_hist_codes = {r[2] for r in _rec_hist_rows if len(r) > 2 and r[2]}
            try:
                _tdcc_map = fetch_tdcc_if_needed(ss, _rec_hist_codes)
            except Exception:
                _tdcc_map = {}
            _analysis_rows = _calc_analysis_rows(ss, date_str, current_prices, current_margin,
                                                  cache_prices=current_prices, fast_mode=True,
                                                  tdcc_map=_tdcc_map, hist_rows=_rec_hist_rows,
                                                  amp_map=amp_map)
        if not _analysis_rows:
            print("  ⚠️ 歷史紀錄無資料，無法計算推薦")
            return
        result_line = update_recommendation(ss, date_str, _analysis_rows, cached_futures=_cached_futures)
        # ★ v11.6 把期貨燈號存回快取（下次 sheet-only 不重打 API）
        if result_line and result_line != _cached_futures:
            _cached_futures = result_line
            try:
                ws_cache = ss.worksheet("快取")
                all_vals = ws_cache.get_all_values()
                for i, row in enumerate(all_vals):
                    if row and row[0] == "futures_signal":
                        ws_cache.update_cell(i + 1, 2, result_line)
                        break
                else:
                    ws_cache.append_row(["futures_signal", result_line])
            except Exception as e:
                print(f"  ⚠️ 期貨快取存回失敗：{e}")

    SHEET_OPTIONS = [
        ("1", "今日買超排行",  lambda: update_buy_sheet(ss, date_str, foreign, trust, dealer)),
        ("2", "今日賣超排行",  lambda: update_sell_sheet(ss, date_str, f_sell, t_sell, d_sell)),
        ("3", "歷史紀錄",      lambda: append_history(ss, date_str, foreign, trust, dealer, f_sell, t_sell, d_sell)),
        ("4", "對照分析+快照", _run_analysis),
        ("5", "族群聯動",      lambda: update_sector_sheet(ss, date_str, all_buy_codes, all_buy_names, current_prices, sheet_only=args.sheet_only, cache_ref=_CACHE_REF)),
        ("6", "明日關注推薦",  _run_recommendation),
        ("7", "推薦成效追蹤",  lambda: update_performance(ss, date_str, current_prices)),
        ("8", "融券歷史",      lambda: update_short_history(ss, date_str, current_margin)),
        ("9", "族群熱度排行",   lambda: update_sector_heatmap(ss, date_str)),
        ("0", "重大訊息歷史",   lambda: update_news_history(ss, date_str, fetch_news_announcements(date_str))),
        ("A", "融資歷史",       lambda: update_margin_history(ss, date_str, current_margin)),  # ★ v11.29
        ("B", "成交量歷史",     lambda: update_volume_history(ss, date_str, current_prices)),  # ★ v11.31
        ("C", "收盤價歷史",     lambda: update_price_history(ss, date_str, current_prices)),  # ★ v11.39
        ("D", "大盤法人",       lambda: update_market_flow(ss, date_str)),  # ★ v11.63
        ("E", "技術面(MACD)",   lambda: update_technical_sheet(ss, date_str)),  # ★ v11.69（需在 6、D 之後）
    ]

    if args.sheet_only:
        print()
        print("┌──────────────────────────────────────┐")
        print("│  選擇要寫入的工作表（可複選）          │")
        print("│  輸入編號，以逗號分隔，Enter 全選      │")
        print("├──────────────────────────────────────┤")
        for key, name, _ in SHEET_OPTIONS:
            print(f"│  {key}) {name:<30}│")
        print("└─────────────────────────────────────┘")
        choice = input("請輸入（例如 1,3,4）：").strip()
        if not choice:
            selected_keys = {o[0] for o in SHEET_OPTIONS}
        else:
            selected_keys = {k.strip() for k in choice.split(",")}
    else:
        selected_keys = {o[0] for o in SHEET_OPTIONS}

    def write_with_retry(name, fn, max_retries=3):
        """寫入 Sheets，遇到 429 自動等待後重試"""
        for attempt in range(1, max_retries + 1):
            try:
                fn()
                time.sleep(5)   # 每張工作表寫完後固定等 5 秒（v10.8 調高避免 429）
                return True
            except Exception as e:
                err = str(e)
                if "429" in err and attempt < max_retries:
                    wait = 30 * attempt
                    print(f"  ⏳ 429 Quota，等待 {wait} 秒後重試（{attempt}/{max_retries}）...")
                    time.sleep(wait)
                else:
                    print(f"\n❌ 寫入失敗（{name}）：{e}")
                    return False
        return False

    # Step 4: 寫入 Sheets
    print("\n📊 Step 4/5 寫入 Google Sheets...")
    _t4 = time.time()
    for key, name, fn in SHEET_OPTIONS:
        if key not in selected_keys:
            continue
        if not write_with_retry(name, fn):
            if not _confirm_continue("繼續其他工作表？(Y/n)"):
                _wait_close(); sys.exit(1)

    save_ohlc_history(date_str, final=True)   # ★ v12 補入保底補抓才抓到的行情（沒有新增就不印）
    print(f"\n🎉 完成！")
    print(f"  https://docs.google.com/spreadsheets/d/{SPREADSHEET_ID}")
    _rotate_log()   # ★ v11.48 只有完整跑到這裡（確認成功）才清理舊 log，中途崩潰不會觸發
    _ask_continue("Step 4/5 寫入 Sheets", start_time=_t4)
    _wait_close()


def _wait_close(timeout: int = 15) -> None:
    """
    ★ v11.32 統一的「按 Enter 關閉」等待，{timeout} 秒無輸入自動關閉。
    比照 _ask_continue 的 threading 做法，避免使用者直接關閉終端機視窗時
    input() 收到 EOF 而噴出未捕捉的 Traceback（見 log.txt 多次紀錄）。
    """
    import sys, threading
    print(f"按 Enter 關閉（{timeout} 秒後自動關閉）...")
    result = []
    event  = threading.Event()

    def _read():
        try:
            val = sys.stdin.readline()
        except Exception:
            val = ""
        result.append(val)
        event.set()

    t = threading.Thread(target=_read, daemon=True)
    t.start()
    event.wait(timeout)


def _rotate_log(keep_runs: int = 14) -> None:
    """
    ★ v11.48 log.txt 自動清理。
    crontab 用 `>> log.txt 2>&1` 純 append，程式本身從未清過，檔案只會越來越大
    （2026/08 已累積超過7000行）。這裡以每次執行最先印出的「✅ 已載入 config.py」
    當作區塊分界，把 log 切成一個個「完整執行區塊」，只保留最近 keep_runs 次，
    整段留或整段刪，不會砍到一半留下殘缺片段。

    ★ 刻意放在流程「結尾」（main() 跑到🎉完成才會呼叫這裡），而不是「開頭」：
    只有這次執行已經證明環境/程式/API 都正常，才信任它去動 log 檔案；
    中途崩潰（像 2026/08/26 18:00 那次 UTF-8 解碼錯誤 + input() EOFError）
    完全不會走到這裡，崩潰當下的完整紀錄會被保留，直到下一次成功執行才會
    被納入「最近14次」的範圍一併整理，不會在排查問題時反而先被清掉。
    """
    log_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "log.txt")
    if not os.path.exists(log_path):
        return
    try:
        with open(log_path, "r", encoding="utf-8", errors="ignore") as f:
            lines = f.readlines()

        marker = "✅ 已載入 config.py\n"
        # 找出每個執行區塊的起始行號
        start_idxs = [i for i, line in enumerate(lines) if line == marker]
        if len(start_idxs) <= keep_runs:
            return   # 執行次數還沒超過保留上限，不用清

        cutoff = start_idxs[-keep_runs]   # 倒數第 keep_runs 次執行的起始行
        new_lines = lines[cutoff:]
        removed_runs = len(start_idxs) - keep_runs

        with open(log_path, "w", encoding="utf-8") as f:
            f.writelines(new_lines)
        print(f"  🗑️  log.txt 清理完成：移除 {removed_runs} 次舊執行紀錄，"
              f"保留最近 {keep_runs} 次（{len(lines)} → {len(new_lines)} 行）")
    except Exception as e:
        print(f"  ⚠️ log.txt 清理失敗（不影響本次資料寫入）：{e}")


def _confirm_continue(prompt: str, timeout: int = 10, default: bool = True) -> bool:
    """
    ★ v11.48 取代原本第4985行的裸 input()。
    背景/cron 執行沒有終端輸入時，input() 收到 EOF 會噴出未捕捉的 Traceback，
    導致單一工作表寫入失敗就讓整批（含明日關注、推薦成效等後續步驟）全部中止
    （見 2026/08/26 18:00 log 紀錄）。
    改用跟 _wait_close/_ask_continue 一樣的 threading 逾時模式：
    有互動終端時可手動輸入 y/n，無人操作或背景執行時 {timeout} 秒後自動採用 default（預設繼續）。
    """
    import sys, threading
    print(f"{prompt}（{timeout} 秒後自動{'繼續' if default else '中止'}）: ", end="", flush=True)
    result = []
    event  = threading.Event()

    def _read():
        try:
            val = sys.stdin.readline().strip().lower()
        except Exception:
            val = ""
        result.append(val)
        event.set()

    t = threading.Thread(target=_read, daemon=True)
    t.start()
    triggered = event.wait(timeout)

    if not triggered:
        print(f"  ⏩ 自動{'繼續' if default else '中止'}。")
        return default
    ans = result[0] if result else ""
    if ans == "n":
        return False
    if ans == "y":
        return True
    return default


def _ask_continue(step_name: str, timeout: int = 5, start_time=None) -> None:
    """每個 Step 結束後詢問是否繼續，{timeout} 秒無輸入自動繼續。"""
    import sys, threading, time as _time
    elapsed = f"  耗時 {_time.time() - start_time:.1f}s" if start_time is not None else ""
    now_str = __import__("datetime").datetime.now().strftime("%H:%M:%S")
    print(f"\n  ▶ [{VERSION}] {now_str}{elapsed}  {step_name} 完成。"
          f"按 [Enter] 繼續，輸入 q 後 Enter 中止（{timeout} 秒後自動繼續）...")
    result = []
    event  = threading.Event()

    def _read():
        try:
            val = sys.stdin.readline().strip().lower()
        except Exception:
            val = ""
        result.append(val)
        event.set()

    t = threading.Thread(target=_read, daemon=True)
    t.start()
    triggered = event.wait(timeout)

    if triggered and result and result[0] == "q":
        print("  ⛔ 使用者中止。")
        _wait_close()
        sys.exit(0)
    if not triggered:
        print("  ⏩ 自動繼續。")


if __name__ == "__main__":
    main()
