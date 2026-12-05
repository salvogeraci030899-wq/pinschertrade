"""Esecutore: porta su Bitget i trade delle strategie in modalità "live".

Segue la prova su carta (paper_trades.json): quando una strategia live apre un trade su carta,
l'esecutore apre la stessa posizione su Bitget; quando il trade su carta si chiude, chiude la posizione.
Così ciò che succede con i soldi veri è sempre confrontabile con la prova su carta.

Tre livelli, tutti necessari per mandare un ordine vero:
1. la strategia è "live" in automation.json, che a sua volta è ammesso solo se confermata dalla prova finale;
2. in automation.json "risk.trading_enabled" è true (interruttore generale, dall'app);
3. i segreti BITGET_API_KEY / SECRET / PASSPHRASE sono impostati su GitHub.
Se manca anche uno dei tre, l'esecutore gira lo stesso ma in modalità SIMULATA (nessun ordine).

Limiti di rischio (automation.json -> risk), controllati prima di ogni ingresso:
- risk_per_trade_pct: perdita massima se scatta lo stop, in % del patrimonio;
- max_leverage: leva massima (margine isolato);
- max_exposure_x: esposizione totale massima (somma dei nominali) in multipli del patrimonio,
  perché BTC, ETH e SOL si muovono insieme: tre posizioni sono quasi una sola scommessa;
- max_open_positions: posizioni aperte contemporaneamente;
- max_same_direction: posizioni nello stesso verso (tutte long o tutte short) al massimo: le crypto si muovono
  insieme, quindi più short (o più long) aperti insieme sono di fatto la stessa scommessa;
- max_daily_loss_pct: se la perdita del giorno (UTC) supera questa soglia, niente nuovi ingressi fino a domani;
- daily_target_pct: se il guadagno del giorno raggiunge l'obiettivo, niente nuovi ingressi fino a domani (0 = nessuno);
- agente eventi (event_guard.py): con una pausa in corso per una notizia di rischio, niente nuovi ingressi.

Sicurezza:
- ogni posizione nasce con lo stop loss già sull'exchange: protetta anche se il bot si ferma;
- riconciliazione a ogni giro: se su Bitget manca una posizione dell'esecutore senza che lo storico di
  Bitget ne mostri la chiusura (stop scattato sull'exchange o chiusa a mano), o c'è con la direzione
  sbagliata, si blocca tutto e arriva un avviso;
- emergenza (dall'app): chiude le posizioni aperte dall'esecutore e blocca.
Limite noto: lo stop che segue il prezzo e le uscite a tempo vengono eseguiti alla chiusura della
candela (quando il trade su carta si chiude), non dentro la candela come nella simulazione.
"""
import hashlib
import json
import os
import tempfile
from datetime import datetime, timezone

import requests

import epoch
from bitget_client import BitgetClient, DryRunClient, round_down
from fmt_it import it, it_g
from market_data import TF_DELTA, TRADE_ASSETS

STATE_PATH = "live_trades.json"
RUIN_PCT = 10.0                     # conto carta: patrimonio sotto questa quota del capitale di partenza = capitale esaurito, partita persa
PAPER_PATH = "paper_account.json"
PAPER_NOBASKET_PATH = "paper_account_senza_chiusura.json"   # conto carta di confronto: stessi segnali e regole, ma senza chiusura totale del portafoglio   # conto della carta: sempre acceso, anche quando gli ordini veri sono attivi
EQUITY_PATH = "equity_history.json"     # un record al giorno: apertura, chiusura, versamenti/prelievi, guadagno
DEFAULT_RISK = {
    "trading_enabled": False,
    "risk_per_trade_pct": 0.5,
    "max_leverage": 3,
    "max_exposure_x": 1.5,
    "max_open_positions": 3,
    "max_same_direction": 2,        # posizioni nello stesso verso al massimo (le coin si muovono insieme)
    "max_daily_loss_pct": 3.0,
    "daily_target_pct": 0.0,        # obiettivo del giorno: raggiunto, niente nuovi ingressi fino a domani (0 = nessuno)
    "portfolio_target_pct": 0.0,    # in AGGIUNTA a stop e target di ogni trade: se il totale delle posizioni aperte (vincenti e perdenti insieme) arriva a +X% del conto, chiude tutto (0 = spento)
    "portfolio_stop_pct": 0.0,      # lo stesso in perdita: a -X% chiude tutto (0 = spento)
    "max_strategy_dd_pct": 5.0,     # perdita massima di una strategia reale dal suo massimo: oltre, l'agente la riporta su carta
    "dry_run_equity": 1000.0,
    "near_candidates": 0,           # 1 = alto rischio: anche le strategie non candidate per poco (automation.near_keys) vengono eseguite, su carta e in REALE, con tutti i limiti
    "real_follows_paper": 0,        # 1 = anche in REALE l'esecutore segue le strategie su carta (non confermate), con tutti i limiti: scelta esplicita, spenta di default
    "shadow_paper": True,           # la carta esegue le strategie migliori (live, candidate, quasi candidate a opzione accesa), con gli STESSI limiti del reale
}
# Valori ammessi per ogni limite (anche dall'app): fuori da qui il comando viene rifiutato
RISK_BOUNDS = {
    "risk_per_trade_pct": (0.1, 2.0),
    "max_leverage": (1, 5),
    "max_exposure_x": (0.5, 3.0),
    "max_open_positions": (1, 6),
    "max_same_direction": (1, 6),
    "max_daily_loss_pct": (1.0, 10.0),
    "daily_target_pct": (0.0, 10.0),
    "max_strategy_dd_pct": (1.0, 20.0),
    "portfolio_target_pct": (0.0, 20.0),
    "portfolio_stop_pct": (0.0, 20.0),
    "near_candidates": (0, 1),
    "real_follows_paper": (0, 1),
    "dry_run_equity": (100.0, 1_000_000.0),
}
DEFAULT_SPECS = {"volume_place": 3, "price_place": 1, "min_size": 0.001}


def risk_config(cfg):
    return {**DEFAULT_RISK, **(cfg.get("risk") or {})}


