# -*- coding: utf-8 -*-
"""
基于 TuShare + AkShare 的核心资产轮动选股脚本。

功能说明：
1. 保留原始聚宽策略中的 ETF 池与打分逻辑；
2. 历史日线通过 TuShare 获取，实时 last_price 通过 AkShare 获取；
3. 输出完整打分结果到 CSV，并支持通过钉钉机器人推送结果；
4. 适合在 VPS 上通过定时任务实时运行。
"""

import argparse
import ast
import base64
import datetime as dt
import hashlib
import hmac
import logging
import math
import os
import sys
import time
import urllib.parse
import numpy as np
import pandas as pd
import requests
import tushare as ts

try:
    import akshare as ak
except Exception:  # pragma: no cover
    ak = None


ETF_POOL = [
    ("513100.SH", "纳指"),
    ("513520.SH", "日经"),
    ("513030.SH", "德国30"),
    ("518880.SH", "黄金"),
    ("159980.SZ", "有色"),
    ("159985.SZ", "豆粕"),
    ("501018.SH", "原油"),
    ("510880.SH", "红利"),
    ("511090.SH", "30年国债"),
    ("159948.SZ", "创业板"),
]

BASE_WINDOW = 21
MAX_SCORE = 500.0
TRADING_DAYS_PER_YEAR = 250

# 短期动量过滤（与 core_asset_rotation_jq.py STRATEGY 对应字段默认值一致）
USE_SHORT_MOMENTUM_FILTER = True
SHORT_LOOKBACK_DAYS = 10
SHORT_MOMENTUM_THRESHOLD = 0.0

log = logging.getLogger(__name__)
if not log.handlers:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")


def get_project_root():
    """
    获取项目根目录。
    """
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def load_env_file():
    """
    从项目根目录读取 .env，并注入到进程环境变量。
    """
    env_path = os.path.join(get_project_root(), ".env")
    if not os.path.exists(env_path):
        return

    with open(env_path, "r", encoding="utf-8") as file_obj:
        for raw_line in file_obj:
            line = raw_line.strip()
            if (not line) or line.startswith("#") or ("=" not in line):
                continue
            key, value = line.split("=", 1)
            key = key.strip()
            value = value.strip().strip('"').strip("'")
            if not key:
                continue
            if key not in os.environ:
                os.environ[key] = value
                continue
            if str(os.environ.get(key, "")).strip() == "":
                os.environ[key] = value


def get_runtime_date():
    """
    获取脚本运行日期，格式 YYYYMMDD。
    """
    return dt.datetime.now().strftime("%Y%m%d")


def parse_args():
    """
    解析命令行参数。
    """
    parser = argparse.ArgumentParser(description="核心资产轮动选股脚本（TuShare + AkShare 实时版）")
    parser.add_argument("--top-n", required=True, type=int, help="选出标的数量")
    parser.add_argument(
        "--holds",
        default="",
        help="当前已持仓标的，逗号分隔，如 513100.SH,518880.SH；用于保留原策略中持仓标的固定长窗口逻辑",
    )
    parser.add_argument(
        "--output-dir",
        default=os.path.join(get_project_root(), "db"),
        help="CSV 输出目录，默认写入项目 db 目录",
    )
    parser.add_argument(
        "--adj-mode",
        default="qfq",
        choices=("qfq", "hfq", "none"),
        help="复权模式：qfq=前复权（默认）；hfq=后复权；none=不复权",
    )
    parser.add_argument(
        "--no-adj",
        action="store_true",
        help="兼容参数：等价于 --adj-mode none",
    )
    parser.add_argument(
        "--sleep",
        default=0.0,
        type=float,
        help="TuShare 接口调用之间的最小间隔秒数（用于降频，避免触发频率限制）。注意：对“IP数量超限”无效",
    )
    parser.add_argument("--webhook", default="", help="钉钉机器人 webhook，未传则尝试读取环境变量 DINGTALK_WEBHOOK")
    parser.add_argument("--secret", default="", help="钉钉机器人加签 secret，未传则尝试读取环境变量 DINGTALK_SECRET")
    parser.add_argument("--no-push", action="store_true", help="本次运行不推送钉钉，仅打印结果并输出 CSV")
    parser.add_argument("--debug-prices", action="store_true", help="调试开关：打印每只标的参与 score 计算的前复权 prices 数组（基金代码 + 价格序列）")
    parser.add_argument("--lookback-days", default=None, type=int, help="回看窗口天数（仅影响加权回归和动量过滤取多少根历史K线）。不传则取 BASE_WINDOW 默认值（当前=21）；传了则以该参数为准，比如 --lookback-days 25 表示固定回看 25 天")
    return parser.parse_args()


def load_tushare_token():
    """
    读取 TuShare Token，优先级：.env/环境变量 > conf.settings。
    """
    load_env_file()
    token = os.getenv("TUSHARE_TOKEN") or os.getenv("TUSHARE_KEY")
    if token:
        return token.strip()

    project_root = get_project_root()
    if project_root not in sys.path:
        sys.path.insert(0, project_root)

    try:
        from conf import settings  # pylint: disable=import-error

        token_value = getattr(settings, "TUSHARE_TOKEN", None)
        token_value = token_value or getattr(settings, "tushare_token", None)
        if token_value:
            return str(token_value).strip()
    except Exception:
        pass

    settings_path = os.path.join(project_root, "conf", "settings.py")
    if os.path.exists(settings_path):
        try:
            with open(settings_path, "r", encoding="utf-8") as file_obj:
                content = file_obj.read()
            marker = "ts.set_token("
            start = content.find(marker)
            if start >= 0:
                start = start + len(marker)
                end = content.find(")", start)
                raw = content[start:end].strip().strip("'").strip('"')
                if raw:
                    return raw
        except Exception:
            pass

    raise RuntimeError("未找到 TuShare Token，请设置环境变量 TUSHARE_TOKEN/TUSHARE_KEY 或在 conf/settings.py 中配置")


def build_dingtalk_webhook(webhook, secret):
    """
    根据 secret 生成加签后的钉钉 webhook。
    """
    if not webhook:
        return ""
    if not secret:
        return webhook

    timestamp = str(round(time.time() * 1000))
    string_to_sign = "{}\n{}".format(timestamp, secret)
    hmac_code = hmac.new(secret.encode("utf-8"), string_to_sign.encode("utf-8"), digestmod=hashlib.sha256).digest()
    sign = urllib.parse.quote_plus(base64.b64encode(hmac_code))
    connector = "&" if "?" in webhook else "?"
    return "{}{}timestamp={}&sign={}".format(webhook, connector, timestamp, sign)


