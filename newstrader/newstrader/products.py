"""Hebelscheine (Knock-outs/Turbos) im echten Depot.

Für Scheine gibt es bei Yahoo keinen Kurs. Ihr Wert folgt aber direkt dem Basiswert:
    Wert ≈ Faktor × (Basiswert − Basispreis)   (Short: Basispreis − Basiswert), in € umgerechnet, nie unter 0.
Der Faktor (Bezugsverhältnis + Währung + Spanne) wird an deinem echten Kaufkurs bei Trade Republic geeicht.

Ein Schein bekommt das Kürzel „<ISIN>.KO“ und ist damit für Portfolio, Kurse und Charts ein ganz normaler Wert.
Die Angaben (Basiswert, Richtung, Basispreis, Knock-out-Schwelle) kommen in dieser Reihenfolge aus
  1. dem Spekulations-Vorschlag mit dieser ISIN (der Normalfall: „nach Vorschlag gekauft“),
  2. den Produktdaten von Trade Republic (beim Abgleich abgefragt).
"""
from __future__ import annotations

import json
import logging
import re
import threading
from datetime import datetime, timezone

import pandas as pd

from .config import STATE_DIR

log = logging.getLogger(__name__)
FILE = STATE_DIR / "products.json"
SUFFIX = ".KO"
_lock = threading.Lock()


def is_product(sym: str | None) -> bool:
    return bool(sym) and sym.endswith(SUFFIX)


def symbol_of(isin: str) -> str:
    return f"{isin}{SUFFIX}"


def load() -> dict:
    try:
        return json.loads(FILE.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def _save(d: dict) -> None:
    FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(d, ensure_ascii=False, indent=1))
    tmp.replace(FILE)


def get(sym_or_isin: str) -> dict | None:
    isin = sym_or_isin[: -len(SUFFIX)] if is_product(sym_or_isin) else sym_or_isin
    return load().get(isin)


def register(isin: str, info: dict) -> dict:
    """Schein eintragen/ergänzen. info: underlying, direction, strike, barrier, size, currency, name."""
    with _lock:
        d = load()
        p = {**d.get(isin, {}), **{k: v for k, v in info.items() if v is not None}}
        p["symbol"] = symbol_of(isin)
        d[isin] = p
        _save(d)
    return p


def known_symbol(isin: str) -> str | None:
    p = load().get(isin)
    return p["symbol"] if p and p.get("underlying") and p.get("strike") else None


# --------------------------------------------------------------------------- Angaben finden
def from_spec(isin: str) -> dict | None:
    """Angaben aus einem Spekulations-Vorschlag mit genau diesem Schein."""
    try:
        from . import spekulation
        hist = spekulation.load().get("history", [])
    except Exception:  # noqa: BLE001
        return None
    for h in reversed(hist):
        ko = h.get("ko") or {}
        if ko.get("isin") != isin:
            continue
        strike = ko.get("strike") or ko.get("barrier")
        if not strike:
            return None
        return {"underlying": h["symbol"], "underlying_isin": h.get("isin"), "direction": h.get("direction") or ko.get("direction"),
                "strike": float(strike), "barrier": float(ko.get("barrier") or strike),
                "size": ko.get("size"), "currency": h.get("currency"),
                "name": f"{'Long' if h.get('direction') == 'long' else 'Short'} {h.get('name')} (Knock-out)",
                "source": "Spekulation"}
    return None


_NAME = re.compile(r"\b(long|short|call|put|bull|bear)\b\s*([\d.,]+)", re.I)


def parse_title(title: str | None) -> dict:
    """„Long 99,463 $“ -> Richtung + Basispreis (TR-Titel eines Scheins)."""
    m = _NAME.search(title or "")
    if not m:
        return {}
    raw = m.group(2)
    num = raw.replace(".", "").replace(",", ".") if "," in raw else raw
    try:
        strike = float(num)
    except ValueError:
        return {}
    d = m.group(1).lower()
    return {"direction": "long" if d in ("long", "call", "bull") else "short", "strike": strike}


def from_tr_details(raw: dict, resolve_underlying) -> dict | None:
    """Angaben aus der TR-Instrumentabfrage (Format nicht dokumentiert – defensiv gelesen)."""
    from .traderepublic import _direction, _num_field
    if not isinstance(raw, dict):
        return None
    flat: dict = {}

    def walk(o, path=""):
        if isinstance(o, dict):
            for k, v in o.items():
                walk(v, f"{path}.{k}" if path else k)
        elif isinstance(o, list):
            for i, v in enumerate(o[:20]):
                walk(v, f"{path}.{i}")
        else:
            flat[path] = o
    walk(raw)
    lower = {k.lower(): v for k, v in flat.items()}
    und_isin = next((v for k, v in lower.items() if "underlying" in k and k.endswith("isin")
                     and isinstance(v, str) and len(v) == 12), None)
    props = {k.rsplit(".", 1)[-1]: v for k, v in lower.items() if "derivative" in k or "properties" in k or "underlying" not in k}
    strike = _num_field(props, "strike", "basispreis")
    barrier = _num_field(props, "barrier", "knockout") or strike
    size = _num_field(props, "size", "ratio", "bezug")
    direction = _direction({k: v for k, v in props.items() if isinstance(v, str)})
    title = next((v for k, v in lower.items() if k.endswith(("shortname", "name")) and isinstance(v, str)), None)
    t = parse_title(title)
    strike = strike or t.get("strike")
    direction = direction or t.get("direction")
    und = resolve_underlying(und_isin) if und_isin else None
    if not (und and strike and direction):
        return None
    cur = next((v for k, v in lower.items() if k.endswith("currency") and isinstance(v, str) and len(v) == 3), None)
    return {"underlying": und, "underlying_isin": und_isin, "direction": direction, "strike": float(strike), "barrier": float(barrier or strike),
            "size": size, "currency": cur, "name": title, "source": "Trade Republic"}