def contract_specs(symbol):
    """Decimali di quantità e prezzo e quantità minima del contratto (API pubblica)."""
    try:
        r = requests.get("https://api.bitget.com/api/v2/mix/market/contracts",
                         params={"symbol": symbol, "productType": "USDT-FUTURES"}, timeout=10)
        c = r.json()["data"][0]
        return {"volume_place": int(c["volumePlace"]), "price_place": int(c["pricePlace"]), "min_size": float(c["minTradeNum"])}
    except Exception:
        return None


def public_prices(symbols):
    """Ultimi prezzi (API pubblica Bitget) per segnare il conto simulato. Errore: {} (il guadagno non realizzato resta a zero)."""
    out = {}
    for s in sorted(set(symbols)):
        try:
            r = requests.get("https://api.bitget.com/api/v2/mix/market/ticker", params={"symbol": s, "productType": "USDT-FUTURES"}, timeout=10)
            out[s] = float(r.json()["data"][0]["lastPr"])
        except Exception:
            continue
    return out


def public_funding(symbols):
    """Tasso di funding attuale per coin (API pubblica Bitget), per addebitare il funding al conto simulato. Errore: {} (niente funding)."""
    out = {}
    for s in sorted(set(symbols)):
        try:
            r = requests.get("https://api.bitget.com/api/v2/mix/market/current-fund-rate", params={"symbol": s, "productType": "USDT-FUTURES"}, timeout=10)
            out[s] = float(r.json()["data"][0]["fundingRate"])
        except Exception:
            continue
    return out


FUNDING_SECONDS = 8 * 3600          # Bitget regola il funding alle 00:00, 08:00 e 16:00 UTC


def sim_strategy_stats(state, ledger_unused=None):
    """Statistiche per strategia dei trade che il conto simulato (cioè il reale) ha davvero aperto, e confronto con lo storico.
    Rendimento per trade in % del nominale (commissioni e funding compresi): lo stesso modo del laboratorio."""
    import paper
    by = {}
    for p in (state.get("positions") or {}).values():
        row = by.setdefault(p.get("key"), {"nets": [], "open": 0, "skipped": 0})
        if p.get("status") == "open":
            row["open"] += 1
        elif p.get("status") == "skipped":
            row["skipped"] += 1
        elif p.get("status") == "closed" and p.get("net") is not None and p.get("size") and p.get("entry"):
            row["nets"].append(p["net"] / (p["size"] * p["entry"]) * 100)
    out = {}
    for key, row in by.items():
        nets, n = row["nets"], len(row["nets"])
        entry = {"n": n, "open": row["open"], "skipped": row["skipped"]}
        if n:
            entry.update(win_rate=round(sum(1 for v in nets if v > 0) / n * 100, 1), avg_net_pct=round(sum(nets) / n, 3), total_net_pct=round(sum(nets), 2))
        try:
            cmp = paper.vs_backtest(nets, paper.lab_result(key))
        except Exception:       # noqa: BLE001 — il confronto e' facoltativo
            cmp = None
        if cmp:
            entry["vs_backtest"] = cmp
        out[key] = entry
    return out


def size_position(equity, entry, stop, risk, open_notional, specs):
    """Quantità (in coin) da aprire, o (0, motivo) se un limite lo impedisce.
    Quantità = rischio ammesso / distanza dello stop, poi tagliata da leva ed esposizione totale."""
    if equity <= 0 or entry <= 0:
        return 0.0, "patrimonio o prezzo non validi"
    dist = abs(entry - stop) / entry
    if dist <= 0:
        return 0.0, "stop uguale all'ingresso"
    notional = equity * risk["risk_per_trade_pct"] / 100 / dist
    notional = min(notional, equity * risk["max_leverage"])                    # leva massima sul solo trade
    room = equity * risk["max_exposure_x"] - open_notional                     # esposizione totale rimasta
    if room <= 0:
        return 0.0, "esposizione totale al massimo"
    notional = min(notional, room)
    size = round_down(notional / entry, specs["volume_place"])
    if size < specs["min_size"]:
        return 0.0, "quantità sotto il minimo del contratto"
    return size, ""


def run_paper_account_senza_chiusura(cfg, ledger, state_path=PAPER_NOBASKET_PATH, **kw):
    """Conto di confronto: identico al conto carta ma con obiettivo e stop di portafoglio spenti. Nessun avviso, mai Bitget.
    Ricorda quando è partito (first_run): il confronto conta solo i trade da allora."""
    now = kw.get("now") or datetime.now(timezone.utc)
    changed = run_paper_account(cfg, ledger, state_path=state_path, notify=None, risk_override={"portfolio_target_pct": 0, "portfolio_stop_pct": 0}, **kw)
    state = _load(state_path)
    if not state.get("first_run"):
        state["first_run"] = now.isoformat(timespec="seconds")
        _save(state, state_path)
    return changed


def run_paper_account(cfg, ledger, state_path=PAPER_PATH, notify=None, risk_override=None, **kw):
    """Conto della carta, SEMPRE acceso: l'esecutore simulato segue le strategie su carta con gli stessi limiti del reale,
    in un file suo (paper_account.json), anche quando gli ordini veri sono accesi. Non tocca mai Bitget."""
    pcfg = {**cfg, "risk": {**(cfg.get("risk") or {}), "shadow_paper": True, **(risk_override or {})}}
    now = kw.get("now") or datetime.now(timezone.utc)
    changed = run(pcfg, ledger, None, "simulata", state_path=state_path, notify=notify, **kw)
    # marca dell'ultimo giro: il controllo di salute (watchdog.py) avvisa se la carta non si aggiorna
    state = _load(state_path)
    state["updated_at"] = now.isoformat(timespec="seconds")
    _save(state, state_path)
    return changed


def _load(path):
    if os.path.exists(path):
        with open(path) as f:
            return json.load(f)
    return {"positions": {}, "day": {}, "halted": False, "events": []}


def _save(state, path):
    state["events"] = state["events"][-300:]
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(os.path.abspath(path)), suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(state, f, indent=1)
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.remove(tmp)
        raise