def push_dingtalk(webhook, secret, message):
    """
    通过钉钉机器人推送文本消息。
    """
    final_webhook = build_dingtalk_webhook(webhook, secret)
    if not final_webhook:
        print("未配置钉钉 webhook，跳过推送。")
        return

    payload = {"msgtype": "text", "text": {"content": message}}
    response = requests.post(final_webhook, json=payload, timeout=15)
    response.raise_for_status()
    result = response.json()
    if int(result.get("errcode", 0)) != 0:
        raise RuntimeError("钉钉推送失败: {}".format(result))


class CoreAssetRotationSelector:
    """
    核心资产轮动选股器。
    """

    def __init__(self, top_n, current_holds=None, tushare_sleep_sec=0.0, adj_mode="qfq", no_adj=False, debug_prices=False, lookback_days=None):
        """
        初始化选股器。

        参数 lookback_days：
            - None：使用模块级常量 BASE_WINDOW（当前=21）作为固定回看窗口
            - >0：强制使用该整数天数，覆盖 BASE_WINDOW
        """
        if ak is None:
            raise RuntimeError("当前环境未安装 akshare，请先执行: pip install akshare")

        self.runtime_date = get_runtime_date()
        self.trade_date = self.runtime_date
        self.top_n = int(top_n)
        self.debug_prices = bool(debug_prices)
        # 若显式传了 lookback_days（>0），则优先使用；否则 fallback 到常量 BASE_WINDOW
        if lookback_days is not None and int(lookback_days) > 0:
            self.lookback_days = int(lookback_days)
        else:
            self.lookback_days = int(BASE_WINDOW)
        self.current_holds = set([item.strip().upper() for item in (current_holds or []) if item.strip()])
        self.tushare_sleep_sec = float(tushare_sleep_sec or 0.0)
        self._tushare_last_call = 0.0
        token = load_tushare_token()
        # 直接把 token 传入 pro_api()，避免 ts.set_token() 写 ~/tk.csv（沙箱/受限环境会 PermissionError）
        # set_token 仅把 token 持久化到用户根目录 csv，pro_api(token=...) 可直接用且无文件 IO
        try:
            ts.set_token(token)
        except Exception:
            pass
        self.pro = ts.pro_api(token=token, timeout=30)
        self.etf_pool = [code for code, _ in ETF_POOL]
        self.name_map = dict(ETF_POOL)
        self.open_days = self._load_open_days()
        self.aligned_trade_date = self._align_trade_date(self.trade_date)
        self.previous_trade_date = self._get_previous_trade_date(self.aligned_trade_date)
        self.daily_end_date = self.previous_trade_date
        self.fund_daily_cache = {}
        self.adj_mode = str(adj_mode or "qfq").strip().lower()
        if bool(no_adj):
            self.adj_mode = "none"
        if self.adj_mode not in ("qfq", "hfq", "none"):
            self.adj_mode = "qfq"
        self.fund_adj_cache = None
        self._fund_adj_ref_factor_cache = {}
        self._synthetic_today_adj_factor_cache = {}
        self._em_event_cache = {}
        self._em_year_cache = {}
        self.current_data_cache = None
        self.price_date_used = ""
        self.price_mode = "akshare_realtime_{}".format(self.adj_mode)

    def _tushare_rate_limit(self):
        """
        TuShare 简单降频：保证相邻请求间隔不小于 tushare_sleep_sec。
        """
        if self.tushare_sleep_sec <= 0:
            return
        now = time.monotonic()
        elapsed = now - float(self._tushare_last_call or 0.0)
        need = float(self.tushare_sleep_sec) - float(elapsed)
        if need > 0:
            time.sleep(need)
        self._tushare_last_call = time.monotonic()

    def _load_fund_adj_cache(self):
        """
        拉取 ETF_POOL 内所有标的的复权因子并缓存，用于把历史日线与实时价格对齐到同一复权口径。
        """
        if self.adj_mode == "none":
            self.fund_adj_cache = {}
            return self.fund_adj_cache
        if self.fund_adj_cache is not None:
            return self.fund_adj_cache

        end_date = str(self.aligned_trade_date)
        start_date = (dt.datetime.strptime(end_date, "%Y%m%d") - dt.timedelta(days=200)).strftime("%Y%m%d")
        ts_codes = ",".join(self.etf_pool)
        try:
            self._tushare_rate_limit()
            df = self.pro.fund_adj(ts_code=ts_codes, start_date=start_date, end_date=end_date)
        except Exception as exc:
            log.info("fund_adj 批量获取失败，将使用不复权价格。error=%s", exc)
            self.fund_adj_cache = {}
            return self.fund_adj_cache

        cache = {}
        if df is not None and (not df.empty):
            df = df.copy()
            df["ts_code"] = df["ts_code"].astype(str).str.upper()
            df["trade_date"] = df["trade_date"].astype(str)
            df["adj_factor"] = pd.to_numeric(df["adj_factor"], errors="coerce")
            df = df.dropna(subset=["ts_code", "trade_date", "adj_factor"])
            for ts_code, group in df.groupby("ts_code"):
                cache[ts_code] = dict(zip(group["trade_date"].tolist(), group["adj_factor"].astype(float).tolist()))

        self.fund_adj_cache = cache
        return cache

    def _ensure_single_fund_adj_in_cache(self, ts_code):
        """
        对单个不在 ETF_POOL 中的标的，单独拉取其 fund_adj 数据并合并到缓存。
        用于验证脚本或手动指定的池外标的，避免因未纳入批量拉取而 fallback 到 1.0。
        """
        ts_code = str(ts_code).upper()
        cache = self.fund_adj_cache if self.fund_adj_cache is not None else {}
        if ts_code in cache and cache[ts_code]:
            return True
        if self.adj_mode == "none":
            return False
        end_date = str(self.aligned_trade_date)
        start_date = (dt.datetime.strptime(end_date, "%Y%m%d") - dt.timedelta(days=200)).strftime("%Y%m%d")
        try:
            self._tushare_rate_limit()
            df = self.pro.fund_adj(ts_code=ts_code, start_date=start_date, end_date=end_date)
        except Exception as exc:
            log.warning("【复权因子】单标的 fund_adj 拉取失败 ts_code=%s error=%s", ts_code, exc)
            return False
        if df is None or df.empty:
            log.warning("【复权因子】单标的 fund_adj 返回空数据 ts_code=%s", ts_code)
            return False
        df = df.copy()
        df["ts_code"] = df["ts_code"].astype(str).str.upper()
        df["trade_date"] = df["trade_date"].astype(str)
        df["adj_factor"] = pd.to_numeric(df["adj_factor"], errors="coerce")
        df = df.dropna(subset=["ts_code", "trade_date", "adj_factor"])
        if df.empty:
            log.warning("【复权因子】单标的 fund_adj 清洗后为空 ts_code=%s", ts_code)
            return False
        merged = {}
        for code, group in df.groupby("ts_code"):
            merged[code] = dict(zip(group["trade_date"].tolist(), group["adj_factor"].astype(float).tolist()))
        if self.fund_adj_cache is None:
            self.fund_adj_cache = {}
        self.fund_adj_cache.update(merged)
        log.info("【复权因子】单标的 fund_adj 拉取成功并合并 ts_code=%s 数据行数=%d", ts_code, len(df))
        return True

    def _get_adj_ref_factor(self, ts_code):
        """
        获取前复权参照因子（最新复权因子）。
        """
        if self.adj_mode != "qfq":
            return 1.0
        ts_code = str(ts_code).upper()
        if ts_code in self._fund_adj_ref_factor_cache:
            return float(self._fund_adj_ref_factor_cache[ts_code])
        cache = self._load_fund_adj_cache()
        mapping = cache.get(ts_code, {})
        if not mapping:
            self._ensure_single_fund_adj_in_cache(ts_code)
            cache = self.fund_adj_cache if self.fund_adj_cache is not None else {}
            mapping = cache.get(ts_code, {})
        if not mapping:
            self._fund_adj_ref_factor_cache[ts_code] = 1.0
            return 1.0
        latest_date = max(mapping.keys())
        ref = float(mapping.get(latest_date, 1.0) or 1.0)
        if ref <= 0:
            ref = 1.0
        self._fund_adj_ref_factor_cache[ts_code] = ref
        return float(ref)

    def _ts_code_to_code6(self, ts_code):
        """
        将 513100.SH / 159948.SZ 转成 6 位基金代码。
        """
        text = str(ts_code or "").strip().upper()
        if "." in text:
            text = text.split(".", 1)[0]
        return text if (len(text) == 6 and text.isdigit()) else ""

    def _fetch_em_fh_year_df(self, year):
        """
        从东财接口按年份读取“基金分红”全量数据并缓存。
        """
        cache_key = ("fh_year", str(year))
        if cache_key in self._em_event_cache:
            return self._em_event_cache[cache_key]

        url = "http://fund.eastmoney.com/Data/funddataIndex_Interface.aspx"
        params = {
            "dt": "8",
            "page": "1",
            "rank": "DJR",
            "sort": "desc",
            "gs": "",
            "ftype": "",
            "year": str(year or ""),
        }
        response = requests.get(url, params=params, timeout=15)
        response.raise_for_status()
        text = response.text
        try:
            total_page = int(eval(text[text.find("=") + 1 : text.find(";")])[0])
        except Exception:
            total_page = 1

        big_df = pd.DataFrame()
        for page in range(1, int(total_page) + 1):
            params["page"] = str(page)
            response = requests.get(url, params=params, timeout=15)
            response.raise_for_status()
            data_text = response.text
            start = data_text.find("[[")
            end = data_text.find(";var jjfh_jjgs")
            if start < 0 or end < 0:
                continue
            raw_list = data_text[start:end].strip()
            if not raw_list:
                continue
            temp_list = ast.literal_eval(raw_list)
            temp_df = pd.DataFrame(temp_list)
            if temp_df.empty:
                continue
            big_df = pd.concat([big_df, temp_df], ignore_index=True)

        if big_df.empty:
            df = pd.DataFrame(columns=["基金代码", "基金简称", "权益登记日", "除息日期", "分红", "分红发放日"])
            self._em_event_cache[cache_key] = df
            return df

        big_df.columns = ["基金代码", "基金简称", "权益登记日", "除息日期", "分红", "分红发放日", "_"]
        df = big_df[["基金代码", "基金简称", "权益登记日", "除息日期", "分红", "分红发放日"]].copy()
        df["权益登记日"] = pd.to_datetime(df["权益登记日"], errors="coerce").dt.date
        df["除息日期"] = pd.to_datetime(df["除息日期"], errors="coerce").dt.date
        df["分红发放日"] = pd.to_datetime(df["分红发放日"], errors="coerce").dt.date
        df["分红"] = pd.to_numeric(df["分红"], errors="coerce")
        df["基金代码"] = df["基金代码"].astype(str).str.zfill(6)
        self._em_event_cache[cache_key] = df
        return df

    def _fetch_em_fh_events(self, code6, year):
        """
        从东财接口读取“基金分红”数据（权益登记日/除息日期/分红等），按基金代码过滤。

        返回 DataFrame 列：基金代码/基金简称/权益登记日/除息日期/分红/分红发放日
        """
        year_df = self._fetch_em_fh_year_df(year)
        if year_df.empty:
            return year_df
        code6 = str(code6 or "").strip().zfill(6)
        return year_df[year_df["基金代码"] == code6].reset_index(drop=True)

    def _fetch_em_cf_year_df(self, year):
        """
        从东财接口按年份读取“基金拆分”全量数据并缓存。
        """
        cache_key = ("cf_year", str(year))
        if cache_key in self._em_event_cache:
            return self._em_event_cache[cache_key]

        url = "http://fund.eastmoney.com/Data/funddataIndex_Interface.aspx"
        params = {
            "dt": "9",
            "page": "1",
            "rank": "FSRQ",
            "sort": "desc",
            "gs": "",
            "ftype": "",
            "year": str(year or ""),
        }
        response = requests.get(url, params=params, timeout=15)
        response.raise_for_status()
        text = response.text
        try:
            total_page = int(eval(text[text.find("=") + 1 : text.find(";")])[0])
        except Exception:
            total_page = 1

        big_df = pd.DataFrame()
        for page in range(1, int(total_page) + 1):
            params["page"] = str(page)
            response = requests.get(url, params=params, timeout=15)
            response.raise_for_status()
            data_text = response.text
            start = data_text.find("[[")
            end = data_text.find(";var jjcf_jjgs")
            if start < 0 or end < 0:
                continue
            raw_list = data_text[start:end].strip()
            if not raw_list:
                continue
            temp_list = ast.literal_eval(raw_list)
            temp_df = pd.DataFrame(temp_list)
            if temp_df.empty:
                continue
            big_df = pd.concat([big_df, temp_df], ignore_index=True)

        if big_df.empty:
            df = pd.DataFrame(columns=["基金代码", "基金简称", "拆分折算日", "拆分类型", "拆分折算"])
            self._em_event_cache[cache_key] = df
            return df

        big_df.columns = ["基金代码", "基金简称", "拆分折算日", "拆分类型", "拆分折算", "_"]
        df = big_df[["基金代码", "基金简称", "拆分折算日", "拆分类型", "拆分折算"]].copy()
        df["拆分折算日"] = pd.to_datetime(df["拆分折算日"], errors="coerce").dt.date
        df["拆分折算"] = pd.to_numeric(df["拆分折算"], errors="coerce")
        df["基金代码"] = df["基金代码"].astype(str).str.zfill(6)
        self._em_event_cache[cache_key] = df
        return df

    def _fetch_em_cf_events(self, code6, year):
        """
        从东财接口读取“基金拆分”数据（拆分折算日/拆分折算等），按基金代码过滤。

        返回 DataFrame 列：基金代码/基金简称/拆分折算日/拆分类型/拆分折算
        """
        year_df = self._fetch_em_cf_year_df(year)
        if year_df.empty:
            return year_df
        code6 = str(code6 or "").strip().zfill(6)
        return year_df[year_df["基金代码"] == code6].reset_index(drop=True)

    def _get_today_adj_factor(self, ts_code):
        """
        获取用于“今日对齐”的复权因子。

        说明：
        - 正常非事件日，优先直接使用 TuShare fund_adj 的当日因子；
        - 若判定为“除息/拆分/两者同日”的事件日，则强制进入“自推因子”流程：
            仅采用“事件定义法”推导：
                * 拆分：拆分比例直接乘；
                * 除息：分红按 per1（每份派现）直接减；
                * 复合事件：按“先拆分后除息”的顺序推一个合成除息昨收，再统一算因子；
        - TuShare fund_adj 的当日因子仅用于“记录 + 偏差告警”，事件日不直接采用（避免 fund_adj 更新滞后或失真）。
        """
        if self.adj_mode == "none":
            return 1.0
        ts_code = str(ts_code).upper()
        if ts_code in self._synthetic_today_adj_factor_cache:
            return float(self._synthetic_today_adj_factor_cache[ts_code])

        today = str(self.aligned_trade_date)
        y_date = str(self.previous_trade_date)
        y_factor = self._get_adj_factor(ts_code, y_date)
        code6 = self._ts_code_to_code6(ts_code)
        today_dt = dt.datetime.strptime(today, "%Y%m%d").date()
        year = str(today_dt.year)

        raw_y_close = float("nan")
        try:
            daily_df = self._get_fund_daily(ts_code, end_date=self.daily_end_date)
            daily_row = daily_df[daily_df["trade_date"] == y_date]
            if not daily_row.empty:
                raw_y_close = float(daily_row["close"].iloc[-1])
        except Exception:
            raw_y_close = float("nan")

        split_ratio = None
        if code6:
            try:
                cf_df = self._fetch_em_cf_events(code6, year)
                hit = cf_df[cf_df["拆分折算日"] == today_dt]
                if not hit.empty:
                    split_ratio = float(hit["拆分折算"].iloc[0])
            except Exception:
                split_ratio = None

        dividend = float("nan")
        is_ex_div = False
        if code6:
            try:
                fh_df = self._fetch_em_fh_events(code6, year)
                hit = fh_df[fh_df["除息日期"] == today_dt]
                if not hit.empty:
                    dividend = float(hit["分红"].iloc[0])
                    is_ex_div = True
            except Exception:
                dividend = float("nan")
                is_ex_div = False

        is_split = bool(split_ratio and split_ratio > 0)
        is_event_day = bool(is_split or is_ex_div)

        ts_today_factor = float("nan")
        try:
            cache = self._load_fund_adj_cache()
            mapping = cache.get(ts_code, {})
            if mapping and today in mapping:
                ts_today_factor = float(mapping[today])
        except Exception:
            ts_today_factor = float("nan")

        if not is_event_day:
            if ts_today_factor == ts_today_factor and ts_today_factor > 0:
                value = float(ts_today_factor)
                self._synthetic_today_adj_factor_cache[ts_code] = value
                return float(value)
            fallback = float(y_factor)
            log.info(
                "【复权因子】非事件日，TuShare fund_adj 当日因子缺失，采用上一日因子延续 ts_code=%s today=%s y_factor=%.9f",
                ts_code, today, fallback,
            )
            self._synthetic_today_adj_factor_cache[ts_code] = fallback
            return float(fallback)

        event_tag = (
            ("拆分+除息" if (is_split and is_ex_div) else ("拆分" if is_split else "除息"))
        )

        event_pre_close_est = float("nan")
        event_factor = float("nan")
        decision = "event_definition"
        warn = False
        if raw_y_close == raw_y_close and raw_y_close > 0:
            if is_split and is_ex_div and dividend == dividend:
                split_adj_close = raw_y_close / float(split_ratio)
                event_pre_close_est = split_adj_close - dividend / float(split_ratio)
            elif is_split:
                event_pre_close_est = raw_y_close / float(split_ratio)
            elif is_ex_div and dividend == dividend:
                event_pre_close_est = raw_y_close - dividend
            if event_pre_close_est == event_pre_close_est and event_pre_close_est > 0:
                event_factor = (float(raw_y_close) * float(y_factor)) / float(event_pre_close_est)

        chosen = float("nan")
        if event_factor == event_factor and event_factor > 0:
            chosen = float(event_factor)
        else:
            chosen = float(y_factor)
            decision = "y_factor_fallback"
            warn = True

        ts_diff_pct = float("nan")
        final = float(chosen)
        if ts_today_factor == ts_today_factor and ts_today_factor > 0:
            ts_diff_pct = abs(final - ts_today_factor) / ts_today_factor * 100.0
            if ts_diff_pct >= 0.2:
                warn = True

        message = (
            "【复权因子】事件日(%s) ts_code=%s today=%s "
            "y_factor=%.9f raw_y_close=%.6f split_ratio=%s dividend=%s "
            "event_pre_close_est=%s event_factor=%s ts_today_factor=%s final=%s ts_diff_pct=%s decision=%s"
            % (
                event_tag, ts_code, today,
                float(y_factor), float(raw_y_close) if raw_y_close == raw_y_close else "nan",
                ("%.6f" % float(split_ratio)) if (split_ratio is not None and split_ratio == split_ratio) else "nan",
                ("%.6f" % float(dividend)) if (dividend == dividend) else "nan",
                ("%.6f" % float(event_pre_close_est)) if (event_pre_close_est == event_pre_close_est) else "nan",
                ("%.9f" % float(event_factor)) if (event_factor == event_factor) else "nan",
                ("%.9f" % float(ts_today_factor)) if (ts_today_factor == ts_today_factor) else "nan",
                ("%.9f" % float(final)) if (final == final) else "nan",
                ("%.6f%%" % float(ts_diff_pct)) if (ts_diff_pct == ts_diff_pct) else "nan",
                decision,
            )
        )
        if warn:
            log.warning(message)
        else:
            log.info(message)

        self._synthetic_today_adj_factor_cache[ts_code] = float(final)
        return float(final)

    def _get_adj_factor(self, ts_code, trade_date):
        """
        获取某标的在不晚于 trade_date 的最近复权因子（TuShare 标准累计后复权因子）。
        说明：若该标的不在 ETF_POOL 批量拉取范围，将自动触发单标的 TuShare 兜底查询。
        """
        if self.adj_mode == "none":
            return 1.0
        cache = self._load_fund_adj_cache()
        ts_code = str(ts_code).upper()
        trade_date = str(trade_date)
        if trade_date == str(self.aligned_trade_date):
            return float(self._get_today_adj_factor(ts_code))
        mapping = cache.get(ts_code, {})
        if not mapping:
            self._ensure_single_fund_adj_in_cache(ts_code)
            cache = self.fund_adj_cache if self.fund_adj_cache is not None else {}
            mapping = cache.get(ts_code, {})
        if not mapping:
            return 1.0
        if trade_date in mapping:
            return float(mapping[trade_date])
        candidates = [d for d in mapping.keys() if d <= trade_date]
        if not candidates:
            return 1.0
        best = max(candidates)
        return float(mapping.get(best, 1.0))

    def _apply_adj(self, ts_code, trade_date, raw_price):
        """
        将 raw_price 转成指定复权口径价格。

        说明：
        - TuShare fund_adj 的 adj_factor 本身是“后复权系数”，即：
            后复权价 = 不复权原始价 * adj_factor
        - 当复权模式为 qfq（前复权）时，为了让“今天的价格 = 今天的原始价”，
          再统一除以“今日对齐参考因子”，也就是 _get_today_adj_factor 的返回值：
            前复权价 = 后复权价 / today_adj_factor
        - 当复权模式为 hfq（后复权）时，保持后复权价不变，不再除参考因子。
        """
        raw_price = float(raw_price or 0.0)
        # 不复权或价格无效，直接返回原始价
        if raw_price <= 0 or self.adj_mode == "none":
            return raw_price
        # factor: 不晚于 trade_date 的最近后复权因子（adj_factor）
        factor = self._get_adj_factor(ts_code, trade_date)
        # hfq_price: 先把不复权原始价统一乘成后复权价
        hfq_price = raw_price * float(factor)
        if self.adj_mode == "hfq":
            # 返回值 1：后复权价。含义是把所有历史分红/拆分按向后累加方式累加到价格序列上。
            return float(hfq_price)
        # ref: 前复权对齐参考因子，通常就是“今日（aligned_trade_date）的后复权因子”
        ref = self._get_today_adj_factor(ts_code)
        # 返回值 2：前复权价。含义是将整个后复权价格序列缩放到“今天的价格 = 今天的原始价”的口径。
        return float(hfq_price) / float(ref) if ref else float(hfq_price)

    def _load_open_days(self):
        """
        读取交易日历。
        """
        start_date = (dt.datetime.strptime(self.trade_date, "%Y%m%d") - dt.timedelta(days=180)).strftime("%Y%m%d")
        try:
            self._tushare_rate_limit()
            df = self.pro.trade_cal(exchange="SSE", start_date=start_date, end_date=self.trade_date, is_open="1")
        except Exception as exc:
            raise RuntimeError(self._format_tushare_error("trade_cal", exc)) from exc
        if df is None or df.empty:
            raise RuntimeError("未获取到交易日历数据")
        df = df.sort_values("cal_date")
        return df["cal_date"].astype(str).tolist()

    def _align_trade_date(self, raw_date):
        """
        将运行日期对齐到不晚于该日期的最近交易日。
        """
        candidates = [item for item in self.open_days if item <= raw_date]
        if not candidates:
            raise RuntimeError("运行日期之前没有可用交易日: {}".format(raw_date))
        return candidates[-1]

    def _get_previous_trade_date(self, trade_date):
        """
        获取给定交易日的上一交易日。
        """
        try:
            index = self.open_days.index(trade_date)
        except ValueError as exc:
            raise RuntimeError("交易日 {} 不在交易日历中".format(trade_date)) from exc
        if index <= 0:
            raise RuntimeError("交易日 {} 没有足够的历史交易日".format(trade_date))
        return self.open_days[index - 1]

    def _format_tushare_error(self, api_name, exc):
        """
        将 TuShare 异常转成更可读的错误信息。
        """
        msg = str(exc)
        if "IP数量超限" in msg or "IP数量" in msg:
            return (
                f"TuShare 调用失败 api={api_name}，原因：{msg}\n"
                "这不是数据量导致的，而是 TuShare Token 绑定的 IP 数超过限制（默认最多10个）。\n"
                "处理方式：登录 tushare.pro -> 用户中心/接口TOKEN -> IP白名单管理，删除旧IP或只保留当前出口IP；\n"
                "若你使用了代理/不同网络，会导致出口IP变化，建议在 VPS 固定出口IP运行。"
            )
        return f"TuShare 调用失败 api={api_name}，原因：{msg}"

    def _get_fund_daily(self, ts_code, end_date):
        """
        读取单只 ETF 的日线数据，并缓存到内存。
        """
        ts_code = ts_code.upper()
        key = f"{ts_code}|{str(end_date)}"
        if key in self.fund_daily_cache:
            return self.fund_daily_cache[key]

        start_date = (dt.datetime.strptime(str(end_date), "%Y%m%d") - dt.timedelta(days=120)).strftime("%Y%m%d")
        try:
            self._tushare_rate_limit()
            df = self.pro.fund_daily(ts_code=ts_code, start_date=start_date, end_date=str(end_date))
        except Exception as exc:
            raise RuntimeError(self._format_tushare_error("fund_daily", exc)) from exc
        if df is None or df.empty:
            df = pd.DataFrame(columns=["ts_code", "trade_date", "close", "high"])
        else:
            df = df.sort_values("trade_date").reset_index(drop=True)
            for column in ("close", "high"):
                if column in df.columns:
                    df[column] = pd.to_numeric(df[column], errors="coerce")
        self.fund_daily_cache[key] = df
        return df

    def _get_prior_close_series(self, ts_code, count, end_date):
        """
        获取某只 ETF 在 end_date 之前的最近 count 个收盘价。
        """
        df = self._get_fund_daily(ts_code, end_date=end_date)
        if df.empty:
            return np.array([], dtype=float)
        prior_df = df[df["trade_date"] <= str(end_date)]
        if prior_df.empty:
            return np.array([], dtype=float)
        tail_df = prior_df.tail(int(count)).copy()
        tail_df["close"] = pd.to_numeric(tail_df["close"], errors="coerce")
        tail_df = tail_df.dropna(subset=["trade_date", "close"])
        if tail_df.empty:
            return np.array([], dtype=float)
        dates = tail_df["trade_date"].astype(str).tolist()
        raw = tail_df["close"].astype(float).values
        adj = [self._apply_adj(ts_code, d, p) for d, p in zip(dates, raw)]
        return np.asarray(adj, dtype=float)

    def _ak_code_to_tushare(self, code_text):
        """
        将 AkShare 的 sh513100 / sz159948 转成 513100.SH / 159948.SZ。
        """
        text = str(code_text or "").strip().lower()
        if len(text) < 8:
            return ""
        prefix = text[:2]
        number = text[2:]
        if prefix == "sh" and number.isdigit():
            return f"{number}.SH"
        if prefix == "sz" and number.isdigit():
            return f"{number}.SZ"
        return ""

    def _normalize_ak_realtime_df(self, df, category_name):
        """
        标准化 AkShare 返回的 ETF/LOF 实时行情表。
        """
        if df is None or df.empty:
            return pd.DataFrame(columns=["ts_code", "name", "last_price", "category"])

        df = df.copy()
        rename_map = {
            "代码": "ak_code",
            "名称": "name",
            "最新价": "last_price",
            "昨收": "pre_close",
        }
        df = df.rename(columns=rename_map)
        required = ["ak_code", "name", "last_price"]
        missing = [col for col in required if col not in df.columns]
        if missing:
            raise RuntimeError("AkShare 实时行情字段缺失 {}，category={}".format(missing, category_name))

        df["ak_code"] = df["ak_code"].astype(str).str.strip().str.lower()
        df["ts_code"] = df["ak_code"].apply(self._ak_code_to_tushare)
        df["last_price"] = pd.to_numeric(df["last_price"], errors="coerce")
        if "pre_close" in df.columns:
            df["pre_close"] = pd.to_numeric(df["pre_close"], errors="coerce")
        else:
            df["pre_close"] = np.nan
        df["category"] = category_name
        df = df.dropna(subset=["last_price"])
        df = df[df["ts_code"] != ""]
        return df[["ts_code", "name", "last_price", "pre_close", "category"]].reset_index(drop=True)

    def _load_current_data_cache(self):
        """
        从 AkShare 一次性读取 ETF基金 和 LOF基金 实时行情，并缓存成类似 get_current_data 的结构。
        """
        if self.current_data_cache is not None:
            return self.current_data_cache

        try:
            etf_df = ak.fund_etf_category_sina(symbol="ETF基金")
            lof_df = ak.fund_etf_category_sina(symbol="LOF基金")
        except Exception as exc:
            raise RuntimeError("AkShare 实时行情获取失败: {}".format(exc)) from exc

        norm_etf_df = self._normalize_ak_realtime_df(etf_df, "ETF基金")
        norm_lof_df = self._normalize_ak_realtime_df(lof_df, "LOF基金")
        full_df = pd.concat([norm_etf_df, norm_lof_df], axis=0, ignore_index=True)
        if full_df.empty:
            raise RuntimeError("AkShare 未返回 ETF/LOF 实时行情数据")

        full_df = full_df.drop_duplicates(subset=["ts_code"], keep="first")
        current_time = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        cache = {}
        pool_set = {str(c).upper() for c in (self.etf_pool or [])}
        for _, row in full_df.iterrows():
            key = str(row["ts_code"]).upper()
            # 真实生产 calculate 只保留池内，这里缓存所有标的（验证场景可能查非池，所以也缓存命中的都存）
            cache[key] = {
                "last_price": float(row["last_price"]),
                "time": current_time,
                "source": "akshare_sina",
                "name": str(row.get("name", "")),
                "category": str(row.get("category", "")),
                "pre_close": float(row.get("pre_close")) if (row.get("pre_close") == row.get("pre_close")) else float("nan"),
            }
            # 池内才作为生产标的，仍然在 calculate 中再过滤，所以不过滤 pool
        self.current_data_cache = cache
        return cache

    def _get_last_price(self, ts_code):
        """
        获取用于拼接到日线序列末尾的实时 last_price。
        """
        current_data = self.get_current_data()
        item = current_data.get(ts_code.upper(), {})
        raw_last_price = float(item.get("last_price", 0.0) or 0.0)
        price_time = str(item.get("time", "") or "")
        price_source = str(item.get("source", "") or "")
        if raw_last_price > 0 and price_time:
            last_price = self._apply_adj(ts_code, self.aligned_trade_date, raw_last_price)
            if self.adj_mode != "none":
                price_source = "{}_{}".format(price_source, self.adj_mode)
            return price_source, price_time, float(last_price)
        return "", "", 0.0

    def get_current_data(self):
        """
        仿照聚宽 get_current_data：返回 {ts_code: {last_price, time, source}}。
        """
        return self._load_current_data_cache()

    def debug_print_prices(self, ts_code, prices, adaptive_days, last_price, hist):
        """
        调试专用：打印参与 score 计算的前复权 prices 数组（含基金代码等上下文）。

        仅在 __init__ 的 debug_prices=True 时调用，不影响主流程任何数据与计算。
        """
        if not bool(self.debug_prices):
            return
        ts_code = str(ts_code or "").upper()
        name = str(self.name_map.get(ts_code, ""))
        prices_arr = np.asarray(prices, dtype=float)
        count = int(prices_arr.shape[0])
        # 拼接成 "idx:price" 列表，方便人眼定位哪一位是 hist、哪一位是 appended last_price
        items = []
        for idx, val in enumerate(prices_arr.tolist()):
            try:
                fval = float(val)
            except Exception:
                fval = float("nan")
            tag = ""
            if idx == count - 1:
                tag = "  <-- appended last_price (今日实时前复权价)"
            elif idx == count - 2:
                tag = "  <-- hist[-1] (上一交易日前复权收盘)"
            items.append("  [%2d] %.6f%s" % (idx, fval, tag))
        header = (
            "\n"
            "================================================================\n"
            "[DEBUG PRICES]  ts_code={ts_code}  name={name}\n"
            "                trade_date(aligned)={aligned}  adj_mode={adj}\n"
            "                adaptive_days={days}  hist_len={hist_n}  prices_len={prices_n}\n"
            "                hist_last(adj)={hist_last:.6f}  appended_last_price(adj)={lp:.6f}\n"
            "----------------------------------------------------------------\n"
            "{body}\n"
            "================================================================\n"
        ).format(
            ts_code=ts_code,
            name=name,
            aligned=str(self.aligned_trade_date),
            adj=str(self.adj_mode),
            days=int(adaptive_days or 0),
            hist_n=int(len(hist)),
            prices_n=count,
            hist_last=float(hist[-1]) if (hasattr(hist, "__len__") and len(hist) > 0) else float("nan"),
            lp=float(last_price or 0.0),
            body="\n".join(items),
        )
        # 直接 print，不走 logger，避免被日志级别过滤掉
        print(header)

    def calculate(self):
        """
        计算全部 ETF 的打分结果，并返回完整结果表与入选列表。
        """
        current_data = self.get_current_data()
        rows = []
        used_price_dates = []
        for ts_code in self.etf_pool:
            row = {
                "trade_date": self.aligned_trade_date,
                "runtime_date": self.trade_date,
                "code": ts_code,
                "name": self.name_map.get(ts_code, ""),
                "is_hold": ts_code in self.current_holds,
                "adaptive_days": None,
                "last_price": 0.0,
                "price_date": "",
                "price_source": "",
                "annualized_returns": 0.0,
                "r2": 0.0,
                "score": 0.0,
                "eligible": False,
                "selected": False,
                "filter_reason": "",
                "recent_return_1": np.nan,
                "recent_return_2": np.nan,
                "recent_return_3": np.nan,
            }

            price_source, price_time_or_date, last_price = self._get_last_price(ts_code)
            row["price_source"] = price_source
            row["price_date"] = price_time_or_date
            row["last_price"] = float(last_price or 0.0)
            if price_time_or_date:
                used_price_dates.append(str(price_time_or_date)[0:10].replace("-", ""))

            if not price_time_or_date or last_price <= 0:
                row["filter_reason"] = "no_last_price"
                rows.append(row)
                continue

            adaptive_days = int(self.lookback_days)
            row["adaptive_days"] = adaptive_days

            hist = self._get_prior_close_series(ts_code, adaptive_days, end_date=self.daily_end_date)
            if len(hist) < 2:
                if not row["filter_reason"]:
                    row["filter_reason"] = "hist_insufficient"
                rows.append(row)
                continue

            prices = np.append(np.asarray(hist, dtype=float), float(last_price))
            if self.debug_prices:
                self.debug_print_prices(
                    ts_code=ts_code,
                    prices=prices,
                    adaptive_days=adaptive_days,
                    last_price=last_price,
                    hist=hist,
                )

            # ---- 短期动量过滤（与 core_asset_rotation_jq.py L55-L61 逻辑一致） ----
            if bool(USE_SHORT_MOMENTUM_FILTER):
                required_len = int(SHORT_LOOKBACK_DAYS) + 1
                if len(prices) >= required_len:
                    base = float(prices[-required_len])
                    cur = float(prices[-1])
                    if base > 0 and cur > 0:
                        short_return = cur / base - 1.0
                        denom_days = float(SHORT_LOOKBACK_DAYS) if int(SHORT_LOOKBACK_DAYS) > 0 else 1.0
                        short_annualized = (1.0 + short_return) ** (float(TRADING_DAYS_PER_YEAR) / denom_days) - 1.0
                        if short_annualized < float(SHORT_MOMENTUM_THRESHOLD):
                            row["filter_reason"] = "short_mom_below_threshold"
                            rows.append(row)
                            continue

            y_date = str(self.daily_end_date)
            raw_y_close = float("nan")
            try:
                daily_df = self._get_fund_daily(ts_code, end_date=self.daily_end_date)
                daily_row = daily_df[daily_df["trade_date"] == y_date]
                if not daily_row.empty:
                    raw_y_close = float(daily_row["close"].iloc[-1])
            except Exception:
                pass

            y_adj_factor = self._get_adj_factor(ts_code, y_date)
            t_adj_factor = self._get_adj_factor(ts_code, str(self.aligned_trade_date))
            ref_factor = self._get_today_adj_factor(ts_code) if self.adj_mode == "qfq" else 1.0
            adj_y_close = self._apply_adj(ts_code, y_date, raw_y_close) if (raw_y_close == raw_y_close) else float("nan")
            raw_rt_price = float(current_data[ts_code]["last_price"])
            adj_rt_price = float(last_price)
            rt_pre_close = float(current_data.get(ts_code, {}).get("pre_close", float("nan")))

            log.info(
                "【价格验证】标的:%s adj_mode=%s y_date=%s y_close_raw=%.3f y_adj_factor=%.6f t_adj_factor=%.6f ref_factor=%.6f "
                "y_close_adj=%.3f hist_last=%.3f rt_raw=%.3f rt_pre_close=%.3f rt_adj=%.3f rt_time=%s rt_source=%s",
                ts_code,
                self.adj_mode,
                y_date,
                float(raw_y_close) if (raw_y_close == raw_y_close) else float("nan"),
                float(y_adj_factor),
                float(t_adj_factor),
                float(ref_factor),
                float(adj_y_close) if (adj_y_close == adj_y_close) else float("nan"),
                float(hist[-1]),
                float(raw_rt_price),
                float(rt_pre_close) if (rt_pre_close == rt_pre_close) else float("nan"),
                float(adj_rt_price),
                str(price_time_or_date),
                str(price_source),
            )
            y = np.log(prices)
            x = np.arange(len(y))
            weights = np.linspace(1, 2, len(y))

            try:
                slope, intercept = np.polyfit(x, y, 1, w=weights)
            except Exception as exc:
                row["filter_reason"] = "polyfit_failed:{}".format(exc.__class__.__name__)
                rows.append(row)
                continue

            annual_return = math.exp(float(slope) * TRADING_DAYS_PER_YEAR) - 1.0
            ss_res = np.sum(weights * (y - (slope * x + intercept)) ** 2)
            ss_tot = np.sum(weights * (y - np.mean(y)) ** 2)
            r2 = 1 - ss_res / ss_tot if ss_tot else 0.0
            score = float(annual_return) * float(r2)

            row["annualized_returns"] = annual_return
            row["r2"] = r2
            row["score"] = score

            if len(prices) >= 4:
                recent_returns = [
                    prices[-1] / prices[-2],
                    prices[-2] / prices[-3],
                    prices[-3] / prices[-4],
                ]
                row["recent_return_1"] = float(recent_returns[0])
                row["recent_return_2"] = float(recent_returns[1])
                row["recent_return_3"] = float(recent_returns[2])
                if min(recent_returns) < 0.97:
                    row["score"] = 0.0
                    row["filter_reason"] = "recent_drop"

            row["eligible"] = bool(0 < float(row["score"]) < MAX_SCORE)
            if (not row["filter_reason"]) and (not row["eligible"]):
                row["filter_reason"] = "score_out_of_range"
            rows.append(row)

        result_df = pd.DataFrame(rows)
        if used_price_dates:
            self.price_date_used = max(used_price_dates)
        ranked_df = result_df[result_df["eligible"]].sort_values(by="score", ascending=False).reset_index(drop=True)
        ranked_df["rank"] = np.arange(1, len(ranked_df) + 1)
        selected_codes = ranked_df.head(self.top_n)["code"].tolist()

        result_df["rank"] = np.nan
        for _, series in ranked_df.iterrows():
            result_df.loc[result_df["code"] == series["code"], "rank"] = int(series["rank"])
        result_df["selected"] = result_df["code"].isin(selected_codes)
        result_df = result_df.sort_values(by=["score", "code"], ascending=[False, True]).reset_index(drop=True)
        return result_df, selected_codes


