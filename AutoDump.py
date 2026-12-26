# ============================================================================
#  AutoDump — автодемпинг цен конкурентов для FunPay Cardinal
#  Author: @tekzorr (https://t.me/tekzorr | https://t.me/tekzorr_hub)
#  Version: 1.0.0
#  Open-source, без обфускации и скрытых запросов.
# ============================================================================

from __future__ import annotations

import html as _html
import json
import logging
import math
import os
import re
import shutil
import tempfile
import threading
import time
from typing import TYPE_CHECKING, Any, Optional

import requests
from bs4 import BeautifulSoup
from telebot.types import InlineKeyboardButton as B
from telebot.types import InlineKeyboardMarkup as K

try:
    from FunPayAPI.common.enums import SubCategoryTypes
except ImportError:
    from FunPayAPI import enums as _fp_enums
    SubCategoryTypes = _fp_enums.SubCategoryTypes

from tg_bot import CBT

if TYPE_CHECKING:
    from cardinal import Cardinal

NAME = "AutoDump"
VERSION = "1.0.0"
DESCRIPTION = "Автодемпинг цен конкурентов FunPay с защитой минимального порога (@tekzorr / @tekzorr_hub)"
CREDITS = "@tekzorr"
UUID = "f1a2b3c4-7101-4e2a-9a11-7e4b0c9a1001"
SETTINGS_PAGE = True

logger = logging.getLogger("FPC.autodump")
LP = "[AutoDump @tekzorr]"
P = "admp"

PLUGIN_DIR = "storage/plugins/autodump"
os.makedirs(PLUGIN_DIR, exist_ok=True)
CONFIG_FILE = os.path.join(PLUGIN_DIR, "config.json")

DEFAULT_CONFIG: dict[str, Any] = {
    "enabled": False,
    "interval_sec": 180,
    "default_step": 0.01,
    "edit_delay_sec": 2.5,
    "notify_changes": True,
    "proxy": "",
    "ignore_sellers": [],
    "lots": {},
}

CONFIG: dict[str, Any] = {}
cardinal_instance: "Cardinal | None" = None
tg = None
bot = None

_storage_lock = threading.RLock()
_cycle_lock = threading.Lock()
_stop_event = threading.Event()
_worker_thread: Optional[threading.Thread] = None
_ui_page: dict[str, int] = {}
_last_run_stats: dict[str, Any] = {"ts": 0.0, "checked": 0, "updated": 0, "errors": 0}


# ============================================================================
#  АТОМАРНОЕ ХРАНИЛИЩЕ JSON
# ============================================================================

def _load_json(path: str, default: Any) -> Any:
    with _storage_lock:
        if not os.path.exists(path):
            return default
        try:
            with open(path, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception as e:
            logger.error(f"{LP} ошибка чтения {path}: {e}")
            try:
                shutil.copy2(path, f"{path}.broken-{int(time.time())}")
            except Exception:
                pass
            return default


def _save_json(path: str, data: Any) -> bool:
    with _storage_lock:
        tmp_path = None
        try:
            parent = os.path.dirname(os.path.abspath(path))
            os.makedirs(parent, exist_ok=True)
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=parent, prefix=".tmp_", delete=False
            ) as tmp:
                tmp_path = tmp.name
                json.dump(data, tmp, indent=2, ensure_ascii=False)
                tmp.flush()
                os.fsync(tmp.fileno())
            os.replace(tmp_path, path)
            return True
        except Exception as e:
            logger.error(f"{LP} ошибка записи {path}: {e}")
            if tmp_path and os.path.exists(tmp_path):
                try:
                    os.remove(tmp_path)
                except Exception:
                    pass
            return False


def load_config():
    global CONFIG
    with _storage_lock:
        raw = _load_json(CONFIG_FILE, {})
        if not isinstance(raw, dict):
            raw = {}
        merged = {**DEFAULT_CONFIG, **raw}
        if not isinstance(merged.get("lots"), dict):
            merged["lots"] = {}
        if not isinstance(merged.get("ignore_sellers"), list):
            merged["ignore_sellers"] = []
        CONFIG = merged


def save_config():
    with _storage_lock:
        _save_json(CONFIG_FILE, CONFIG)


# ============================================================================
#  УТИЛИТЫ И FUNPAY СОВМЕСТИМОСТЬ
# ============================================================================

def _save_lot_compat(account, lot_fields) -> None:
    if hasattr(account, "save_lot"):
        account.save_lot(lot_fields)
    elif hasattr(account, "save_lot_fields"):
        account.save_lot_fields(lot_fields)
    else:
        raise RuntimeError("FunPayAPI account has neither save_lot nor save_lot_fields")


def _fmt_price(val: float) -> str:
    try:
        v = round(float(val), 2)
    except Exception:
        return str(val)
    if v == int(v):
        return str(int(v))
    return f"{v:.2f}".rstrip("0").rstrip(".")


def _parse_float(raw: str) -> Optional[float]:
    try:
        v = float(str(raw or "").strip().replace(",", "."))
        if not math.isfinite(v):
            return None
        return round(v, 2)
    except Exception:
        return None


def _parse_lot_id(raw: str) -> Optional[int]:
    s = str(raw or "").strip()
    m = re.search(r"(?:id|offer)=(\d+)", s) or re.search(r"/offer/(\d+)", s) or re.search(r"(\d{4,})", s)
    return int(m.group(1)) if m else None


def _admins() -> list:
    if cardinal_instance and getattr(cardinal_instance, "telegram", None):
        return list(cardinal_instance.telegram.authorized_users)
    return []


def _notify_admins(text: str):
    if not bot:
        return
    for uid in _admins():
        try:
            bot.send_message(uid, f"{LP} {text}", parse_mode="HTML", disable_web_page_preview=True)
        except Exception:
            pass


