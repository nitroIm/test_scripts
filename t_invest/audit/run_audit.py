# ============================================================
# T-INVEST - AUDIT RUNNER (v2.1)
# Path: t_invest/audit/run_audit.py
# Python: 3.10, PROD
#
# ЛОГИКА:
#  1) Мясорубка: >=5 закрытых за день и винрейт <40% -> +0.02, потолок 0.60.
#  2) 3 LOSS подряд -> +0.02 + трейлинг +0.2, потолок 0.60.
#  3) ГОЛОДАНИЕ: если за последние 2 часа не было ни одного BUY по режиму
#     (или сегодня входов вообще нет) -> снижаем порог.
#     Шаг: 0.10 если >0.60, 0.05 если >0.50, иначе 0.02. Пол 0.35.
#  4) Смена лучшей модели по режиму -> сброс порога к 0.45.
# ============================================================

import os
import json
import logging
import requests
from pathlib import Path
from datetime import datetime, timezone, timedelta

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("audit")

BASE_DIR = Path(__file__).resolve().parent.parent.parent
HISTORY_FILE = BASE_DIR / "t_invest/data/simulator/trade_history.json"
CONFIG_FILE = BASE_DIR / "t_invest/data/simulator/simulator_config.json"
BEST_PARAMS_FILE = BASE_DIR / "t_invest/data/model/best_params.json"

TG_TOKEN = os.environ.get("INVEST_BOT_TOKEN")
TG_CHAT_ID = os.environ.get("INVEST_BOT_CHAT_ID")
KLG_TZ = timezone(timedelta(hours=2))

DEFAULT_MIN_PROB = 0.45
MIN_PROB_FLOOR = 0.35
MAX_PROB_CEIL = 0.60
STARVATION_HOURS = 2   # сколько часов без новых входов считаем голоданием

def send_tg(text):
    if not TG_TOKEN or not TG_CHAT_ID: return
    try:
        requests.post(f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage",
                      json={"chat_id": TG_CHAT_ID, "text": text, "parse_mode": "HTML"},
                      timeout=10)
    except Exception as e:
        log.error(f"TG error: {e}")

def load_json(path, default):
    if not path.exists(): return default
    try:
        with open(path, "r", encoding="utf-8") as f: return json.load(f)
    except: return default

def save_json(path, data):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)

def parse_dt(s):
    try:
        return datetime.fromisoformat(s)
    except Exception:
        return None

