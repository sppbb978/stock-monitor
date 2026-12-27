"""Streamlit 股票關鍵價位監控工具 (終極修復完整版)。"""

from __future__ import annotations

import base64
import hashlib
import json
import re
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import requests
import streamlit as st
import twstock
import yfinance as yf

# 嘗試載入 ZoneInfo，若環境缺乏 tzdata 則回退至固定時區
try:
    from zoneinfo import ZoneInfo
    TAIPEI_TZ = ZoneInfo("Asia/Taipei")
except Exception:
    TAIPEI_TZ = timezone(timedelta(hours=8))

BASE_DIR = Path(__file__).resolve().parent
WATCHLIST_FILE = BASE_DIR / "watchlist.json"
CONFIG_FILE = BASE_DIR / "config.json"
# 休市節流：休市、盤後或暫時無報價時，不在每次自動更新都重複寫入日誌。
MARKET_CLOSED_LOG_THROTTLE_SECONDS = 30 * 60
GITHUB_WATCHLIST_PATH = "watchlist.json"
GITHUB_SETTINGS_PATH = "settings.json"


def load_json(path: Path, default: dict[str, Any]) -> dict[str, Any]:
    """讀取 JSON；第一次使用或檔案損壞時回傳預設值。"""
    if not path.exists():
        return default.copy()
    try:
        with path.open("r", encoding="utf-8") as file:
            value = json.load(file)
            return value if isinstance(value, dict) else default.copy()
    except (json.JSONDecodeError, OSError):
        return default.copy()


def save_json(path: Path, data: dict[str, Any]) -> None:
    """寫入 JSON 檔案。"""
    try:
        with path.open("w", encoding="utf-8") as file:
            json.dump(data, file, ensure_ascii=False, indent=2)
    except OSError:
        pass


def init_config() -> dict[str, Any]:
    """初始化全域 Config 並存在 Session State 中。"""
    default_config = {
        "line_channel_access_token": "",
        "line_user_id": "",
        "refresh_seconds": 60,
        "monitoring_enabled": False,
    }
    saved_config = load_json(CONFIG_FILE, default_config)
    # 遷移舊設定：GitHub 憑證與 Repo 僅允許存在 Streamlit Secrets，不再寫入 config.json。
    removed_legacy_github_settings = False
    for key in ("github_token", "github_repo", "github_branch"):
        if key in saved_config:
            saved_config.pop(key)
            removed_legacy_github_settings = True
    if removed_legacy_github_settings:
        save_json(CONFIG_FILE, saved_config)
    if "config" not in st.session_state:
        st.session_state.config = saved_config
    else:
        st.session_state.config.update(saved_config)
    if not st.session_state.get("remote_settings_loaded", False):
        remote_refresh = get_remote_refresh_seconds()
        if remote_refresh in (30, 60, 180, 300, 600):
            st.session_state.config["refresh_seconds"] = remote_refresh
        remote_monitoring = get_remote_monitoring_enabled()
        if remote_monitoring is not None:
            st.session_state.config["monitoring_enabled"] = remote_monitoring
        st.session_state.remote_settings_loaded = True
    return st.session_state.config


def update_config(new_settings: dict[str, Any]) -> bool | None:
    """同步更新 Session State 與硬碟中的 config.json。"""
    if "config" not in st.session_state:
        st.session_state.config = {}
    for key in ("github_token", "github_repo", "github_branch"):
        st.session_state.config.pop(key, None)
        new_settings.pop(key, None)
    st.session_state.config.update(new_settings)
    save_json(CONFIG_FILE, st.session_state.config)
    if "refresh_seconds" in new_settings:
        token, repo, _ = github_settings()
        if token and repo:
            return sync_refresh_seconds_to_github(int(new_settings["refresh_seconds"]))
        return None
    return True


def get_remote_refresh_seconds() -> int | None:
    """由 GitHub 還原雲端部署重啟後會消失的重新整理設定。"""
    token, repo, branch = github_settings()
    if not token or not repo:
        return None
    try:
        response = requests.get(
            f"https://api.github.com/repos/{repo}/contents/{GITHUB_SETTINGS_PATH}",
            headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"},
            params={"ref": branch}, timeout=15,
        )
        if response.status_code == 404:
            return None
        response.raise_for_status()
        payload = json.loads(base64.b64decode(response.json().get("content", "")).decode("utf-8"))
        value = int(payload.get("refresh_seconds"))
        return value if value in (30, 60, 180, 300, 600) else None
    except (requests.RequestException, ValueError, TypeError, KeyError):
        return None


def get_remote_monitoring_enabled() -> bool | None:
    """還原雲端部署重啟前最後一次的監控開關狀態。"""
    token, repo, branch = github_settings()
    if not token or not repo:
        return None
    try:
        response = requests.get(
            f"https://api.github.com/repos/{repo}/contents/{GITHUB_SETTINGS_PATH}",
            headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"},
            params={"ref": branch}, timeout=15,
        )
        if response.status_code == 404:
            return None
        response.raise_for_status()
        payload = json.loads(base64.b64decode(response.json().get("content", "")).decode("utf-8"))
        value = payload.get("monitoring_enabled")
        return value if isinstance(value, bool) else None
    except (requests.RequestException, ValueError, TypeError, KeyError):
        return None