def _mask_proxy(proxy: str) -> str:
    if not proxy:
        return "не задан (IP сервера)"
    return re.sub(r"://([^:@]+):([^@]+)@", r"://\1:***@", proxy)


# ============================================================================
#  ПАРСИНГ КОНКУРЕНТОВ И РАСЧЁТ ЦЕНЫ
# ============================================================================

def _fetch_public_lots_via_proxy(subcat_id: int, proxy_url: str) -> Optional[list[dict]]:
    url = f"https://funpay.com/lots/{int(subcat_id)}/"
    proxies = {"http": proxy_url, "https": proxy_url}
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
        "Accept-Language": "ru-RU,ru;q=0.9",
    }
    try:
        resp = requests.get(url, headers=headers, proxies=proxies, timeout=15)
        if resp.status_code != 200:
            logger.warning(f"{LP} proxy fetch subcat={subcat_id} HTTP {resp.status_code}")
            return None
        soup = BeautifulSoup(resp.text, "lxml")
        out: list[dict] = []
        for item in soup.select("a.tc-item"):
            href = item.get("href") or ""
            m_id = re.search(r"id=(\d+)", href)
            lid = int(m_id.group(1)) if m_id else 0

            price_el = item.select_one(".tc-price")
            raw_price = ""
            if price_el:
                raw_price = str(price_el.get("data-s") or price_el.get_text(" ", strip=True) or "")
            m_pr = re.search(r"(\d+(?:[.,]\d+)?)", raw_price.replace(" ", ""))
            if not m_pr:
                continue
            price = float(m_pr.group(1).replace(",", "."))
            if price <= 0:
                continue

            desc_el = item.select_one(".tc-desc-text")
            desc = desc_el.get_text(" ", strip=True) if desc_el else ""
            server_el = item.select_one(".tc-server")
            server = server_el.get_text(" ", strip=True) if server_el else ""
            seller_el = item.select_one(".media-user-name")
            seller = seller_el.get_text(" ", strip=True) if seller_el else ""

            online = str(item.get("data-online") or "") == "1"
            auto_deliv = str(item.get("data-auto") or "") == "1"

            out.append({
                "id": lid,
                "price": price,
                "description": f"{desc} {server}".strip(),
                "seller": seller,
                "online": online,
                "auto": auto_deliv,
            })
        return out
    except Exception as e:
        logger.warning(f"{LP} proxy parse error subcat={subcat_id}: {e}")
        return None


def _fetch_public_lots(subcat_id: int) -> list[dict] | None:
    proxy_url = str(CONFIG.get("proxy") or "").strip()
    if proxy_url:
        via_proxy = _fetch_public_lots_via_proxy(subcat_id, proxy_url)
        if via_proxy:
            return via_proxy

    if not cardinal_instance or not getattr(cardinal_instance, "account", None):
        return None
    out: list[dict] = []
    try:
        lots = cardinal_instance.account.get_subcategory_public_lots(SubCategoryTypes.COMMON, int(subcat_id))
        if lots is None:
            return None
        for lot in lots:
            pr = float(getattr(lot, "price", 0) or 0)
            if pr <= 0:
                continue
            desc = str(getattr(lot, "description", "") or "")
            server = str(getattr(lot, "server", "") or "")
            seller_obj = getattr(lot, "seller", None)
            seller_name = (
                str(getattr(seller_obj, "username", "") or "")
                if seller_obj is not None
                else str(getattr(lot, "seller_username", "") or "")
            )
            online = bool(
                getattr(seller_obj, "online", False)
                if seller_obj is not None
                else getattr(lot, "seller_online", False)
            )
            auto_deliv = bool(getattr(lot, "auto", False))
            try:
                lot_id_int = int(getattr(lot, "id", 0) or 0)
            except (ValueError, TypeError):
                lot_id_int = 0
            out.append({
                "id": lot_id_int,
                "price": pr,
                "description": f"{desc} {server}".strip(),
                "seller": seller_name,
                "online": online,
                "auto": auto_deliv,
            })
    except Exception as e:
        logger.warning(f"{LP} get_subcategory_public_lots({subcat_id}) error: {e}")
        return None
    return out


def compute_target_price(
    lot_rule: dict,
    competitor_lots: list[dict],
    own_lot_id: int,
    own_username: str = "",
    global_ignore: Optional[list[str]] = None,
) -> tuple[Optional[float], Optional[dict]]:
    """
    Возвращает (target_price, best_competitor_or_None).
    Гарантирует: target_price >= min_price.
    """
    min_price = max(0.01, float(lot_rule.get("min_price") or 1.0))
    max_price = float(lot_rule.get("max_price") or 0.0)
    step = max(0.01, float(lot_rule.get("step") or CONFIG.get("default_step") or 0.01))
    online_only = bool(lot_rule.get("online_only", True))
    auto_only = bool(lot_rule.get("auto_delivery_only", False))

    inc_kws = [k.strip().lower() for k in (lot_rule.get("keywords") or []) if str(k).strip()]
    exc_kws = [k.strip().lower() for k in (lot_rule.get("exclude_keywords") or []) if str(k).strip()]

    ignored = {s.strip().lower() for s in (global_ignore or []) if str(s).strip()}
    ignored |= {s.strip().lower() for s in (lot_rule.get("ignore_sellers") or []) if str(s).strip()}
    if own_username:
        ignored.add(own_username.strip().lower())

    filtered: list[dict] = []
    for item in competitor_lots:
        if int(item.get("id") or 0) == int(own_lot_id):
            continue
        seller_l = str(item.get("seller") or "").strip().lower()
        if seller_l and seller_l in ignored:
            continue
        if online_only and not item.get("online", False):
            continue
        if auto_only and not item.get("auto", False):
            continue
        desc_l = str(item.get("description") or "").lower()
        if inc_kws and not all(kw in desc_l for kw in inc_kws):
            continue
        if exc_kws and any(kw in desc_l for kw in exc_kws):
            continue
        pr = float(item.get("price") or 0)
        if pr <= 0:
            continue
        filtered.append(item)

    if not filtered:
        if max_price > 0:
            return round(max(min_price, max_price), 2), None
        return None, None

    best = min(filtered, key=lambda x: float(x["price"]))
    undercut = round(float(best["price"]) - step, 2)
    target = max(min_price, undercut)
    if max_price > 0 and max_price >= min_price:
        target = min(target, max_price)
    return round(target, 2), best