def make_client(cfg):
    """Client vero solo se l'interruttore generale è acceso e le chiavi ci sono; altrimenti simulato."""
    risk = risk_config(cfg)
    keys = all(os.environ.get(k) for k in ("BITGET_API_KEY", "BITGET_API_SECRET", "BITGET_API_PASSPHRASE"))
    if risk["trading_enabled"] and keys and not cfg.get("emergency"):
        return BitgetClient.from_env(), ("demo" if os.environ.get("BITGET_DEMO", "0") == "1" else "reale")
    return None, "simulata"


def run(cfg, ledger, client=None, mode="simulata", state_path=STATE_PATH, now=None, notify=None, specs_fn=contract_specs,
        guard_path=None, prices_fn=public_prices, epoch_path=None, funding_fn=public_funding, near_keys=frozenset(), candidate_keys=None):
    """Un giro dell'esecutore. Ritorna True se lo stato è cambiato."""
    now = now or datetime.now(timezone.utc)
    now_ts, today = int(now.timestamp()), now.strftime("%Y-%m-%d")
    risk = risk_config(cfg)
    state = _load(state_path)
    before = json.dumps(state, sort_keys=True)
    # Ripartenza da zero (reset_epoch.json): solo il conto SIMULATO ricomincia. Con un client vero le posizioni non si toccano mai.
    ep = epoch.current(epoch_path)
    if state.get("epoch", "") != ep:
        if client is None and mode == "simulata":
            state = {"positions": {}, "day": {}, "halted": False, "events": [], "epoch": ep}
        state["epoch"] = ep
    state["mode"] = mode
    if client is None:
        sim = state.setdefault("simulated", {"cash": risk["dry_run_equity"], "equity": risk["dry_run_equity"], "positions": {}})
        client = DryRunClient(sim.get("cash", sim.get("equity", risk["dry_run_equity"])), sim.get("positions"))
        sim.setdefault("start", risk["dry_run_equity"])
    import events

    def say(text):
        """Avviso su Telegram e riga nel registro degli eventi (con la modalità: simulata, demo o reale)."""
        events.record("ordini", "esecutore", f"Esecutore ({mode}): {text}", at=now, mode=mode)
        if notify:
            # niente "_" (big_candle:1d…): Telegram lo leggerebbe come inizio del corsivo e rifiuterebbe il messaggio
            notify(f"{'🤖' if mode != 'simulata' else '🧪'} ESECUTORE ({mode.upper()})\n{text.replace('_', ' ')}")

    def log(kind, **data):
        state["events"].append({"at": now.isoformat(timespec="seconds"), "kind": kind, **data})

    ours = {tid: p for tid, p in state["positions"].items() if p["status"] == "open"}

    # --- emergenza: chiude tutto ciò che ha aperto e si ferma ---
    if cfg.get("emergency"):
        for tid, p in ours.items():
            try:
                client.close_position(p["symbol"], p["side"])
                p.update(status="closed", closed_at=now.isoformat(timespec="seconds"), close_reason="EMERGENZA")
                log("close", id=tid, reason="EMERGENZA")
            except Exception as e:
                log("error", id=tid, error=str(e))
                say(f"Emergenza: chiusura di {p['symbol']} FALLITA ({e}). Controlla subito su Bitget.")
        if ours:
            say(f"Emergenza: chiuse {len(ours)} posizioni.")
        state["halted"], state["halt_reason"] = True, "emergency"
        return _finish(state, before, state_path, client, mode)

    # Blocco dovuto all'emergenza ed emergenza ormai tolta: si sblocca da solo. Serve perché lo
    # sblocco dall'app può arrivare prima che il bot abbia salvato il blocco (due workflow diversi).
    # Il blocco per posizioni diverse dal previsto invece resta finché non lo togli tu.
    if state["halted"]:
        reason = state.get("halt_reason") or ("mismatch" if any(e.get("kind") == "halt" for e in state["events"]) else "emergency")
        if reason == "emergency":
            state["halted"], state["halt_reason"] = False, None
            log("unhalt", reason="emergenza tolta")

    # --- il conto simulato si segna ai prezzi di adesso (il reale lo fa da solo) ---
    if isinstance(client, DryRunClient) and client._positions:
        try:
            client.set_marks(prices_fn([s for s in client._positions]))
        except Exception:       # noqa: BLE001 — senza prezzi il guadagno non realizzato resta a zero
            pass

    # --- funding: ogni 8 ore le posizioni aperte pagano o incassano il funding, come sul conto vero ---
    if isinstance(client, DryRunClient) and client._positions:
        try:
            due = {}
            for s, pos in client._positions.items():
                if not pos.get("funded_to"):
                    pos["funded_to"] = now_ts           # posizioni di prima del funding: si parte da adesso
                last = pos["funded_to"]
                k = now_ts // FUNDING_SECONDS - int(last) // FUNDING_SECONDS
                if k > 0 and pos.get("entry"):
                    due[s] = k
            rates = funding_fn(list(due)) if due else {}
            for s, k in due.items():
                pos = client._positions[s]
                mark = client._marks.get(s) or pos["entry"]
                if s in rates:
                    client.charge_funding(s, k * pos["size"] * mark * rates[s] * client._dir(pos["side"]))
                    pos["funded_to"] = now_ts
        except Exception:       # noqa: BLE001 — senza tassi il funding non si addebita e si riprova al giro dopo
            pass

    # --- riconciliazione: Bitget deve avere esattamente le posizioni aperte dall'esecutore ---
    try:
        equity, exchange = client.equity(), client.positions()
    except Exception as e:
        log("error", error=f"lettura conto: {e}")
        say(f"Impossibile leggere il conto Bitget ({e}): nessuna operazione in questo giro.")
        return _finish(state, before, state_path, client, mode)
    # Le posizioni dell'esecutore devono esserci, con la direzione giusta. Le altre posizioni su Bitget sono
    # manuali (aperte da te nell'app o su Bitget): non bloccano nulla, ma su quella coin l'esecutore non entra.
    actual = {s: p["side"] for s, p in exchange.items()}
    # Posizione dell'esecutore sparita da Bitget perché chiusa lì (stop scattato sull'exchange, o chiusa a mano):
    # lo storico delle posizioni chiuse lo conferma, quindi non è un'anomalia. Il trade su carta si chiude alla
    # fine della candela e l'esecutore non la riapre (resta registrata come chiusa).
    gone = [(tid, p) for tid, p in ours.items() if p["symbol"] not in actual]
    if gone and hasattr(client, "closed_positions"):
        try:
            closed = client.closed_positions(30)
        except Exception as e:
            closed = []
            log("error", error=f"storico posizioni chiuse: {e}")
        for tid, p in gone:
            opened_ms = int(datetime.fromisoformat(p["opened_at"]).timestamp() * 1000) if p.get("opened_at") else 0
            h = next((h for h in closed if h.get("symbol") == p["symbol"] and h.get("side") == p["side"]
                      and (h.get("closed_at") or 0) >= opened_ms), None)
            if h:
                p.update(status="closed", closed_at=now.isoformat(timespec="seconds"), close_reason="CHIUSA SU BITGET",
                         exit=h.get("exit"), net=h.get("net"))
                log("close", id=tid, symbol=p["symbol"], reason="chiusa su Bitget")
                say(f"{p['symbol']} {p['side'].upper()} ({p['key']}) chiusa su Bitget (stop o a mano)"
                    + (f": netto {it(h['net'], 2, True)} USDT." if isinstance(h.get("net"), (int, float)) else "."))
        ours = {tid: p for tid, p in ours.items() if p["status"] == "open"}
    expected = {p["symbol"]: p["side"] for p in ours.values()}
    missing = {s: v for s, v in expected.items() if actual.get(s) != v}
    manual = {s: p for s, p in exchange.items() if s not in expected}
    state["manual"] = sorted(manual)
    if missing:
        if not state["halted"]:
            say(f"Posizioni diverse dal previsto (attese {expected or 'nessuna'}, su Bitget {actual or 'nessuna'}). "
                "Esecutore bloccato: controlla su Bitget, poi usa Sblocca nell'app.")
            log("halt", expected=expected, actual=actual)
        state["halted"], state["halt_reason"] = True, "mismatch"
    if state["halted"]:
        return _finish(state, before, state_path, client, mode)

    # --- capitale esaurito (solo conto simulato): il bot ha perso la partita e ricomincia, la perdita resta registrata ---
    if isinstance(client, DryRunClient) and mode == "simulata":
        base = float((state.get("simulated") or {}).get("start") or risk["dry_run_equity"])
        if base > 0 and equity <= base * RUIN_PCT / 100:
            for p in list(ours.values()):
                before = client._equity
                try:
                    client.close_position(p["symbol"], p["side"])
                except Exception:       # noqa: BLE001
                    pass
                p.update(status="closed", closed_at=now.isoformat(timespec="seconds"), close_reason="CAPITALE ESAURITO", net=round(client._equity - before, 4))
            state.setdefault("rounds", []).append({"ended": now.isoformat(timespec="seconds"), "result": "capitale esaurito", "equity": round(equity, 2), "start": base})
            log("ruin", equity=round(equity, 2), start=base)
            client._equity, client._positions, equity, ours = base, {}, base, {}
            state["day"] = {}
            say(f"Capitale della carta esaurito ({it(state['rounds'][-1]['equity'])} su {it(base, 0)}): il bot ha perso questa partita. "
                f"Riparte da {it(base, 0)} (partite perse: {len(state['rounds'])}).")

    # --- perdita massima del giorno ---
    if state["day"].get("date") != today:
        state["day"] = {"date": today, "start_equity": equity, "blocked": False}
    day_pnl = (equity / state["day"]["start_equity"] - 1) * 100 if state["day"]["start_equity"] else 0.0
    if day_pnl <= -risk["max_daily_loss_pct"] and not state["day"]["blocked"]:
        state["day"]["blocked"] = True
        say(f"Perdita del giorno {it(day_pnl, 2)}% oltre il limite ({it_g(risk['max_daily_loss_pct'])}%): niente nuovi ingressi fino a domani.")
        log("daily_limit", pnl_pct=round(day_pnl, 2))
    # obiettivo del giorno: raggiunto, si smette di aprire (le posizioni aperte restano con i loro stop)
    target = risk.get("daily_target_pct") or 0
    if target > 0 and day_pnl >= target and not state["day"].get("target_hit"):
        state["day"]["target_hit"] = True
        say(f"Obiettivo del giorno raggiunto: {it(day_pnl, 2, True)}% (obiettivo {it_g(target)}%). Niente nuovi ingressi fino a domani.")
        log("daily_target", pnl_pct=round(day_pnl, 2))

    # --- obiettivo di portafoglio: in aggiunta a stop e target dei singoli trade ---
    # Si segue il totale del "cestino": dal momento in cui il conto è senza posizioni fino a ora (posizioni già chiuse
    # nel cestino comprese). Se arriva a +X% (o -Y%) si chiude tutto quello che l'esecutore ha aperto. I trade su carta
    # già aperti non si riaprono: restano registrati come chiusi dall'esecutore.
    p_target, p_stop = risk.get("portfolio_target_pct") or 0, risk.get("portfolio_stop_pct") or 0
    live_open = {tid: p for tid, p in state["positions"].items() if p["status"] == "open"}
    if not live_open:
        state["basket"] = {"start": equity}
    elif not state.get("basket"):
        state["basket"] = {"start": equity}      # posizioni di prima dell'obiettivo: si parte da adesso
    if live_open and (p_target > 0 or p_stop > 0) and state["basket"].get("start"):
        b_pnl = (equity / state["basket"]["start"] - 1) * 100
        hit = "OBIETTIVO DI PORTAFOGLIO" if p_target > 0 and b_pnl >= p_target else "STOP DI PORTAFOGLIO" if p_stop > 0 and b_pnl <= -p_stop else None
        if hit:
            closed_n = 0
            for tid, p in live_open.items():
                try:
                    client.close_position(p["symbol"], p["side"])
                    p.update(status="closed", closed_at=now.isoformat(timespec="seconds"), close_reason=hit)
                    closed_n += 1
                except Exception as e:
                    log("error", id=tid, error=str(e))
                    say(f"{hit}: chiusura di {p['symbol']} FALLITA ({e}). Controlla su Bitget.")
            gain = equity - state["basket"]["start"]
            log("portfolio_exit", reason=hit, pnl_pct=round(b_pnl, 2), closed=closed_n)
            say(f"{hit}: totale delle posizioni {it(b_pnl, 2, True)}% ({it(gain, 2, True)} USDT). Chiuse {closed_n} posizioni, si aspettano nuovi segnali.")
            ours = {}
            state["basket"] = {"start": equity}

    # --- trade che le strategie live vogliono aperti adesso ---
    # Con gli ordini veri (demo o reale) si seguono solo le strategie live. Con gli ordini simulati si seguono anche quelle su carta
    # (shadow_paper): stessi limiti, stessa dimensione, stessa gestione del giorno: il passaggio al reale cambia solo il client.
    # Anche la demo di Bitget (soldi finti) segue la carta: serve a provare ordini, stop e quantita' veri senza rischio.
    # Il reale no: li' solo le strategie live, cioe' confermate.
    follow_paper = (mode in ("simulata", "demo") and risk.get("shadow_paper", True)) or (mode == "reale" and int(risk.get("real_follows_paper") or 0) == 1)
    follow = {"live"} | ({"paper"} if follow_paper else set())
    wanted, exits = {}, {}
    # Alto rischio (near_candidates = 1): anche le strategie su carta non candidate per poco, in REALE come in simulata
    near_on = int(risk.get("near_candidates") or 0) == 1
    # Chi esegue davvero (con candidate_keys passato dal bot): le strategie live, le candidate del laboratorio e, se l'opzione è accesa,
    # le quasi candidate. Le altre strategie su carta (in osservazione) restano solo nel registro per raccogliere dati: il conto non le esegue.
    # Il reale che segue la carta usa la stessa regola, quindi fa in parallelo esattamente ciò che fa la carta.
    # candidate_keys=None: nessun filtro (comportamento di prima, per i test).
    only_best = candidate_keys is not None
    for key, entry in (ledger.get("strategies") or {}).items():
        cfg_mode = (cfg.get("strategies") or {}).get(key)
        near_paper = near_on and key in near_keys and entry.get("mode") == "paper" and cfg_mode == "paper"
        if not near_paper:
            if entry.get("mode") not in follow or cfg_mode not in follow:
                continue
            if only_best and entry.get("mode") == "paper" and cfg_mode == "paper" and key not in candidate_keys:
                continue
        for t in entry.get("trades", []):
            if t.get("open"):
                wanted[t["id"]] = dict(t, key=key)
            else:
                exits[t["id"]] = t.get("exit")

    # uscite: il trade su carta si è chiuso (o la strategia non è più live)
    for tid, p in ours.items():
        if tid in wanted:
            continue
        try:
            exit_px = exits.get(tid)
            if isinstance(client, DryRunClient):
                before_cash = client._equity
                funding = (client._positions.get(p["symbol"]) or {}).get("funding", 0.0)
                client.close_position(p["symbol"], p["side"], price=exit_px)
                # netto del trade intero: anche la commissione d'ingresso e il funding pagato durante la posizione
                p["net"] = round(client._equity - before_cash - (p.get("size") or 0) * (p.get("entry") or 0) * client.fee_pct / 100 - funding, 4)
                p["funding"] = round(funding, 4)
                p["exit"] = exit_px
            else:
                client.close_position(p["symbol"], p["side"])
            p.update(status="closed", closed_at=now.isoformat(timespec="seconds"), close_reason="SEGUE LA CARTA")
            log("close", id=tid, symbol=p["symbol"])
            say(f"Chiusa {p['symbol']} {p['side'].upper()} ({p['key']})" + (f": netto {it(p['net'], 2, True)} USDT." if "net" in p else "."))
        except Exception as e:
            log("error", id=tid, error=str(e))
            say(f"Chiusura di {p['symbol']} FALLITA ({e}). Controlla su Bitget.")

    # ingressi: trade su carta appena aperti, entro una candela dal segnale
    # (agente eventi: con una pausa in corso niente nuovi ingressi; le uscite qui sopra continuano)
    import event_guard
    guard = event_guard.active_pause(now, guard_path or os.path.join(os.path.dirname(os.path.abspath(state_path)), event_guard.STATE_PATH))
    open_now = {tid: p for tid, p in state["positions"].items() if p["status"] == "open"}
    open_notional = sum(p["size"] * p["entry"] for p in open_now.values())
    open_notional += sum((p.get("size") or 0) * (p.get("entry") or p.get("mark") or 0) for p in manual.values())   # anche le manuali pesano
    busy = {p["symbol"] for p in open_now.values()} | set(manual)
    # Precedenza (carta, demo e reale, anche con "reale segue la carta"): prima le strategie live e le candidate, poi le quasi candidate
    # (alto rischio), poi le altre su carta. Se c'è una strategia candidata o live accesa, l'ultimo posto resta per lei.
    strategies_cfg = cfg.get("strategies") or {}

    def rank(key):
        if strategies_cfg.get(key) == "live" or key in (candidate_keys or ()):
            return 0
        return 1 if key in near_keys else 2
    reserve = 1 if risk["max_open_positions"] >= 2 and any(m != "off" and rank(k) == 0 for k, m in strategies_cfg.items()) else 0
    for tid, t in sorted(wanted.items(), key=lambda kv: (rank(kv[1]["key"]), kv[1]["t"])):
        if tid in state["positions"]:
            continue
        tf = t["key"].split(":")[1]
        skip = None
        if now_ts - t["t_entry"] > TF_DELTA[tf].total_seconds():
            skip = "segnale troppo vecchio (oltre una candela)"
        elif state["day"].get("blocked"):
            skip = "limite di perdita giornaliera"
        elif state["day"].get("target_hit"):
            skip = "obiettivo del giorno già raggiunto"
        elif guard:
            skip = f"pausa dell'agente eventi ({guard.get('reason') or 'evento di rischio'})"
        elif t["symbol"] in busy:
            skip = "già una posizione su questa coin" + (" (aperta a mano)" if t["symbol"] in manual else "")
        elif len(open_now) >= risk["max_open_positions"]:
            skip = "numero massimo di posizioni"
        elif rank(t["key"]) > 0 and reserve and len(open_now) >= risk["max_open_positions"] - reserve:
            skip = "ultimo posto riservato alle strategie candidate"
        side = "long" if t["dir"] > 0 else "short"
        if not skip:
            same = sum(1 for p in open_now.values() if p.get("side") == side) + sum(1 for p in manual.values() if p.get("side") == side)
            if same >= risk["max_same_direction"]:
                skip = f"già {same} posizioni {side} aperte (massimo nello stesso verso)"
        size, why = (0.0, "")
        if not skip:
            specs = specs_fn(t["symbol"]) or DEFAULT_SPECS
            size, why = size_position(equity, t["entry"], t["stop"], risk, open_notional, specs)
            skip = why or None
        if skip:
            state["positions"][tid] = {"key": t["key"], "symbol": t["symbol"], "side": side, "status": "skipped", "reason": skip}
            log("skip", id=tid, reason=skip)
            say(f"{t['symbol']} {side.upper()} ({t['key']}) NON aperta: {skip}.")
            continue
        stop = round(t["stop"], specs["price_place"])
        try:
            client.setup_symbol(t["symbol"], risk["max_leverage"])
            extra = {"price": t["entry"]} if isinstance(client, DryRunClient) else {}
            client.open_position(t["symbol"], side, size, stop, client_oid="pt" + hashlib.sha1(tid.encode()).hexdigest()[:24], **extra)
        except Exception as e:
            state["positions"][tid] = {"key": t["key"], "symbol": t["symbol"], "side": side, "status": "error", "reason": str(e)}
            log("error", id=tid, error=str(e))
            say(f"Apertura di {t['symbol']} FALLITA ({e}).")
            continue
        if isinstance(client, DryRunClient) and t["symbol"] in client._positions:
            client._positions[t["symbol"]]["funded_to"] = now_ts
        p = {"key": t["key"], "symbol": t["symbol"], "side": side, "size": size, "entry": t["entry"], "stop": stop,
             "status": "open", "opened_at": now.isoformat(timespec="seconds"), "equity_at_open": round(equity, 2)}
        state["positions"][tid] = p
        open_now[tid] = p
        busy.add(t["symbol"])
        open_notional += size * t["entry"]
        log("open", id=tid, symbol=t["symbol"], side=side, size=size, stop=stop)
        risk_usdt = size * abs(t["entry"] - stop)
        say(f"Aperta {t['symbol']} {side.upper()} ({t['key']}): {size} a ~{t['entry']:,.2f}, stop {stop:,.2f} (rischio ~{risk_usdt:,.2f} USDT).")
    return _finish(state, before, state_path, client, mode)