# --------------------------------------------------------------------------- Bewertung
def _intrinsic(p: dict, underlying: float) -> float:
    v = (underlying - p["strike"]) if p["direction"] == "long" else (p["strike"] - underlying)
    return max(0.0, v)


def _knocked(p: dict, underlying: float) -> bool:
    b = p.get("barrier") or p["strike"]
    return underlying <= b if p["direction"] == "long" else underlying >= b


def _underlying_eur(sym: str, cfg=None) -> tuple[float, float, datetime, bool | None] | None:
    """(Kurs in Handelswährung, Umrechnungskurs nach €, Zeit, handelbar)."""
    from .market import get_quote
    q = get_quote(sym, "EUR", cfg)
    if q is None or not q.native_price:
        return None
    return q.native_price, (q.price / q.native_price), q.time, q.tradable


def _underlying_at(p: dict, when: datetime, fx: float) -> float | None:
    """Kurs des Basiswerts (Handelswährung) zum Kaufzeitpunkt: Tradegate-Umsätze von heute (auch vor der US-Eröffnung),
    sonst Minutendaten von Yahoo, wenn sie bis an den Kaufzeitpunkt heranreichen."""
    when = pd.Timestamp(when).tz_convert("UTC")
    if p.get("underlying_isin") and fx:
        try:
            from .realtime import tradegate_intraday
            rows = [r for r in (tradegate_intraday(p["underlying_isin"], min_age=0) or [])
                    if pd.Timestamp(r[0]) <= when + pd.Timedelta(seconds=30)]
            if rows and when - pd.Timestamp(rows[-1][0]) < pd.Timedelta(minutes=20):
                return float(rows[-1][1]) / fx
        except Exception as e:  # noqa: BLE001
            log.info("Tradegate-Umsätze %s nicht abrufbar: %s", p.get("underlying_isin"), e)
    try:
        import yfinance as yf
        h = yf.Ticker(p["underlying"]).history(period="5d", interval="1m")
        if h.empty:
            return None
        idx = h.index.tz_convert("UTC") if h.index.tz is not None else h.index.tz_localize("UTC")
        s = pd.Series(h["Close"].values, index=idx).dropna()
        s = s[s.index <= when]
        if not s.empty and when - s.index[-1] < pd.Timedelta(minutes=20):
            return float(s.iloc[-1])
    except Exception as e:  # noqa: BLE001
        log.info("Minutenkurs %s nicht abrufbar: %s", p.get("underlying"), e)
    return None


def calibrate(isin: str, price_eur: float, when: datetime | None = None, cfg=None) -> dict | None:
    """Faktor so setzen, dass der Schein beim Kauf genau deinen TR-Kurs hatte."""
    p = get(isin)
    if not p or not price_eur or not p.get("underlying"):
        return None
    now = _underlying_eur(p["underlying"], cfg)
    if now is None:
        return None
    fx = now[1]
    underlying = _underlying_at(p, when, fx) if when is not None else None
    used = "Kaufzeitpunkt" if underlying is not None else "aktueller Kurs"
    if underlying is None:
        underlying = now[0]
    v = _intrinsic(p, underlying) * fx
    if v <= 0:
        return None
    log.info("Schein %s geeicht: Kaufkurs %.4f € bei Basiswert %.4f (%s) -> Faktor %.5f",
             isin, price_eur, underlying, used, price_eur / v)
    return register(isin, {"factor": price_eur / v, "calibrated": {
        "price": price_eur, "underlying": underlying, "fx": fx, "basis": used,
        "time": (when or datetime.now(timezone.utc)).isoformat(timespec="seconds")}})


def _factor(p: dict) -> float | None:
    if p.get("factor"):
        return float(p["factor"])
    if p.get("size"):
        return float(p["size"])
    return None


def value_eur(p: dict, underlying: float, fx: float) -> float | None:
    f = _factor(p)
    if f is None:
        return None
    if p.get("knocked") or _knocked(p, underlying):
        return 0.0
    return round(f * _intrinsic(p, underlying) * fx, 4)


TR_FRESH_MIN = 6   # so lange gilt ein Kurs von Trade Republic als aktuell


def tr_fresh(p: dict, minutes: float = TR_FRESH_MIN) -> dict | None:
    t = p.get("tr") or {}
    if not t.get("price") or not t.get("time"):
        return None
    age = (datetime.now(timezone.utc) - datetime.fromisoformat(t["time"])).total_seconds() / 60
    return t if age <= minutes else None


