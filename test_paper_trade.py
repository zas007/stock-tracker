import sys, os
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import paper_trade as pt
pt.HOLIDAYS = set()
ok = fail = 0
def check(name, cond, extra=""):
    global ok, fail
    if cond: ok += 1; print("PASS", name)
    else: fail += 1; print("FAIL", name, extra)

REC = "20261221"                      # 週一
D = pt.trading_days_after(REC, 8)     # 12/22 12/23 12/24 12/25 12/28 ...
def sig(**k):
    s = dict(rec_date=REC, rec_close=99.0, buy_high=100.0, target=110.0, stop=95.0, etf=False); s.update(k); return s
def run(v, bars, latest=None, hz=3, **k):
    b = {D[i]: x for i, x in enumerate(bars) if x is not None}
    return pt.simulate(v, sig(**k), b, latest or D[len(bars) - 1], hz)
flat = lambda o, h, l, c: (o, h, l, c)

# 1 E1 正常到期
r = run("E1", [flat(100,102,99,101), flat(101,103,100,102), flat(102,104,101,103)])
check("E1 到期 T+3 收盤", r["status"] == "已結" and r["exit"] == 103 and r["reason"] == "到期" and r["entry"] == 100 and r["exit_date"] == D[2], r)
check("E1 毛報酬 3.0%", abs(r["gross"] - 3.0) < 1e-6, r["gross"])
check("成本：淨 2.515%", abs(r["net"] - 2.5152) < 0.001, r["net"])
check("ETF 證交稅較低", pt.net_return_pct(100, 103, True) > pt.net_return_pct(100, 103, False))
# 2 E1 進場當天停損
r = run("E1", [flat(100,102,94,96), flat(96,97,95.5,96), flat(96,97,95.5,96)])
check("E1 進場日觸停損以停損價出", r["status"] == "已結" and r["exit"] == 95.0 and r["reason"] == "停損" and r["exit_date"] == D[0], r)
# 3 目標跳空
r = run("E1", [flat(100,102,99,101), flat(111,112,110,111.5), flat(1,1,1,1)])
check("E1 次日開盤≥目標 → 目標-跳空以開盤出", r["exit"] == 111 and r["reason"] == "目標-跳空", r)
# 4 同日雙觸
r = run("E1", [flat(100,102,99,101), flat(101,111,94,100), flat(1,1,1,1)])
check("同日雙觸 → 保守停損並記雙觸", r["reason"] == "停損" and r["exit"] == 95.0 and r["dual"] is True, r)
# 5 停損跳空
r = run("E1", [flat(100,102,99,101), flat(93,94,92,93), flat(1,1,1,1)])
check("停損跳空以開盤價出", r["reason"] == "停損-跳空" and r["exit"] == 93, r)
# 6 E1 開盤已越界
r = run("E1", [flat(94,95,93,94.5), flat(1,1,1,1), flat(1,1,1,1)])
check("E1 開盤已破停損 → 未成交", r["status"] == "未成交" and "停損" in r["note"], r)
r = run("E1", [flat(111,112,110,111), flat(1,1,1,1), flat(1,1,1,1)])
check("E1 開盤已達目標 → 未成交", r["status"] == "未成交" and "目標" in r["note"], r)
# 7 E2
r = run("E2", [flat(102,103,99.5,101), flat(101,103,100,102), flat(102,104,101,103)])
check("E2 掛區間高成交價=區間高", r["status"] == "已結" and r["entry"] == 100.0, r)
r = run("E2", [flat(98,99,97,98.5), flat(98,99,97,98), flat(98,99,97,98)])
check("E2 開盤≤區間高 → 以開盤成交", r["entry"] == 98, r)
r = run("E2", [flat(102,103,100.5,102), flat(1,1,1,1), flat(1,1,1,1)])
check("E2 最低>區間高 → 未成交", r["status"] == "未成交" and "區間" in r["note"], r)
r = run("E2", [flat(102,112,99.5,101), flat(101,103,100,102), flat(102,104,101,103)])
check("E2 非開盤成交：進場日不計目標", r["reason"] == "到期", r)
r = run("E2", [flat(102,103,94,96), flat(1,1,1,1), flat(1,1,1,1)])
check("E2 非開盤成交：進場日仍計停損", r["reason"] == "停損" and r["exit_date"] == D[0], r)
# 8 E3
r = run("E3", [flat(100,102,90,101), flat(101,103,100,102), flat(102,104,101,103)])
check("E3 進場日收盤買、當天不判停損", r["entry"] == 101 and r["exit"] == 103 and r["reason"] == "到期", r)
r = run("E3", [flat(100,102,99,101), flat(101,111,100,110.5), flat(1,1,1,1)])
check("E3 次日觸目標", r["reason"] == "目標" and r["exit"] == 110.0 and r["exit_date"] == D[1], r)
# 9 一字漲停
for v in pt.VARIANTS:
    r = run(v, [flat(108.8,108.8,108.8,108.8), flat(1,1,1,1), flat(1,1,1,1)], rec_close=99.0)
    check(f"{v} 一字漲停 → 未成交", r["status"] == "未成交" and "漲停" in r["note"], r)