def save_result_csv(result_df, output_dir, trade_date):
    """
    保存完整打分结果到 CSV。
    """
    os.makedirs(output_dir, exist_ok=True)
    output_path = os.path.join(output_dir, "core_asset_rotation_scores_{}.csv".format(trade_date))
    result_df.to_csv(output_path, index=False, encoding="utf-8-sig")
    return output_path


def build_message(selector, result_df, selected_codes, csv_path):
    """
    组装钉钉推送消息。
    """
    selected_lines = []
    if selected_codes:
        selected_df = result_df[result_df["code"].isin(selected_codes)].sort_values(by="rank", ascending=True)
        for _, row in selected_df.iterrows():
            selected_lines.append(
                "{} {} score={:.3f} annual_return={:.3f} r2={:.3f} adaptive_days={}".format(
                    row["code"],
                    row["name"],
                    float(row["score"]),
                    float(row["annualized_returns"]),
                    float(row["r2"]),
                    int(row["adaptive_days"]),
                )
            )
    else:
        selected_lines.append("无符合条件的标的")

    top_preview = result_df.head(min(len(result_df), 5))
    preview_lines = []
    for _, row in top_preview.iterrows():
        preview_lines.append(
            "{} {} score={:.3f} eligible={} selected={} reason={}".format(
                row["code"],
                row["name"],
                float(row["score"]),
                bool(row["eligible"]),
                bool(row["selected"]),
                row["filter_reason"] or "OK",
            )
        )

    return "\n".join(
        [
            "核心资产轮动选股完成",
            "运行日期: {}".format(selector.trade_date),
            "对齐交易日: {}".format(selector.aligned_trade_date),
            "上一交易日: {}".format(selector.previous_trade_date),
            "last_price 模式: {}".format(getattr(selector, "price_mode", "")),
            "last_price 日期: {}".format(selector.price_date_used or "unknown"),
            "选股数量: {}".format(selector.top_n),
            "当前持仓: {}".format(",".join(sorted(selector.current_holds)) if selector.current_holds else "空"),
            "入选结果:",
            "\n".join(selected_lines),
            "打分预览:",
            "\n".join(preview_lines),
            "CSV: {}".format(csv_path),
        ]
    )


def main():
    """
    主执行入口。
    """
    args = parse_args()
    current_holds = [item for item in args.holds.split(",") if item.strip()]
    adj_mode = "none" if bool(args.no_adj) else str(args.adj_mode or "qfq")

    selector = CoreAssetRotationSelector(
        top_n=args.top_n,
        current_holds=current_holds,
        tushare_sleep_sec=args.sleep,
        adj_mode=adj_mode,
        no_adj=args.no_adj,
        debug_prices=args.debug_prices,
        lookback_days=args.lookback_days,
    )
    try:
        result_df, selected_codes = selector.calculate()
    except Exception as exc:
        print(str(exc))
        sys.exit(1)

    csv_path = save_result_csv(result_df, args.output_dir, selector.trade_date)
    message = build_message(selector, result_df, selected_codes, csv_path)
    print(message)

    load_env_file()
    webhook = args.webhook or os.getenv("DINGTALK_WEBHOOK", "")
    secret = args.secret or os.getenv("DINGTALK_SECRET", "")
    if args.no_push:
        print("已启用 --no-push，跳过钉钉推送。")
        return
    push_dingtalk(webhook, secret, message)


if __name__ == "__main__":
    main()
