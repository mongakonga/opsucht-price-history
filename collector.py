import argparse
import json
import os
import re
import statistics
import time
import urllib.error
import urllib.request
from pathlib import Path

BASE_URL = "https://api.opsucht.net"
USER_AGENT = "opsucht-price-history-collector/1.0"
RETENTION_SECONDS = 30 * 24 * 3600
SEVEN_DAYS_SECONDS = 7 * 24 * 3600
MAX_SALES_PER_ITEM = 200
COLOR_CODE_RE = re.compile(r"§[0-9a-fk-orx]|&[0-9a-fk-or]", re.IGNORECASE)


def fetch_json(path: str):
    req = urllib.request.Request(
        f"{BASE_URL}{path}",
        headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=20) as resp:
        if resp.status != 200:
            raise RuntimeError(f"HTTP {resp.status} for {path}")
        return json.loads(resp.read().decode("utf-8"))


def normalize_material(raw: str) -> str:
    if not raw:
        return "minecraft:air"
    mat = raw.strip().lower()
    return mat if ":" in mat else f"minecraft:{mat}"


def clean_name(raw: str) -> str:
    if not raw:
        return ""
    return " ".join(COLOR_CODE_RE.sub("", raw).strip().split())


def build_item_key(material: str, display_name: str) -> str:
    mat = normalize_material(material)
    name = clean_name(display_name).lower()
    return f"{mat}|{name}" if name else mat