def sync_refresh_seconds_to_github(refresh_seconds: int) -> bool:
    """將非敏感的重新整理頻率儲存至 GitHub，供其他電腦及雲端重啟還原。"""
    token, repo, branch = github_settings()
    if not token or not repo:
        return False
    try:
        url = f"https://api.github.com/repos/{repo}/contents/{GITHUB_SETTINGS_PATH}"
        headers = {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"}
        current = requests.get(url, headers=headers, params={"ref": branch}, timeout=15)
        sha = current.json().get("sha") if current.ok else None
        if not current.ok and current.status_code != 404:
            current.raise_for_status()
        settings = {}
        if current.ok:
            try:
                settings = json.loads(base64.b64decode(current.json().get("content", "")).decode("utf-8"))
            except (ValueError, TypeError):
                settings = {}
        settings["refresh_seconds"] = refresh_seconds
        content = json.dumps(settings, indent=2).encode("utf-8")
        payload = {"message": "chore: save refresh interval", "content": base64.b64encode(content).decode("ascii"), "branch": branch}
        if sha:
            payload["sha"] = sha
        response = requests.put(url, headers=headers, json=payload, timeout=15)
        response.raise_for_status()
        return True
    except (requests.RequestException, ValueError):
        return False


def sync_monitoring_enabled_to_github(enabled: bool) -> bool:
    """同步監控開關，讓雲端重啟後仍沿用最後操作。"""
    token, repo, branch = github_settings()
    if not token or not repo:
        return False
    try:
        url = f"https://api.github.com/repos/{repo}/contents/{GITHUB_SETTINGS_PATH}"
        headers = {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"}
        current = requests.get(url, headers=headers, params={"ref": branch}, timeout=15)
        sha = current.json().get("sha") if current.ok else None
        if not current.ok and current.status_code != 404:
            current.raise_for_status()
        settings = {}
        if current.ok:
            try:
                settings = json.loads(base64.b64decode(current.json().get("content", "")).decode("utf-8"))
            except (ValueError, TypeError):
                settings = {}
        settings["monitoring_enabled"] = enabled
        content = json.dumps(settings, indent=2).encode("utf-8")
        payload = {"message": "chore: save monitoring state", "content": base64.b64encode(content).decode("ascii"), "branch": branch}
        if sha:
            payload["sha"] = sha
        response = requests.put(url, headers=headers, json=payload, timeout=15)
        response.raise_for_status()
        return True
    except (requests.RequestException, ValueError):
        return False


def github_secrets() -> tuple[str, str, str]:
    """唯一從部署環境的 Streamlit Secrets 讀取 GitHub 設定。"""
    try:
        return (
            str(st.secrets.get("github_token", "")).strip(),
            str(st.secrets.get("github_repo", "")).strip(),
            str(st.secrets.get("github_branch", "")).strip(),
        )
    except Exception:
        # 未建立 secrets.toml 或 Secrets 格式有誤時，停用 GitHub 同步。
        return "", "", ""


def normalize_github_token(token: str) -> str:
    """接受直接貼上 Token 或帶 Bearer 前綴的格式。"""
    value = token.strip().strip('"').strip("'").strip()
    if value.lower().startswith("bearer "):
        value = value[7:].strip()
    return value


def github_settings() -> tuple[str, str, str]:
    """優先使用本次工作階段手動輸入的設定，否則讀取 Streamlit Secrets。"""
    secret_token, secret_repo, secret_branch = github_secrets()
    return (
        normalize_github_token(str(st.session_state.get("github_token_override") or secret_token)),
        str(st.session_state.get("github_repo_override") or secret_repo).strip(),
        str(st.session_state.get("github_branch_override") or secret_branch or "main").strip(),
    )


def clean_stocks_for_github(stocks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """清理動態快取欄位，避免 GitHub commit 充斥無關歷史變更。"""
    cleaned = []
    for s in stocks:
        item = {
            "symbol": s.get("symbol"),
            "name": s.get("name"),
            "buy_price": s.get("buy_price"),
            "buy_price_2": s.get("buy_price_2"),
            "sell_price": s.get("sell_price"),
            "sell_price_2": s.get("sell_price_2"),
            "notes": s.get("notes", ""),
            "status": s.get("status", "active"),
            "buy_notified": s.get("buy_notified", False),
            "sell_notified": s.get("sell_notified", False),
            "last_alerts": s.get("last_alerts", {}),
            "notifications_enabled": s.get("notifications_enabled", True),
            # 保留上次報價，關閉監控或從 GitHub 還原時仍可顯示最後結果。
            "last_price": s.get("last_price"),
            "last_checked": s.get("last_checked"),
        }
        cleaned.append(item)
    return cleaned


def clear_widget_state():
    """徹底清除表格所有 Widget 的 Session State，防止舊 Key 污染新清單。"""
    prefixes = ("buy_price_", "sell_price_", "notes_", "status_", "archive_", "delete_", "move_")
    for key in list(st.session_state.keys()):
        if any(key.startswith(p) for p in prefixes):
            del st.session_state[key]


def get_remote_watchlist() -> list[dict[str, Any]] | None:
    """從 GitHub 下載已同步的監控清單。"""
    token, repo, branch = github_settings()
    if not token or not repo:
        return None
    try:
        response = requests.get(
            f"https://api.github.com/repos/{repo}/contents/{GITHUB_WATCHLIST_PATH}",
            headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"},
            params={"ref": branch},
            timeout=15,
        )
        if response.status_code == 404:
            return None
        response.raise_for_status()
        encoded_content = response.json().get("content", "")
        payload = json.loads(base64.b64decode(encoded_content).decode("utf-8"))
        stocks = payload.get("stocks", [])
        return stocks if isinstance(stocks, list) else None
    except Exception:
        return None


def sync_watchlist_to_github(stocks: list[dict[str, Any]], force: bool = False) -> tuple[bool, str]:
    """將清單上傳至 GitHub，回報失敗原因供介面顯示。"""
    token, repo, branch = github_settings()
    if not token or not repo:
        return False, "尚未設定 GitHub Token 或 Repo。"

    # 同一個失效 Token 在本次工作階段只嘗試一次；Token 更新後會自動恢復同步。
    token_fingerprint = hashlib.sha256(token.encode("utf-8")).hexdigest()
    if st.session_state.get("github_auth_failed"):
        if st.session_state.get("github_auth_failed_token") == token_fingerprint and not force:
            return False, "GitHub Token 驗證失敗，已略過自動同步；更新 Token 後會自動恢復。"
        if st.session_state.get("github_auth_failed_token") != token_fingerprint:
            st.session_state.pop("github_auth_failed", None)
            st.session_state.pop("github_auth_failed_token", None)

    try:
        url = f"https://api.github.com/repos/{repo}/contents/{GITHUB_WATCHLIST_PATH}"
        headers = {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"}
        current = requests.get(url, headers=headers, params={"ref": branch}, timeout=15)
        if current.status_code == 401:
            st.session_state["github_auth_failed"] = True
            st.session_state["github_auth_failed_token"] = token_fingerprint
            return False, "GitHub 拒絕了 Token（401 Bad credentials）。已停止自動同步；更新 Token 後會自動恢復。"
        sha = current.json().get("sha") if current.ok else None
        if not current.ok and current.status_code != 404:
            current.raise_for_status()

        cleaned_stocks = clean_stocks_for_github(stocks)
        content = json.dumps({"stocks": cleaned_stocks}, ensure_ascii=False, indent=2).encode("utf-8")
        payload: dict[str, Any] = {
            "message": "chore: sync stock watchlist",
            "content": base64.b64encode(content).decode("ascii"),
            "branch": branch,
        }
        if sha:
            payload["sha"] = sha
        response = requests.put(url, headers=headers, json=payload, timeout=15)
        if response.status_code == 401:
            st.session_state["github_auth_failed"] = True
            st.session_state["github_auth_failed_token"] = token_fingerprint
            return False, "GitHub 拒絕了 Token（401 Bad credentials）。已停止自動同步；更新 Token 後會自動恢復。"
        response.raise_for_status()
        return True, ""
    except requests.HTTPError as error:
        response = error.response
        detail = ""
        if response is not None:
            try:
                detail = str(response.json().get("message", ""))
            except ValueError:
                detail = response.text[:300]
            if response.status_code == 401:
                return False, "GitHub 拒絕了 Token（401 Bad credentials）。Token 無效、已撤銷或已過期；Repo 名稱不會造成此 401。請建立新 Token 並在上方輸入後套用。"
            if response.status_code == 404:
                return False, f"找不到 Repo、分支或檔案（404）：{detail or response.reason}。請確認 owner/repository 與分支名稱。"
            return False, f"GitHub API HTTP {response.status_code}: {detail or response.reason}"
        return False, f"GitHub API 請求失敗：{error}"
    except (requests.RequestException, ValueError) as error:
        return False, f"GitHub 同步失敗：{error}"


def load_watchlist() -> list[dict[str, Any]]:
    """讀取本地 Watchlist，首次進入頁面時嘗試由 GitHub 還原。"""
    data = load_json(WATCHLIST_FILE, {"stocks": []})
    stocks = data.get("stocks", []) if isinstance(data.get("stocks"), list) else []
    # 相容舊版 buy_prices=[第一批, 第二批] 與 note 欄位，避免再次遺失歷史設定。
    for stock in stocks:
        legacy_buy_prices = stock.get("buy_prices")
        if isinstance(legacy_buy_prices, list):
            stock.setdefault("buy_price", legacy_buy_prices[0] if legacy_buy_prices else None)
            stock.setdefault("buy_price_2", legacy_buy_prices[1] if len(legacy_buy_prices) > 1 else None)
        if "notes" not in stock and "note" in stock:
            stock["notes"] = str(stock.get("note") or "")

    # 每個瀏覽器工作階段只從遠端同步一次，讓不同電腦載入最新清單。
    # 之後的編輯由 save_watchlist 即時推送，避免每次 rerun 覆蓋本機編輯。
    if not stocks and not st.session_state.get("remote_watchlist_loaded", False):
        try:
            remote_stocks = get_remote_watchlist()
            if remote_stocks is not None:
                stocks = remote_stocks
                save_json(WATCHLIST_FILE, {"stocks": stocks})
                clear_widget_state()
        except Exception:
            pass
        st.session_state.remote_watchlist_loaded = True
    elif not st.session_state.get("remote_watchlist_loaded", False):
        try:
            remote_stocks = get_remote_watchlist()
            if remote_stocks is not None:
                stocks = remote_stocks
                save_json(WATCHLIST_FILE, {"stocks": stocks})
                clear_widget_state()
        except Exception:
            pass
        st.session_state.remote_watchlist_loaded = True
    return stocks


def save_watchlist(stocks: list[dict[str, Any]]) -> None:
    """儲存清單到本地與 GitHub。"""
    save_json(WATCHLIST_FILE, {"stocks": stocks})
    ok, error = sync_watchlist_to_github(stocks)
    st.session_state.github_last_sync_error = "" if ok else error


def sort_watchlist_by_status(stocks: list[dict[str, Any]]) -> None:
    """維持啟用、暫停、庫藏三組順序，組內保留手動排序。"""
    status_order = {"active": 0, "paused": 1, "archived": 2}
    stocks.sort(key=lambda stock: status_order.get(stock.get("status", "active"), 0))


def apply_table_action(stocks: list[dict[str, Any]], symbol: str, action: str) -> None:
    """處理原生操作按鈕，儲存成功後立即重繪清單。"""
    if action not in {"toggle", "archive", "unarchive", "delete", "up", "down"}:
        return
    index = next((i for i, stock in enumerate(stocks) if str(stock.get("symbol", "")).upper() == symbol), None)
    if index is None:
        return

    changed = False
    if action == "toggle":
        old_status = stocks[index].get("status", "active")
        stocks[index]["status"] = "paused" if old_status == "active" else "active"
        item = stocks.pop(index)
        if old_status == "active":
            first_archived = next((i for i, stock in enumerate(stocks) if stock.get("status") == "archived"), len(stocks))
            stocks.insert(first_archived, item)
        else:
            first_paused = next((i for i, stock in enumerate(stocks) if stock.get("status") == "paused"), len(stocks))
            stocks.insert(first_paused, item)
        changed = True
    elif action == "archive":
        stocks[index]["status"] = "archived"
        item = stocks.pop(index)
        stocks.append(item)
        changed = True
    elif action == "unarchive":
        stocks[index]["status"] = "active"
        item = stocks.pop(index)
        first_archived = next((i for i, stock in enumerate(stocks) if stock.get("status") == "archived"), len(stocks))
        stocks.insert(first_archived, item)
        changed = True
    elif action == "delete":
        stocks.pop(index)
        changed = True
    else:
        destination = index - 1 if action == "up" else index + 1
        same_status = stocks[index].get("status", "active")
        if 0 <= destination < len(stocks) and stocks[destination].get("status", "active") == same_status:
            stocks[index], stocks[destination] = stocks[destination], stocks[index]
            changed = True

    if changed:
        sort_watchlist_by_status(stocks)
        save_watchlist(stocks)
        st.rerun(scope="fragment")


def taiwan_yfinance_symbol(stock_code: str) -> str:
    """依 twstock 判斷上市(.TW)或上櫃(.TWO)。"""
    stock_info = twstock.codes.get(stock_code)
    if stock_info and stock_info.market == "上櫃":
        return f"{stock_code}.TWO"
    return f"{stock_code}.TW"


def normalize_stock_symbol(raw_symbol: str) -> str:
    """支援 4~6 位數台股代碼、ETF 與中文模糊搜尋。"""
    symbol = raw_symbol.strip().upper()

    if re.fullmatch(r"\d{4,6}[A-Z]?", symbol):
        return taiwan_yfinance_symbol(symbol)

    if re.search(r"[\u4e00-\u9fff]", raw_symbol):
        search_kw = raw_symbol.strip()
        matched_stocks = [
            info for info in twstock.codes.values() if search_kw in info.name
        ]
        if not matched_stocks:
            raise ValueError(f"找不到包含「{raw_symbol}」的台股名稱，請嘗試輸入完整代碼。")
        return taiwan_yfinance_symbol(matched_stocks[0].code)

    return symbol


def display_stock_symbol(symbol: str) -> str:
    """畫面與通知僅顯示股票代碼，隱藏 yfinance 市場後綴。"""
    return re.sub(r"\.(?:TW|TWO)$", "", symbol, flags=re.IGNORECASE)


@st.cache_data(ttl=86400, show_spinner=False)
def get_stock_name(symbol: str) -> str:
    """取得股票名稱 (修正未知名稱避免無效重試)。"""
    taiwan_match = re.fullmatch(r"(\d{4,6}[A-Z]?)\.(?:TW|TWO)", symbol.upper())
    if taiwan_match:
        stock_info = twstock.codes.get(taiwan_match.group(1))
        if stock_info:
            return stock_info.name

    try:
        ticker = yf.Ticker(symbol)
        info = ticker.info
        name = str(info.get("longName") or info.get("shortName") or "")
        return name if name else symbol
    except Exception:
        return symbol


@st.cache_data(ttl=45, show_spinner=False)
def fetch_latest_prices(symbols: tuple[str, ...]) -> dict[str, float]:
    """批次拉取多檔股票最新價格 (修復 FastInfo 物件屬性讀取)。"""
    if not symbols:
        return {}

    prices: dict[str, float] = {}
    try:
        data = yf.download(tickers=list(symbols), period="1d", interval="1m", progress=False)

        if not data.empty and "Close" in data:
            close_data = data["Close"]
            for sym in symbols:
                try:
                    if len(symbols) == 1:
                        series = close_data.dropna()
                        if not series.empty:
                            val = series.iloc[-1]
                            prices[sym] = float(val.iloc[0]) if hasattr(val, "iloc") else float(val)
                    else:
                        if sym in close_data:
                            series = close_data[sym].dropna()
                            if not series.empty:
                                prices[sym] = float(series.iloc[-1])
                except Exception:
                    pass

        # 針對沒抓到 1m 價格的股票，使用 FastInfo 屬性或 5d 歷史退回
        missing_symbols = [s for s in symbols if s not in prices]
        for sym in missing_symbols:
            try:
                ticker = yf.Ticker(sym)
                fast_info = ticker.fast_info
                fast_price = getattr(fast_info, "last_price", None) or getattr(
                    fast_info, "regular_market_previous_close", None
                )
                if fast_price is not None:
                    prices[sym] = float(fast_price)
                else:
                    hist = ticker.history(period="5d", interval="1d")
                    if not hist.empty and not hist["Close"].dropna().empty:
                        prices[sym] = float(hist["Close"].dropna().iloc[-1])
            except Exception:
                pass
    except Exception:
        pass

    return prices


def send_line_message(channel_access_token: str, user_id: str, message: str) -> None:
    """透過 LINE Messaging API 發送 Push Message。"""
    response = requests.post(
        "https://api.line.me/v2/bot/message/push",
        headers={
            "Authorization": f"Bearer {channel_access_token}",
            "Content-Type": "application/json",
        },
        json={
            "to": user_id,
            "messages": [{"type": "text", "text": message}],
            "notificationDisabled": False,
        },
        timeout=15,
    )
    response.raise_for_status()


def get_line_quota(channel_access_token: str) -> tuple[int, int] | None:
    """取得 LINE 官方帳號本月訊息額度與已使用量。"""
    headers = {"Authorization": f"Bearer {channel_access_token}"}
    try:
        quota = requests.get("https://api.line.me/v2/bot/message/quota", headers=headers, timeout=10)
        usage = requests.get("https://api.line.me/v2/bot/message/quota/consumption", headers=headers, timeout=10)
        quota.raise_for_status()
        usage.raise_for_status()
        limit = int(quota.json().get("value", 0))
        used = int(usage.json().get("totalUsage", 0))
        return limit, max(0, limit - used)
    except (requests.RequestException, ValueError, TypeError):
        return None


def line_user_ids(config: dict[str, Any]) -> list[str]:
    """將逗號（或換行）分隔的 LINE User ID 正規化並去除重複值。"""
    raw_ids = str(config.get("line_user_id", "")).replace("\n", ",").split(",")
    return list(dict.fromkeys(user_id.strip() for user_id in raw_ids if user_id.strip()))


def can_notify(stock: dict[str, Any], alert_type: str, now: float) -> bool:
    """同一標的、同一目標價每天最多通知一次。"""
    last_alerts = stock.get("last_alerts", {})
    last_sent = last_alerts.get(alert_type)
    if not last_sent:
        return True
    try:
        sent_day = datetime.fromtimestamp(float(last_sent), TAIPEI_TZ).date()
    except (TypeError, ValueError, OSError):
        return True
    return sent_day != datetime.fromtimestamp(now, TAIPEI_TZ).date()


def should_report_market_closed(symbol: str, now: float) -> bool:
    """休市節流：同一標的沒有即時價格時，每 30 分鐘才提示一次。"""
    key = f"market_closed_report_{symbol}"
    last_reported = float(st.session_state.get(key, 0))
    if now - last_reported < MARKET_CLOSED_LOG_THROTTLE_SECONDS:
        return False
    st.session_state[key] = now
    return True


def reset_notification_state(stock: dict[str, Any], alert_type: str) -> None:
    """目標價變更後，清除該方向的已通知狀態。"""
    stock[f"{alert_type}_notified"] = False
    stock.setdefault("last_alerts", {}).pop(alert_type, None)


def run_monitor(stocks: list[dict[str, Any]], config: dict[str, Any]) -> list[str]:
    """檢查所有股票，優化到價提醒與冷卻機制。"""
    messages: list[str] = []
    channel_access_token = str(config.get("line_channel_access_token", "")).strip()
    user_ids = line_user_ids(config)
    now = time.time()
    notification_state_changed = False
    quote_state_changed = False

    # 暫停與庫藏股票仍更新報價；庫藏股票不參與到價通知。
    active_symbols = [str(s.get("symbol", "")).upper() for s in stocks if s.get("symbol")]

    fetched_prices = fetch_latest_prices(tuple(active_symbols))

    for stock in stocks:
        symbol = str(stock.get("symbol", "")).upper()
        # 名稱由監控清單保存；不在每次檢查時重新查詢，以免通知流程受網路查詢影響。
        stock_name = str(stock.get("name") or "").strip()
        price = fetched_prices.get(symbol)
        if price is None:
            # 休市節流：保留休市／無報價提示，但避免自動刷新時洗版。
            if should_report_market_closed(symbol, now):
                messages.append(f"⚪ {symbol}: 休市中或暫時無法取得即時價格")
            continue

        checked_at = datetime.now(TAIPEI_TZ).strftime("%H:%M")
        if stock.get("last_price") != price or stock.get("last_checked") != checked_at:
            stock["last_price"] = price
            stock["last_checked"] = checked_at
            quote_state_changed = True
        messages.append(f"🔹 {symbol}: {price:,.2f}")

        if stock.get("status", "active") != "active":
            state_label = "已移至庫藏區" if stock.get("status") == "archived" else "LINE 通知已暫停"
            messages.append(f"🔕 {symbol}: {state_label}")
            continue

        # 新增標的只提供顏色提醒；舊標的每個目標價每日最多通知一次。
        if stock.get("notifications_enabled", True) is False:
            continue
        buy_price = stock.get("buy_price")
        buy_price_2 = stock.get("buy_price_2")
        sell_price = stock.get("sell_price")
        sell_price_2 = stock.get("sell_price_2")

        alerts: list[tuple[str, float]] = []

        if buy_price is not None and float(buy_price) > 0 and price <= float(buy_price):
            if can_notify(stock, "buy", now):
                alerts.append(("buy", float(buy_price)))

        if buy_price_2 is not None and float(buy_price_2) > 0 and price <= float(buy_price_2):
            if can_notify(stock, "buy_2", now):
                alerts.append(("buy_2", float(buy_price_2)))

        if sell_price is not None and float(sell_price) > 0 and price >= float(sell_price):
            if can_notify(stock, "sell", now):
                alerts.append(("sell", float(sell_price)))

        if sell_price_2 is not None and float(sell_price_2) > 0 and price >= float(sell_price_2):
            if can_notify(stock, "sell_2", now):
                alerts.append(("sell_2", float(sell_price_2)))

        for alert_type, target in alerts:
            verb = "第 2 批買入" if alert_type == "buy_2" else (
                "第 1 批買入" if alert_type == "buy" else ("第 2 批賣出" if alert_type == "sell_2" else "第 1 批賣出")
            )
            # 與既有 LINE 推播格式一致：名稱優先、代碼置於括號，並附上操作備註。
            display_symbol = display_stock_symbol(symbol)
            stock_label = f"{stock_name} ({display_symbol})" if stock_name else display_symbol
            text_lines = [
                f"📈 {stock_label} 已觸發{verb}價提醒",
                f"目前價格：{price:,.2f}",
                f"目標價格：{target:,.2f}",
            ]
            notes = str(stock.get("notes") or "").strip()
            if notes:
                text_lines.append(f"備註：{notes}")
            text = "\n".join(text_lines)

            if channel_access_token and user_ids:
                try:
                    for user_id in user_ids:
                        send_line_message(channel_access_token, user_id, text)
                    stock[f"{alert_type}_notified"] = True
                    stock.setdefault("last_alerts", {})[alert_type] = now
                    notification_state_changed = True
                    messages.append(f"✅ 已發送 LINE：{symbol} {verb}價提醒")
                except Exception as e:
                    messages.append(f"❌ {symbol} LINE 發送失敗：{e}")
            else:
                stock.setdefault("last_alerts", {})[alert_type] = now
                messages.append(f"🔔 {symbol} 已觸發{verb}價（未設定 LINE 憑證）")

    if notification_state_changed:
        save_watchlist(stocks)
    elif quote_state_changed:
        # 報價快取寫回本機，避免關閉監控或頁面重整後遺失；不因每次報價檢查推送 GitHub。
        save_json(WATCHLIST_FILE, {"stocks": stocks})

    return messages


# --- 介面渲染 ---

st.set_page_config(page_title="股票到價提醒", page_icon="📈", layout="wide")
st.markdown(
    """<style>
    /* 以直接輸入為主，收起 number_input 預設的加減控制鈕 */
    div[data-testid="stNumberInput"] button { display: none; }
    div[data-testid="stNumberInput"] input { text-align: right; }
    /* 清單專用的緊湊排版：縮小欄距、欄位內距與操作鈕高度。 */
    /* 徹底移除 Streamlit 欄位及其內部 block 的隱形留白。 */
    [data-testid="stHorizontalBlock"] { gap: 2px !important; column-gap: 2px !important; row-gap: 0 !important; }
    [data-testid="stHorizontalBlock"] > div { gap: 0 !important; column-gap: 0 !important; row-gap: 0 !important; }
    [data-testid="stHorizontalBlock"] > [data-testid="stColumn"],
    [data-testid="stHorizontalBlock"] > [data-testid="column"],
    [data-testid="stColumn"], [data-testid="column"] {
        min-width: 0 !important; margin: 0 !important; padding: 0 !important;
    }
    [data-testid="stColumn"] div, [data-testid="column"] div,
    .stVerticalBlock, div[data-testid="element-container"] {
        margin: 0 !important; padding: 0 !important;
    }
    div[data-testid="stButton"] { margin: 0 !important; padding: 0 !important; }
    div[data-testid="stButton"] > button { width: 100% !important; min-width: 0 !important; min-height: 1.55rem; height: 1.55rem; padding: 0; font-size: .75rem; line-height: 1; }
    div[data-testid="stNumberInput"], div[data-testid="stTextInput"],
    div[data-testid="stNumberInput"] > div, div[data-testid="stTextInput"] > div {
        margin: 0 !important; padding: 0 !important;
    }
    div[data-testid="stNumberInput"] input, div[data-testid="stTextInput"] input { min-height: 1.7rem; margin: 0 !important; padding: .05rem .15rem !important; }
    .stock-actions { display: flex !important; flex-flow: row nowrap !important; align-items: center !important; justify-content: space-between !important; gap: .12rem !important; min-width: 0 !important; white-space: nowrap !important; }
    .stock-action { display: inline-flex !important; flex: 1 1 0 !important; min-width: 0 !important; height: 1.55rem !important; align-items: center !important; justify-content: center !important; padding: 0 !important; border: 1px solid rgba(151, 166, 195, .35) !important; border-radius: .35rem !important; color: inherit !important; text-decoration: none !important; font-size: .78rem !important; line-height: 1 !important; }
    .stock-action:hover { background: rgba(255, 255, 255, .10) !important; border-color: rgba(255, 255, 255, .65) !important; }
    .price-buy-1, .price-buy-2, .price-sell-1, .price-sell-2 {
        display: inline-block; min-width: 4.4rem; text-align: right; padding: .15rem .4rem;
        border-radius: .3rem; font-weight: 800; color: #111;
    }
    .price-buy-1 { background: #ffcc00; }
    .price-buy-2 { background: #20b14b; color: #fff; }
    .price-sell-1 { background: #ff91b5; }
    .price-sell-2 { background: #a53caf; color: #fff; }
    </style>""",
    unsafe_allow_html=True,
)
st.title("📈 股票關鍵價位監控")
st.caption("到價 LINE 提醒與即時價格對照")

config = init_config()
stocks = load_watchlist()
sort_watchlist_by_status(stocks)

with st.sidebar:
    st.header("新增股票")
    st.caption("支援 4~6 位代碼（如 2330、00878）、中文名稱（如 台積電）或美股（如 NVDA）")
    with st.form("add_stock_form", clear_on_submit=True):
        stock_input = st.text_input("股票代碼／名稱", placeholder="例如：2330、00878、台積電、NVDA")
        buy_price = st.number_input("第 1 批買入價（0 代表不設定）", min_value=0.0, value=0.0, step=0.01)
        buy_price_2 = st.number_input("第 2 批買入價（0 代表不設定）", min_value=0.0, value=0.0, step=0.01)
        sell_price = st.number_input("第 1 批賣出價（0 代表不設定）", min_value=0.0, value=0.0, step=0.01)
        sell_price_2 = st.number_input("第 2 批賣出價（0 代表不設定）", min_value=0.0, value=0.0, step=0.01)
        notes = st.text_input("決策思維／進出場備註（選填）")
        add_clicked = st.form_submit_button("新增股票", use_container_width=True)

    if add_clicked:
        if not stock_input.strip():
            st.error("請輸入股票代碼。")
        elif buy_price == 0 and buy_price_2 == 0 and sell_price == 0 and sell_price_2 == 0:
            st.error("請至少設定一個價格。")
        else:
            try:
                symbol = normalize_stock_symbol(stock_input)
                if any(item.get("symbol", "").upper() == symbol for item in stocks):
                    st.error("此股票代碼已在監控清單中。")
                else:
                    stocks.append({
                        "symbol": symbol,
                        "name": get_stock_name(symbol),
                        "buy_price": round(buy_price, 4) if buy_price > 0 else None,
                        "buy_price_2": round(buy_price_2, 4) if buy_price_2 > 0 else None,
                        "sell_price": round(sell_price, 4) if sell_price > 0 else None,
                        "sell_price_2": round(sell_price_2, 4) if sell_price_2 > 0 else None,
                        "notes": notes.strip(),
                        "status": "active",
                        "buy_notified": False,
                        "sell_notified": False,
                        "last_alerts": {},
                        "notifications_enabled": False,
                    })
                    save_watchlist(stocks)
                    st.success(f"已加入 {symbol}")
                    st.rerun()
            except ValueError as error:
                st.error(str(error))

    st.divider()
    with st.expander("💾 備份與 GitHub 同步", expanded=False):
        st.download_button(
            "匯出監控清單 JSON",
            data=json.dumps({"stocks": clean_stocks_for_github(stocks)}, ensure_ascii=False, indent=2),
            file_name="watchlist-backup.json",
            mime="application/json",
            use_container_width=True,
        )
        backup_file = st.file_uploader("匯入監控清單 JSON", type=["json"])
        if backup_file and st.button("匯入並覆蓋目前清單", use_container_width=True):
            try:
                backup_data = json.loads(backup_file.getvalue().decode("utf-8"))
                imported_stocks = backup_data.get("stocks")
                if not isinstance(imported_stocks, list):
                    raise ValueError("備份檔案缺少 stocks 清單。")
                save_watchlist(imported_stocks)
                clear_widget_state()
                st.success("監控清單已匯入。")
                st.rerun()
            except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as error:
                st.error(f"無法匯入備份：{error}")

        secret_token, secret_repo, secret_branch = github_secrets()
        active_token, active_repo, active_branch = github_settings()
        with st.form("github_connection_form"):
            st.caption("401 Bad credentials 代表 Token 無效或已撤銷；更新後按套用，再執行檢查與上傳。")
            use_secret_token = st.checkbox(
                "使用 Streamlit Secrets 中的 Token",
                value=False,
            )
            github_token_input = st.text_input(
                "GitHub Token（需有目標 Repo 的 Contents 讀寫權限）",
                value=st.session_state.get("github_token_override", ""),
                type="password",
                placeholder="貼上新 Token（可含 Bearer 前綴）",
                disabled=use_secret_token,
            )
            github_repo_input = st.text_input(
                "GitHub Repo（owner/repository）",
                value=st.session_state.get("github_repo_override") or secret_repo,
                placeholder="例如：username/stock-monitor",
            )
            github_branch_input = st.text_input(
                "分支",
                value=st.session_state.get("github_branch_override") or secret_branch or "main",
            )
            github_settings_saved = st.form_submit_button("套用 GitHub 設定")
        if github_settings_saved:
            st.session_state.github_token_override = "" if use_secret_token else normalize_github_token(github_token_input)
            st.session_state.github_repo_override = github_repo_input.strip()
            st.session_state.github_branch_override = github_branch_input.strip() or "main"
            st.success("本次工作階段已套用 GitHub 設定。")
            st.rerun()

        active_token, active_repo, active_branch = github_settings()
        if active_token and active_repo:
            st.caption(f"目前目標：{active_repo}（{active_branch}）")
            if st.button("檢查 GitHub Token／Repo／分支", use_container_width=True):
                try:
                    check = requests.get(
                        f"https://api.github.com/repos/{active_repo}/branches/{active_branch}",
                        headers={"Authorization": f"Bearer {active_token}", "Accept": "application/vnd.github+json"},
                        timeout=15,
                    )
                    check.raise_for_status()
                    st.success("Token、Repo 與分支有效，且可讀取分支。")
                except requests.HTTPError as error:
                    response = error.response
                    try:
                        detail = response.json().get("message", "") if response is not None else str(error)
                    except ValueError:
                        detail = response.text[:300] if response is not None else str(error)
                    status = response.status_code if response is not None else "?"
                    if status == 401:
                        st.error("GitHub 回覆 401 Bad credentials：目前選用的 Token 無效、已撤銷或已過期。這不是 Repo 名稱錯誤；請貼上新 Token 並套用。")
                    elif status == 404:
                        st.error(f"GitHub 回覆 404：找不到 Repo 或分支，請檢查 owner/repository 與分支名稱。{detail}")
                    else:
                        st.error(f"GitHub 檢查失敗（HTTP {status}）：{detail}")
                except requests.RequestException as error:
                    st.error(f"GitHub 連線失敗：{error}")
            if st.button("🔄 手動上傳目前清單至 GitHub", use_container_width=True):
                ok, error = sync_watchlist_to_github(stocks, force=True)
                st.session_state.github_last_sync_error = "" if ok else error
                if ok:
                    st.success("監控清單已上傳至 GitHub。")
                else:
                    st.error(error)
            last_sync_error = st.session_state.get("github_last_sync_error", "")
            if last_sync_error:
                st.warning(f"最近一次自動同步失敗：{last_sync_error}")
            elif "github_last_sync_error" in st.session_state and not last_sync_error:
                st.caption("最近一次清單同步成功。")
        else:
            st.warning("尚未設定 GitHub Token 或 Repo；清單只儲存在目前執行環境。")

    with st.popover("⚙️ 系統設定", use_container_width=True):
        with st.form("system_settings_form"):
            refresh_seconds = st.selectbox(
                "重新整理頻率",
                options=[30, 60, 180, 300, 600],
                index=[30, 60, 180, 300, 600].index(int(config.get("refresh_seconds", 60)))
                if int(config.get("refresh_seconds", 60)) in [30, 60, 180, 300, 600] else 1,
                format_func=lambda seconds: f"{seconds // 60} 分鐘" if seconds >= 60 else f"{seconds} 秒",
            )
            if st.form_submit_button("儲存系統設定", use_container_width=True):
                synced = update_config({"refresh_seconds": refresh_seconds})
                if synced is False:
                    st.warning("本機已儲存，但 GitHub 同步失敗；雲端重啟後可能無法還原此設定。")
                elif synced is None:
                    st.info("設定已儲存在目前執行環境；未設定 GitHub Secrets 時，雲端重啟後無法保證保留。")
                else:
                    st.success("重新整理頻率已儲存並同步至 GitHub。")
                st.rerun()

    with st.popover("⚙️ LINE 設定", use_container_width=True):
        st.caption("儲存憑證或發送測試通知。")
        line_channel_access_token = st.text_input(
            "LINE Channel Access Token",
            value=config.get("line_channel_access_token", ""),
            type="password",
            key="line_channel_access_token_input",
        )
        line_user_id = st.text_input(
            "LINE User ID（可用逗號分隔多位）",
            value=config.get("line_user_id", ""),
            type="password",
            key="line_user_id_input",
        )
        save_config = st.button("儲存 LINE 設定", use_container_width=True)
        test_line_message = st.button("🧪 發送測試通知", use_container_width=True)

        if save_config:
            update_config({
                "line_channel_access_token": line_channel_access_token.strip(),
                "line_user_id": line_user_id.strip(),
            })
            st.success("LINE 設定已儲存。")
            st.rerun()

        if line_channel_access_token.strip():
            quota_info = get_line_quota(line_channel_access_token.strip())
            if quota_info:
                quota_limit, quota_remaining = quota_info
                st.caption(f"LINE 本月免費推播剩餘：{quota_remaining}/{quota_limit}")
                if quota_remaining <= 10:
                    st.warning(f"免費推播額度只剩 {quota_remaining} 則，請留意使用量。")
            else:
                st.caption("目前無法讀取 LINE 訊息額度；請確認 Token 權限或方案額度。")

        if test_line_message:
            try:
                test_ids = [item.strip() for item in line_user_id.replace("\n", ",").split(",") if item.strip()]
                if not line_channel_access_token.strip() or not test_ids:
                    raise ValueError("請先輸入 LINE Channel Access Token 與 LINE User ID。")
                for test_id in test_ids:
                    send_line_message(line_channel_access_token.strip(), test_id, "LINE 機器人連線成功測試！")
                st.success("測試通知已發送。")
            except (requests.RequestException, ValueError) as error:
                st.error(f"測試通知發送失敗：{error}")

# 主監控區域
refresh_seconds = int(config.get("refresh_seconds", 60))
monitoring = st.toggle(
    f"啟動監控（每 {refresh_seconds // 60} 分鐘檢查一次）" if refresh_seconds >= 60 else f"啟動監控（每 {refresh_seconds} 秒檢查一次）",
    value=bool(config.get("monitoring_enabled", False)),
    key="monitoring",
)
if monitoring != bool(config.get("monitoring_enabled", False)):
    config["monitoring_enabled"] = monitoring
    save_json(CONFIG_FILE, config)
    sync_monitoring_enabled_to_github(monitoring)

@st.fragment(run_every=timedelta(seconds=refresh_seconds) if monitoring else None)
def render_monitoring_section(watchlist: list[dict[str, Any]], settings: dict[str, Any]) -> None:
    """只重繪監控區，避免定時報價檢查觸發整頁 rerun。"""
    st.subheader("監控清單")
    if not watchlist:
        st.info("尚未加入任何股票。")
        return

    save_refresh = st.button("💾 儲存/重新整理", type="primary")
    if monitoring or save_refresh:
        monitor_messages = run_monitor(watchlist, settings)
        log_column, sort_column = st.columns([2.2, 1.3], gap="small")
        with log_column:
            with st.expander("🔍 即時檢查日誌", expanded=False):
                for msg in monitor_messages:
                    st.write(msg)
        with sort_column:
            sort_mode = st.radio("排序", ["手動排序", "依代碼排序"], horizontal=True, label_visibility="collapsed")
    else:
        st.caption("監控目前已停止；可按「💾 儲存/重新整理」手動刷新報價。")
        sort_mode = st.radio("排序", ["手動排序", "依代碼排序"], horizontal=True, label_visibility="collapsed")

    column_widths = [0.46, 0.68, 0.88, 0.88, 0.88, 0.88, 0.56, 0.50, 2.02, 2.05]
    header = st.columns(column_widths, gap="small")
    titles = ("**股票代碼**", "**股票名稱**", "<span style='color:#00c853; font-weight:bold;'>第 1 批買入</span>", "<span style='color:#00c853; font-weight:bold;'>第 2 批買入</span>", "<span style='color:#ff5252; font-weight:bold;'>第 1 批賣出</span>", "<span style='color:#ff5252; font-weight:bold;'>第 2 批賣出</span>", "**最新價格**", "**最後檢查**", "**決策思維／進出場備註**", "**操作**")
    for column, title in zip(header, titles):
        column.markdown(title, unsafe_allow_html=True)

    def render_stock_row(stock: dict[str, Any]) -> bool:
        row_changed = False
        columns = st.columns(column_widths, gap="small")
        symbol = str(stock.get("symbol", "-"))
        columns[0].write(display_stock_symbol(symbol))
        name = stock.get("name") or get_stock_name(symbol)
        stock["name"] = name
        columns[1].write(name)

        current_buy = float(stock.get("buy_price") or 0.0)
        current_buy_2 = float(stock.get("buy_price_2") or 0.0)
        current_sell = float(stock.get("sell_price") or 0.0)
        current_sell_2 = float(stock.get("sell_price_2") or 0.0)
        new_prices = (
            columns[2].number_input("第 1 批買入價", min_value=0.0, value=current_buy, step=0.01, label_visibility="collapsed", key=f"buy_price_{symbol}"),
            columns[3].number_input("第 2 批買入價", min_value=0.0, value=current_buy_2, step=0.01, label_visibility="collapsed", key=f"buy_price_2_{symbol}"),
            columns[4].number_input("第 1 批賣出價", min_value=0.0, value=current_sell, step=0.01, label_visibility="collapsed", key=f"sell_price_{symbol}"),
            columns[5].number_input("第 2 批賣出價", min_value=0.0, value=current_sell_2, step=0.01, label_visibility="collapsed", key=f"sell_price_2_{symbol}"),
        )
        price = stock.get("last_price")
        price_markup = "-"
        if price is not None:
            numeric_price = float(price)
            triggered = []
            for target, css_class in ((current_buy, "price-buy-1"), (current_buy_2, "price-buy-2")):
                if target > 0 and numeric_price <= target:
                    triggered.append((abs(numeric_price - target), css_class))
            for target, css_class in ((current_sell, "price-sell-1"), (current_sell_2, "price-sell-2")):
                if target > 0 and numeric_price >= target:
                    triggered.append((abs(numeric_price - target), css_class))
            css_class = min(triggered, key=lambda item: item[0])[1] if triggered else ""
            price_markup = f"<span class='{css_class}'>{numeric_price:,.2f}</span>" if css_class else f"{numeric_price:,.2f}"
        columns[6].markdown(price_markup, unsafe_allow_html=True)
        checked_at = str(stock.get("last_checked", "尚未檢查"))
        time_match = re.search(r"(\d{1,2}:\d{2})(?::\d{2})?", checked_at)
        columns[7].write(time_match.group(1) if time_match else checked_at)
        new_notes = columns[8].text_input("決策思維／進出場備註", value=str(stock.get("notes", "")), label_visibility="collapsed", key=f"notes_{symbol}", placeholder="例：突破後分批進場")

        for field, alert_type, new_price in zip(("buy_price", "buy_price_2", "sell_price", "sell_price_2"), ("buy", "buy_2", "sell", "sell_2"), new_prices):
            normalized_price = None if new_price <= 0 else round(float(new_price), 4)
            if stock.get(field) != normalized_price:
                stock[field] = normalized_price
                reset_notification_state(stock, alert_type)
                row_changed = True
        if stock.get("notes", "") != new_notes.strip():
            stock["notes"] = new_notes.strip()
            row_changed = True

        status = stock.get("status", "active")
        action_columns = columns[9].columns(5, gap="small")
        status_label = "移出庫藏" if status == "archived" else ("🔕" if status == "paused" else "🔔")
        status_help = "移回監控清單並啟用通知" if status == "archived" else ("恢復 LINE 到價通知" if status == "paused" else "暫停 LINE 通知並移到清單底部")
        if action_columns[0].button(status_label, key=f"status_{symbol}", help=status_help, use_container_width=True):
            apply_table_action(watchlist, symbol.upper(), "unarchive" if status == "archived" else "toggle")
        if status != "archived" and action_columns[1].button("庫藏", key=f"archive_{symbol}", help="移至庫藏區；繼續更新價格，不發送通知", use_container_width=True):
            apply_table_action(watchlist, symbol.upper(), "archive")
        if action_columns[2].button("刪除", key=f"delete_{symbol}", use_container_width=True):
            apply_table_action(watchlist, symbol.upper(), "delete")
        if action_columns[3].button("↑", key=f"move_up_{symbol}", help="在同狀態清單中上移", use_container_width=True):
            apply_table_action(watchlist, symbol.upper(), "up")
        if action_columns[4].button("↓", key=f"move_down_{symbol}", help="在同狀態清單中下移", use_container_width=True):
            apply_table_action(watchlist, symbol.upper(), "down")
        return row_changed

    active_items = [stock for stock in watchlist if stock.get("status", "active") in ("active", "paused")]
    if sort_mode == "依代碼排序":
        active_items.sort(key=lambda stock: (stock.get("status") == "paused", str(stock.get("symbol", ""))))
    watchlist_changed = False
    paused_divider_shown = False
    for stock in active_items:
        if stock.get("status", "active") == "paused" and not paused_divider_shown:
            st.divider()
            paused_divider_shown = True
        watchlist_changed = render_stock_row(stock) or watchlist_changed
    archived_items = [stock for stock in watchlist if stock.get("status") == "archived"]
    if archived_items:
        with st.expander(f"📦 庫藏區（{len(archived_items)}）", expanded=False):
            for stock in archived_items:
                watchlist_changed = render_stock_row(stock) or watchlist_changed
    if watchlist_changed:
        save_watchlist(watchlist)
        st.success("監控清單已儲存。")
        st.rerun(scope="fragment")


render_monitoring_section(stocks, config)