def main():
    log.info("STARTING AUDIT v2.1")
    now_utc = datetime.now(timezone.utc)
    now_klg = now_utc.astimezone(KLG_TZ)
    today_str = now_klg.strftime("%Y-%m-%d")

    history = load_json(HISTORY_FILE, [])
    best_params = load_json(BEST_PARAMS_FILE, {})

    config = load_json(CONFIG_FILE, {
        "intraday": {"min_prob": DEFAULT_MIN_PROB, "trail_mult": 0.8, "news_block": -0.5, "starvation_count": 0},
        "swing":    {"min_prob": DEFAULT_MIN_PROB, "trail_mult": 0.8, "news_block": -0.5, "starvation_count": 0}
    })

    for mode in ["intraday", "swing"]:
        config[mode].setdefault("starvation_count", 0)
        config[mode].setdefault("last_model", None)
        config[mode].setdefault("min_prob", DEFAULT_MIN_PROB)

    changes = []

    for mode in ["intraday", "swing"]:
        # 1) Закрытые сделки за сегодня (для винрейта и серии)
        today_sells = [t for t in history
                       if t.get("type") == "SELL"
                       and t.get("mode") == mode
                       and t.get("exit_time", "").startswith(today_str)]

        total_closed = len(today_sells)
        wins = sum(1 for t in today_sells if t.get("result") == "WIN")
        winrate = (wins / total_closed * 100) if total_closed > 0 else 0.0

        consec_loss = 0
        for t in reversed(today_sells):
            if t.get("result") == "LOSS": consec_loss += 1
            else: break

        # 2) Последний BUY по режиму (по нему считаем «голодание»)
        last_buy_dt = None
        for t in history:
            if t.get("type") == "BUY" and t.get("mode") == mode:
                dt = parse_dt(t.get("entry_time", ""))
                if dt and (last_buy_dt is None or dt > last_buy_dt):
                    last_buy_dt = dt

        if last_buy_dt:
            hours_since_buy = (now_utc - last_buy_dt).total_seconds() / 3600.0
        else:
            hours_since_buy = 999.0

        # 3) Смена модели -> сброс порога
        try:
            cur_model = best_params.get(mode, {}).get("long", {}).get("source")
        except Exception:
            cur_model = None

        if cur_model and config[mode].get("last_model") and cur_model != config[mode]["last_model"]:
            if config[mode]["min_prob"] != DEFAULT_MIN_PROB:
                old = config[mode]["min_prob"]
                config[mode]["min_prob"] = DEFAULT_MIN_PROB
                config[mode]["starvation_count"] = 0
                changes.append(f"{mode.upper()}: смена модели ({config[mode]['last_model']} -> {cur_model}). Порог сброшен {old}->{DEFAULT_MIN_PROB}")
        if cur_model:
            config[mode]["last_model"] = cur_model

        log.info(f"{mode.upper()}: closed={total_closed}, winrate={winrate:.1f}%, "
                 f"consec_loss={consec_loss}, hours_since_buy={hours_since_buy:.1f}, "
                 f"min_prob={config[mode]['min_prob']}, starv={config[mode]['starvation_count']}")

        # 4) Мясорубка
        if total_closed >= 5 and winrate < 40.0:
            old = config[mode]["min_prob"]
            new = min(MAX_PROB_CEIL, round(old + 0.02, 2))
            config[mode]["min_prob"] = new
            config[mode]["trail_mult"] = min(1.5, round(config[mode]["trail_mult"] + 0.2, 1))
            config[mode]["starvation_count"] = 0
            if new != old:
                changes.append(f"{mode.upper()}: винрейт {winrate:.1f}% на {total_closed} сделках. Порог {old}->{new}")

        # 5) 3 LOSS подряд
        elif consec_loss >= 3:
            old = config[mode]["min_prob"]
            new = min(MAX_PROB_CEIL, round(old + 0.02, 2))
            config[mode]["min_prob"] = new
            config[mode]["trail_mult"] = min(1.5, round(config[mode]["trail_mult"] + 0.2, 1))
            config[mode]["starvation_count"] = 0
            if new != old:
                changes.append(f"{mode.upper()}: {consec_loss} LOSS подряд. Порог {old}->{new}")

        # 6) ГОЛОДАНИЕ: >=2 часов без новых BUY
        elif hours_since_buy >= STARVATION_HOURS:
            config[mode]["starvation_count"] += 1
            log.info(f"{mode.upper()}: нет новых входов {hours_since_buy:.1f}ч. Счётчик голодания: {config[mode]['starvation_count']}")

            if config[mode]["starvation_count"] >= 2:
                old = config[mode]["min_prob"]
                if old > 0.60:
                    step = 0.10
                elif old > 0.50:
                    step = 0.05
                else:
                    step = 0.02
                new = max(MIN_PROB_FLOOR, round(old - step, 2))
                config[mode]["min_prob"] = new
                config[mode]["starvation_count"] = 0
                if new != old:
                    changes.append(f"{mode.upper()}: нет входов {hours_since_buy:.1f}ч. Порог снижен {old}->{new}")

        else:
            # вход был недавно — счётчик сбрасываем
            config[mode]["starvation_count"] = 0

    if changes:
        save_json(CONFIG_FILE, config)
        msg = "🚨 <b>АУДИТ ВНЁС ИЗМЕНЕНИЯ</b>\n\n" + "\n".join([f"• {c}" for c in changes])
        send_tg(msg)
        log.info("Config updated.")
    else:
        log.info("Изменений не требуется.")

if __name__ == "__main__":
    main()