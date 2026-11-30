"""Tägliche KI-Durchsicht des ganzen Portfolios (Mo–Fr 8:30): Zusammenhang statt Einzelaktien.

Die KI (Gemini, sonst Claude) sieht alle Positionen mit Signal, Nachrichtenlage, Gewicht und die Marktlage und gibt
je Position halten / reduzieren / verkaufen mit Begründung. „verkaufen“ wird nur zusammen mit einem negativen
Signal zur Empfehlung – die KI allein verkauft nichts.
"""
from __future__ import annotations

import json
import logging
import threading
from datetime import datetime, timezone

from . import portfolio as pf
from .config import Config, STATE_DIR

log = logging.getLogger(__name__)
REVIEW_FILE = STATE_DIR / "review.json"
AT = (8, 30)
_running = {"on": False}

SYSTEM = """Du bist Portfoliomanager und schaust jeden Morgen vor Börsenstart auf ein privates Aktiendepot.
Du bekommst alle Positionen (Gewicht, Gewinn/Verlust, Bot-Signal −1…+1, Nachrichtenlage) und die Marktlage.
Beurteile das Depot als Ganzes: Klumpenrisiken (Branche, Land, gleiche Treiber), Positionen mit gekippter Story,
anstehende Risiken. Je Position: "halten", "reduzieren" oder "verkaufen" – nur bei klarem Grund nicht "halten".
summary: 2–3 deutsche Sätze für eine Push-Nachricht. Antworte nur im JSON-Format."""

SCHEMA = {
    "type": "object",
    "properties": {
        "summary": {"type": "string"},
        "risks": {"type": "array", "items": {"type": "string"}},
        "positions": {"type": "array", "items": {
            "type": "object",
            "properties": {"symbol": {"type": "string"}, "view": {"type": "string", "enum": ["halten", "reduzieren", "verkaufen"]},
                           "reason": {"type": "string"}},
            "required": ["symbol", "view", "reason"], "additionalProperties": False}},
    },
    "required": ["summary", "risks", "positions"],
    "additionalProperties": False,
}


CLAUDE_FILE = STATE_DIR / "review_claude.json"
CLAUDE_HOURS = (9, 21)          # Mo–Fr stündlich von 9 bis 21 Uhr (zur vollen Stunde)
_running_claude = {"on": False}

SYSTEM_CLAUDE = """Du bist Portfoliomanager und schaust während der Handelszeit jede Stunde auf ein privates Aktiendepot.
Du bekommst alle Positionen (Gewicht, Gewinn/Verlust, Bot-Signal −1…+1, Nachrichtenlage), die Marktlage, die
Einschätzung von Gemini von heute früh und deine eigene Einschätzung von vor einer Stunde (falls vorhanden).
Beurteile das Depot als Ganzes: Klumpenrisiken (Branche, Land, gleiche Treiber), Positionen mit gekippter Story,
neue Risiken seit heute früh. Prüfe Geminis Einschätzung kritisch – übernimm sie nicht ungeprüft. Ändere deine
Einschätzung von vor einer Stunde nur, wenn sich etwas Wesentliches geändert hat.
Je Position: "halten", "reduzieren" oder "verkaufen" – nur bei klarem Grund nicht "halten".
Hebelscheine (Branche „Hebelschein“) sind kurzfristige Spekulationen mit eigenem Stop – bewerte sie am Basiswert.
summary: 2–3 deutsche Sätze für eine Push-Nachricht. Antworte nur im JSON-Format."""