def set_tr_price(isin: str, price: float, pre: float | None = None, cfg=None) -> dict | None:
    """Echter Kurs von Trade Republic (Geldkurs = Verkaufswert). Eicht zugleich den Faktor neu – mit derselben
    Basiswert-Quelle, die zwischen zwei TR-Abfragen bewertet, damit sich deren Fehler aufheben."""
    p = get(isin)
    if not p:
        return None
    upd = {"tr": {"price": float(price), "pre": float(pre) if pre else None,
                  "time": datetime.now(timezone.utc).isoformat(timespec="seconds")}}
    u = _underlying_eur(p["underlying"], cfg) if p.get("underlying") else None
    if u is not None and price > 0:
        v = _intrinsic(p, u[0]) * u[1]
        if v > 0:
            upd["factor"] = float(price) / v
    return register(isin, upd)


def quote(sym: str, cfg=None):
    """Quote wie bei Aktien (Preis in €) – oder None, wenn Schein unbekannt/kein Kurs.
    Frischer TR-Kurs zuerst; dazwischen aus dem Basiswert fortgeschrieben."""
    from .market import Quote
    p = get(sym)
    if not p or not p.get("underlying"):
        return None
    t = tr_fresh(p)
    if t and not p.get("knocked"):
        return Quote(sym, t["price"], t["price"], "EUR", datetime.fromisoformat(t["time"]), "Trade Republic", True)
    u = _underlying_eur(p["underlying"], cfg)
    if u is None:
        return None
    px, fx, ts, tradable = u
    if _knocked(p, px) and not p.get("knocked"):
        register(sym[: -len(SUFFIX)], {"knocked": datetime.now(timezone.utc).isoformat(timespec="seconds")})
        log.warning("Schein %s: Knock-out-Schwelle erreicht (Basiswert %.4g)", sym, px)
    v = value_eur(p, px, fx)
    if v is None:
        return None
    return Quote(sym, v, v, "EUR", ts, f"Basiswert {p['underlying']}", tradable)


def closes(sym: str, period: str = "1y") -> pd.Series | None:
    """Tageswerte des Scheins in € (aus den Schlusskursen des Basiswerts, mit dem heutigen Umrechnungskurs)."""
    from .market import fx_rate, get_currency, get_daily_closes
    p = get(sym)
    if not p or not p.get("underlying") or _factor(p) is None:
        return None
    c = get_daily_closes(p["underlying"], period)
    if c is None or c.empty:
        return None
    cur = get_currency(p["underlying"])
    fx = fx_rate(cur, "EUR") if cur != "EUR" else 1.0
    f = _factor(p)
    sign = 1 if p["direction"] == "long" else -1
    out = ((c - p["strike"]) * sign).clip(lower=0) * f * fx
    if p.get("since"):   # vor dem Kauf gab es den Schein (für dich) nicht – kein erfundener Verlauf
        out = out[out.index >= pd.Timestamp(p["since"][:10])]
    return out


def history(sym: str, period: str, interval: str) -> pd.DataFrame:
    """Verlauf für Charts (Spalte Close, in €), aus dem Verlauf des Basiswerts."""
    import yfinance as yf
    from .market import fx_rate, get_currency
    p = get(sym)
    if not p or not p.get("underlying") or _factor(p) is None:
        return pd.DataFrame()
    h = yf.Ticker(p["underlying"]).history(period=period, interval=interval)
    if h.empty:
        return h
    cur = get_currency(p["underlying"])
    fx = fx_rate(cur, "EUR") if cur != "EUR" else 1.0
    sign = 1 if p["direction"] == "long" else -1
    out = pd.DataFrame({"Close": ((h["Close"] - p["strike"]) * sign).clip(lower=0) * _factor(p) * fx}, index=h.index)
    if p.get("since"):
        since = pd.Timestamp(p["since"])
        idx = out.index.tz_convert("UTC") if out.index.tz is not None else out.index.tz_localize("UTC")
        out = out[idx >= (since.tz_convert("UTC") if since.tz is not None else since.tz_localize("UTC")) - pd.Timedelta(minutes=30)]
    return out


def prev_close(sym: str) -> float | None:
    """Schlusskurs des Scheins vom letzten Handelstag (von TR)."""
    p = get(sym) or {}
    return (p.get("tr") or {}).get("pre")


def spec_stop_eur(sym: str, cfg=None) -> float | None:
    """Stop-Marke des Scheins: sein Wert, wenn der Basiswert den Stop-Loss der Spekulation erreicht."""
    p = get(sym)
    if not p or not p.get("underlying"):
        return None
    try:
        from . import spekulation
        isin = sym[: -len(SUFFIX)]
        h = next((h for h in reversed(spekulation.load().get("history", [])) if (h.get("ko") or {}).get("isin") == isin), None)
    except Exception:  # noqa: BLE001
        return None
    if not h or not h.get("stop"):
        return None
    u = _underlying_eur(p["underlying"], cfg)
    if u is None:
        return None
    return value_eur({**p, "knocked": None}, float(h["stop"]), u[1])