def _run_dump_for_lot(lot_id_str: str, subcat_cache: dict[int, list[dict] | None]) -> dict[str, Any]:
    res: dict[str, Any] = {"status": "skip", "old_price": None, "new_price": None, "comp_price": None, "error": ""}
    if not cardinal_instance or not getattr(cardinal_instance, "account", None):
        res["status"] = "error"
        res["error"] = "Нет подключения к аккаунту FunPay"
        return res

    with _storage_lock:
        rule = dict((CONFIG.get("lots") or {}).get(lot_id_str) or {})
        global_ignore = list(CONFIG.get("ignore_sellers") or [])
    if not rule:
        return res

    account = cardinal_instance.account
    own_username = str(getattr(account, "username", "") or "")
    lot_id = int(lot_id_str)

    try:
        lf = account.get_lot_fields(lot_id)
    except Exception as e:
        res["status"] = "error"
        res["error"] = f"get_lot_fields: {e}"
        return res

    subcat_id = int(
        rule.get("subcategory_id")
        or getattr(getattr(lf, "subcategory", None), "id", 0)
        or (lf.fields.get("node_id") if isinstance(getattr(lf, "fields", None), dict) else 0)
        or 0
    )
    if not subcat_id:
        res["status"] = "error"
        res["error"] = "Не удалось определить подкатегорию лота"
        return res

    if subcat_id != int(rule.get("subcategory_id") or 0):
        with _storage_lock:
            if lot_id_str in CONFIG.get("lots", {}):
                CONFIG["lots"][lot_id_str]["subcategory_id"] = subcat_id
                save_config()

    if subcat_id not in subcat_cache:
        subcat_cache[subcat_id] = _fetch_public_lots(subcat_id)
        time.sleep(0.5)

    if subcat_cache[subcat_id] is None:
        res["status"] = "error"
        res["error"] = "Не удалось получить данные рынка; цена не изменена"
        return res

    target_price, best_comp = compute_target_price(
        rule, subcat_cache[subcat_id], lot_id, own_username=own_username, global_ignore=global_ignore
    )
    if target_price is None:
        res["status"] = "no_competitors"
        return res

    raw_cur = getattr(lf, "price", None)
    if raw_cur in (None, "") and isinstance(getattr(lf, "fields", None), dict):
        raw_cur = lf.fields.get("price")
    cur_price = _parse_float(str(raw_cur or "0")) or 0.0

    res["old_price"] = cur_price
    res["new_price"] = target_price
    res["comp_price"] = float(best_comp["price"]) if best_comp else None

    if abs(cur_price - target_price) < 0.005:
        res["status"] = "unchanged"
        with _storage_lock:
            if lot_id_str in CONFIG.get("lots", {}):
                CONFIG["lots"][lot_id_str]["last_price"] = cur_price
                CONFIG["lots"][lot_id_str]["last_comp"] = res["comp_price"]
                save_config()
        return res

    try:
        try:
            lf.price = float(target_price)
        except Exception:
            pass
        if isinstance(getattr(lf, "fields", None), dict):
            lf.fields["price"] = str(target_price)
            if getattr(account, "csrf_token", None):
                lf.fields["csrf_token"] = account.csrf_token
        _save_lot_compat(account, lf)
        with _storage_lock:
            if lot_id_str in CONFIG.get("lots", {}):
                CONFIG["lots"][lot_id_str]["last_price"] = target_price
                CONFIG["lots"][lot_id_str]["last_comp"] = res["comp_price"]
                CONFIG["lots"][lot_id_str]["last_updated"] = time.strftime("%H:%M:%S")
                save_config()
        res["status"] = "updated"
        return res
    except Exception as e:
        res["status"] = "error"
        res["error"] = str(e)
        return res


def run_dump_cycle(force_all: bool = False) -> dict[str, Any]:
    if not _cycle_lock.acquire(blocking=False):
        return {"busy": True, "checked": 0, "updated": 0, "errors": 0, "changes": []}
    summary: dict[str, Any] = {"busy": False, "checked": 0, "updated": 0, "errors": 0, "changes": []}
    try:
        with _storage_lock:
            lots_copy = dict(CONFIG.get("lots") or {})
            delay = max(1.0, float(CONFIG.get("edit_delay_sec") or 2.5))
            notify = bool(CONFIG.get("notify_changes", True))

        subcat_cache: dict[int, list[dict] | None] = {}
        for lid, rule in lots_copy.items():
            if _stop_event.is_set():
                break
            if not force_all and not rule.get("enabled", True):
                continue
            summary["checked"] += 1
            r = _run_dump_for_lot(lid, subcat_cache)
            if r["status"] == "updated":
                summary["updated"] += 1
                comp_txt = f" (конкурент: {_fmt_price(r['comp_price'])}₽)" if r["comp_price"] else " (возврат к макс.)"
                line = (
                    f"• <code>#{lid}</code> {_html.escape(str(rule.get('title', ''))[:32])}: "
                    f"<b>{_fmt_price(r['old_price'])}₽ → {_fmt_price(r['new_price'])}₽</b>{comp_txt}"
                )
                summary["changes"].append(line)
                time.sleep(delay)
            elif r["status"] == "error":
                summary["errors"] += 1
                logger.warning(f"{LP} lot #{lid} error: {r['error']}")

        _last_run_stats.update({
            "ts": time.time(),
            "checked": summary["checked"],
            "updated": summary["updated"],
            "errors": summary["errors"],
        })
        if notify and summary["changes"] and not force_all:
            _notify_admins("📉 <b>Обновлены цены:</b>\n" + "\n".join(summary["changes"][:15]))
    finally:
        _cycle_lock.release()
    return summary