def _finish(state, before, path, client, mode):
    if isinstance(client, DryRunClient):
        sim = state.setdefault("simulated", {})
        sim["positions"] = client.positions()
        sim["cash"] = round(client._equity, 6)                      # cassa (senza il non realizzato): da qui riparte il giro dopo
        sim["equity"] = round(client.equity(), 6)                   # patrimonio ai prezzi di adesso
        sim["unrealized"] = round(client.unrealized(), 6)
        sim["marks"] = {s: v for s, v in client._marks.items() if s in sim["positions"]}
        state["strategy_stats"] = sim_strategy_stats(state)
    changed = json.dumps(state, sort_keys=True) != before
    if changed:
        _save(state, path)
    return changed


def _spot_value(client):
    """Valore del conto spot in USDT (saldi * prezzo pubblico). Le coin senza prezzo restano fuori
    dal totale ma sono elencate. Errori qui non rendono il conto "non collegato"."""
    if not hasattr(client, "spot_balances"):
        return {}
    try:
        balances = client.spot_balances()
    except Exception as e:
        return {"spot_error": str(e)[:120]}
    coins, total = [], 0.0
    for coin, qty in sorted(balances.items()):
        px = client.spot_price_usdt(coin)
        value = qty * px if px else None
        if value is not None:
            total += value
        if value is None or value >= 0.01:
            coins.append({"coin": coin, "qty": round(qty, 8), "usdt": round(value, 2) if value is not None else None})
    coins.sort(key=lambda c: -(c["usdt"] or 0))
    return {"spot_usdt": round(total, 2), "spot_coins": coins[:10]}