def load() -> dict:
    try:
        return json.loads(REVIEW_FILE.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def load_claude() -> dict:
    try:
        return json.loads(CLAUDE_FILE.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def sell_views() -> dict[str, str]:
    """Symbol -> Begründung, wo die heutige Durchsicht „verkaufen“ sagt. Die stündliche Claude-Durchsicht (wenn höchstens
    2 Std. alt) gilt je Position vor der Gemini-Durchsicht vom Morgen."""
    today = datetime.now(pf.BERLIN).date().isoformat()
    views: dict[str, tuple[str, str]] = {}
    r = load()
    if r.get("day") == today and not r.get("error"):
        views.update({p["symbol"]: (p.get("view"), p.get("reason", "")) for p in r.get("positions", [])})
    c = load_claude()
    if c.get("day") == today and not c.get("error") and c.get("time"):
        age = (datetime.now(timezone.utc) - datetime.fromisoformat(c["time"])).total_seconds()
        if age <= 2 * 3600:
            views.update({p["symbol"]: (p.get("view"), "Claude: " + p.get("reason", "")) for p in c.get("positions", [])})
    return {s: why for s, (view, why) in views.items() if view == "verkaufen"}


def _depot_lines(cfg: Config) -> list[str] | None:
    from . import manager
    from .portfolio_service import overview
    state = manager.load_state()
    if not state.get("start_capital"):
        return None
    txns = pf.load_txns("model")
    ov = overview(cfg, manager.cash_of(state["start_capital"], txns), "model", txns)
    k = ov["kpi"]
    reg = manager._last_regime or {}
    lines = [f"Depot {k['total']:.0f} €, Cash {k.get('cash') or 0:.0f} €. Marktlage: {reg.get('text', 'unbekannt')}."]
    for p in ov["positions"]:
        lines.append(f"- {p['name']} ({p['symbol']}), {p.get('sector') or '?'}/{p.get('country') or '?'}: Gewicht "
                     f"{p['value'] / k['total']:.0%}, G/V {p['pnl_pct'] or 0:+.0%}, Signal "
                     f"{p['signal'] if p['signal'] is not None else 0:+.2f}; {p.get('signal_summary') or 'keine Meldungen'}")
    return lines


def run(cfg: Config, analyst, notify) -> dict | None:
    lines = _depot_lines(cfg)
    if lines is None:
        return None
    data, provider = analyst.ask_json(SYSTEM, "\n".join(lines), SCHEMA)
    rev = {**data, "day": datetime.now(pf.BERLIN).date().isoformat(), "provider": provider,
           "time": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    pf._atomic_write(REVIEW_FILE, rev)
    flagged = [p for p in rev.get("positions", []) if p.get("view") != "halten"]
    msg = rev["summary"] + ("\n" + "\n".join(f"• {p['symbol']}: {p['view']} – {p['reason']}" for p in flagged[:4]) if flagged else "")
    notify(cfg, "☀️ Depot-Durchsicht", msg)
    log.info("Depot-Durchsicht (%s): %d Hinweise", provider, len(flagged))
    return rev


def tick(cfg: Config, analyst, notify) -> None:
    now = datetime.now(pf.BERLIN)
    if analyst is None or now.weekday() >= 5 or (now.hour, now.minute) < AT or now.hour >= 12 or _running["on"]:
        return
    if load().get("day") == now.date().isoformat():
        return
    _running["on"] = True

    def go():
        try:
            run(cfg, analyst, notify)
        except Exception as e:  # noqa: BLE001
            log.warning("Depot-Durchsicht fehlgeschlagen: %s", e)
            pf._atomic_write(REVIEW_FILE, {**load(), "day": now.date().isoformat(), "error": str(e)[:200]})
        finally:
            _running["on"] = False
    threading.Thread(target=go, daemon=True, name="review").start()


# --------------------------------------------------------------------------- stündlich: Claude
def _flags(r: dict) -> dict[str, str]:
    return {p["symbol"]: p["view"] for p in r.get("positions", []) if p.get("view") != "halten"}


def run_claude(cfg: Config, analyst, notify, now: datetime | None = None) -> dict | None:
    """Stündliche Claude-Durchsicht (zusätzlich zur Gemini-Durchsicht am Morgen). Push nur, wenn sich Claudes
    Hinweise gegenüber der letzten Stunde ändern."""
    now = now or datetime.now(pf.BERLIN)
    lines = _depot_lines(cfg)
    if lines is None:
        return None
    today = now.date().isoformat()
    gem = load()
    if gem.get("day") == today and not gem.get("error"):
        lines.append(f"\nEinschätzung von {(gem.get('provider') or 'gemini').capitalize()} heute früh: {gem.get('summary', '')}")
        lines += [f"- {p['symbol']}: {p['view']} – {p.get('reason', '')}" for p in gem.get("positions", [])
                  if p.get("view") != "halten"]
    prev = load_claude()
    if prev.get("day") == today and not prev.get("error"):
        lines.append(f"\nDeine Einschätzung um {prev.get('hour', '?')} Uhr: {prev.get('summary', '')}")
        lines += [f"- {s}: {v}" for s, v in _flags(prev).items()]
    data = analyst.ask_claude_json(SYSTEM_CLAUDE, "\n".join(lines), SCHEMA, timeout=300)
    rev = {**data, "day": today, "hour": f"{now.hour:02d}:00", "provider": "claude",
           "time": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    pf._atomic_write(CLAUDE_FILE, rev)
    before = _flags(prev) if prev.get("day") == today and not prev.get("error") else {}
    after = _flags(rev)
    if after != before and (after or before):
        changed = [f"• {s}: {v} – {next((p['reason'] for p in rev['positions'] if p['symbol'] == s), '')}"
                   for s, v in after.items() if before.get(s) != v]
        gone = [s for s in before if s not in after]
        msg = rev["summary"] + ("\n" + "\n".join(changed[:4]) if changed else "") + (
            f"\nWieder „halten“: {', '.join(gone)}" if gone else "")
        notify(cfg, f"🧠 Claude-Durchsicht {rev['hour']}", msg)
    log.info("Claude-Durchsicht %s: %d Hinweise", rev["hour"], len(after))
    return rev


def tick_claude(cfg: Config, analyst, notify) -> None:
    now = datetime.now(pf.BERLIN)
    if analyst is None or now.weekday() >= 5 or not CLAUDE_HOURS[0] <= now.hour <= CLAUDE_HOURS[1] or _running_claude["on"]:
        return
    if getattr(analyst, "backend", None) != "cli" or not analyst.claude_ok():
        return
    last = load_claude()
    if last.get("day") == now.date().isoformat() and last.get("hour") == f"{now.hour:02d}:00":
        return
    _running_claude["on"] = True

    def go():
        try:
            run_claude(cfg, analyst, notify, now)
        except Exception as e:  # noqa: BLE001
            log.warning("Claude-Durchsicht fehlgeschlagen: %s", e)
            pf._atomic_write(CLAUDE_FILE, {**load_claude(), "day": now.date().isoformat(), "hour": f"{now.hour:02d}:00",
                                           "error": str(e)[:200], "time": datetime.now(timezone.utc).isoformat(timespec="seconds")})
        finally:
            _running_claude["on"] = False
    threading.Thread(target=go, daemon=True, name="review-claude").start()