def _worker_loop():
    _stop_event.wait(10)
    while not _stop_event.is_set():
        interval = max(60, int(CONFIG.get("interval_sec") or 180))
        _stop_event.wait(interval)
        if _stop_event.is_set():
            break
        try:
            if CONFIG.get("enabled"):
                run_dump_cycle(force_all=False)
        except Exception as e:
            logger.error(f"{LP} worker error: {e}", exc_info=True)


def _start_worker():
    global _worker_thread
    if _worker_thread and _worker_thread.is_alive():
        return
    _stop_event.clear()
    _worker_thread = threading.Thread(target=_worker_loop, name="autodump-worker", daemon=True)
    _worker_thread.start()


def on_delete(*args, **kwargs):
    _stop_event.set()
    logger.info(f"{LP} остановлен.")


# ============================================================================
#  TELEGRAM ИНТЕРФЕЙС
# ============================================================================

def _edit(call, text: str, kb):
    try:
        bot.edit_message_text(
            text, call.message.chat.id, call.message.id,
            reply_markup=kb, parse_mode="HTML", disable_web_page_preview=True,
        )
    except Exception as e:
        if "not modified" not in str(e).lower():
            try:
                bot.send_message(
                    call.message.chat.id, text,
                    reply_markup=kb, parse_mode="HTML", disable_web_page_preview=True,
                )
            except Exception:
                pass
    try:
        bot.answer_callback_query(call.id)
    except Exception:
        pass