def spot_round_trips(fills, symbol):
    """Vendite spot come trade chiusi, con il costo medio degli acquisti precedenti (commissioni comprese).
    fills: eseguiti di Bitget di una coppia (qualunque ordine). Le vendite di coin comprate prima della
    finestra dello storico (90 giorni) non hanno un costo noto: restano fuori."""
    def num(v):
        try:
            return float(v)
        except (TypeError, ValueError):
            return 0.0
    def fee_usdt(f, price):
        fd = f.get("feeDetail") or {}
        fee = abs(num(fd.get("totalFee") or fd.get("totalDeductionFee") or f.get("fee")))
        coin = str(fd.get("feeCoin") or "USDT").upper()
        return fee if coin in ("USDT", "") else fee * price          # commissione pagata in coin: valore in USDT
    rows = sorted(fills or [], key=lambda f: int(num(f.get("cTime"))))
    qty, cost, first_buy, out = 0.0, 0.0, None, []
    for f in rows:
        size, price = num(f.get("size")), num(f.get("priceAvg") or f.get("price"))
        if size <= 0 or price <= 0:
            continue
        fee, t = fee_usdt(f, price), int(num(f.get("cTime")))
        if str(f.get("side")).lower() == "buy":
            if qty <= 1e-12:
                first_buy = t
            qty += size
            cost += size * price + fee
        elif qty > 1e-12:
            sold = min(size, qty)
            avg = cost / qty
            gross = (price - avg) * sold
            out.append({"id": f"spot-{f.get('tradeId') or f.get('orderId') or t}", "symbol": symbol, "side": "long", "market": "spot",
                        "size": round(sold, 8), "entry": round(avg, 8), "exit": price, "pnl": round(gross, 6), "fees": round(fee, 6),
                        "funding": 0.0, "net": round(gross - fee, 6), "opened_at": first_buy, "closed_at": t})
            cost -= avg * sold
            qty -= sold
    return out