def load_json(path: Path, default):
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def calc_trend_7d(history_points: list, now: int):
    if len(history_points) < 2:
        return None
    cutoff = now - SEVEN_DAYS_SECONDS
    recent = [pt for pt in history_points if pt["t"] >= cutoff and pt.get("p", 0) > 0]
    if len(recent) < 2:
        return None
    # Mindestens ~24 Stunden Zeitspanne, sonst keinen Scheintrend melden
    if recent[-1]["t"] - recent[0]["t"] < 24 * 3600:
        return None
    oldest = recent[0]["p"]
    newest = recent[-1]["p"]
    if oldest <= 0:
        return None
    return round(((newest - oldest) / oldest) * 100.0, 2)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--data-dir", required=True)
    args = parser.parse_args()

    data_dir = Path(args.data_dir)
    data_dir.mkdir(parents=True, exist_ok=True)
    history_path = data_dir / "history.json"
    state_path = data_dir / "state.json"

    now = int(time.time())
    hour_bucket = (now // 3600) * 3600

    try:
        auctions = fetch_json("/auctions/active")
    except Exception as exc:
        print(f"Warnung: /auctions/active nicht erreichbar ({exc}) – Durchlauf übersprungen.")
        return

    try:
        market_raw = fetch_json("/market/prices")
    except Exception as exc:
        print(f"Warnung: /market/prices nicht erreichbar ({exc}) – nur Auktionen verarbeitet.")
        market_raw = None

    history = load_json(
        history_path,
        {"schemaVersion": 1, "updatedAtEpochSeconds": 0, "snapshotCount": 0, "items": {}, "market": {}},
    )
    prev_state = load_json(state_path, {"updatedAt": 0, "activeAuctions": {}})
    prev_auctions = prev_state.get("activeAuctions", {})

    current_auctions = {}
    active_prices_by_key = {}

    if isinstance(auctions, list):
        for entry in auctions:
            if not isinstance(entry, dict):
                continue
            uid = str(entry.get("uid") or "")
            item = entry.get("item") or {}
            material = normalize_material(item.get("material", ""))
            display = clean_name(item.get("displayName", ""))
            amount = max(1, int(item.get("amount") or 1))
            start_bid = float(entry.get("startBid") or 0)
            current_bid = float(entry.get("currentBid") or 0)
            instant_buy = float(entry.get("instantBuyPrice") or 0)
            enchants = item.get("enchantments") if isinstance(item.get("enchantments"), dict) else {}

            key = build_item_key(material, display)

            # Realistischen Stückpreis für aktive Angebote ermitteln (Lock-Startgebote ignorieren)
            unit_price = None
            if current_bid > 0:
                unit_price = current_bid / amount
            elif instant_buy > 0:
                unit_price = instant_buy / amount
            elif start_bid >= 100:
                unit_price = start_bid / amount

            if unit_price and unit_price > 0:
                active_prices_by_key.setdefault(key, []).append(unit_price)

            if uid:
                current_auctions[uid] = {
                    "key": key,
                    "material": material,
                    "displayName": display,
                    "enchants": enchants,
                    "amount": amount,
                    "startBid": start_bid,
                    "currentBid": current_bid,
                    "instantBuyPrice": instant_buy,
                    "lastSeen": now,
                }

    items_db = history.setdefault("items", {})

    # 1) Verschwundene Auktionen per UID-Diffing als wahrscheinliche Verkäufe auswerten
    for uid, old in prev_auctions.items():
        if uid in current_auctions:
            continue
        amount = max(1, int(old.get("amount") or 1))
        current_bid = float(old.get("currentBid") or 0)
        # Hohe Verlässlichkeit: Auktion hatte mindestens ein echtes Gebot und ist nun beendet
        if current_bid <= 0:
            continue

        sale_unit_price = round(current_bid / amount, 2)
        if sale_unit_price <= 0:
            continue

        key = old["key"]
        rec = items_db.setdefault(
            key,
            {
                "material": old.get("material", "minecraft:air"),
                "displayName": old.get("displayName", ""),
                "enchants": old.get("enchants", {}),
                "sales": [],
                "history": [],
            },
        )
        sales = rec.setdefault("sales", [])
        sales.append({"t": now, "p": sale_unit_price})
        cutoff = now - RETENTION_SECONDS
        sales = [s for s in sales if s["t"] >= cutoff][-MAX_SALES_PER_ITEM:]
        rec["sales"] = sales

    # 2) Aktive Angebots-Mediane pro Stunde mitschneiden + Kennzahlen aktualisieren
    cutoff = now - RETENTION_SECONDS
    for key, prices in active_prices_by_key.items():
        # Bei >=4 Angeboten extreme Ausreißer (oberste/unterste 10%) kappen
        sorted_p = sorted(prices)
        if len(sorted_p) >= 4:
            trim = max(1, len(sorted_p) // 10)
            trimmed = sorted_p[trim:-trim] or sorted_p
        else:
            trimmed = sorted_p
        active_median = round(statistics.median(trimmed), 2)

        # Metadaten aus einem aktuellen Eintrag übernehmen
        sample = next((a for a in current_auctions.values() if a["key"] == key), None)
        rec = items_db.setdefault(
            key,
            {
                "material": sample["material"] if sample else key.split("|")[0],
                "displayName": sample["displayName"] if sample else "",
                "enchants": sample["enchants"] if sample else {},
                "sales": [],
                "history": [],
            },
        )
        rec["activeMedianPrice"] = active_median
        rec["activeListingCount"] = len(prices)

        hist = [pt for pt in rec.get("history", []) if pt["t"] >= cutoff]
        if hist and hist[-1]["t"] == hour_bucket:
            hist[-1]["p"] = active_median
            hist[-1]["n"] = len(prices)
        else:
            hist.append({"t": hour_bucket, "p": active_median, "n": len(prices)})
        rec["history"] = hist

    # 3) Verkaufsstatistiken & 7T-Trend für alle Items neu berechnen
    for key, rec in items_db.items():
        sales = [s for s in rec.get("sales", []) if s["t"] >= cutoff]
        rec["sales"] = sales
        sale_prices = [s["p"] for s in sales]
        week_cutoff = now - SEVEN_DAYS_SECONDS
        weekly_sales = sum(1 for s in sales if s["t"] >= week_cutoff)

        rec["saleCount"] = len(sale_prices)
        rec["weeklySales"] = weekly_sales
        rec["latestSalePrice"] = sale_prices[-1] if sale_prices else None
        rec["medianSalePrice"] = round(statistics.median(sale_prices), 2) if sale_prices else None
        rec["avgSalePrice"] = round(sum(sale_prices) / len(sale_prices), 2) if sale_prices else None

        # Für 7T-Trend Verkäufe bevorzugen, falls genug vorhanden, sonst Stunden-Verlauf
        trend_source = sales if len(sales) >= 4 else rec.get("history", [])
        rec["trendPct7d"] = calc_trend_7d(trend_source, now)

    # 4) Vanilla-/Marktplatzpreise (/market/prices) pro Stunde kompakt speichern
    if isinstance(market_raw, dict):
        market_db = history.setdefault("market", {})
        for _category, items_map in market_raw.items():
            if not isinstance(items_map, dict):
                continue
            for item_name, orders in items_map.items():
                if not isinstance(orders, list):
                    continue
                buy_p = None
                sell_p = None
                for o in orders:
                    if not isinstance(o, dict):
                        continue
                    side = str(o.get("orderSide", "")).upper()
                    price = float(o.get("price") or 0)
                    if price <= 0:
                        continue
                    if side == "BUY":
                        buy_p = price if buy_p is None else max(buy_p, price)
                    elif side == "SELL":
                        sell_p = price if sell_p is None else min(sell_p, price)
                if buy_p is None and sell_p is None:
                    continue
                mrec = market_db.setdefault(item_name, {"history": []})
                mrec["buyPrice"] = buy_p
                mrec["sellPrice"] = sell_p
                mhist = [pt for pt in mrec.get("history", []) if pt["t"] >= cutoff]
                point = {"t": hour_bucket, "b": buy_p, "s": sell_p}
                if mhist and mhist[-1]["t"] == hour_bucket:
                    mhist[-1] = point
                else:
                    mhist.append(point)
                mrec["history"] = mhist

    history["updatedAtEpochSeconds"] = now
    history["snapshotCount"] = int(history.get("snapshotCount", 0)) + 1

    history_path.write_text(json.dumps(history, separators=(",", ":"), ensure_ascii=False), encoding="utf-8")
    state_path.write_text(
        json.dumps({"updatedAt": now, "activeAuctions": current_auctions}, separators=(",", ":"), ensure_ascii=False),
        encoding="utf-8",
    )
    print(f"OK: {len(current_auctions)} aktive Auktionen verarbeitet, {len(items_db)} Items in history.json.")


if __name__ == "__main__":
    main()