def _nav(prefix: str, page: int, total: int, per: int) -> list:
    pages = max(1, (total + per - 1) // per)
    row = []
    if page > 0:
        row.append(B("‹", callback_data=f"{prefix}{page - 1}"))
    row.append(B(f"{page + 1}/{pages}", callback_data=f"{P}_noop"))
    if (page + 1) * per < total:
        row.append(B("›", callback_data=f"{prefix}{page + 1}"))
    return row if len(row) > 1 else []


def _render_main() -> tuple[str, K]:
    en = bool(CONFIG.get("enabled", False))
    lots = CONFIG.get("lots") or {}
    active_cnt = sum(1 for r in lots.values() if r.get("enabled", True))
    ign_cnt = len(CONFIG.get("ignore_sellers") or [])
    last_ts = _last_run_stats.get("ts") or 0
    last_str = time.strftime("%H:%M:%S", time.localtime(last_ts)) if last_ts else "ещё не запускался"

    txt = (
        f"<b>📉 AutoDump v{VERSION}</b> · <i>{CREDITS}</i>\n\n"
        f"Статус: <b>{'🟢 ВКЛ' if en else '🔴 ВЫКЛ'}</b>\n"
        f"Лотов в работе: <b>{active_cnt}/{len(lots)}</b>\n"
        f"Интервал: <b>{CONFIG.get('interval_sec', 180)} сек</b> · Шаг по умолч.: <b>{_fmt_price(CONFIG.get('default_step', 0.01))} ₽</b>\n"
        f"Игнор-лист продавцов: <b>{ign_cnt}</b>\n"
        f"Прокси парсера: <code>{_html.escape(_mask_proxy(str(CONFIG.get('proxy') or '')))}</code>\n"
        f"Последний проход: <b>{last_str}</b> (обновлено: {_last_run_stats.get('updated', 0)}, ошибок: {_last_run_stats.get('errors', 0)})"
    )
    kb = K()
    kb.row(B(f"{'🟢 Автодемпинг: ВКЛ' if en else '🔴 Автодемпинг: ВЫКЛ'}", callback_data=f"{P}_tgl:enabled"))
    kb.row(
        B(f"📋 Лоты ({len(lots)})", callback_data=f"{P}_lots:0"),
        B("➕ Добавить лот", callback_data=f"{P}_addlot:0"),
    )
    kb.row(B("▶️ Прогнать цены сейчас", callback_data=f"{P}_run_now"))
    kb.row(
        B(f"⏱ Интервал ({CONFIG.get('interval_sec', 180)}с)", callback_data=f"{P}_set:interval_sec"),
        B(f"📏 Шаг ({_fmt_price(CONFIG.get('default_step', 0.01))}₽)", callback_data=f"{P}_set:default_step"),
    )
    kb.row(
        B(f"🙈 Игнор ников ({ign_cnt})", callback_data=f"{P}_ignore"),
        B("🌐 Прокси парсера", callback_data=f"{P}_set:proxy"),
    )
    kb.row(B(f"{'🟢' if CONFIG.get('notify_changes') else '🔴'} Уведомлять о смене цен", callback_data=f"{P}_tgl:notify_changes"))
    kb.row(B("📢 Канал @tekzorr_hub", url="https://t.me/tekzorr_hub"))
    kb.row(B("◀️ Назад", callback_data=f"{CBT.EDIT_PLUGIN}:{UUID}:0"))
    return txt, kb


def _clear_own_state(chat_id: int, user_id: int):
    if not tg:
        return
    try:
        sd = tg.get_state(chat_id, user_id)
        if isinstance(sd, dict) and str(sd.get("state") or "").startswith(f"{P}_"):
            tg.clear_state(chat_id, user_id, False)
    except Exception:
        pass


def tg_main(call):
    _clear_own_state(call.message.chat.id, call.from_user.id)
    txt, kb = _render_main()
    _edit(call, txt, kb)


def cmd_autodump(message):
    txt, kb = _render_main()
    bot.send_message(message.chat.id, txt, parse_mode="HTML", reply_markup=kb, disable_web_page_preview=True)


def tg_tgl(call):
    key = call.data.split(":", 1)[1]
    with _storage_lock:
        CONFIG[key] = not bool(CONFIG.get(key, False))
        save_config()
    tg_main(call)


def tg_run_now(call):
    try:
        bot.answer_callback_query(call.id, "⏳ Запускаю проверку цен…")
    except Exception:
        pass
    _edit(call, "⏳ <b>Запускаю проверку и обновление цен AutoDump…</b>", None)

    def _worker():
        res = run_dump_cycle(force_all=False)
        kb = K()
        kb.row(B("◀️ В меню AutoDump", callback_data=f"{P}_main"))
        if res.get("busy"):
            try:
                bot.edit_message_text(
                    "⏳ Цикл уже выполняется, подождите пару секунд.",
                    call.message.chat.id, call.message.id, reply_markup=kb,
                )
            except Exception:
                pass
            return
        lines = [
            "📉 <b>Проход AutoDump завершён</b>",
            f"Проверено: <b>{res['checked']}</b> · Обновлено: <b>{res['updated']}</b> · Ошибок: <b>{res['errors']}</b>",
        ]
        if res["changes"]:
            lines.append("")
            lines.extend(res["changes"][:15])
        body = "\n".join(lines)
        try:
            bot.edit_message_text(
                body, call.message.chat.id, call.message.id,
                reply_markup=kb, parse_mode="HTML", disable_web_page_preview=True,
            )
        except Exception:
            try:
                bot.send_message(
                    call.message.chat.id, body,
                    reply_markup=kb, parse_mode="HTML", disable_web_page_preview=True,
                )
            except Exception:
                pass

    threading.Thread(target=_worker, daemon=True).start()


def tg_lots(call):
    page = int(call.data.split(":")[1]) if ":" in call.data else 0
    lots = list((CONFIG.get("lots") or {}).items())
    per = 7
    if page * per >= len(lots):
        page = max(0, (len(lots) - 1) // per)
    _ui_page["lots"] = page
    chunk = lots[page * per : (page + 1) * per]

    kb = K()
    for lid, r in chunk:
        icon = "🟢" if r.get("enabled", True) else "🔴"
        lbl = f"{icon} #{lid} · мин {_fmt_price(r.get('min_price', 1))}₽ · {str(r.get('title', ''))[:26]}"
        kb.row(B(lbl[:60], callback_data=f"{P}_lot:{lid}"))
    nav = _nav(f"{P}_lots:", page, len(lots), per)
    if nav:
        kb.row(*nav)
    kb.row(B("➕ Добавить лот", callback_data=f"{P}_addlot:0"))
    kb.row(B("◀️ Назад", callback_data=f"{P}_main"))
    _edit(call, f"<b>📋 Отслеживаемые лоты ({len(lots)})</b>\nВыберите лот для настройки порога и фильтров:", kb)


def _render_lot_card(lid: str) -> Optional[tuple[str, K]]:
    with _storage_lock:
        r = dict((CONFIG.get("lots") or {}).get(lid) or {})
    if not r:
        return None

    en = bool(r.get("enabled", True))
    kws = ", ".join(r.get("keywords") or []) or "любые"
    exc = ", ".join(r.get("exclude_keywords") or []) or "нет"
    max_p = _fmt_price(r.get("max_price", 0)) + " ₽" if float(r.get("max_price") or 0) > 0 else "не задан"
    last_p = _fmt_price(r.get("last_price")) + " ₽" if r.get("last_price") is not None else "—"
    last_c = _fmt_price(r.get("last_comp")) + " ₽" if r.get("last_comp") is not None else "—"

    txt = (
        f"<b>📦 Лот #{lid}</b>\n"
        f"{_html.escape(str(r.get('title') or 'Без названия')[:80])}\n\n"
        f"Статус: <b>{'🟢 Активен' if en else '🔴 На паузе'}</b>\n"
        f"Минималка (пол): <b>{_fmt_price(r.get('min_price', 1))} ₽</b>\n"
        f"Максимум (потолок): <b>{max_p}</b>\n"
        f"Шаг демпинга: <b>{_fmt_price(r.get('step', 0.01))} ₽</b>\n"
        f"Только онлайн: <b>{'✅' if r.get('online_only', True) else '❌'}</b> · "
        f"Только автовыдача: <b>{'✅' if r.get('auto_delivery_only', False) else '❌'}</b>\n"
        f"Ключевые слова (+): <code>{_html.escape(kws)}</code>\n"
        f"Стоп-слова (-): <code>{_html.escape(exc)}</code>\n"
        f"Последняя цена: <b>{last_p}</b> · Конкурент: <b>{last_c}</b>"
    )
    kb = K()
    kb.row(B(f"{'🟢 ВКЛ' if en else '🔴 ВЫКЛ'}", callback_data=f"{P}_ltgl:{lid}:enabled"),
           B("▶️ Демпнуть сейчас", callback_data=f"{P}_lrun:{lid}"))
    kb.row(B("💰 Мин. цена (пол)", callback_data=f"{P}_lset:{lid}:min_price"),
           B("🔝 Макс. цена", callback_data=f"{P}_lset:{lid}:max_price"))
    kb.row(B("📏 Шаг ₽", callback_data=f"{P}_lset:{lid}:step"),
           B("🔑 Ключевые слова", callback_data=f"{P}_lset:{lid}:keywords"))
    kb.row(B("🚫 Стоп-слова", callback_data=f"{P}_lset:{lid}:exclude_keywords"))
    kb.row(
        B(f"{'🟢' if r.get('online_only', True) else '🔴'} Онлайн", callback_data=f"{P}_ltgl:{lid}:online_only"),
        B(f"{'🟢' if r.get('auto_delivery_only', False) else '🔴'} Автовыдача", callback_data=f"{P}_ltgl:{lid}:auto_delivery_only"),
    )
    kb.row(B("🗑 Удалить из AutoDump", callback_data=f"{P}_ldel:{lid}"))
    kb.row(B("◀️ К списку лотов", callback_data=f"{P}_lots:{_ui_page.get('lots', 0)}"))
    return txt, kb


def tg_lot_card(call):
    _clear_own_state(call.message.chat.id, call.from_user.id)
    lid = call.data.split(":", 1)[1]
    rendered = _render_lot_card(lid)
    if not rendered:
        bot.answer_callback_query(call.id, "Лот не найден", show_alert=True)
        return
    txt, kb = rendered
    _edit(call, txt, kb)


def tg_lot_toggle(call):
    _, lid, field = call.data.split(":", 2)
    default_val = field in ("enabled", "online_only")
    with _storage_lock:
        r = (CONFIG.get("lots") or {}).get(lid)
        if r is not None:
            r[field] = not bool(r.get(field, default_val))
            save_config()
    call.data = f"{P}_lot:{lid}"
    tg_lot_card(call)


def tg_lot_run(call):
    lid = call.data.split(":", 1)[1]
    chat_id = call.message.chat.id
    mid = call.message.id
    try:
        bot.answer_callback_query(call.id, "⏳ Проверяю конкурентов…")
    except Exception:
        pass

    def _worker():
        r = _run_dump_for_lot(lid, {})
        if r["status"] == "updated":
            msg = f"✅ Цена лота #{lid} обновлена: {_fmt_price(r['old_price'])}₽ → {_fmt_price(r['new_price'])}₽"
        elif r["status"] == "unchanged":
            msg = f"👌 Цена лота #{lid} уже оптимальна ({_fmt_price(r['old_price'])}₽)"
        elif r["status"] == "no_competitors":
            msg = f"ℹ️ Подходящие конкуренты для лота #{lid} не найдены"
        else:
            msg = f"❌ Ошибка: {r['error']}"
        try:
            bot.send_message(chat_id, msg)
        except Exception:
            pass
        rendered = _render_lot_card(lid)
        if rendered:
            txt, kb = rendered
            try:
                bot.edit_message_text(
                    txt, chat_id, mid,
                    reply_markup=kb, parse_mode="HTML", disable_web_page_preview=True,
                )
            except Exception:
                pass

    threading.Thread(target=_worker, daemon=True).start()


def tg_lot_del(call):
    lid = call.data.split(":", 1)[1]
    with _storage_lock:
        (CONFIG.get("lots") or {}).pop(lid, None)
        save_config()
    bot.answer_callback_query(call.id, "🗑 Удалено")
    call.data = f"{P}_lots:{_ui_page.get('lots', 0)}"
    tg_lots(call)


def tg_addlot(call):
    page = int(call.data.split(":")[1]) if ":" in call.data else 0
    lots = []
    try:
        if cardinal_instance and getattr(cardinal_instance, "profile", None):
            raw_lots = cardinal_instance.profile.get_lots() or []
            for lot in raw_lots:
                sc = getattr(lot, "subcategory", None)
                if sc is not None and getattr(sc, "type", SubCategoryTypes.COMMON) != SubCategoryTypes.COMMON:
                    continue
                if str(getattr(lot, "id", "")).isdigit():
                    lots.append(lot)
    except Exception:
        pass
    per = 7
    pages = max(1, (len(lots) + per - 1) // per)
    page = max(0, min(page, pages - 1))
    chunk = lots[page * per : (page + 1) * per]
    kb = K()
    for lot in chunk:
        lid = str(lot.id)
        mark = "✅" if lid in (CONFIG.get("lots") or {}) else "➕"
        lbl = f"{mark} {(lot.description or lid)[:40]} (#{lid})"
        kb.row(B(lbl[:60], callback_data=f"{P}_picklot:{lid}"))
    nav = _nav(f"{P}_addlot:", page, len(lots), per)
    if nav:
        kb.row(*nav)
    kb.row(B("✍️ Ввести ID или ссылку вручную", callback_data=f"{P}_addlot_manual"))
    kb.row(B("◀️ Назад", callback_data=f"{P}_main"))
    _edit(call, "<b>➕ Добавление лота в AutoDump</b>\nВыберите ваш лот или введите его ID/ссылку:", kb)


def _register_lot_rule(lid: int) -> tuple[bool, str]:
    if not cardinal_instance or not getattr(cardinal_instance, "account", None):
        return False, "Нет подключения к аккаунту FunPay"
    try:
        lf = cardinal_instance.account.get_lot_fields(int(lid))
        fields = getattr(lf, "fields", {}) or {}
        title = str(
            getattr(lf, "title_ru", "")
            or fields.get("fields[summary][ru]")
            or fields.get("fields[summary][en]")
            or f"Лот #{lid}"
        ).strip()
        subcat_id = int(getattr(getattr(lf, "subcategory", None), "id", 0) or fields.get("node_id") or 0)
        cur_price = _parse_float(str(getattr(lf, "price", None) or fields.get("price") or "10")) or 10.0
    except Exception as e:
        return False, f"Не удалось прочитать лот #{lid}: {e}"

    with _storage_lock:
        CONFIG.setdefault("lots", {})[str(lid)] = {
            "lot_id": int(lid),
            "subcategory_id": subcat_id,
            "title": title[:100],
            "min_price": cur_price,
            "max_price": 0.0,
            "step": float(CONFIG.get("default_step") or 0.01),
            "keywords": [],
            "exclude_keywords": [],
            "ignore_sellers": [],
            "online_only": True,
            "auto_delivery_only": False,
            "enabled": True,
            "last_price": cur_price,
            "last_comp": None,
        }
        save_config()
    return True, title


def tg_picklot(call):
    raw_lid = call.data.split(":", 1)[1]
    if not raw_lid.isdigit():
        bot.answer_callback_query(call.id, "❌ Некорректный ID лота", show_alert=True)
        return
    lid = int(raw_lid)
    ok, msg = _register_lot_rule(lid)
    if not ok:
        bot.answer_callback_query(call.id, f"❌ {msg[:150]}", show_alert=True)
        return
    call.data = f"{P}_lot:{lid}"
    tg_lot_card(call)


def tg_addlot_manual(call):
    tg.set_state(call.message.chat.id, call.message.id, call.from_user.id, f"{P}_state_addlot")
    kb = K()
    kb.row(B("❌ Отмена", callback_data=f"{P}_main"))
    _edit(call, "Отправьте ID лота FunPay или ссылку на ваш лот (например: <code>63635527</code>):", kb)


def tg_ignore_menu(call):
    ign = CONFIG.get("ignore_sellers") or []
    txt = (
        "<b>🙈 Игнор-лист продавцов</b>\n\n"
        "AutoDump не будет демпить цены этих аккаунтов (удобно добавить второй аккаунт или аккаунт друга).\n\n"
        + ("\n".join(f"• <code>{_html.escape(s)}</code>" for s in ign) if ign else "<i>Список пуст</i>")
    )
    kb = K()
    kb.row(B("➕ Добавить ник", callback_data=f"{P}_set:add_ignore"),
           B("🗑 Очистить список", callback_data=f"{P}_clr_ignore"))
    kb.row(B("◀️ Назад", callback_data=f"{P}_main"))
    _edit(call, txt, kb)


def tg_clr_ignore(call):
    with _storage_lock:
        CONFIG["ignore_sellers"] = []
        save_config()
    tg_ignore_menu(call)


def tg_set_global(call):
    field = call.data.split(":", 1)[1]
    prompts = {
        "interval_sec": "Введите интервал проверки в секундах (минимум 60, рекомендуется 180–300):",
        "default_step": "Введите шаг демпинга по умолчанию в рублях (например: <code>0.01</code> или <code>1</code>):",
        "proxy": "Введите HTTP/SOCKS5 прокси для парсинга (<code>http://user:pass@ip:port</code>) или <code>-</code> чтобы отключить:",
        "add_ignore": "Введите ник продавца на FunPay для добавления в игнор-лист (можно несколько через запятую):",
    }
    tg.set_state(call.message.chat.id, call.message.id, call.from_user.id, f"{P}_gset:{field}")
    kb = K()
    kb.row(B("❌ Отмена", callback_data=f"{P}_main"))
    _edit(call, prompts.get(field, "Введите значение:"), kb)


def tg_set_lot_field(call):
    _, lid, field = call.data.split(":", 2)
    prompts = {
        "min_price": f"Введите минимальную цену (порог себестоимости) для лота #{lid} в ₽. Ниже этой цены бот не опустится:",
        "max_price": f"Введите максимальную цену (потолок) для лота #{lid} в ₽ (или <code>0</code> без потолка):",
        "step": f"Введите шаг демпинга для лота #{lid} в ₽ (например <code>0.01</code> или <code>0.5</code>):",
        "keywords": "Введите обязательные ключевые слова конкурентов через запятую (или <code>-</code> чтобы очистить):",
        "exclude_keywords": "Введите стоп-слова конкурентов через запятую (или <code>-</code> чтобы очистить):",
    }
    tg.set_state(call.message.chat.id, call.message.id, call.from_user.id, f"{P}_lset:{lid}:{field}")
    kb = K()
    kb.row(B("❌ Отмена", callback_data=f"{P}_lot:{lid}"))
    _edit(call, prompts.get(field, "Введите значение:"), kb)


def tg_msg_dispatch(message):
    chat_id = message.chat.id
    user_id = message.from_user.id
    sd = tg.get_state(chat_id, user_id)
    if not sd or not isinstance(sd, dict):
        return
    state = str(sd.get("state") or "")
    if not state.startswith(f"{P}_"):
        return

    text = str(message.text or "").strip()
    tg.clear_state(chat_id, user_id, True)

    def _back(cb: str):
        kb = K()
        kb.row(B("◀️ Назад", callback_data=cb))
        return kb

    if state == f"{P}_state_addlot":
        lid = _parse_lot_id(text)
        if not lid:
            bot.send_message(chat_id, "❌ Не удалось распознать ID лота.", reply_markup=_back(f"{P}_main"))
            return
        ok, msg = _register_lot_rule(lid)
        if not ok:
            bot.send_message(chat_id, f"❌ {_html.escape(msg)}", parse_mode="HTML", reply_markup=_back(f"{P}_main"))
            return
        bot.send_message(
            chat_id,
            f"✅ Лот <code>#{lid}</code> добавлен в AutoDump!\nНе забудьте задать минимальную цену (пол).",
            parse_mode="HTML",
            reply_markup=_back(f"{P}_lot:{lid}"),
        )
        return

    if state.startswith(f"{P}_gset:"):
        field = state.split(":", 1)[1]
        if field == "interval_sec":
            val = _parse_float(text)
            if val is None or val < 60:
                bot.send_message(chat_id, "❌ Введите число от 60 секунд.", reply_markup=_back(f"{P}_main"))
                return
            with _storage_lock:
                CONFIG["interval_sec"] = int(val)
                save_config()
            bot.send_message(chat_id, f"✅ Интервал установлен: {int(val)} сек.", reply_markup=_back(f"{P}_main"))
        elif field == "default_step":
            val = _parse_float(text)
            if val is None or val < 0.01:
                bot.send_message(chat_id, "❌ Шаг должен быть не меньше 0.01.", reply_markup=_back(f"{P}_main"))
                return
            with _storage_lock:
                CONFIG["default_step"] = round(val, 2)
                save_config()
            bot.send_message(chat_id, f"✅ Шаг по умолчанию: {_fmt_price(val)} ₽.", reply_markup=_back(f"{P}_main"))
        elif field == "proxy":
            with _storage_lock:
                CONFIG["proxy"] = "" if text in ("-", "0", "off") else text
                save_config()
            bot.send_message(chat_id, "✅ Настройка прокси обновлена.", reply_markup=_back(f"{P}_main"))
        elif field == "add_ignore":
            nicks = [n.strip() for n in text.split(",") if n.strip()]
            with _storage_lock:
                cur = list(CONFIG.get("ignore_sellers") or [])
                for n in nicks:
                    if n.lower() not in {x.lower() for x in cur}:
                        cur.append(n)
                CONFIG["ignore_sellers"] = cur
                save_config()
            bot.send_message(chat_id, f"✅ Добавлено в игнор-лист: {len(nicks)}", reply_markup=_back(f"{P}_ignore"))
        return

    if state.startswith(f"{P}_lset:"):
        _, lid, field = state.split(":", 2)
        with _storage_lock:
            r = (CONFIG.get("lots") or {}).get(lid)
        if not r:
            bot.send_message(chat_id, "❌ Лот не найден.", reply_markup=_back(f"{P}_main"))
            return
        if field in ("min_price", "max_price", "step"):
            val = _parse_float(text)
            if val is None or (field == "min_price" and val < 0.01) or (field == "step" and val < 0.01) or (field == "max_price" and val < 0):
                bot.send_message(chat_id, "❌ Некорректное число.", reply_markup=_back(f"{P}_lot:{lid}"))
                return
            with _storage_lock:
                if lid not in (CONFIG.get("lots") or {}):
                    bot.send_message(chat_id, "❌ Лот не найден.", reply_markup=_back(f"{P}_main"))
                    return
                CONFIG["lots"][lid][field] = round(val, 2)
                save_config()
            bot.send_message(chat_id, f"✅ Обновлено: {_fmt_price(val)} ₽", reply_markup=_back(f"{P}_lot:{lid}"))
        elif field in ("keywords", "exclude_keywords"):
            kws = [] if text == "-" else [k.strip() for k in text.split(",") if k.strip()]
            with _storage_lock:
                if lid not in (CONFIG.get("lots") or {}):
                    bot.send_message(chat_id, "❌ Лот не найден.", reply_markup=_back(f"{P}_main"))
                    return
                CONFIG["lots"][lid][field] = kws
                save_config()
            bot.send_message(chat_id, f"✅ Слова обновлены ({len(kws)} шт.).", reply_markup=_back(f"{P}_lot:{lid}"))


def init(cardinal: "Cardinal"):
    global cardinal_instance, tg, bot
    cardinal_instance = cardinal
    tg = cardinal.telegram
    bot = tg.bot if tg else None

    load_config()
    _start_worker()

    if tg and bot:
        cardinal.add_telegram_commands(UUID, [("autodump", "Меню AutoDump (@tekzorr)", True)])

        def _safe(fn):
            def _wrap(call):
                try:
                    fn(call)
                except Exception as e:
                    logger.error(f"{LP} [TG] {fn.__name__}: {e}", exc_info=True)
                    try:
                        bot.answer_callback_query(call.id, "Ошибка, см. логи", show_alert=True)
                    except Exception:
                        pass
            return _wrap

        handlers = [
            (tg_main, lambda c: f"{CBT.PLUGIN_SETTINGS}:{UUID}" in c.data),
            (tg_main, lambda c: c.data == f"{P}_main"),
            (lambda c: bot.answer_callback_query(c.id), lambda c: c.data == f"{P}_noop"),
            (tg_tgl, lambda c: c.data.startswith(f"{P}_tgl:")),
            (tg_run_now, lambda c: c.data == f"{P}_run_now"),
            (tg_lots, lambda c: c.data.startswith(f"{P}_lots:")),
            (tg_lot_card, lambda c: c.data.startswith(f"{P}_lot:")),
            (tg_lot_toggle, lambda c: c.data.startswith(f"{P}_ltgl:")),
            (tg_lot_run, lambda c: c.data.startswith(f"{P}_lrun:")),
            (tg_lot_del, lambda c: c.data.startswith(f"{P}_ldel:")),
            (tg_addlot, lambda c: c.data.startswith(f"{P}_addlot:")),
            (tg_addlot_manual, lambda c: c.data == f"{P}_addlot_manual"),
            (tg_picklot, lambda c: c.data.startswith(f"{P}_picklot:")),
            (tg_ignore_menu, lambda c: c.data == f"{P}_ignore"),
            (tg_clr_ignore, lambda c: c.data == f"{P}_clr_ignore"),
            (tg_set_global, lambda c: c.data.startswith(f"{P}_set:")),
            (tg_set_lot_field, lambda c: c.data.startswith(f"{P}_lset:")),
        ]
        for fn, cond in handlers:
            tg.cbq_handler(_safe(fn), cond)

        tg.msg_handler(cmd_autodump, commands=["autodump"])

        def _state_filter(m):
            sd = tg.get_state(m.chat.id, m.from_user.id)
            return isinstance(sd, dict) and str(sd.get("state") or "").startswith(f"{P}_")

        def _safe_msg(m):
            try:
                tg_msg_dispatch(m)
            except Exception as e:
                logger.error(f"{LP} [TG MSG]: {e}", exc_info=True)

        tg.msg_handler(_safe_msg, func=_state_filter)

    logger.info(f"{LP} Initialized v{VERSION} by {CREDITS} (lots={len(CONFIG.get('lots') or {})})")


BIND_TO_PRE_INIT = [init]
BIND_TO_DELETE = on_delete