def _spot_history(client, limit=30):
    out = []
    if not hasattr(client, "spot_fills_raw"):
        return out
    for sym in TRADE_ASSETS:
        try:
            out += spot_round_trips(client.spot_fills_raw(sym, 100), sym)
        except Exception as e:
            print(f"Eseguiti spot {sym} non letti: {e}")
    return sorted(out, key=lambda h: -(h.get("closed_at") or 0))[:limit]


def _spot_detail(client, coins):
    out = []
    if not hasattr(client, "spot_plan_orders"):
        return out
    for c in coins:
        sym = f"{c.get('coin')}USDT"
        if sym not in TRADE_ASSETS or not c.get("usdt") or c["usdt"] < 1:
            continue
        price = c["usdt"] / c["qty"] if c.get("qty") else None
        d = {"symbol": sym, "qty": c["qty"], "usdt": c["usdt"], "price": price, "tp": None, "sl": None}
        try:
            for o in client.spot_plan_orders(sym):
                if o.get("side") == "sell" and price:
                    d["tp" if o["price"] > price else "sl"] = o["price"]
        except Exception as e:
            d["orders_error"] = str(e)[:80]
        out.append(d)
    return out


def account_snapshot(state_path=STATE_PATH, client=None, now=None, notify=None):
    """Lettura del conto Bitget in SOLA LETTURA (patrimonio futures e numero di posizioni), a ogni giro,
    anche con gli ordini veri spenti: l'app mostra se le chiavi funzionano. Nessun ordine.
    Avvisa una sola volta quando la lettura passa da riuscita a fallita (es. chiave scaduta)."""
    keys = all(os.environ.get(k) for k in ("BITGET_API_KEY", "BITGET_API_SECRET", "BITGET_API_PASSPHRASE"))
    if client is None and not keys:
        account = {"connected": False, "reason": "chiavi non impostate"}
    else:
        now = now or datetime.now(timezone.utc)
        try:
            client = client or BitgetClient.from_env()
            pos = client.positions()
            account = {"connected": True, "demo": bool(client.demo), "equity": round(float(client.equity()), 2),
                       "positions": len(pos),
                       "positions_detail": [{"symbol": sym, **{k: (round(v, 6) if isinstance(v, float) else v) for k, v in p.items()}}
                                            for sym, p in sorted(pos.items())],
                       "upl": round(sum((p.get("upl") or 0) for p in pos.values()), 2)}
            # take profit / stop loss impostati sull'exchange (per mostrarli sulla posizione)
            if pos and hasattr(client, "tpsl_orders"):
                try:
                    orders = client.tpsl_orders()
                    for row in account["positions_detail"]:
                        o = orders.get(row["symbol"]) or {}
                        row["tp"] = (o.get("tp") or {}).get("price")
                        row["sl"] = (o.get("sl") or {}).get("price")
                except Exception as e:
                    account["tpsl_error"] = str(e)[:120]
            account.update(_spot_value(client))
            account["total_usdt"] = round(account["equity"] + (account.get("spot_usdt") or 0), 2)
            # Tutti i conti (anche Earn, Funding, bot): se Bitget li dà, il totale è la loro somma
            if hasattr(client, "all_balances_usdt"):
                try:
                    acc_all = {k: round(v, 2) for k, v in client.all_balances_usdt().items()}
                    if acc_all:
                        account["accounts_usdt"] = acc_all
                        account["total_usdt"] = round(sum(acc_all.values()), 2)
                except Exception as e:
                    account["accounts_error"] = str(e)[:120]
            # Coin spot di BTC, ETH e SOL (valore almeno 1 USDT) come "posizioni spot": stop e target sono gli
            # ordini a scatto di vendita in attesa; il prezzo d'acquisto lo aggiunge sotto chi ha lo stato
            account["spot_detail"] = _spot_detail(client, account.get("spot_coins") or [])
            # Posizioni chiuse (Diario dell'app in modalità Reale): un errore qui tiene lo storico precedente
            if hasattr(client, "closed_positions"):
                try:
                    account["history"] = client.closed_positions(30) + _spot_history(client)
                except Exception as e:
                    account["history_error"] = str(e)[:120]
        except Exception as e:
            account = {"connected": False, "demo": bool(getattr(client, "demo", False)), "reason": str(e)[:160]}
        account["checked_at"] = now.isoformat(timespec="seconds")
    state = _load(state_path)
    previous = state.get("account") or {}
    for d in account.get("spot_detail") or []:      # prezzo d'acquisto, se la coin è stata comprata dall'app
        e = (state.get("spot_entries") or {}).get(d["symbol"])
        if e:
            d["entry"] = e.get("entry")
    if account.get("connected") and "history" not in account and previous.get("history"):
        account["history"] = previous["history"]
    # Variazione di oggi: patrimonio totale rispetto alla prima lettura del giorno (UTC). Comprende
    # anche depositi e prelievi del giorno: nell'app è indicata come "variazione", non come guadagno.
    if account.get("connected") and account.get("total_usdt") is not None:
        today = (now or datetime.now(timezone.utc)).strftime("%Y-%m-%d")
        same_day = previous.get("day") == today and previous.get("day_start_total") is not None
        account["day"] = today
        start = previous["day_start_total"] if same_day else account["total_usdt"]
        # Versamenti e trasferimenti non sono guadagni: si spostano nella base del giorno.
        # - conto vuoto a inizio giornata e poi finanziato: la base diventa il saldo senza il PnL aperto;
        # - nessuna posizione né prima né ora: il saldo può cambiare solo per un trasferimento.
        if same_day and start <= 0.01 and account["total_usdt"] > 0.01:
            start = round(account["total_usdt"] - (account.get("upl") or 0), 2)
        elif (same_day and not previous.get("positions") and not account.get("positions")
              and previous.get("total_usdt") is not None):
            start = round(start + account["total_usdt"] - previous["total_usdt"], 2)
        account["day_start_total"] = start
        account["day_change"] = round(account["total_usdt"] - start, 2)
        # prima lettura del giorno così com'era (senza le correzioni per i versamenti): serve allo storico
        account["day_open_total"] = previous.get("day_open_total", previous["day_start_total"]) if same_day else account["total_usdt"]
        try:
            record_equity(account, previous, now or datetime.now(timezone.utc),
                          os.path.join(os.path.dirname(os.path.abspath(state_path)), EQUITY_PATH))
        except Exception as e:      # noqa: BLE001 — lo storico non deve mai fermare la lettura del conto
            print(f"Storico del patrimonio non aggiornato: {e}")
    if notify and keys and previous.get("connected") and not account["connected"]:
        notify(f"⚠️ Bitget non risponde alla lettura del conto: {account.get('reason')}. "
               "Se la chiave è scaduta, creane una nuova e aggiorna i segreti BITGET_*.")
    # gli avvisi delle posizioni chiuse partono dal controllo rapido ogni 5 minuti (quick.py → _notify_closed)
    if account != previous:
        state["account"] = account
        _save(state, state_path)
    return account


