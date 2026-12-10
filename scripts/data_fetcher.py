#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""QDII 基金净值跟踪 - 数据获取模块（多源降级版）

数据源降级链（参考 homjanon/portfolio、douban-tracker、cmb-tracker 生产验证过的源）：

- 净值：东财 f10/lsjz 直连（主，portfolio 验证）→ akshare fund_open_fund_info_em（备）
- 汇率：中行牌价 currency_boc_safe（主，portfolio 验证，每日更新）→ 东财 push2his curl_cffi（备）→ yfinance（兜底）
- 美股：yfinance（主，含当天实时，2026-08-19 起首选）→ akshare 新浪日线（兜底）→ 腾讯快照（当日兜底）
- 港股：akshare stock_hk_daily（主）→ 腾讯 qt.gtimg.cn hk 快照（当日兜底）
- A股：akshare stock_zh_a_daily（新浪）
- 美股指数：akshare index_us_stock_sina（新浪）
- 恒生指数：akshare stock_hk_index_daily_sina('HSI')
- F10 持仓：天天基金 FundArchivesDatas.aspx（HTTP/1.1 直连）

market 识别规则（F10 返回无市场前缀）：
- 纯字母（MU/GOOGL/NVDA）→ 美股
- 5位数字 0/1/2 开头（02513 智谱）→ 港股
- 6位 3 开头（300408 三环集团）→ A股
- 其他（285A KIOXIA、005930 三星、000660 SK海力士）→ 无行情源，跳过
"""
import os, re, time, json, datetime, warnings, signal
from contextlib import contextmanager
import numpy as np
import pandas as pd

# ===== 网络环境修复（必须在导入 requests 之前）=====
for _k in ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY", "all_proxy", "ALL_PROXY"):
    os.environ.pop(_k, None)
import socket
_orig_getaddrinfo = socket.getaddrinfo
def _ipv4(host, port, family=0, type=0, proto=0, flags=0):
    return _orig_getaddrinfo(host, port, socket.AF_INET, type, proto, flags)
socket.getaddrinfo = _ipv4

import requests as requests_mod
try:
    import curl_cffi.requests as cffi_requests
    _HAS_CFFI = True
except ImportError:
    _HAS_CFFI = False
try:
    import yfinance as yf
    _HAS_YF = True
except ImportError:
    _HAS_YF = False

# ===== 静音 yfinance 触发的 pandas 弃用警告（2026-10-27）=====
# 现象：CI 每次运行刷 ~237 行「Pandas4Warning: The inplace keyword in DataFrame.xxx is deprecated (PDEP-8)」。
# 根因：pandas 3.1.0（2026-10-22 发布）按 PDEP-8 弃用 inplace=；yfinance 1.5.1~1.7.0 内部仍有
#   11 处 inplace 调用（utils.py 505/509/559/576/578/595/597），每下载一次行情触发 4 行。
#   本项目 scripts/ 自身 0 处 inplace —— 警告 100% 来自上游。
# 为什么会显示：yfinance/__init__.py 对 ^yfinance 模块开启 DeprecationWarning='default'，而 pandas 用
#   stacklevel 把告警位置算到 yfinance/utils.py（模块名 yfinance.utils）→ 恰好命中该过滤器。
# ⚠ 顺序要求：必须在 import yfinance 之后设置。yfinance 的 filter 会插入 filters 列表最前，先设置的会被
#   压过 —— 实测 PYTHONWARNINGS 环境变量与 -W 启动参数均无效（-W 还因 module 字段带点而报 invalid）。
# 只压 inplace 这一类，其他弃用/警告照常暴露。功能无影响：inplace 在 3.1.x 仍生效，pandas 4.0 才真删。
if _HAS_YF:
    try:
        warnings.filterwarnings("ignore", category=pd.errors.Pandas4Warning, message=".*inplace.*")
    except AttributeError:  # pandas < 3.1 无 Pandas4Warning
        pass

import akshare as ak

F10_URL = "http://fundf10.eastmoney.com/FundArchivesDatas.aspx"
EM_LSJZ_URL = "https://api.fund.eastmoney.com/f10/lsjz"
TX_URL = "https://qt.gtimg.cn/q="
HEADERS_F10 = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
               "Referer": "http://fundf10.eastmoney.com/"}
HEADERS_EM = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
              "Referer": "https://fund.eastmoney.com/"}  # 2026-08-21 修复：fundf10→fund（portfolio 生产验证，lsjz 需此 Referer）
HEADERS_TX = {"User-Agent": "Mozilla/5.0", "Referer": "https://gu.qq.com/"}

# 全局行情缓存（多基金重仓股去重）
_CACHE = {}

# 日韩股代码映射（东财 secid 市场号）：JP=176, KR=177
# 东财搜索实测：铠侠 285A → 176(JPX)、爱德万测试 6857 → 176(JPX)、三星 005930 → 177(KRX)、SK海力士 000660 → 177(KRX)
JP_CODES = {"285A": "KIOXIA", "6857": "爱德万测试"}
KR_CODES = {"005930": "三星电子", "000660": "SK海力士"}
EM_MKT = {"JP": 176, "KR": 177, "TW": 178}
# 台股市场号来自东财 searchapi（2026-12-08 实测）：2330/2308/3081 → QuoteID 178.xxxx（JYS=TWSE）
TX_PREFIX = {"JP": "jp", "KR": "kr"}

# ---- 市场判定（2026-12-08 重构）----
# A 股合法前缀白名单：沪(600/601/603/605/688/689/900) 深(000/001/002/003/200/300/301)
#   北交所(920/43/83/87/88)。不在白名单的 6 位数字 → 待判（如韩股 009150/017670/402340）。
CN_PREFIX = ("600", "601", "603", "605", "688", "689", "900",
             "000", "001", "002", "003", "200", "300", "301",
             "920", "43", "83", "87", "88")
# 待判市场 → yfinance 后缀 / 汇率对（报价为 1 外币兑 CNY）
MKT_YF_SUFFIX = {"TW": ".TW", "JP": ".T", "KR": ".KS"}
MKT_FX_PAIR = {"TW": "TWDCNY=X", "JP": "JPYCNY=X", "KR": "KRWCNY=X"}
# 反解结果持久化（跨运行复用；output/* 由 workflow 提交，故放这里）
MARKET_MAP_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                               "output", "market_map.json")
_MARKET_MAP = {}


def _load_market_map():
    """读 market_map.json → {code: {"market","name","src","dev","ts"}}；缺失/损坏则空表"""
    global _MARKET_MAP
    try:
        with open(MARKET_MAP_PATH, encoding="utf-8") as f:
            d = json.load(f)
        _MARKET_MAP = d if isinstance(d, dict) else {}
    except Exception:
        _MARKET_MAP = {}
    return _MARKET_MAP


def _save_market_map():
    """原子写 market_map.json（失败不影响主流程）"""
    try:
        os.makedirs(os.path.dirname(MARKET_MAP_PATH), exist_ok=True)
        tmp = MARKET_MAP_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8", newline="") as f:
            json.dump(_MARKET_MAP, f, ensure_ascii=False, indent=1, sort_keys=True)
        os.replace(tmp, MARKET_MAP_PATH)
    except Exception as e:
        print(f"    ⚠ [市场表] 落盘失败: {repr(e)[:80]}")


_load_market_map()


def classify_market(code):
    """代码 → 市场：US / HK / CN / JP / KR / TW / UNK / SKIP

    2026-12-08 重构。旧规则「4 位数字→SKIP、6 位数字→CN」有两个硬伤：
      ① 台股 2308/2330/3037/2454 被判 SKIP → analyze_fund 直接 continue，**从不取价**；
      ② 韩股 009150/017670/402340 是 6 位、且 009/017/402 不走 A 股白名单，
         但旧规则一律 CN → 交给新浪 A 股接口 → 报 KeyError('date') → 被丢弃。
    现在 A 股只认白名单前缀，其余数字代码返回 **UNK（待判）**，
    由 resolve_holdings_markets() 用「持股数 × 持仓市值」反解真实市场。
    """
    if not code:
        return "SKIP"
    if re.fullmatch(r"[A-Za-z]+", code):
        return "US"
    # 日韩股优先（如 285A/6857 日股、005930/000660 韩股）
    if code in JP_CODES:
        return "JP"
    if code in KR_CODES:
        return "KR"
    m = _MARKET_MAP.get(code)
    if m and m.get("market"):
        return m["market"]          # 反解结果（跨运行复用）
    if code.isdigit():
        if len(code) == 5 and code.startswith(("0", "1", "2")):
            return "HK"
        if len(code) == 6 and code.startswith(CN_PREFIX):
            return "CN"
        return "UNK"                # 4 位（台/日）、6 位非 A 股前缀（韩）
    return "SKIP"


def _refresh_marks(holdings):
    """按**当前** classify_market 重算每只持仓的 market（纯本地，0 网络）

    2026-12-10：持仓缓存（holdings_cache.json）里存的是**解析后的字典**，market 字段是
      写入当天判定的。市场判定逻辑一升级（如 12-08 新增 TW/KR），旧缓存就让新规则整条失效：
      12-09/12-10 两次运行 009150 仍是 CN（走新浪 A 股 → KeyError）、台股 4 只仍是 SKIP
      （"未判市场 11.7%"），而缓存 7 天才重新校验 → 这个 bug 会自己撑 5 天。
    所以在**每个返回持仓的出口**用当前规则重算，以后改判定逻辑无需清缓存。
    """
    for h in (holdings or []):
        if isinstance(h, dict) and h.get("code"):
            try:
                h["market"] = classify_market(h["code"])
            except Exception:
                pass
    return holdings

# 数据源使用统计（可观测性汇总，2026-08-21）
SRC_STATS = {}  # {源名: {"ok": N, "fail": M, "sec": 累计秒}}

def _src_record(label, ok, dur=0.0):
    """记录数据源使用情况。label 传「源名」即可（如 'yf'/'sina'/'em'/'boc'）
    dur：本次调用耗时（秒）—— 2026-09-25 加入，用于定位网络耗时分布"""
    s = SRC_STATS.setdefault(label, {"ok": 0, "fail": 0, "sec": 0.0})
    s["ok" if ok else "fail"] += 1
    try:
        s["sec"] = float(s.get("sec") or 0.0) + float(dur or 0.0)
    except Exception:
        pass

def _src_total():
    """已记账总次数（ok + fail）—— 判断内层 _retry_call 是否已记账，防双重计数"""
    return sum(v.get("ok", 0) + v.get("fail", 0) for v in SRC_STATS.values())

def _src_key(label):
    """从各种 label 提取纯源名（用于 _retry_call 统计）：
    'yf_MU'→'yf'、'东财lsjz 022184'→'东财lsjz'、'中行牌价'→'中行牌价'、'指数 .NDX'→'指数'"""
    if not label:
        return "?"
    key = label.split("_")[0] if "_" in label else label.split(" ")[0]
    return key

def src_summary():
    """数据源使用汇总（按累计耗时降序）：'yf=✓113成功/0失败/128.3s ...'（2026-09-25 加耗时）"""
    if not SRC_STATS:
        return "（无数据源调用）"
    items = sorted(SRC_STATS.items(), key=lambda kv: -(float(kv[1].get("sec") or 0.0)))
    parts = []
    for k, v in items:
        mark = "✓" if v["fail"] == 0 else "✗"
        parts.append("%s=%s%d成功/%d失败/%.1fs" % (k, mark, v["ok"], v["fail"], float(v.get("sec") or 0.0)))
    return " ".join(parts)

@contextmanager
def _time_limit(seconds=20, label=""):
    """给不可控的第三方调用加硬超时（2026-10-27）
    背景：akshare 内部 requests 调用**没有 timeout** —— 实测 CI 上一次新浪 A 股请求发出后
    17 分钟不返回，进程被永久阻塞（_retry_call 等不到异常，无法介入），唯一出口是 workflow 的
    60 分钟超时 → 当日无产出。Linux/macOS 用 SIGALRM；Windows 无此信号 → 退化为无超时
    （仅影响本地调试，不阻塞 CI）。"""
    if not hasattr(signal, "SIGALRM"):
        yield
        return

    def _raise(signum, frame):
        raise TimeoutError("硬超时 %ss%s" % (seconds, (" [" + label + "]") if label else ""))

    try:
        old = signal.signal(signal.SIGALRM, _raise)
    except (ValueError, OSError):      # 非主线程无法安放信号处理器
        yield
        return
    signal.setitimer(signal.ITIMER_REAL, seconds)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, old)


def _ak_call(fn, *args, timeout=20, **kwargs):
    """带硬超时地调用 akshare（或任意第三方函数）。超时抛 TimeoutError，
    由上层 _retry_call / fallback_chain 捕获并降级到备用源（腾讯快照/东财）。
    正常单次调用 0.4~2s，20s 上限只用于掐断挂死连接。"""
    with _time_limit(timeout, getattr(fn, "__name__", "call")):
        return fn(*args, **kwargs)


def _retry_call(fn, *args, attempts=3, wait=2.0, label="", verbose=False):
    """统一重试包装：异常全部吞掉，失败返回 None（不抛，避免拖垮整体）
    verbose=True 时成功/空也打印（数据源可观测性，2026-08-21）：
      ✓ [label] 成功 (N条) / ⚠ [label] 空数据 / ✗ [label] 失败: 原因"""
    last_err = None
    _t_all = time.time()
    for i in range(attempts):
        _t0 = time.time()
        try:
            r = fn(*args)
            if r is not None and (not isinstance(r, pd.DataFrame) or len(r) > 0):
                if label:
                    _src_record(_src_key(label), True, time.time() - _t0)
                if verbose:
                    n = len(r) if isinstance(r, pd.DataFrame) else "?"
                    print(f"    ✓ [{label}] 成功 ({n}条)")
                return r
            if verbose:
                print(f"    ⚠ [{label}] 空数据")
        except Exception as e:
            last_err = e
            time.sleep(wait * (i + 1))
    if label:
        _src_record(_src_key(label), False, time.time() - _t_all)
        print(f"    ✗ [{label}] 失败: {repr(last_err)[:120]}")
    return None

def fallback_chain(fetchers, label="", verbose=True):
    """多源降级链：依次尝试，返回首个非 None 结果
    每次尝试都打印数据源结果（数据源可观测性，2026-08-21）：
      ✓ [label/source] 成功 (N条) / ⚠ 空数据 / ✗ 失败: 原因

    2026-09-25 修复「双重记账」：链内 fetcher 多已走 _retry_call（其内部已记账），
    外层再记一次会让 SRC_STATS 计数与耗时约 ×2（实例：中行牌价 =✓2成功/19.4s，
    实为 1 次/9.7s；yf=113 实为 ~57）。故此处仅在「内层未记账」时补记。"""
    for name, fn in fetchers:
        _t0 = time.time()
        _before = _src_total()
        try:
            r = fn()
            if r is not None and (not isinstance(r, pd.DataFrame) or len(r) > 0):
                n = len(r) if isinstance(r, pd.DataFrame) else "?"
                if _src_total() == _before:  # 内层未记账 → 补记源名（yf/sina/em/akshare 等）
                    _src_record(name, True, time.time() - _t0)
                if verbose:
                    print(f"    ✓ [{label}/{name}] 成功 ({n}条)")
                return r
            if verbose:
                print(f"    ⚠ [{label}/{name}] 空数据")
        except Exception as e:
            if _src_total() == _before:
                _src_record(name, False, time.time() - _t0)
            print(f"    ✗ [{label}/{name}] 失败: {repr(e)[:100]}")
    return None

# ============ 持仓 ============

HOLDINGS_TOP_N = 20  # 2026-09-05 升级：十大→二十大（覆盖率 47.8%→68.8%，NNLS 维度 21 < 60 窗口安全）

def fetch_f10(code, topline=20, year="", month=""):
    """F10 持仓接口（HTTP/1.1 直连，稳定）
    默认取前 20 大（HOLDINGS_TOP_N=20 是**截断上限**，不是固定条数）
    ⚠️ 实际条数由数据源的报告期决定：季报（Q1/Q3）只披露前十大 → 只会返回 10 条；
       半年报/年报（Q2/Q4）披露全持仓 → 才可能取满 20 条。"""
    params = {"type": "jjcc", "code": code, "topline": topline}
    if year:
        params["year"], params["month"] = year, month

    def _fetch():
        # 2026-12-08：requests 的 timeout 管不到 DNS 解析。2026-12-08 06:00 那次
        #   008254 的 F10 挂在 DNS 上 13 分钟（3 次重试 × ~4min），撞穿 step 的 25 分钟上限。
        #   这里用 SIGALRM 硬超时（同 _ak_call），Linux CI 可中断 select/connect。
        with _time_limit(25, f"F10 {code}"):
            r = requests_mod.get(F10_URL, params=params, headers=HEADERS_F10, timeout=20)
            r.encoding = "utf-8"
            m = re.search(r'var apidata=\s*\{\s*content:"(.*?)",\s*arryear', r.text, re.S)
            return m.group(1) if m else r.text

    return _retry_call(_fetch, label=f"F10 {code}", attempts=2)

def _split_period_sections(html):
    """把 F10 content 按「20XX年N季度股票投资明细」切成 [(year, quarter, section), ...]
    页面按月倒序（最新期在前），一次返回多期。"""
    marks = [(m.start(), int(m.group(1)), int(m.group(2)))
             for m in re.finditer(r"(20\d{2})年(\d)季度", html or "")]
    out = []
    for i, (pos, y, q) in enumerate(marks):
        end = marks[i + 1][0] if i + 1 < len(marks) else len(html)
        out.append((y, q, html[pos:end]))
    return out


def _col_indexes(section):
    """按表头定位列位 → {"pct","shares","mv"}（找不到的键不出现）

    两类表格列位不同，写死必然错：
      最新期（含实时行情）9 列：序号/代码/名称/最新价/涨跌幅/相关资讯/**占净值比例**/持股数/市值
      历史期（半年报/年报）7 列：序号/代码/名称/相关资讯/**占净值比例**/持股数/市值
    2026-12-08：同时取「持股数（万股）」和「持仓市值（万元人民币）」——市场反解要用。
    """
    th = re.search(r"<thead>(.*?)</thead>", section or "", re.S)
    if not th:
        return {}
    heads = [re.sub(r"<[^>]+>", "", x) for x in re.findall(r"<th[^>]*>(.*?)</th>", th.group(1), re.S)]
    out = {}
    for i, h in enumerate(heads):
        if "占净值比例" in h:
            out["pct"] = i
        elif "持股数" in h:
            out["shares"] = i
        elif "市值" in h:
            out["mv"] = i
    return out


def _pct_col_index(section):
    """按表头定位「占净值比例」列位（找不到返回 None）"""
    return _col_indexes(section).get("pct")


def _cell_num(tds, i):
    """取第 i 个单元格的数值（去千分位/百分号；越界/空/占位 → None）"""
    if i is None or i < 0 or i >= len(tds):
        return None
    s = re.sub(r"<[^>]+>", "", tds[i]).strip().replace(",", "").replace("%", "")
    try:
        return float(s)
    except ValueError:
        return None


def _period_end(year, quarter):
    """(2026, 3) → '2026-09-30'；任一为空 → None"""
    if not year or not quarter:
        return None
    qe = {1: "03-31", 2: "06-30", 3: "09-30", 4: "12-31"}.get(int(quarter))
    return f"{int(year)}-{qe}" if qe else None


def parse_holdings(html, year=None, quarter=None):
    """解析持仓表 → [{seq, code, name, pct, market}, ...]

    year/quarter 指定时只取该期；都不给则取第一个（最新期）。

    2026-11-03 修复（此前「全部持仓档案」一直拿不到全量，静默只拿到最新期前十大）：
      ① **必须按报告期取段** —— F10 content 一次返回多期（最新期在前），原实现无条件取
         第一个 <tbody>，于是"请求 2026Q2 全持仓"实际拿到的是 2026Q3 前十大；
         9 月时碰巧最新期就是 Q2，所以一直没暴露。
      ② **列位必须按表头定位** —— 最新期表格 9 列（多出 最新价/涨跌幅），历史期只有 7 列，
         原实现写死 tds[6] 且要求 ≥9 列 → 历史期整段 7 列全部被 skip，一条都出不来。
    """
    section = html
    py, pq = None, None
    secs = _split_period_sections(html)
    if secs:
        if year and quarter:
            hit = [s for s in secs if s[0] == int(year) and s[1] == int(quarter)]
            if hit:
                section, py, pq = hit[0][2], hit[0][0], hit[0][1]
            else:
                section = ""
        elif quarter:
            hit = [s for s in secs if s[1] == int(quarter)]
            if hit:
                section, py, pq = hit[0][2], hit[0][0], hit[0][1]
            else:
                section = ""
        else:
            section, py, pq = secs[0][2], secs[0][0], secs[0][1]
    if not section:
        return []

    m = re.search(r"<tbody>(.*?)</tbody>", section, re.S)
    body = m.group(1) if m else section
    _cols = _col_indexes(section)
    pct_i = _cols.get("pct")
    _pend = _period_end(py, pq)

    out = []
    for tr in re.findall(r"<tr>(.*?)</tr>", body, re.S):
        tds = re.findall(r"<td[^>]*>(.*?)</td>", tr, re.S)
        if len(tds) < 3:
            continue
        seq = re.sub(r"<[^>]+>", "", tds[0]).strip()
        if not seq.isdigit():
            continue
        code = re.sub(r"<[^>]+>", "", tds[1]).strip()
        name = re.sub(r"<[^>]+>", "", tds[2]).strip()
        pct_txt = ""
        if pct_i is not None and pct_i < len(tds):
            pct_txt = re.sub(r"<[^>]+>", "", tds[pct_i])
        else:
            # 兜底：表头缺失时，取第一个"纯数字 + %"的单元格。
            # 涨跌幅带正负号（+1.23% / -1.23%），is.digit() 为 False，不会误命中。
            for t in tds[3:]:
                s = re.sub(r"<[^>]+>", "", t).strip()
                if s.endswith("%") and s[:-1].replace(".", "").replace(",", "").isdigit():
                    pct_txt = s
                    break
        pct_txt = pct_txt.strip().replace("%", "").replace(",", "")
        try:
            pct = float(pct_txt)
        except ValueError:
            # 2026-09-05 容错：占比为 '---'/空 等占位（部分基金披露格式），该行占比按 0 处理
            pct = 0.0
        out.append({"seq": int(seq), "code": code, "name": name, "pct": pct,
                    "market": classify_market(code),
                    # 2026-12-08：市场反解用（持股数万股 / 持仓市值万元人民币 / 报告期末）
                    "shares": _cell_num(tds, _cols.get("shares")),
                    "mv": _cell_num(tds, _cols.get("mv")),
                    "period_end": _pend})
    return out

# ============ 持仓报告期校验（2026-09-18 加入）============
# 背景：ETF 联接基金 / FOF 等特殊基金的 F10「股票投资明细」可能长期停更
#   （实例 017093 景顺纳科C：数据停在 2023Q3，解析出的 20 条为跨期混合垃圾，
#    且 analyze_fund 的"空持仓保护"不触发 → 会静默产出错误预测）。
# 规则：解析 F10 最新报告期，与"当前应已披露期（留 4 个月缓冲）"比较，
#   落后超过 HOLDING_STALE_QUARTERS 个季度 → 判定过期，跳过预测并告警。
HOLDING_STALE_QUARTERS = 2

def parse_report_period(html):
    """从 F10 HTML 解析最新报告期 → (year, quarter)；解析不到返回 None。
    形如 '2026年2季度股票投资明细'（页面按最新期在前排序）。"""
    m = re.search(r"(20\d{2})年(\d)季度", html or "")
    if not m:
        return None
    return int(m.group(1)), int(m.group(2))

def _expected_period(d=None, lag_months=4):
    """当前日期下最保守的"应已披露"报告期（往前留 lag_months 个月缓冲）"""
    d = d or datetime.date.today()
    y, m = d.year, d.month - lag_months
    while m <= 0:
        m += 12
        y -= 1
    return y, (m - 1) // 3 + 1

def is_period_stale(period, max_lag=HOLDING_STALE_QUARTERS):
    """报告期是否过期（比"应已披露期"落后超过 max_lag 个季度）。
    period 为 None（解析不到）时返回 False（保守放行，兼容无期次标记的返回）。"""
    if not period:
        return False
    exp = _expected_period()
    lag = (exp[0] * 4 + exp[1]) - (period[0] * 4 + period[1])
    return lag > max_lag

def _full_period_candidates(d=None):
    """「全部持仓」候选报告期（最近优先）—— 只含年报/半年报，不含季报

    为什么不能直接取最新期（2026-11-03 修正）：
      F10 jjcc 返回的是**最新报告期**，而季报（Q1/Q3）只披露前十大重仓股，
      用季报期做「全部持仓」会得到 10 条、且与"全部"语义不符。
      故本档案固定只取年报/半年报，期次按法定披露时限推导：
        半年报（6/30）→ 当年 9/1 起可用（法定 8/31 前披露）
        年报（12/31） → 次年 4/1 起可用（法定次年 3/31 前披露）
    返回 [(year, month, "YYYY-MM-DD"), ...]，最多 3 个（供逐级回退）。
    """
    d = d or datetime.date.today()
    out = []
    for yy in (d.year, d.year - 1, d.year - 2):   # 3 年 → 至少留出 2 个回退候选
        if d >= datetime.date(yy, 9, 1):
            out.append((str(yy), "6", "%d-06-30" % yy))
        if d >= datetime.date(yy + 1, 4, 1):
            out.append((str(yy), "12", "%d-12-31" % yy))
    out.sort(key=lambda x: x[2], reverse=True)
    return out[:3]


def latest_full_period(d=None):
    """最近一个已过披露时限的年报/半年报报告期 → "YYYY-MM-DD"（无则空串）"""
    c = _full_period_candidates(d)
    return c[0][2] if c else ""


def fetch_f10_all(code, year="", month=""):
    """拉取某期全部股票持仓（topline=1000，覆盖 021277 805 只等全量）
    ⚠️ year/month 务必显式传年报/半年报期（见 _full_period_candidates）；
       留空会退回"最新期"，季报期只有前十大 → 不是"全部持仓"。
    返回解析后的全持仓列表（纯标的+占比，不含行情）"""
    html = fetch_f10(code, topline=1000, year=year, month=month)
    if not html:
        return []
    # 期次 → 季度：month 6 → Q2（半年报）、12 → Q4（年报）
    try:
        _y = int(year) if year else None
        _q = int(month) // 3 if month else None
    except (TypeError, ValueError):
        _y, _q = None, None
    return parse_holdings(html, year=_y, quarter=_q)

# 全持仓静态缓存（中报/年报披露后抓一次，非每日行情）
# 2026-09-05 修复：缓存文件与报告文件分离 —— 报告 holdings_full.json 是
# {report_date, funds} 结构（render 用）；此处私有缓存用独立文件存 {code: {...}}
# 结构，避免两种结构互相覆盖导致 120 天缓存失效、天天重拉全持仓。
HOLDINGS_FULL_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "output", "holdings_full.json")
HOLDINGS_FULL_CACHE_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "output", ".holdings_full_cache.json")
HOLDINGS_FULL_MAX_AGE_DAYS = 120  # 披露期（8月底中报/3月底年报）才刷新，120 天足够
# 负缓存（2026-11-03）：年报迟发的基金，若"应披露期"已切换但实际还没出，
#   每天都会重试最新期再回退 → 每只基金每天多吃 1–2 次请求。
#   记录「上次尝试的期次 + 时间」，3 天内不重复尝试同一期次。
HOLDINGS_FULL_RETRY_DAYS = 3
# 缓存版本（2026-11-03）：v1 的缓存条目来自"取第一个 tbody + 写死列位"的旧解析器，
#   半年报/年报期实际只存到当期前十大（如 080006 存了 10 条、真值 62 条）。
#   条目不带 v=2 即视为失效 → 一次性重拉，之后正常按期次复用。
HOLDINGS_FULL_CACHE_V = 2

def _load_full_cache():
    try:
        if os.path.exists(HOLDINGS_FULL_CACHE_PATH):
            with open(HOLDINGS_FULL_CACHE_PATH, encoding="utf-8") as f:
                return json.load(f)
    except Exception:
        pass
    return {}

def _save_full_cache(cache):
    try:
        os.makedirs(os.path.dirname(HOLDINGS_FULL_CACHE_PATH), exist_ok=True)
        with open(HOLDINGS_FULL_CACHE_PATH, "w", encoding="utf-8") as f:
            json.dump(cache, f, ensure_ascii=False, indent=1)
    except Exception:
        pass

def get_holdings_full(code, force=False):
    """获取某基金全部持仓（年报/半年报口径，静态档案；force=True 强制刷新）
    返回 (holdings, source, period)
      source: 'live' 实时 / 'cache' 缓存命中或兜底 / 'none' 无数据
      period: 实际使用的报告期 "YYYY-MM-DD"（未知时空串）

    2026-11-03 改造（此前 year/month/report_date 全硬编码 "2026"/"6"，
      年报出来后不会自动更新，必须手改代码）：
      ① 期次自动判定 —— 只取年报/半年报（季报只有前十大，不是"全部持仓"）；
      ② 期次入缓存 —— 缓存条目带 report_date，"应披露期"变了即视为失效；
      ③ 逐级回退 —— 年报未出/抓取失败时退到半年报，不空手而归；
      ④ 负缓存 —— 同一期次 3 天内失败过就先用旧数据，避免天天重拉。
    """
    cache = _load_full_cache()
    entry = cache.get(code) or {}
    cands = _full_period_candidates()
    latest = cands[0][2] if cands else ""

    # ① 缓存命中：期次与「最近应披露期」一致 且 未超龄 且 非强制 且 解析器版本当前 → 0 请求
    _v_ok = entry.get("v") == HOLDINGS_FULL_CACHE_V
    if (not force and _v_ok and entry.get("holdings") and latest
            and entry.get("report_date") == latest):
        try:
            ts = datetime.datetime.strptime(entry["ts"], "%Y-%m-%d %H:%M:%S")
            if (datetime.datetime.now() - ts).days <= HOLDINGS_FULL_MAX_AGE_DAYS:
                return _refresh_marks(entry["holdings"]), "cache", entry.get("report_date", "")
        except Exception:
            return _refresh_marks(entry["holdings"]), "cache", entry.get("report_date", "")

    # ①.5 负缓存：最近 HOLDINGS_FULL_RETRY_DAYS 天内已尝试过该期次 → 先用旧数据
    _tr = entry.get("try") or {}
    if (not force and _v_ok and entry.get("holdings") and latest
            and _tr.get("period") == latest):
        try:
            ts2 = datetime.datetime.strptime(_tr.get("ts", ""), "%Y-%m-%d %H:%M:%S")
            if (datetime.datetime.now() - ts2).days <= HOLDINGS_FULL_RETRY_DAYS:
                return _refresh_marks(entry["holdings"]), "cache", entry.get("report_date", "")
        except Exception:
            pass

    # ② 逐级尝试候选期次（最近优先），拿到非空即用
    for yy, mm, rd in cands:
        h = fetch_f10_all(code, year=yy, month=mm)
        if h:
            cache[code] = {"ts": time.strftime("%Y-%m-%d %H:%M:%S"),
                           "year": yy, "month": mm, "report_date": rd,
                           "holdings": h, "count": len(h),
                           "v": HOLDINGS_FULL_CACHE_V,
                           "try": {"period": latest, "ts": time.strftime("%Y-%m-%d %H:%M:%S")}}
            _save_full_cache(cache)
            return _refresh_marks(h), "live", rd

    # ③ 全失败 → 旧缓存兜底，并记下负缓存时间戳（避免天天重拉）
    if entry.get("holdings"):
        entry["try"] = {"period": latest, "ts": time.strftime("%Y-%m-%d %H:%M:%S")}
        cache[code] = entry
        _save_full_cache(cache)
        return _refresh_marks(entry["holdings"]), "cache", entry.get("report_date", "")
    return [], "none", ""

# 持仓缓存（F10 偶发超时兜底）：output/holdings_cache.json
# key = f"{code}-{year}-{month}（默认最新期 year='' month='' → key 带 current 标记）"
HOLDINGS_CACHE_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "output", "holdings_cache.json")
HOLDINGS_CACHE_MAX_AGE_DAYS = 90  # 实时失败时的兜底有效期（持仓按季度披露，90 天足够）
# 缓存优先（2026-09-25）：QDII 二十大持仓只在披露期（季报/中报/年报）变化，静默期内
#   每天实时拉是纯浪费。距上次实时校验 ≥ 本天数才重新联网核对期次。
#   安全性：期次落后 >2 个季度才判过期（HOLDING_STALE_QUARTERS=2），7 天延迟完全无害。
HOLDINGS_REVALIDATE_DAYS = 7
# 解析器版本（2026-12-10）：条目里带 "v"，与当前不一致即视为失效并重解析一次。
#   动机：12-08 给持仓加了 shares/mv/period_end（市场反解要用），但旧缓存条目没有这些字段，
#   且 market 是按旧判定写死的。没有版本号时，旧缓存会一直命中到 7 天过期为止。
#   与本文件 parse_holdings 的输出结构有任何改动时，都要 +1。
HOLDINGS_CACHE_V = 3


def _period_to_str(period):
    """(2026, 2) → '2026Q2'；None/异常 → None"""
    try:
        return "%dQ%d" % (int(period[0]), int(period[1]))
    except Exception:
        return None


def _period_from_str(s):
    """'2026Q2' → (2026, 2)；解析失败 → None"""
    try:
        y, q = str(s).split("Q")
        return int(y), int(q)
    except Exception:
        return None


def _entry_age_days(entry):
    """缓存条目距今天数；时间戳缺失/异常返回 None"""
    try:
        ts = datetime.datetime.strptime(entry["ts"], "%Y-%m-%d %H:%M:%S")
        return (datetime.datetime.now() - ts).days
    except Exception:
        return None

def _load_holdings_cache():
    try:
        if os.path.exists(HOLDINGS_CACHE_PATH):
            with open(HOLDINGS_CACHE_PATH, encoding="utf-8") as f:
                return json.load(f)
    except Exception:
        pass
    return {}

def _save_holdings_cache(cache):
    try:
        os.makedirs(os.path.dirname(HOLDINGS_CACHE_PATH), exist_ok=True)
        with open(HOLDINGS_CACHE_PATH, "w", encoding="utf-8") as f:
            json.dump(cache, f, ensure_ascii=False, indent=1)
    except Exception:
        pass

def get_holdings(code, year="", month=""):
    """获取某期披露持仓（季报=前十大 / 年报半年报=前二十大），并顺带返回报告期。返回 (holdings, source, period)
      source: 'live' 实时 / 'cache-fresh' 缓存复用（未到重新校验期）/ 'cache' 失败兜底 / 'none'
      period: (year, quarter) 或 None

    2026-09-05 升级 10→20；2026-09-25 两处改造：
      ① 报告期合并 —— 期次与持仓在同一份 HTML 里，原先由 get_holdings_period() 单独
         发一次轻量请求（每基金每天多 1 次，12 只共 12 次/天），现改为就地解析。
      ② 缓存优先 —— 原先「每次实时拉、失败才读缓存」，改为「缓存未过期直接用」：
         距上次实时校验 < HOLDINGS_REVALIDATE_DAYS 天且缓存带报告期 → 0 请求；
         到期/旧缓存无 period/无缓存 → 实时拉并回写（旧缓存自动迁移）。
    """
    cache_key = "%s|%s|%s" % (code, year or "current", month or "")
    cache = _load_holdings_cache()
    entry = cache.get(cache_key)

    # ① 缓存优先：未到重新校验期、带报告期、解析器版本一致 → 直接复用（0 网络请求）
    if (entry and entry.get("holdings") and entry.get("period")
            and entry.get("v") == HOLDINGS_CACHE_V):
        age = _entry_age_days(entry)
        if age is not None and age < HOLDINGS_REVALIDATE_DAYS:
            return _refresh_marks(entry["holdings"]), "cache-fresh", _period_from_str(entry.get("period"))

    # ② 实时获取（同时解析报告期，替代原先独立的一次请求）
    html = fetch_f10(code, HOLDINGS_TOP_N, year, month)
    if html:
        h = parse_holdings(html)
        if h:
            period = _period_to_str(parse_report_period(html))
            cache[cache_key] = {"ts": time.strftime("%Y-%m-%d %H:%M:%S"),
                                "year": year, "month": month, "v": HOLDINGS_CACHE_V,
                                "period": period, "holdings": h}
            _save_holdings_cache(cache)
            return _refresh_marks(h), "live", _period_from_str(period)

    # ③ 实时失败 → 缓存兜底（沿用 HOLDINGS_CACHE_MAX_AGE_DAYS 有效期）
    if entry and entry.get("holdings"):
        age = _entry_age_days(entry)
        if age is None or age <= HOLDINGS_CACHE_MAX_AGE_DAYS:
            print("    !! %s F10 实时失败，使用持仓缓存（%s）" % (code, entry.get("ts")))
            return _refresh_marks(entry["holdings"]), "cache", _period_from_str(entry.get("period"))
    return [], "none", None

# ============ 净值（双源：东财 lsjz 直连主 → akshare 备）============

def _em_lsjz(code, page_size=500):
    """东财 f10/lsjz 净值直连（portfolio 生产验证，速度快）"""
    def _fetch():
        r = requests_mod.get(EM_LSJZ_URL,
                             params={"fundCode": code, "pageIndex": 1, "pageSize": page_size},
                             headers=HEADERS_EM, timeout=20)
        d = r.json()
        lst = ((d.get("Data") or {}).get("LSJZList")) or []
        rows = [{"date": x["FSRQ"], "nav": float(x["DWJZ"]),
                 "growth": float(x["JZZZL"]) if x.get("JZZZL") not in (None, "") else np.nan}
                for x in lst]
        return pd.DataFrame(rows)

    return _retry_call(_fetch, label=f"东财lsjz {code}")

def _ak_nav(code):
    """akshare 净值（备源）"""
    def _fetch():
        return _ak_call(ak.fund_open_fund_info_em, symbol=code, indicator="单位净值走势", period="近1年")
    df = _retry_call(_fetch, label=f"akshare净值 {code}")
    if df is None or len(df) == 0:
        return None
    df = df.rename(columns={"净值日期": "date", "单位净值": "nav", "日增长率": "growth"})
    df["date"] = pd.to_datetime(df["date"])
    df["growth"] = pd.to_numeric(df["growth"], errors="coerce")
    return df

_NAV_CACHE = {}


def get_nav(code, start_date=None):
    """基金净值（akshare 主 → 东财 lsjz 备）

    2026-08-21 提升 akshare 首选：云端(GitHub Actions IP) lsjz 持续被东财限流(30次全失败)，akshare 稳定✓
    2026-09-24 加进程内缓存：同一只基金在一次运行里被 4 处调用
      （run_daily 的 nav_probe 探测 / analysis 分析 / 30日走势 / 摘要），
      实测 12 只基金共 37 次网络请求（仅需 12 次）。净值当日不变 → 缓存安全；
      返回**副本**，调用方改写不会相互影响。
    """
    if code not in _NAV_CACHE:
        df = fallback_chain([("akshare", lambda: _ak_nav(code)),
                             ("em_lsjz", lambda: _em_lsjz(code))], label=f"净值{code}")
        if df is None or len(df) == 0:
            _NAV_CACHE[code] = None
        else:
            d = df.rename(columns={c: c for c in df.columns})
            if "date" not in d.columns:
                _NAV_CACHE[code] = None
            else:
                d = d.copy()
                d["date"] = pd.to_datetime(d["date"])
                _NAV_CACHE[code] = d.sort_values("date").drop_duplicates("date").reset_index(drop=True)
    df = _NAV_CACHE[code]
    if df is None:
        return None
    out = df.copy()
    if start_date:
        out = out[out["date"] >= pd.Timestamp(start_date)].reset_index(drop=True)
    return out

def get_fund_purchase(codes):
    """场外基金申购限额（东财 fund_purchase_em，akshare）。
    返回 {code: {"status": str, "limit": float|None}}；接口失败返回 {}（不影响主流程）。
    字段：申购状态（开放申购/限大额/暂停申购/场内交易）、日累计限定金额（元，NaN 表示不限购）。
    2026-08-18 加入（ba7dae3），2026-08-21 从被覆盖状态恢复。"""
    def _fetch():
        df = _ak_call(ak.fund_purchase_em)
        out = {}
        for _, r in df.iterrows():
            c = str(r["基金代码"])
            if c in codes:
                lim = r.get("日累计限定金额")
                out[c] = {
                    "status": str(r.get("申购状态", "")),
                    "limit": float(lim) if lim is not None and str(lim) not in ("nan", "") else None,
                }
        return out
    return _retry_call(_fetch, attempts=2, wait=1.0, label="fund_purchase_em")

# ============ 个股行情（美股 yfinance 主 → 新浪 → 腾讯快照；港A股新浪主）============

def _yf_us_daily(code):
    """美股日线（yfinance / Yahoo，首选，2026-08-19 启用）：
    period="6mo" 的 Close 含当天实时价（美东收盘后即更新），解决新浪美股日线滞后一天的问题。
    2026-08-22 精简：1y→6mo（~130 交易日，足够 60 日 NNLS + 近6月 β 回归，精度无影响）。
    失败（限流/网络）返回 None，由调用方回退新浪日线。"""
    if not _HAS_YF:
        return None

    def _fetch():
        tk = yf.Ticker(code)
        hist = _yf_history(tk, auto_adjust=True)
        if hist is None or hist.empty:
            return None
        return pd.DataFrame({
            "date": pd.to_datetime(hist.index.tz_localize(None).date),
            "close": hist["Close"].values,
        })

    return _retry_call(_fetch, attempts=2, wait=1.5, label=f"yf_{code}", verbose=True)

def _sina_price(code, market):
    """akshare 新浪源日线"""
    if market == "US":
        return _ak_call(ak.stock_us_daily, symbol=code)
    if market == "HK":
        return _ak_call(ak.stock_hk_daily, symbol=code)
    if market == "CN":
        sym = ("sh" if code.startswith("6") else "sz") + code
        return _ak_call(ak.stock_zh_a_daily, symbol=sym)
    return None

# ============ 日韩股行情（东财 push2his 主 → yfinance 备 → 腾讯快照兜底）============

def _em_jpkr(code, market):
    """东财 push2his 日韩股历史K线（secid=市场号.代码：JP=176 / KR=177）
    返回 DataFrame(date, close) 或 None"""
    secid = f"{EM_MKT[market]}.{code}"
    headers = {"User-Agent": "Mozilla/5.0", "Referer": "https://quote.eastmoney.com/"}

    def _fetch():
        # 尝试多个 push2his 域名（个别偶发断连）
        for host in ("push2his.eastmoney.com", "22.push2his.eastmoney.com",
                     "19.push2his.eastmoney.com"):
            try:
                r = requests_mod.get(
                    f"https://{host}/api/qt/stock/kline/get",
                    params={"secid": secid, "fields1": "f1,f2,f3,f4,f5,f6",
                            "fields2": "f51,f52,f53,f54,f55,f56,f57",
                            "klt": "101", "fqt": "1", "beg": "20240101", "end": "20500101"},
                    headers=headers, timeout=15)
                if r.status_code != 200:
                    continue
                d = r.json()
                kl = ((d.get("data") or {}).get("klines")) or []
                if kl:
                    rows = []
                    for line in kl:
                        parts = line.split(",")
                        rows.append({"date": parts[0], "close": float(parts[2])})
                    df = pd.DataFrame(rows)
                    # 2026-08-22 精简：仅保留近 200 个交易日（足够 NNLS+β），防全量占用
                    return df.tail(200) if len(df) > 200 else df
            except Exception:
                continue
        return None

    return _retry_call(_fetch, label=f"东财{market} {code}", attempts=2, wait=1.5, verbose=True)

def _em_tw(code):
    """东财台股日线（secid=178.xxxx）

    2026-12-08：台股「境内优先」用东财主源，但东财 push2his 在 CI 常被 IP 限流
    （项目历史实测 11 成功 / 35 失败），放在首位会让每只台股先白等好几个请求。
    故复用源级熔断：连续 _SRC_BREAK_AFTER 次拿不到数据 → 本次运行直接跳过东财，
    后续台股走 yfinance。可用时优先用境内源（更新更及时、无跨市场时差）。
    """
    if not _src_usable("东财"):
        return None
    df = _em_jpkr(code, "TW")
    _src_mark("东财", df is not None)
    return df


def _yf_jpkr(code, market):
    """yfinance 日/韩/台股（JP=.T / KR=.KS / TW=.TW）
    2026-08-22 精简：固定 period='6mo'（~130 交易日，足够 NNLS+β 回归）
    2026-12-08：加台股 .TW（yfinance 是台股唯一可用源：东财 push2his IP 限流、
     腾讯/新浪均无台股接口。实测 2308/2330/3037/2454 各 126 行）"""
    if not _HAS_YF:
        return None
    # 台股两个后缀：上市 .TW / 上柜 .TWO（3081 联亚光电只有 .TWO，实测 126 行）
    syms = ([code + ".TW", code + ".TWO"] if market == "TW"
            else [code + MKT_YF_SUFFIX.get(market, ".T")])

    def _mk(sym):
        def _fetch():
            hist = _yf_history(yf.Ticker(sym), auto_adjust=False)
            if hist is None or len(hist) == 0:
                return None
            df = hist.reset_index()[["Date", "Close"]].rename(
                columns={"Date": "date", "Close": "close"})
            df["date"] = pd.to_datetime(df["date"])
            # 2026-08-26 修复：yfinance 返回 tz-aware 日期，与新浪(朴素)比较崩溃
            # （012922 等含日韩股基金报 Cannot compare tz-naive and tz-aware）
            if getattr(df["date"].dtype, "tz", None) is not None:
                df["date"] = df["date"].dt.tz_localize(None)
            return df
        return _fetch

    for i, sym in enumerate(syms):
        # 第一个后缀只试 1 次（多数台股是 .TW，别为偶发失败多等一轮）；兜底后缀试 2 次
        r = _retry_call(_mk(sym), label=f"yf{market} {sym}",
                        attempts=(1 if i == 0 and len(syms) > 1 else 2),
                        wait=2.0, verbose=True)
        if r is not None and len(r):
            return r
    return None

def _tencent_jpkr_snapshot(code, market):
    """腾讯日韩股快照（当日预测兜底，kr005930 / jp285A）"""
    prefix = TX_PREFIX.get(market)
    if not prefix:
        return None

    def _fetch():
        r = requests_mod.get(TX_URL + f"{prefix}{code}", headers=HEADERS_TX, timeout=15)
        r.encoding = "gbk"
        for line in r.text.strip().split("\n"):
            if "=" not in line:
                continue
            parts = line.split("=", 1)[1].strip().strip('"').split("~")
            if len(parts) < 5:
                return None
            try:
                price = float(parts[3])
                prev = float(parts[4])
            except (ValueError, TypeError):
                return None
            if price <= 0:
                return None
            today = pd.Timestamp.now().normalize()
            prev_date = today - pd.Timedelta(days=1)
            return pd.DataFrame({"date": [prev_date, today], "close": [prev, price]})
        return None

    return _retry_call(_fetch, label=f"腾讯{market} {code}", attempts=2, wait=1.0)

def _tencent_snapshot_df(code, market):
    """腾讯实时快照 → 构造仅含「昨日收盘/最新收盘」两行的迷你日线（当日预测兜底）
    腾讯 [3]=最新价 [4]=昨收 [32]=涨跌幅% → 构造 [昨日, 今日] 两日收盘序列"""
    prefix = {"US": "us", "HK": "hk", "CN": ("sh" if code.startswith("6") else "sz")}.get(market)
    if not prefix:
        return None

    def _fetch():
        r = requests_mod.get(TX_URL + f"{prefix}{code}", headers=HEADERS_TX, timeout=15)
        r.encoding = "gbk"
        for line in r.text.strip().split("\n"):
            if "=" not in line:
                continue
            parts = line.split("=", 1)[1].strip().strip('"').split("~")
            if len(parts) < 33:
                return None
            try:
                price = float(parts[3])
                prev = float(parts[4])
            except (ValueError, TypeError):
                return None
            today = pd.Timestamp.now().normalize()
            prev_date = today - pd.Timedelta(days=1)
            return pd.DataFrame({"date": [prev_date, today], "close": [prev, price]})
        return None

    return _retry_call(_fetch, label=f"腾讯快照 {code}", attempts=2, wait=1.0)

# ============ 市场反解（2026-12-08）============
# 背景：数字代码无法靠位数判市场 ——
#   台股 2308/2330/3037/2454 与日股 5706/9984/8035 都是 4 位，且**存在同号撞车**
#   （2330.TW 台积电 vs 2330.T 日本某股；2454/2317/2345/3443/5706 同理）
#   → "哪个后缀先取到数据就用哪个" 会静默选错市场；
#   韩股 009150/017670/402340 是 6 位，被旧规则当深市 A 股 → 新浪接口 KeyError → 丢弃。
# 判据：F10 每行同时披露「持股数（万股）」「持仓市值（万元人民币）」，相除 = 隐含人民币价；
#   候选市场在**报告期末**的收盘 × 当日汇率(→CNY) 与之比对，偏差最小者即真实市场。
# 实测 29 个待判代码：正确市场偏差 −0.2%~−1.1%，撞号市场 −69%~−99%，判别力充分。
_FX_CACHE = {}


def _close_on(sym, day, days_back=12):
    """yfinance 取 sym 在 day（含）之前最近一个交易日的收盘价"""
    if not _HAS_YF or not day:
        return None
    s = (pd.Timestamp(day) - pd.Timedelta(days=days_back)).strftime("%Y-%m-%d")
    e = (pd.Timestamp(day) + pd.Timedelta(days=3)).strftime("%Y-%m-%d")

    def _fetch():
        h = yf.Ticker(sym).history(start=s, end=e, auto_adjust=False)
        if h is None or len(h) == 0:
            return None
        if getattr(h.index.dtype, "tz", None) is not None:
            h.index = h.index.tz_localize(None)
        h = h[h.index <= pd.Timestamp(day)]
        if not len(h):
            return None
        return float(h["Close"].iloc[-1])

    return _retry_call(_fetch, attempts=2, wait=1.0)


def _fx_on(mk, day):
    """报告期末「1 单位外币 → CNY」汇率（TWDCNY=X 等）"""
    key = (mk, str(day)[:10])
    if key not in _FX_CACHE:
        pair = MKT_FX_PAIR.get(mk)
        _FX_CACHE[key] = _close_on(pair, day, days_back=7) if pair else None
    return _FX_CACHE[key]


def resolve_market(code, name="", mv=None, shares=None, day=None, tol=6.0):
    """反解数字代码的真实市场 → (market|None, {候选市场: 偏差%})"""
    if not (mv and shares and shares > 0 and day):
        return None, {}
    p_imp = float(mv) / float(shares)
    ev = {}
    for mk in ("TW", "JP", "KR"):
        c = _close_on(code + MKT_YF_SUFFIX[mk], day)
        fx = _fx_on(mk, day) if c is not None else None
        if c is None or not fx:
            continue
        ev[mk] = (c * fx - p_imp) / p_imp * 100.0
    if not ev:
        print(f"    ⚠ [市场反解] {code} {name[:14]} 无任何候选行情，保持跳过")
        return None, ev
    best = min(ev, key=lambda k: abs(ev[k]))
    if abs(ev[best]) <= tol:
        return best, ev
    if len(ev) == 1:
        # 唯一候选 → 市场确定；偏差大通常是拆股（yfinance 历史价已按拆股回溯调整）
        print(f"    ⚠ [市场反解] {code} {name[:14]} 唯一候选 {best}，偏差 {ev[best]:+.1f}%"
              f"（疑似拆股），按候选采纳")
        return best, ev
    print("    ⚠ [市场反解] %s %s 歧义未解，保持跳过：%s"
          % (code, name[:14], " ".join("%s%+.1f%%" % (k, v) for k, v in sorted(ev.items()))))
    return None, ev


def resolve_holdings_markets(holdings, verbose=True):
    """把持仓里「待判(UNK)」的代码反解成具体市场，并就地更新 market 字段

    结果落 output/market_map.json（跨运行复用 → 只有新代码才付网络成本）。
    未解出的保持 UNK（等价于原 SKIP 行为），不会静默用错市场。
    返回 {code: market}（本次新解出的）。
    """
    todo = [h for h in holdings if h.get("market") == "UNK"]
    if not todo:
        return {}
    # 熔断（2026-12-08）：每个新代码最多 3 个候选 × 2 次重试 = 6 个 yfinance 请求，
    #   首次遇到大批新代码可能一口气打爆 Yahoo 限流 —— 而 yfinance 同时是美股/日韩/台股的
    #   主行情源，被打限流会**连带毁掉整份报告**。所以：单轮最多探 40 个代码，连续 3 个
    #   代码取不到任何候选行情即停止（下轮重试），余下保持 UNK（= 原 SKIP 行为）。
    MAX_PROBES = 40
    seen, new = set(), {}
    misses = 0
    t0 = time.time()
    for h in todo:
        c = h.get("code")
        if not c or c in seen:
            continue
        if len(seen) >= MAX_PROBES:
            print(f"    ⚠ [市场反解] 本轮已探 {MAX_PROBES} 个代码，余下留到下轮（防限流）")
            break
        seen.add(c)
        mk, ev = resolve_market(c, h.get("name", ""), h.get("mv"), h.get("shares"),
                                h.get("period_end"))
        if not ev:
            misses += 1
            if misses >= 3:
                print("    ⚠ [市场反解] 连续 3 个代码无候选行情（疑似 yfinance 限流/不可用），"
                      "本轮停止反解，余下保持跳过（下轮重试）")
                break
            continue
        misses = 0
        if not mk:
            continue
        new[c] = mk
        _MARKET_MAP[c] = {"market": mk, "name": h.get("name", ""), "src": "implied",
                          "dev": round(ev.get(mk, 0.0), 2),
                          "ts": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")}
        if verbose:
            print("    + [市场] %s %s → %s（隐含价偏差 %+.1f%%）"
                  % (c, (h.get("name") or "")[:14], mk, ev.get(mk, 0.0)))
    if new:
        _save_market_map()
        for h in holdings:
            if h.get("code") in new:
                h["market"] = new[h["code"]]
        print("    [市场] 新解出 %d 个代码（耗时 %.1fs），已写 market_map.json"
              % (len(new), time.time() - t0))
    return new


def get_price_df(code, market, allow_snapshot=True):
    """个股日线（主源 → 备源，均失败再退腾讯快照兜底）：
    - US:    yfinance（6mo，含当天实时）→ akshare 新浪（全历史）
    - JP/KR: yfinance（.T/.KS）→ 东财 push2his（176/177）
    - HK/CN: akshare 新浪（stock_hk_daily / stock_zh_a_daily）
    返回 DataFrame(date, close)；快照模式返回的只有最近两日。
    """
    if code in _CACHE:
        return _CACHE[code]

    if market == "US":
        # 美股：yfinance 主（含当天实时）→ 新浪日线兜底
        df = fallback_chain([("yf", lambda: _yf_us_daily(code)),
                             ("sina", lambda: _sina_price(code, market))],
                            label=f"美股{code}")
    elif market == "TW":
        # 台股（2026-12-08）：yfinance 优先（.TW 上市 / .TWO 上柜，一次请求覆盖绝大多数票），
        #   东财 secid 178.xxxx 兜底（腾讯/新浪均无台股接口）。东财在 CI 常被 IP 限流
        #   （历史实测 11 成功 / 35 失败），放最后可避免每只票先白等几轮；
        #   真有漏网时再走东财，且受源级熔断约束。
        df = fallback_chain([("yf", lambda: _yf_jpkr(code, market)),
                             ("em", lambda: _em_tw(code))],
                            label=f"台股{code}")
    elif market in ("JP", "KR"):
        # 日韩股：yfinance 首选（云端稳定 .T/.KS）→ 东财备源 → 腾讯快照兜底
        df = fallback_chain([("yf", lambda: _yf_jpkr(code, market)),
                             ("em", lambda: _em_jpkr(code, market))],
                            label=f"日韩{code}")
    else:
        df = fallback_chain([("sina", lambda: _sina_price(code, market))], label=f"行情{code}")
    if df is not None and len(df) > 0:
        df = df.rename(columns={"close": "close"})
        df = df[["date", "close"]].copy()
        df["date"] = pd.to_datetime(df["date"])
        df = df.sort_values("date").drop_duplicates("date")
        # 缺口补齐（2026-09-24）：只对「以 yfinance 为主源」的市场（US/JP/KR）
        #   US:    新浪 → 腾讯（日线，权威后缀）→ 东财（105/106/107）
        #   JP/KR: 东财 → 腾讯快照（注意：新浪源不覆盖日韩，不能放进这条链）
        if market == "US":
            _fx = [("新浪", lambda: _sina_series(code, "US")),
                   ("腾讯", lambda: _tencent_series(code, "US")),
                   ("东财", lambda: _em_us_stock_series(code))]
        elif market in ("JP", "KR"):
            _fx = [("东财", lambda: _em_jpkr(code, market)),
                   ("腾讯", lambda: _tencent_series(code, market))]
        elif market == "TW":
            _fx = [("东财", lambda: _em_jpkr(code, "TW"))]   # 腾讯/新浪无台股接口
        else:
            _fx = None
        if _fx:
            df, _ = _repair_missing_days(df, market, code, _fx)
        _CACHE[code] = df
        return df

    # 主源失败 → 腾讯快照兜底（仅当日预测用）
    if allow_snapshot:
        snap = _tencent_jpkr_snapshot(code, market) if market in ("JP", "KR") \
            else _tencent_snapshot_df(code, market)
        if snap is not None and len(snap) > 0:
            print(f"    [{code}] 主源失败，使用腾讯快照兜底（仅当日）")
            _CACHE[code] = snap
            return snap

    if market == "CN":
        print(f"    ⚠ [CN 取价失败] {code} —— 若该标的其实在台/日/韩上市，"
              f"可在 output/market_map.json 手工指定 market")
    _CACHE[code] = None
    return None

# ============ 汇率（中行牌价主 → 东财 push2his 备 → yfinance 兜底）============

def _boc_fx():
    """中行牌价（portfolio 生产验证）：美元列 ÷100 = USD/CNY，每日更新，1994 至今"""
    def _fetch():
        df = _ak_call(ak.currency_boc_safe)
        df = df[["日期", "美元"]].dropna()
        df = df.rename(columns={"日期": "date", "美元": "usd"})
        df["date"] = pd.to_datetime(df["date"])
        df["close"] = df["usd"] / 100.0
        return df[["date", "close"]]

    return _retry_call(_fetch, label="中行牌价", verbose=True)

def _em_fx():
    """东财 push2his USDCNH（备，需 HTTP/2）"""
    if not _HAS_CFFI:
        return None

    def _fetch():
        url = "https://push2his.eastmoney.com/api/qt/stock/kline/get"
        params = {
            "secid": "133.USDCNH", "fields1": "f1,f2,f3,f4,f5,f6",
            "fields2": "f51,f52,f53,f54,f55,f56,f57",
            "klt": "101", "fqt": "1", "beg": "20240101", "end": "20500101",
        }
        r = cffi_requests.get(url, params=params, timeout=20)
        data = r.json()
        kl = (data.get("data") or {}).get("klines") or []
        rows = []
        for line in kl:
            parts = line.split(",")
            rows.append({"date": parts[0], "close": float(parts[2])})
        return pd.DataFrame(rows)

    return _retry_call(_fetch, label="东财USDCNH", verbose=True)

def _yf_fx():
    """yfinance USDCNH=X（兜底，GitHub Actions 云端 IP 较干净）"""
    if not _HAS_YF:
        return None

    def _fetch():
        t = yf.Ticker("USDCNH=X")
        hist = t.history(start="2025-06-01", end="2026-12-31", auto_adjust=False)
        if hist is None or len(hist) == 0:
            return None
        df = hist.reset_index()[["Date", "Close"]].rename(
            columns={"Date": "date", "Close": "close"})
        df["date"] = pd.to_datetime(df["date"])
        return df

    return _retry_call(_fetch, label="yfinance USDCNH", attempts=2, wait=2.0, verbose=True)

def get_usdcnh():
    """USD/CNH 日线：中行牌价主 → 东财 push2his 备 → yfinance 兜底"""
    if "__FX__" in _CACHE:
        return _CACHE["__FX__"]

    df = fallback_chain([("中行牌价", _boc_fx),
                         ("东财USDCNH", _em_fx),
                         ("yfinance", _yf_fx)], label="汇率")
    if df is None or len(df) == 0:
        _CACHE["__FX__"] = None
        print("    !! 汇率源全部不可用，本次预测不含汇率因子")
        return None
    df["date"] = pd.to_datetime(df["date"])
    df = df[["date", "close"]].sort_values("date").drop_duplicates("date")
    _CACHE["__FX__"] = df
    print(f"    汇率源: {len(df)} 行, 最新 {df['date'].max().date()} {df['close'].iloc[-1]:.4f}")
    return df

# ============ 指数 ============

def _yf_history(tk, period="6mo", auto_adjust=True):
    """yfinance history() 统一入口（2026-09-24）。

    keepna=True 是关键：Yahoo 偶发返回「整行空值」的日K（实例 2026-09-22 的 ^NDX / ASML），
    yfinance 默认 keepna=False 会把这类行**静默丢弃** → 序列出现交易日缺口 →
    下游「相邻两行 = 相邻交易日」的假设失效（事故：NDX 显示 -0.04%，实为 -0.85%；
    ASML 算出 +1.95%，实为 -0.19%，方向都反了）。
    保留空行后交由 _repair_missing_days 补齐 / 置 NaN。

    兼容处理：若 yfinance 版本过老不认识 keepna 参数 → 自动降级（不阻断主流程）。
    """
    try:
        return tk.history(period=period, auto_adjust=auto_adjust, keepna=True)
    except TypeError:
        return tk.history(period=period, auto_adjust=auto_adjust)


def _yf_index(symbol):
    """美股指数（yfinance，首选，2026-08-22 起）：
    与美股个股同源同步（新浪清晨滞后一天 → 背离误判，已修复）
    symbol: '.NDX'→'^NDX'、'.INX'→'^GSPC'；period='6mo' 足够 β 回归（~130 交易日）

    ⚠️ keepna=True（2026-09-24 起，关键）：Yahoo 偶发返回「整行空值」的日K（实例：
    2026-09-22 的 ^NDX / ASML 全 None）。yfinance 默认 keepna=False 会把这类行
    **静默丢弃** → 序列出现交易日缺口 → 下游「相邻两行=相邻交易日」的假设失效
    （事故：NDX 显示 -0.04%，实为 -0.85%）。保留空行后由 _repair_missing_days 补齐。"""
    if not _HAS_YF:
        return None
    ysym = {"^NDX": "^NDX", ".NDX": "^NDX", ".INX": "^GSPC", "^GSPC": "^GSPC"}.get(symbol, symbol)

    def _fetch():
        tk = yf.Ticker(ysym)
        hist = _yf_history(tk, auto_adjust=True)
        if hist is None or hist.empty:
            return None
        return pd.DataFrame({
            "date": pd.to_datetime(hist.index.tz_localize(None).date),
            "close": hist["Close"].values,
        })

    return _retry_call(_fetch, attempts=2, wait=1.5, label=f"yf指数 {symbol}", verbose=True)

def get_index(symbol):
    """美股指数（yfinance 首选 → 新浪兜底）
    2026-08-22 修复：新浪清晨滞后一天导致 NDX 与个股不同步 → 背离误判"""
    key = f"__IDX_{symbol}__"
    if key in _CACHE:
        return _CACHE[key]

    df = fallback_chain([("yf", lambda: _yf_index(symbol)),
                         ("sina", lambda: _ak_call(ak.index_us_stock_sina, symbol=symbol))],
                        label=f"指数 {symbol}")
    if df is None or len(df) == 0:
        _CACHE[key] = None
        return None
    df["date"] = pd.to_datetime(df["date"])
    df = df[["date", "close"]].sort_values("date").drop_duplicates("date")
    # 缺口补齐（2026-09-24）：新浪 → 腾讯 → 东财
    # 顺序依据（云端实测）：新浪补缺口 22/22 成功；腾讯日线实测 20/20 命中（可补历史缺口）；
    #   东财 push2his 仅 11/46（runner IP 被限流），每次失败带重试+休眠，是最慢的一环 → 放最后。
    #   三者补的都是同一交易日的真实收盘，顺序不影响结果。
    df, _ = _repair_missing_days(df, "US", f"指数 {symbol}", [
        ("新浪", lambda: _sina_series(symbol, "US")),
        ("腾讯", lambda: _tencent_series(symbol, "US", symbol=symbol)),
        ("东财", lambda: _em_index_series(symbol)),
    ])
    _CACHE[key] = df
    return df

def get_hs_index():
    """恒生指数（新浪港股）"""
    if "__HSI__" in _CACHE:
        return _CACHE["__HSI__"]

    def _fetch():
        return _ak_call(ak.stock_hk_index_daily_sina, symbol="HSI")

    df = _retry_call(_fetch, label="HSI", verbose=True)
    if df is None or len(df) == 0:
        _CACHE["__HSI__"] = None
        return None
    df["date"] = pd.to_datetime(df["date"])
    df = df[["date", "close"]].sort_values("date").drop_duplicates("date")
    _CACHE["__HSI__"] = df
    return df

# ============ 价格序列缺口检测与补齐（2026-09-24）============
# 背景：Yahoo 偶发返回「整行空值」的日K（实例：2026-09-22 的 ^NDX / ASML 全 None），
#   yfinance 默认 keepna=False 会**静默丢弃**该行 → 序列出现交易日缺口 →
#   任何「相邻两行 = 相邻交易日」的假设（close[-1]/close[-2]、pct_change）都会
#   把多日累计当单日。事故：NDX 显示 -0.04%（实为 -0.85%）；ASML 算出 +1.95%（实为 -0.19%，方向都反了）。
# 处置：① yfinance 全部改 keepna=True（空行不再无声消失）
#   ② 本模块用市场交易日历检测缺口 → 按 东财 → 新浪 → 腾讯快照 顺序补齐
#   ③ 补到的记 repaired；全都取不到 → 记 unresolved，上层跳过该标的当日预测并告警

DATA_QUALITY = {"found": [], "repaired": [], "unresolved": [], "from_cache": []}

# 只对「最近 N 个自然日」内的缺口做联网补齐（足够当日预测+页面展示，避免历史长尾拖慢）
GAP_WINDOW_DAYS = 35
# 单标的近期缺口上限：超过视为「日历不匹配 / 长期停牌」，不做占位，仅告警
GAP_MAX_PER_SYMBOL = 12
# 需要做缺口补齐的市场：以 yfinance 为主源的市场（HK/CN 主源是新浪，历史完整，不动）
# 2026-12-11：加 TW —— 台股同样以 yfinance 为主源，Yahoo 偶发返回「最后一根 K 线整行空值」
#   （台湾 13:30 收盘，06:00 跑批时当日数据有时尚未落定）。原先 TW 不在名单里 →
#   NaN 收盘价既不补齐、也不告警，`asof_ret` 直接返回 NaN，4 只台股被静默剔除
#   （实测 2026-12-11 那次：021662 的 contributors 只有 7 只，台股 4 只全丢）。
REPAIR_MARKETS = {"US", "JP", "KR", "TW"}

# ---- 缺口补齐结果持久化缓存（2026-09-25）----
# 历史交易日的收盘价**不可变** → 补一次即可永久复用。
# 动机：Yahoo 的整行空值（如 2026-09-22 共 22 个标的同时中招）若不落盘，每次运行都会
#   重新向 新浪/腾讯/东财 请求同一批历史值（GAP_WINDOW_DAYS=35 → 约 35 天反复重补；
#   实测 data_quality 连续多次都是 found=26 / repaired=22，补的标的清单完全一致）。
#   落盘后，第二次起降为 **0 请求**；同时避免「35 天窗口过后 NaN 永久留在序列里」。
GAP_CACHE_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..",
                              "output", ".gap_repair_cache.json")
GAP_CACHE_MAX_ENTRIES = 8000  # 上限保护（缺口罕见，正常远低于此）


def _load_gap_cache():
    try:
        if os.path.exists(GAP_CACHE_PATH):
            with open(GAP_CACHE_PATH, encoding="utf-8") as f:
                d = json.load(f)
            return d if isinstance(d, dict) else {}
    except Exception:
        pass
    return {}


def _save_gap_cache(data):
    try:
        os.makedirs(os.path.dirname(GAP_CACHE_PATH), exist_ok=True)
        with open(GAP_CACHE_PATH, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
    except Exception:
        pass


# 用「容器 + dirty 标记」避免函数内 global 赋值
_GAP_CACHE = {"data": _load_gap_cache(), "dirty": False}


def gap_cache_get(key, dt):
    """取某标的某交易日的历史收盘（命中返回 float，未命中 None）"""
    v = _GAP_CACHE["data"].get("%s|%s" % (key, dt))
    try:
        return float(v) if v is not None else None
    except Exception:
        return None


def gap_cache_put(key, dt, val):
    """写入缓存。只应由补齐流程调用——写入值是真实日线源给出的**已结算**交易日收盘"""
    try:
        _GAP_CACHE["data"]["%s|%s" % (key, dt)] = float(val)
        _GAP_CACHE["dirty"] = True
    except Exception:
        pass


def gap_cache_stats():
    return {"entries": len(_GAP_CACHE["data"]), "dirty": bool(_GAP_CACHE["dirty"])}


def gap_cache_flush():
    """落盘（run_daily 在分析结束后调用一次；失败不影响主流程）。返回落地条目数"""
    data = _GAP_CACHE["data"]
    if not _GAP_CACHE["dirty"]:
        return len(data)
    if len(data) > GAP_CACHE_MAX_ENTRIES:
        # 超限：按日期倒序保留最新的（键格式 'SYMBOL|YYYY-MM-DD'）
        keep = sorted(data.items(), key=lambda kv: str(kv[0]).rsplit("|", 1)[-1], reverse=True)
        data = dict(keep[:GAP_CACHE_MAX_ENTRIES])
        _GAP_CACHE["data"] = data
    _save_gap_cache(data)
    _GAP_CACHE["dirty"] = False
    return len(data)


_TRADING_DAY_CACHE = {}
_MKT_CAL_NAME = {"US": "NYSE", "HK": "XHKG", "CN": "XSHG", "JP": "JPX", "KR": "XKRX",
                 "TW": "XTAI"}   # TW 2026-12-08 新增（pandas_market_calendars 实测可用）

# 源级熔断（2026-09-24）：同一补齐源连续 N 次补不到 → 本次运行不再尝试该源。
# 动机（云端实测）：GitHub runner 上 东财 push2his 仅 11 成功 / 35 失败，每次失败都含
#   2 次重试 + 休眠，把分析步骤从 ~153s 拖到 ~479s。
# 语义安全：熔断只影响「用哪个源补齐缺失交易日」，不改变补齐后的数值口径
#   （都是同一交易日的真实收盘），因此运行结果不变。
_SRC_FAIL_STREAK = {}
_SRC_DISABLED = set()
_SRC_BREAK_AFTER = 3


def _src_usable(name):
    return name not in _SRC_DISABLED


def _src_mark(name, got_something):
    """记录某补齐源本次是否补到了数据；连续失败达阈值则熔断"""
    if got_something:
        _SRC_FAIL_STREAK[name] = 0
        return
    n = _SRC_FAIL_STREAK.get(name, 0) + 1
    _SRC_FAIL_STREAK[name] = n
    if n >= _SRC_BREAK_AFTER and name not in _SRC_DISABLED:
        _SRC_DISABLED.add(name)
        print(f"    ⚠ [熔断] 补齐源「{name}」连续 {n} 次未补到 → 本次运行不再尝试该源")


def trading_day_set(market, lookback_days=800):
    """某市场近 N 天的交易日集合 set[datetime.date]；不支持的市场返回 None（调用方据此跳过检查）

    2026-09-26：默认 420 → 800。420 的覆盖起点 ≈ 回测起点（2025-08-01）之后，
    导致 basket_returns 首日被 market_open_mask 误判「休市」→ 全部成分收益被误置 0
    （已实测复现：2025-08-01 not in set）。800 保证完整覆盖回测区间，成本可忽略。
    """
    key = (market, lookback_days)
    if key in _TRADING_DAY_CACHE:
        return _TRADING_DAY_CACHE[key]
    name = _MKT_CAL_NAME.get(market)
    out = None
    if name:
        try:
            import pandas_market_calendars as mcal
            cal = mcal.get_calendar(name)
            end = datetime.date.today() + datetime.timedelta(days=1)
            start = end - datetime.timedelta(days=lookback_days)
            days = cal.valid_days(start_date=str(start), end_date=str(end))
            out = {pd.Timestamp(d).date() for d in days}
        except Exception as e:
            print(f"    ⚠ [缺口检测] 日历 {name} 不可用: {repr(e)[:80]}")
    _TRADING_DAY_CACHE[key] = out
    return out


def is_market_open(market, date):
    """某市场在某日是否开市：True / False；日历不可用（不支持的市场）→ None（调用方不做休市判定）

    2026-09-26 休市修正用。背景：asof_ret 的语义是「取 ≤ D 的最近交易日收益」，
    对休市日（实例 2026-09-25 中秋 A股休市）会**静默返回前一日收益**，把旧值当当日值
    （实测：600183 在 9/25 返回 −4.3396%，实为 9/24 的收益；中行牌价同样返回 9/24 的 +0.031%）。
    预测路径据此把休市日的成分收益按 0 计（价格确实没变），而不是沿用旧值。
    """
    d = pd.Timestamp(date).date()
    key = ("mktopen", market, d)
    if key in _TRADING_DAY_CACHE:
        return _TRADING_DAY_CACHE[key]
    s = trading_day_set(market)
    r = None if s is None else (d in s)
    _TRADING_DAY_CACHE[key] = r
    return r


def market_open_mask(market, dates):
    """一批日期中该市场是否开市 → list[bool]；日历不可用 → None（调用方跳过休市修正）

    供向量化路径一次判定整列（如 basket_returns 的某标的整段收益序列）。
    """
    s = trading_day_set(market)
    if s is None:
        return None
    return [pd.Timestamp(x).date() in s for x in dates]

def _em_kline_series(secid, lmt=45):
    """东财 push2his 日线 → {date: close}（需 curl_cffi；境内源不可走代理）"""
    def _fetch():
        url = "https://push2his.eastmoney.com/api/qt/stock/kline/get"
        params = {"secid": secid, "fields1": "f1,f2,f3,f4,f5,f6",
                  "fields2": "f51,f52,f53,f54,f55,f56,f57,f58,f59,f60,f61",
                  "klt": "101", "fqt": "1", "end": "20500101", "lmt": str(lmt)}
        if _HAS_CFFI:
            r = cffi_requests.get(url, params=params, headers=HEADERS_EM,
                                  impersonate="chrome", timeout=20)
        else:
            r = requests_mod.get(url, params=params, headers=HEADERS_EM, timeout=20)
        data = (r.json() or {}).get("data") or {}
        out = {}
        for line in (data.get("klines") or []):
            p = line.split(",")
            try:
                out[pd.Timestamp(p[0]).date()] = float(p[2])
            except Exception:
                continue
        return out or None

    return _retry_call(_fetch, attempts=2, wait=1.0, label="东财补缺口", verbose=False)


def _em_us_stock_series(code, lmt=45):
    """美股个股东财日线：市场号 105=NASDAQ / 106=NYSE / 107=AMEX，依次尝试"""
    if not _src_usable("东财"):
        return None
    for mkt in (105, 106, 107):
        s = _em_kline_series(f"{mkt}.{code}", lmt=lmt)
        if s:
            return s
    return None


# ⚠️ 地雷：东财 100.NDX = 纳斯达克**综合**指数；纳指100 必须用 100.NDX100
_EM_INDEX_SECID = {".NDX": "100.NDX100", "^NDX": "100.NDX100",
                   ".INX": "100.SPX", "^GSPC": "100.SPX",
                   ".DJI": "100.DJIA", "^DJI": "100.DJIA"}


def _em_index_series(symbol, lmt=45):
    secid = _EM_INDEX_SECID.get(symbol)
    return _em_kline_series(secid, lmt=lmt) if secid else None


def _sina_series(code, market):
    """新浪日线 → {date: close}（美股/指数为全历史，是缺口补齐的主力兜底）"""
    def _fetch():
        if code.startswith(".") or code.startswith("^"):
            df = _ak_call(ak.index_us_stock_sina, symbol=code)
        else:
            df = _sina_price(code, market)
        if df is None or len(df) == 0:
            return None
        cols = {str(c).lower(): c for c in df.columns}
        dc, cc = cols.get("date"), cols.get("close")
        if not dc or not cc:
            return None
        dd = pd.to_datetime(df[dc], errors="coerce")
        out = {}
        for t, v in zip(dd, df[cc]):
            if pd.isna(t) or pd.isna(v):
                continue
            try:
                out[pd.Timestamp(t).date()] = float(v)
            except Exception:
                continue
        return out or None

    return _retry_call(_fetch, attempts=2, wait=1.0, label="新浪补缺口", verbose=False)


_TX_INDEX_CODE = {".NDX": "usNDX", "^NDX": "usNDX", ".INX": "usINX", "^GSPC": "usINX"}
# 腾讯美股日线（2026-09-24 新增）
# ⚠️ 关键坑：美股个股**必须带交易所后缀**，否则腾讯只返回 1~2 条废数据（看似成功、实则无用）。
#   后缀不能猜——实测 usCIEN 正确码是 CIEN.N（NYSE），若猜成 .OQ，返回的是混入 2014 年
#   数据的错误序列，会静默写入错误收盘。**权威做法：先取快照 [2] 字段（如 'CIEN.N'）再请求日线**。
TX_KLINE_URL = "https://web.ifzq.gtimg.cn/appstock/app/usfqkline/get"
TX_KLINE_MIN_ROWS = 5   # 少于该条数视为无有效日线


def _tx_snapshot_fields(q):
    """腾讯快照原始字段（[2]=权威代码含后缀、[3]=最新价、[4]=昨收、[32]=涨跌幅%）"""
    def _fetch():
        r = requests_mod.get(TX_URL + q, headers=HEADERS_TX, timeout=15)
        r.encoding = "gbk"
        txt = (r.text or "").strip()
        if "=" not in txt:
            return None
        parts = txt.split("=", 1)[1].strip().strip('"').split("~")
        return parts if len(parts) >= 33 else None

    return _retry_call(_fetch, attempts=2, wait=1.0, label="腾讯快照", verbose=False)


def _tx_kline_fetch(q, lmt=60):
    """腾讯日线接口（web.ifzq.gtimg.cn）→ {date: close}；条数不足返回 None"""
    def _fetch():
        r = requests_mod.get(TX_KLINE_URL, params={"param": f"{q},day,,,{lmt},qfq"},
                             headers=HEADERS_TX, timeout=15)
        j = json.loads((r.text or "").strip())
        node = (j.get("data") or {}).get(q) or {}
        arr = None
        for k in ("qfqday", "day", "hfqday"):
            if isinstance(node.get(k), list) and node[k]:
                arr = node[k]
                break
        if not arr or len(arr) < TX_KLINE_MIN_ROWS:
            return None
        out = {}
        for row in arr:
            try:
                # 行格式: [日期, 开, 收, 高, 低, 量, ...] → [0]=日期 [2]=收盘
                out[pd.Timestamp(row[0]).date()] = float(row[2])
            except Exception:
                continue
        return out or None

    return _retry_call(_fetch, attempts=1, wait=0.5, label="腾讯补缺口", verbose=False)


def _tencent_kline_series(code, market, symbol=None):
    """腾讯日线补齐（可补历史缺口，含缺口日）

    先取快照 [2] 拿**权威代码**（含交易所后缀，如 ASML.OQ / CIEN.N）再请求日线；
    指数直接用 usNDX（无需后缀）。后缀绝不猜测——猜错会静默写入错误标的的收盘。
    """
    if market != "US":
        return None
    idx_q = _TX_INDEX_CODE.get(symbol or "")
    if idx_q:
        return _tx_kline_fetch(idx_q)
    parts = _tx_snapshot_fields("us" + code)
    if not parts:
        return None
    raw = (parts[2] or "").strip()
    if not raw or "." not in raw:
        return None
    return _tx_kline_fetch("us" + raw)


def _tencent_series(code, market, symbol=None):
    """腾讯：日线（可补历史缺口）→ 快照（仅能补最近一日，作最后兜底）

    覆盖范围（实测）：美股个股/指数可补任意历史缺口；日韩只能用快照补最近一日。
    ⚠️ 新浪源不覆盖日韩（_sina_price 仅 US/HK/CN），日韩的补齐链必须用 东财/腾讯。
    """
    s = _tencent_kline_series(code, market, symbol=symbol)
    if s:
        return s

    if market in ("JP", "KR"):
        snap = _tencent_jpkr_snapshot(code, market)
        if snap is None or len(snap) == 0:
            return None
        out = {}
        for _, row in snap.iterrows():
            try:
                v = float(row["close"])
                if v > 0:
                    out[pd.Timestamp(row["date"]).date()] = v
            except Exception:
                continue
        return out or None

    q = _TX_INDEX_CODE.get(symbol or "") or (("us" + code) if market == "US" else None)
    if not q:
        return None

    def _fetch():
        r = requests_mod.get(TX_URL + q, headers=HEADERS_TX, timeout=15)
        r.encoding = "gbk"
        txt = (r.text or "").strip()
        if "=" not in txt:
            return None
        parts = txt.split("=", 1)[1].strip().strip('"').split("~")
        if len(parts) < 33:
            return None
        cur, prev = float(parts[3]), float(parts[4])
        m = re.search(r"(20\d{2}-\d{2}-\d{2})", txt)
        if not m:
            return None
        d1 = pd.Timestamp(m.group(1)).date()
        out = {d1: cur}
        cal = trading_day_set(market)
        if cal:
            prevs = sorted(x for x in cal if x < d1)
            if prevs:
                out[prevs[-1]] = prev
        return out or None

    return _retry_call(_fetch, attempts=2, wait=1.0, label="腾讯补缺口", verbose=False)


def _repair_missing_days(df, market, key, fetchers):
    """检测并补齐价格序列的交易日缺口。

    参数：
      df       DataFrame(date, close)
      market   US/JP/KR（其它市场直接原样返回）
      key      记录用标识（如 'ASML' / '指数 .NDX'）
      fetchers [(源名, callable() -> {date: close} | None), ...] 按序补齐
    返回 (df, unresolved_dates)：最近窗口内每个交易日都有一行；
      补不到的以 close=NaN **占位** —— 让下游拿到 NaN，而不是伪造的两日累计。
    """
    if df is None or len(df) == 0 or market not in REPAIR_MARKETS:
        return df, []
    cal = trading_day_set(market)
    if not cal:
        return df, []

    d = df.copy()
    d["date"] = pd.to_datetime(d["date"]).dt.normalize()
    d = d.drop_duplicates("date", keep="last").sort_values("date")
    dmin, dmax = d["date"].min().date(), d["date"].max().date()
    have = set(d["date"].dt.date)

    win_start = datetime.date.today() - datetime.timedelta(days=GAP_WINDOW_DAYS)
    # ⚠️ 必须与序列自身起点 dmin 求交：序列覆盖范围之外的日期不算缺口
    # （否则"新上市/序列较短"的标的会被误判为大量缺口）
    win_lo = max(win_start, dmin)
    need = sorted({x for x in cal if win_lo <= x <= dmax and x not in have}
                  | set(d.loc[d["close"].isna(), "date"].dt.date))
    if not need:
        hist_missing = sorted(x for x in cal if dmin <= x <= dmax and x not in have)
        if hist_missing:
            for x in hist_missing:
                DATA_QUALITY["found"].append({"symbol": key, "date": str(x), "scope": "history"})
            print(f"    ⚠ [缺口] {key} 历史区间缺 {len(hist_missing)} 个交易日（超出补齐窗口，仅记录）")
        return d.reset_index(drop=True), []

    for x in need:
        DATA_QUALITY["found"].append({"symbol": key, "date": str(x), "scope": "recent"})

    if len(need) > GAP_MAX_PER_SYMBOL:
        print(f"    ⚠ [缺口] {key} 近期缺 {len(need)} 天（>{GAP_MAX_PER_SYMBOL}）"
              f"→ 疑日历不匹配/长期停牌，不占位也不补齐，仅登记告警")
        for x in need:
            DATA_QUALITY["unresolved"].append({"symbol": key, "date": str(x), "scope": "capped"})
        return d.reset_index(drop=True), need

    # ---- ① 先套持久化缓存（历史交易日的收盘价不可变 → 0 网络请求）----
    got = {}
    _new_got = set()
    for x in need:
        v = gap_cache_get(key, x)
        if v is not None and v > 0:
            got[x] = v
            DATA_QUALITY["from_cache"].append({"symbol": key, "date": str(x), "src": "cache"})

    # ---- ② 未命中的才走备用源（同一个源只请求一次，批量补多天；已熔断的源直接跳过）----
    for name, fn in fetchers:
        still = [x for x in need if x not in got]
        if not still:
            break
        if not _src_usable(name):
            continue
        try:
            series = fn()
        except Exception as e:
            print(f"    ✗ [缺口补齐 {key}/{name}] {repr(e)[:70]}")
            _src_mark(name, False)
            continue
        # 2026-11-03 修复：日韩的 _em_jpkr 返回的是 DataFrame（不是 {date: close} 字典），
        # 原代码直接 `if not series:` 对 DataFrame 做布尔判断 → ValueError
        # 「The truth value of a DataFrame is ambiguous」→ 含韩股的基金整只分析失败。
        # 今日（11-03 08:02）因 yfinance 韩股少 1 天触发补齐路径才暴露。
        if isinstance(series, pd.DataFrame):
            if len(series) == 0:
                _src_mark(name, False)
                continue
            try:
                _s = series[["date", "close"]].copy()
                _s["date"] = pd.to_datetime(_s["date"]).dt.normalize().dt.date
                series = dict(zip(_s["date"], _s["close"]))
            except Exception as e:
                print(f"    ✗ [缺口补齐 {key}/{name}] 返回值无法归一化为 {{date: close}}: {repr(e)[:60]}")
                _src_mark(name, False)
                continue
        if not series:
            _src_mark(name, False)
            continue
        before = len(got)
        for x in still:
            v = series.get(x)
            if v is not None and pd.notna(v) and float(v) > 0:
                got[x] = float(v)
                _new_got.add(x)
        _src_mark(name, len(got) > before)
        if len(got) > before:
            print(f"    ✓ [缺口补齐 {key}/{name}] 补到 {len([x for x in need if x in got])}/{len(need)} 天")

    # ---- ③ 回填（缓存命中 + 本次新补），并把新补值落盘复用 ----
    if got:
        d = d[~d["date"].dt.date.isin(set(got))]
        add = pd.DataFrame({"date": pd.to_datetime(sorted(got)), "close": [got[x] for x in sorted(got)]})
        d = pd.concat([d, add], ignore_index=True)
        for x in sorted(got):
            if x in _new_got:
                DATA_QUALITY["repaired"].append({"symbol": key, "date": str(x)})
                gap_cache_put(key, x, got[x])  # 历史收盘不可变 → 永久复用

    unresolved = [x for x in need if x not in got]
    # 2026-12-11：台股「目标日那根 K 线为空」通常是 Yahoo 当日数据还没落定，不是数据错。
    #   若登记为 unresolved，缺口门控（analysis: unresolved_gaps）会让**整只基金**当天不出预测 ——
    #   为了 4 个成分丢掉整只基金，代价过大。故 TW 的「末行空缺」走 stale（仅展示层标注），
    #   历史中间缺日仍按 unresolved 处理（真缺口，照旧补齐/告警）。
    if unresolved and market == "TW":
        _st = [x for x in unresolved if x >= dmax]
        if _st:
            for x in _st:
                DATA_QUALITY.setdefault("stale", []).append({"symbol": key, "date": str(x)})
            print(f"    ⚠ [数据未到] {key} 目标日 {[str(x) for x in _st]} 收盘价缺失"
                  f"（台股当日数据未落定）→ 该成分本日不计入预测")
            unresolved = [x for x in unresolved if x not in _st]
    if unresolved:
        have_now = set(d["date"].dt.date)
        ph = [x for x in unresolved if x not in have_now]
        if ph:
            d = pd.concat([d, pd.DataFrame({"date": pd.to_datetime(ph),
                                            "close": [float("nan")] * len(ph)})], ignore_index=True)
        for x in unresolved:
            DATA_QUALITY["unresolved"].append({"symbol": key, "date": str(x)})
        print(f"    ⚠ [缺口] {key} 未补齐 {len(unresolved)} 天：{[str(x) for x in unresolved]}"
              f" → 该因子当日不可用（上层将跳过相关预测）")

    d = d[["date", "close"]].sort_values("date").drop_duplicates("date", keep="last").reset_index(drop=True)
    return d, unresolved


def unresolved_gaps(symbols=None, since=None):
    """未修复缺口查询（供 analysis 决定是否跳过当日预测）"""
    out = []
    for g in DATA_QUALITY["unresolved"]:
        if symbols and g["symbol"] not in symbols:
            continue
        if since:
            try:
                if pd.Timestamp(g["date"]).date() < pd.Timestamp(since).date():
                    continue
            except Exception:
                pass
        out.append(g)
    return out


def index_quote(symbol):
    """指数「当日点位 + 当日涨跌幅%」——**直接取行情接口自带的涨跌幅**，
    不再用日线序列最后两根相减（序列可能因 Yahoo 空行出现缺口 → 会把多日累计当单日，
    事故：NDX 显示 -0.04%，实为 -0.85%）。
    源优先级：腾讯快照（自带涨跌幅%）→ 东财 → 新浪。返回 {date, close, pct, src} 或 None。
    """
    q = _TX_INDEX_CODE.get(symbol)
    if q:
        def _tx():
            r = requests_mod.get(TX_URL + q, headers=HEADERS_TX, timeout=15)
            r.encoding = "gbk"
            txt = (r.text or "").strip()
            if "=" not in txt:
                return None
            parts = txt.split("=", 1)[1].strip().strip('"').split("~")
            if len(parts) < 33:
                return None
            cur, pctv = float(parts[3]), float(parts[32])
            m = re.search(r"(20\d{2}-\d{2}-\d{2})", txt)
            return {"date": m.group(1) if m else "", "close": cur, "pct": pctv, "src": "腾讯"}

        out = _retry_call(_tx, attempts=2, wait=1.0, label="指数行情", verbose=False)
        if out and out.get("close"):
            return out

    for name, fn in (("新浪", lambda: _sina_series(symbol, "US")),
                     ("东财", lambda: _em_index_series(symbol))):
        if not _src_usable(name):
            continue
        try:
            s = fn()
        except Exception as e:
            print(f"    ✗ [指数行情 {symbol}/{name}] {repr(e)[:70]}")
            continue
        if not s or len(s) < 2:
            continue
        ds = sorted(s)
        d1, d2 = ds[-1], ds[-2]
        # 相邻交易日校验：d2 必须是 d1 的前一个交易日，否则说明有缺口 → 不用（防多日累计当单日）
        cal = trading_day_set("US")
        if cal:
            prevs = sorted(x for x in cal if x < d1)
            if not prevs or prevs[-1] != d2:
                continue
        if not (s[d2] and s[d2] > 0):
            continue
        return {"date": str(d1), "close": float(s[d1]),
                "pct": (float(s[d1]) / float(s[d2]) - 1) * 100, "src": name}

    # 最后兜底：用「已补齐」的日线序列相减，但**必须通过相邻交易日校验**
    df = get_index(symbol)
    if df is not None and len(df) >= 2:
        d1 = pd.Timestamp(df["date"].iloc[-1])
        d2 = pd.Timestamp(df["date"].iloc[-2])
        lc, pc = float(df["close"].iloc[-1]), float(df["close"].iloc[-2])
        cal = trading_day_set("US")
        ok_adj = True
        if cal:
            prevs = sorted(x for x in cal if x < d1.date())
            ok_adj = bool(prevs) and prevs[-1] == d2.date()
        if ok_adj and pd.notna(lc) and pd.notna(pc) and pc > 0:
            return {"date": str(d1.date()), "close": lc, "pct": (lc / pc - 1) * 100, "src": "yf(已校验)"}
        print(f"    ⚠ [指数行情 {symbol}] 日线最后两根非相邻交易日（{d2.date()} → {d1.date()}）→ 不出涨跌幅")
    return None


def data_quality_summary():
    """报告用：缺口统计 + 明细（各最多列 20 条）"""
    def _dedup(lst):
        seen, out = set(), []
        for g in lst:
            k = (g.get("symbol"), g.get("date"))
            if k in seen:
                continue
            seen.add(k)
            out.append(g)
        return out

    found, repaired, unresolved = (_dedup(DATA_QUALITY["found"]),
                                   _dedup(DATA_QUALITY["repaired"]),
                                   _dedup(DATA_QUALITY["unresolved"]))
    from_cache = _dedup(DATA_QUALITY.get("from_cache") or [])
    return {
        "counts": {"found": len(found), "repaired": len(repaired),
                   "from_cache": len(from_cache), "unresolved": len(unresolved)},
        "repaired": repaired[:20],
        "unresolved": unresolved[:20],
        "sources_disabled": sorted(_SRC_DISABLED),
        "gap_cache_entries": len(_GAP_CACHE["data"]),
    }


# ============ 收益对齐 ============

def asof_ret(prices, nav_dates, lag=0):
    """对每个净值日期 D，取美股 '交易日 <= D-lag' 的最新收盘计算当日收益

    2026-09-24 加固（缺口防线）：**不再预先 dropna 掉 NaN 收益行**。
    原因：若序列存在未修复缺口（close=NaN 占位），pct_change 会给出 NaN；
    旧实现把它 drop 后，searchsorted 会静默回退到**更早一个交易日**的收益
    → 返回一个"看起来正常但实际不对应目标日"的值（正是本次 NDX/ASML 事故的模式）。
    现在 NaN 行保留在索引里 → 命中即返回 NaN，上层据此跳过预测，**宁可无数据不给错数据**。
    """
    if prices is None or len(prices) == 0:
        return np.array([np.nan] * len(nav_dates))
    p = prices[["date", "close"]].copy()
    p["date"] = pd.to_datetime(p["date"])
    p = p.drop_duplicates("date", keep="last").sort_values("date")
    p["ret"] = p["close"].pct_change()
    s = p.set_index("date")["ret"].sort_index()
    idx = s.index
    out = []
    for d in nav_dates:
        key = pd.Timestamp(d) - pd.Timedelta(days=lag)
        pos = idx.searchsorted(key, side="right") - 1
        out.append(s.iloc[pos] if pos >= 0 else np.nan)
    return np.array(out)

def latest_ret(prices, asof_date):
    """最新可得收益（≤ asof_date 的最后一个交易日收益），用于前瞻预测"""
    return asof_ret(prices, [pd.Timestamp(asof_date)])[0]

def us_trade_dates(start, end):
    """美股交易日列表（NYSE 日历）"""
    import pandas_market_calendars as mcal
    nyse = mcal.get_calendar("NYSE")
    sched = nyse.schedule(start_date=start, end_date=end)
    return [pd.Timestamp(d).date() for d in sched.index]

def us_last_trade_date():
    """美股最近一个已收盘交易日（美东视角，统一预测基准）
    规则：净值日期 D 对应美股「交易日 ≤ D」最新收盘（lag=0）。
    先检查「美东今天」是否已收盘（UTC 视角：美东收盘=UTC 20:00），
    是则返回今天；否则往前找最近已收盘交易日。
    返回: datetime.date
    """
    import datetime as _dt
    import pandas_market_calendars as mcal
    nyse = mcal.get_calendar("NYSE")
    now_utc = _dt.datetime.now(_dt.timezone.utc)

    # 先看美东今天（UTC 日期，美股收盘于 UTC 20:00 → 当天 UTC 若已过 20:00 即已收盘）
    today = now_utc.date()
    for offset in range(0, 6):  # 0=今天, 1=昨天, ... 覆盖周末
        d = (now_utc - _dt.timedelta(days=offset)).date()
        try:
            sched = nyse.schedule(start_date=str(d), end_date=str(d))
            if len(sched) > 0:
                close_utc = sched.iloc[0]["market_close"]
                if now_utc >= close_utc.to_pydatetime().replace(tzinfo=_dt.timezone.utc):
                    return d
        except Exception:
            continue
    # 兜底：最近一个工作日
    d = now_utc.date()
    while d.weekday() >= 5:
        d -= _dt.timedelta(days=1)
    return d
