#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
513100 纳指ETF 溢价率规则监控
--------------------------------
核心逻辑：按场内价格相对 IOPV（份额参考净值）的溢价率分档，输出买入/减仓信号，
并通过 Telegram Bot 推送。

规则（经 2014-2026 回测确定，仅保留溢价率档位，估值分位条件已剔除）：
    溢价率 <= 2%    加倍低吸
    2% < 溢价率 <= 5%    正常定投
    5% < 溢价率 <= 8%    减半定投
    8% < 溢价率 <= 15%   暂停买入
    溢价率 > 15%     减仓 / 不买

数据源（自动降级）：
    1) 腾讯行情 qt.gtimg.cn        —— 直出 IOPV 与溢价率
    2) 东方财富 push2 stock/get    —— f441=IOPV, f402=折价率
    3) 新浪行情 + 仅价格（溢价率缺失则报错退出，绝不猜测）

环境变量：
    TELEGRAM_BOT_TOKEN  必填
    TELEGRAM_CHAT_ID    必填
    DRY_RUN=1           只打印不推送（本地调试）
"""

import os
import sys
import time
import datetime as dt
from zoneinfo import ZoneInfo

import requests

SYMBOL = "513100"
TENCENT_CODE = "sh513100"
EM_SECID = "1.513100"
BJT = ZoneInfo("Asia/Shanghai")
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/120 Safari/537.36"


def http_get(url, headers=None, timeout=20, retries=3):
    """带重试的 GET，返回文本；全部失败返回 None。"""
    h = {"User-Agent": UA}
    if headers:
        h.update(headers)
    for i in range(retries):
        try:
            r = requests.get(url, headers=h, timeout=timeout)
            if r.status_code == 200 and r.text.strip():
                return r
        except Exception as e:
            print(f"[warn] {url.split('?')[0]} 第{i+1}次请求失败: {type(e).__name__}", file=sys.stderr)
        time.sleep(2 * (i + 1))
    return None


# ---------------------------------------------------------------- 数据源

def fetch_tencent():
    """腾讯行情：字段 3=现价, 30=行情时间, 77=溢价率(%), 78=IOPV, 67/68=一年高/低"""
    r = http_get(f"http://qt.gtimg.cn/q={TENCENT_CODE}")
    if r is None:
        return None
    r.encoding = "gbk"
    try:
        body = r.text.split('"')[1]
    except IndexError:
        return None
    f = body.split("~")
    if len(f) < 82:
        return None
    try:
        price = float(f[3])
        premium = float(f[77])          # 已是百分比数值，正数=溢价
        iopv = float(f[78])
        ts = f[30]
        data_date = dt.datetime.strptime(ts[:8], "%Y%m%d").date()
        high52 = float(f[67]) if f[67] else None
        low52 = float(f[68]) if f[68] else None
        pct_chg = float(f[32]) if f[32] else None
    except (ValueError, IndexError):
        return None
    if price <= 0 or iopv <= 0:
        return None
    # 自校验：溢价率应与 价格/IOPV-1 一致，偏差过大说明字段口径变了
    calc = (price / iopv - 1) * 100
    if abs(calc - premium) > 1.0:
        print(f"[warn] 腾讯溢价率字段与自算值偏差过大: 字段={premium:.2f} 自算={calc:.2f}", file=sys.stderr)
        premium = calc
    return {
        "source": "腾讯行情",
        "price": price,
        "iopv": iopv,
        "premium": premium,
        "pct_chg": pct_chg,
        "data_date": data_date,
        "high52": high52,
        "low52": low52,
    }


def fetch_eastmoney():
    """东财 push2：f441=IOPV实时估值, f402=基金折价率(正=折价，与溢价相反)"""
    hosts = ["push2delay.eastmoney.com", "1.push2.eastmoney.com", "push2.eastmoney.com"]
    fields = "f43,f57,f58,f60,f441,f402,f170,f124"
    for host in hosts:
        url = (f"https://{host}/api/qt/stock/get?secid={EM_SECID}"
               f"&fltt=2&invt=2&ut=bd1d9ddb04089700cf9c27f6f7426281&fields={fields}")
        r = http_get(url, headers={"Referer": "https://quote.eastmoney.com/"}, retries=1)
        if r is None:
            continue
        try:
            d = r.json().get("data") or {}
            price = float(d.get("f43"))
            iopv = float(d.get("f441"))
        except (TypeError, ValueError):
            continue
        if price <= 0 or iopv <= 0:
            continue
        premium = (price / iopv - 1) * 100
        data_date = dt.datetime.now(BJT).date()
        try:
            ts = int(d.get("f124"))
            if ts > 0:
                data_date = dt.datetime.fromtimestamp(ts, BJT).date()
        except (TypeError, ValueError, OSError):
            pass
        try:
            pct_chg = float(d.get("f170"))
        except (TypeError, ValueError):
            pct_chg = None
        return {
            "source": "东方财富",
            "price": price,
            "iopv": iopv,
            "premium": premium,
            "pct_chg": pct_chg,
            "data_date": data_date,
            "high52": None,
            "low52": None,
        }
    return None


def fetch_quote():
    for fn in (fetch_tencent, fetch_eastmoney):
        try:
            q = fn()
        except Exception as e:
            print(f"[warn] {fn.__name__} 异常: {type(e).__name__} {e}", file=sys.stderr)
            q = None
        if q:
            print(f"[info] 数据源={q['source']} 价格={q['price']} IOPV={q['iopv']} 溢价率={q['premium']:.2f}%")
            return q
    return None


# ---------------------------------------------------------------- 规则引擎

LEVELS = [
    # (上限溢价率%, 档位名, 标记, 动作说明)
    (2.0, "加倍低吸", "🟢", "溢价率极低，可加倍买入 / 加大定投"),
    (5.0, "正常定投", "🟢", "溢价率正常，按计划正常买入"),
    (8.0, "减半定投", "🟡", "溢价率偏高，买入额度减半"),
    (15.0, "暂停买入", "🟠", "溢价率过高，暂停买入，不追高"),
    (float("inf"), "减仓", "🔴", "极端溢价，有持仓建议分批减仓"),
]


def judge(premium):
    for cap, name, mark, action in LEVELS:
        if premium <= cap:
            return cap, name, mark, action
    return float("inf"), "减仓", "🔴", "极端溢价，有持仓建议分批减仓"


def build_message(q):
    premium = q["premium"]
    cap, name, mark, action = judge(premium)

    # 档位区间展示
    if cap == 2.0:
        band = "≤ 2%"
    elif cap == 5.0:
        band = "2% ~ 5%"
    elif cap == 8.0:
        band = "5% ~ 8%"
    elif cap == 15.0:
        band = "8% ~ 15%"
    else:
        band = "> 15%"

    # 持仓建议补充
    if name == "减仓":
        detail = ("有持仓：建议分批减仓，例如先减 30%–50%，保留底仓，不要一次性清仓。\n"
                  "无持仓：不买入，等待溢价率回落至 5% 以下再考虑低吸。")
    elif name == "暂停买入":
        detail = ("有持仓：继续持有，不加仓。\n"
                  "无持仓：暂不买入，等溢价率回落到 8% 以下。")
    elif name == "减半定投":
        detail = "有持仓或空仓：买入额度减半，不追高。"
    elif name == "正常定投":
        detail = "按既定计划正常买入。"
    else:
        detail = "溢价率处于低位，是加大投入的窗口。"

    lines = []
    lines.append(f"📊 513100 纳指ETF 每日监控")
    lines.append(f"数据日期：{q['data_date']:%Y-%m-%d}")
    lines.append("")
    lines.append(f"收盘价：{q['price']:.3f}")
    lines.append(f"IOPV：{q['iopv']:.4f}")
    if q.get("pct_chg") is not None:
        lines.append(f"当日涨跌：{q['pct_chg']:+.2f}%")
    lines.append(f"溢价率：{premium:+.2f}%")
    lines.append("")
    lines.append(f"信号：{mark} {name}")
    lines.append(f"触发档位：溢价率 {band}")
    lines.append(f"规则动作：{action}")
    lines.append("")
    lines.append(detail)

    if q.get("high52"):
        dd = (q["price"] / q["high52"] - 1) * 100
        lines.append("")
        lines.append(f"参考：距一年高点 {q['high52']:.3f} 回撤 {dd:.1f}%")

    lines.append("")
    lines.append("档位规则：≤2% 加倍低吸 | 2-5% 正常 | 5-8% 减半 | 8-15% 暂停 | >15% 减仓")
    lines.append(f"数据源：{q['source']}")
    return "\n".join(lines), name


# ---------------------------------------------------------------- 推送

def push_telegram(text):
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat_id:
        print("[error] 缺少 TELEGRAM_BOT_TOKEN 或 TELEGRAM_CHAT_ID", file=sys.stderr)
        return False
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    payload = {
        "chat_id": chat_id,
        "text": text,
        "disable_web_page_preview": True,
    }
    for i in range(3):
        try:
            r = requests.post(url, data=payload, timeout=25)
            if r.status_code == 200 and r.json().get("ok"):
                print("[info] Telegram 推送成功")
                return True
            print(f"[warn] Telegram 返回 {r.status_code}: {r.text[:200]}", file=sys.stderr)
        except Exception as e:
            print(f"[warn] Telegram 推送异常: {type(e).__name__} {e}", file=sys.stderr)
        time.sleep(3 * (i + 1))
    return False


def main():
    now = dt.datetime.now(BJT)
    print(f"[info] 运行时间（北京）：{now:%Y-%m-%d %H:%M:%S}")

    q = fetch_quote()
    if q is None:
        msg = f"⚠️ 513100 监控异常\n{now:%Y-%m-%d %H:%M}\n所有数据源均未取到有效的价格与 IOPV，本次未生成信号，请检查接口。"
        print("[error] 数据获取失败")
        if os.environ.get("DRY_RUN") != "1":
            push_telegram(msg)
        sys.exit(1)

    msg, signal = build_message(q)
    print("-" * 50)
    print(msg)
    print("-" * 50)

    if os.environ.get("DRY_RUN") == "1":
        print("[info] DRY_RUN=1，跳过推送")
        return

    if not push_telegram(msg):
        sys.exit(1)

    # 写一份到 Job Summary，方便在 Actions 页面直接看
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        try:
            with open(summary, "a", encoding="utf-8") as fp:
                fp.write(f"## 513100 监控 ({now:%Y-%m-%d})\n\n```\n{msg}\n```\n")
        except OSError:
            pass


if __name__ == "__main__":
    main()