def record_equity(account, previous, now, path=None):
    """Storico giornaliero del patrimonio Bitget (futures + spot), per la pagina Risultati.
    open: prima lettura del giorno; close: ultima; flows: versamenti (+) e prelievi (-) riconosciuti,
    cioè la correzione della base del giorno; pnl: guadagno o perdita del giorno, senza i versamenti.
    Versamenti fatti con posizioni aperte non si riconoscono dal saldo: finiscono nel pnl (limite noto)."""
    import events
    path = path or EQUITY_PATH
    try:
        with open(path) as f:
            hist = json.load(f)
    except (OSError, ValueError):
        hist = {"note": "Patrimonio Bitget giorno per giorno (UTC), in USDT. pnl = close - open - flows.", "days": {}}
    day = account["day"]
    flows = round(account["day_start_total"] - account["day_open_total"], 2)
    row = {"open": round(account["day_open_total"], 2), "close": round(account["total_usdt"], 2), "flows": flows,
           "pnl": round(account["day_change"], 2), "demo": bool(account.get("demo")), "at": now.isoformat(timespec="seconds")}
    old = hist["days"].get(day) or {}
    if {k: v for k, v in old.items() if k != "at"} == {k: v for k, v in row.items() if k != "at"}:
        return False
    if abs(flows - (old.get("flows") or 0)) >= 0.01:
        moved = round(flows - (old.get("flows") or 0), 2)
        events.record("conto", "versamento" if moved > 0 else "prelievo",
                      f"{'Versamento' if moved > 0 else 'Prelievo'} riconosciuto su Bitget: {_num_it(abs(moved))} USDT (non conta come guadagno).",
                      at=now, usdt=moved)
    hist["days"][day] = row
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(os.path.abspath(path)), suffix=".tmp")
    with os.fdopen(fd, "w") as f:
        json.dump(hist, f, indent=1, sort_keys=True)
    os.replace(tmp, path)
    return True