# 10 一字跌停順延
r = run("E1", [flat(100,102,99,101), flat(90.9,90.9,90.9,90.9), flat(89,90,88,89)])
check("跌停鎖死順延、之後跳空停損出", r["deferred"] and r["reason"] == "停損-跳空" and r["exit"] == 89 and r["exit_date"] == D[2], r)
b = [flat(100,102,99.2,101), flat(101,103,100,102), flat(92.4,92.4,92.4,92.4), flat(90,91,89,90.5)]
r = run("E1", b, stop=80.0)
check("到期日跌停鎖死 → 下一個可成交日開盤出", r["reason"] == "到期-順延" and r["exit"] == 90 and r["exit_date"] == D[3] and r["deferred"], r)
# 11 狀態
r = run("E1", [], latest="20261218")
check("尚未到進場日 → 待進場", r["status"] == "待進場", r)
r = run("E1", [flat(100,102,99,101), flat(101,103,100,102)])
check("到期前 → 持有中", r["status"] == "持有中", r)
b = {D[0]: flat(100,102,99,101), D[2]: flat(102,104,101,103)}
r = pt.simulate("E1", sig(), b, D[2], 3)
check("中間缺一天 → 資料缺漏", r["status"] == "資料缺漏" and D[1] in r["note"], r)
b = {D[1]: flat(100,102,99,101)}
r = pt.simulate("E1", sig(), b, D[1], 3)
check("進場日缺 → 資料缺漏", r["status"] == "資料缺漏", r)
# 12 T+5 對照
bars = [flat(100,102,99,101), flat(101,103,100,102), flat(102,104,101,103), flat(103,105,102,104), flat(104,106,103,105)]
r3 = run("E1", bars, hz=3); r5 = run("E1", bars, hz=5)
check("T+5 對照：到第 5 個交易日收盤", r3["exit"] == 103 and r5["exit"] == 105 and r5["exit_date"] == D[4], (r3, r5))
# 14 p1.2：進場價越過目標／停損 → 未成交（三種變體一致）
r = run("E2", [flat(111,112,100.5,111.5), flat(1,1,1,1), flat(1,1,1,1)], buy_high=112.0)
check("E2 以開盤價成交但已高於目標 → 未成交", r["status"] == "未成交" and "已達目標" in r["note"], r)
r = run("E3", [flat(100,112,99,111), flat(112,113,111,112), flat(1,1,1,1)])
check("E3 收盤已達目標 → 未成交", r["status"] == "未成交" and "已達目標" in r["note"], r)
r = run("E3", [flat(100,101,93,94), flat(94,95,93,94), flat(1,1,1,1)])
check("E3 收盤已破停損 → 未成交", r["status"] == "未成交" and "已破停損" in r["note"], r)
r = run("E2", [flat(94,96,93,95), flat(1,1,1,1), flat(1,1,1,1)])
check("E2 進場價已破停損 → 未成交", r["status"] == "未成交" and "已破停損" in r["note"], r)
r = run("E3", [flat(100,102,99,101), flat(101,103,100,102), flat(102,104,101,103)])
check("E3 正常單不受影響", r["status"] == "已結" and r["entry"] == 101 and r["reason"] == "到期", r)

# 13 日曆
check("日曆跳過週末與假日", pt.trading_days_after("20261224", 3) == ["20261225", "20261228", "20261229"])
pt.HOLIDAYS = {"20261225"}
check("HOLIDAYS 生效", pt.trading_days_after("20261224", 2) == ["20261228", "20261229"])
pt.HOLIDAYS = set()
print(f"\n{ok} passed, {fail} failed"); sys.exit(1 if fail else 0)