def _num_it(v, d=2, sign=False):
    s = f"{abs(v):,.{d}f}".replace(",", "§").replace(".", ",").replace("§", ".")
    return ("+" if v > 0 and sign else "-" if v < 0 else "") + s


def _price_it(v):
    """Prezzo all'italiana senza zeri inutili: 72.000 · 83,724 · 0,12345"""
    return _num_it(v, 1 if v >= 1000 else 3 if v >= 1 else 5).rstrip("0").rstrip(",")


def _notify_closed(state, account, notify, now):
    """Messaggio su Telegram per ogni posizione reale chiusa su Bitget (stop, target, a mano, liquidazione).
    Lo usa il controllo rapido (quick.py, ogni 5 minuti): gli id già avvisati restano in
    state["closed_notified"] (quick_state.json), così nessuna chiusura viene avvisata due volte.
    Alla prima lettura dello storico non si avvisa nulla (sarebbero chiusure vecchie)."""
    hist = account.get("history")
    if not notify or not account.get("connected") or hist is None:
        return False
    ids = [h.get("id") for h in hist if h.get("id")]
    seen = state.get("closed_notified")
    if seen is None:
        state["closed_notified"] = ids[:60]
        return True
    new = [h for h in hist if h.get("id") and h["id"] not in seen]
    if not new:
        return False
    recent = now.timestamp() * 1000 - 24 * 3600e3
    for h in reversed(new):                       # dalla più vecchia
        if (h.get("closed_at") or 0) < recent:
            continue
        net = h.get("net") if h.get("net") is not None else (h.get("pnl") or 0) - (h.get("fees") or 0)
        name = f"{(h.get('symbol') or '').replace('USDT', '')} {(h.get('side') or '').upper()}"
        import events
        closed_at = datetime.fromtimestamp((h.get("closed_at") or now.timestamp() * 1000) / 1000, timezone.utc)
        events.record("posizioni", "chiusa", f"Posizione chiusa su Bitget: {name}{' spot' if h.get('market') == 'spot' else ''}, "
                      f"entrata {_price_it(h.get('entry') or 0)} → uscita {_price_it(h.get('exit') or 0)}, netto {_num_it(net, sign=True)} USDT.",
                      at=closed_at, symbol=h.get("symbol"), side=h.get("side"), net=round(net, 4), market=h.get("market") or "futures",
                      demo=bool(account.get("demo")), ref=h.get("id"))
        try:
            notify(f"{'✅' if net >= 0 else '❌'} POSIZIONE CHIUSA · Bitget {'demo' if account.get('demo') else 'reale'}\n"
                   f"{name} {_num_it(h.get('size') or 0, 4).rstrip('0').rstrip(',')}: entrata {_price_it(h.get('entry') or 0)} → uscita {_price_it(h.get('exit') or 0)}\n"
                   f"Netto {_num_it(net, sign=True)} USDT (lordo {_num_it(h.get('pnl') or 0, sign=True)}, commissioni {_num_it(h.get('fees') or 0)}, "
                   f"funding {_num_it(h.get('funding') or 0, sign=True)})")
        except Exception as e:
            print(f"Avviso di chiusura non inviato: {e}")
    state["closed_notified"] = (ids + [x for x in seen if x not in ids])[:60]
    return True


def unhalt(state_path=STATE_PATH):
    """Sblocco dopo un blocco per riconciliazione o emergenza (dall'app, comando resume)."""
    state = _load(state_path)
    state["halted"], state["halt_reason"] = False, None
    state["events"].append({"at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "kind": "unhalt"})
    _save(state, state_path)
