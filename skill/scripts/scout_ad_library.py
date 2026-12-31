#!/usr/bin/env python3
"""Ad Library Scout: trova prodotti fisici e digitali attivi nella Meta Ad Library.

Due modalità (browser_mode): "playwright", raccolta automatica, e "real_browser", che apre
Brave normalmente, fotografa la finestra e lascia a Claude la lettura (--import-ads).

Due fasi:
1. --query     raccoglie i candidati grezzi (scheda, testi, landing) in output_dir/candidates/;
2. --finalize  legge le classificazioni scritte da Claude e crea il report con i migliori.

Con Playwright: un solo browser, una sola tab, nessun login. Se Meta mostra un captcha, un blocco
o un rate limit, lo script salva quanto raccolto ed esce senza insistere.
"""
from __future__ import annotations

import argparse
import ipaddress
import json
import math
import os
import random
import re
import shutil
import signal
import struct
import subprocess
import sys
import time
import zlib
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

DEFAULT_CONFIG = Path("~/.config/ad-library-scout/config.json").expanduser()
EXAMPLE_CONFIG = Path(__file__).resolve().parent.parent / "config.example.json"
LIBRARY_URL = "https://www.facebook.com/ads/library/"

EXIT_OK, EXIT_ERROR, EXIT_CONFIG, EXIT_BLOCKED, EXIT_INTERRUPTED = 0, 1, 2, 3, 130

SEARCH_SCROLLS = 8
ADVERTISER_SCROLLS = 5
LANDING_TEXT_CHARS = 2000
BROWSER_MODES = ("playwright", "real_browser")
BRAVE_COMMANDS = ("brave-browser", "brave-browser-stable", "brave", "brave-origin-stable", "brave-origin")
SEARCH_SHOTS = 10
WINDOW_TRIES = 20
ISOLATED_SCREEN = (1600, 1800)
ISOLATED_PROFILE = Path("~/.local/share/ad-library-scout/brave-profile").expanduser()
WHEEL_PIXELS = 120  # scorrimento massimo di Chromium per ogni scatto della rotella
LIBRARY_TITLE = re.compile(r"ad library|libreria inserzioni", re.I)
PRODUCT_TYPES = ("physical", "digital", "other")

# Mai piccoli store: esclusi prima della raccolta. Gli altri casi li valuta Claude.
GIANT_HOSTS = (
    "amazon.com", "amzn.to", "a.co", "walmart.com", "target.com", "ebay.com", "aliexpress.com",
    "alibaba.com", "temu.com", "shein.com", "bestbuy.com", "costco.com", "homedepot.com", "lowes.com",
    "wayfair.com", "macys.com", "apps.apple.com", "play.google.com",
)
# Pagine social: niente checkout da leggere e spesso serve il login.
SOCIAL_HOSTS = ("facebook.com", "fb.com", "fb.me", "instagram.com", "messenger.com", "m.me", "whatsapp.com", "wa.me")
STOPWORDS = {"a", "an", "and", "for", "in", "of", "on", "or", "the", "to", "with"}
BLOCK_PHRASES = (
    "temporarily blocked", "going too fast", "rate limit exceeded", "too many requests",
    "security check", "confirm you're human", "confirm you’re human", "unusual activity",
    "temporaneamente bloccato", "controllo di sicurezza",
)
CAPTCHA_SELECTOR = (
    "iframe[src*='captcha' i], iframe[title*='captcha' i], iframe[src*='arkoselabs'], "
    "form[action*='checkpoint'], #captcha"
)


class ConfigError(Exception):
    """Configurazione o dipendenze non valide."""


class BlockedError(Exception):
    """Meta ha risposto 403 o ha mostrato captcha, pagina di blocco o rate limit."""

    ads: list = []  # inserzioni lette nella pagina prima del blocco
    url: str | None = None  # pagina che si stava aprendo

    def __init__(self, message: str, status: str = "blocked_403"):
        super().__init__(message)
        self.status = status  # "interrotto_blocco" solo per i rate limit


def log(message: str) -> None:
    print(message, file=sys.stderr, flush=True)


# --------------------------------------------------------------------------- config

def resolve_config_path(explicit: str | None) -> Path:
    if explicit:
        return Path(explicit).expanduser()
    if DEFAULT_CONFIG.exists():
        return DEFAULT_CONFIG
    log(f"Avviso: {DEFAULT_CONFIG} non esiste, uso i valori predefiniti di {EXAMPLE_CONFIG.name}.")
    return EXAMPLE_CONFIG


def read_json(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise ConfigError(f"file non trovato: {path}") from exc
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ConfigError(f"impossibile leggere {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise ConfigError(f"{path} deve contenere un oggetto JSON")
    return data


def load_config(path: Path) -> dict:
    # I valori mancanti (es. dopo un aggiornamento) arrivano dall'esempio.
    cfg = {**read_json(EXAMPLE_CONFIG), **read_json(path)}

    for key in ("user_name", "country", "language", "active_status", "output_dir"):
        if not isinstance(cfg[key], str) or (key != "user_name" and not cfg[key].strip()):
            raise ConfigError(f"'{key}' deve essere un testo")
    if not isinstance(cfg["user_data_dir"], str):
        raise ConfigError("'user_data_dir' deve essere un testo (vuoto = profilo temporaneo)")
    if cfg["browser_mode"] not in BROWSER_MODES:
        raise ConfigError(f"'browser_mode' deve essere uno tra {', '.join(BROWSER_MODES)}")
    if type(cfg["isolated_display"]) is not bool:
        raise ConfigError("'isolated_display' deve essere true o false")
    platforms = cfg["platforms"]
    if not isinstance(platforms, list) or not platforms or not all(isinstance(p, str) for p in platforms):
        raise ConfigError("'platforms' deve essere una lista di testi non vuota")
    for key, minimum in (("lookback_days", 1), ("target_ads", 1), ("min_age_days", 0), ("min_comments", 0),
                         ("max_candidates", 1), ("min_keyword_relevance", 0)):
        if type(cfg[key]) is not int or cfg[key] < minimum:
            raise ConfigError(f"'{key}' deve essere un numero intero >= {minimum}")
    for low, high in (
        ("delay_min_sec", "delay_max_sec"),
        ("pause_between_ads_min_sec", "pause_between_ads_max_sec"),
    ):
        if any(type(cfg[k]) not in (int, float) for k in (low, high)) or not 0 < cfg[low] <= cfg[high]:
            raise ConfigError(f"deve valere 0 < '{low}' <= '{high}'")
    return cfg


def to_json(data) -> str:
    return json.dumps(data, ensure_ascii=False, indent=2) + "\n"


def write_atomic(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(path)


def set_user_name(explicit: str | None, name: str) -> Path:
    name = " ".join(name.split())
    if not name:
        raise ConfigError("il nome non può essere vuoto")
    path = Path(explicit).expanduser() if explicit else DEFAULT_CONFIG
    cfg = read_json(path if path.exists() else EXAMPLE_CONFIG)
    cfg["user_name"] = name
    write_atomic(path, to_json(cfg))
    return path


# ------------------------------------------------------------------------------ URL

def _base_params(cfg: dict) -> dict:
    params = {"active_status": cfg["active_status"], "ad_type": "all", "country": cfg["country"],
              "media_type": "all"}
    for i, platform in enumerate(cfg["platforms"]):
        params[f"publisher_platforms[{i}]"] = platform
    return params


def build_search_url(cfg: dict, query: str, today: date) -> str:
    params = _base_params(cfg)
    params.update({
        "content_languages[0]": cfg["language"],
        "q": query,
        "search_type": "keyword_unordered",
        "start_date[min]": (today - timedelta(days=cfg["lookback_days"])).isoformat(),
    })
    return f"{LIBRARY_URL}?{urlencode(params)}"


def build_advertiser_url(cfg: dict, page_id: str) -> str:
    # Senza start_date: qui serve trovare l'inserzione attiva più vecchia.
    params = _base_params(cfg)
    params.update({"search_type": "page", "view_all_page_id": page_id})
    return f"{LIBRARY_URL}?{urlencode(params)}"


def ad_url(ad_id: str) -> str:
    return f"{LIBRARY_URL}?{urlencode({'id': ad_id})}"


def unwrap_url(url: str | None) -> str:
    """Rimuove il redirect l.facebook.com e accetta solo URL http(s)."""
    if not isinstance(url, str) or not url:
        return ""
    try:
        parts = urlsplit(url)
        host = parts.hostname or ""
        if host in ("l.facebook.com", "lm.facebook.com", "l.instagram.com"):
            url = parse_qs(parts.query).get("u", [""])[0]
            parts = urlsplit(url)
        return url if parts.scheme in ("http", "https") and parts.netloc else ""
    except ValueError:
        return ""


def host_in(url: str, hosts) -> bool:
    host = (urlsplit(url).hostname or "").lower()
    return any(host == h or host.endswith("." + h) for h in hosts)


def is_public_url(url: str) -> bool:
    """Le landing sono dati di terzi: mai aprire indirizzi locali o di rete privata."""
    try:
        parts = urlsplit(url)
        host = (parts.hostname or "").rstrip(".").lower()
    except ValueError:
        return False
    if parts.scheme not in ("http", "https"):
        return False
    try:
        return ipaddress.ip_address(host).is_global
    except ValueError:
        # Un ultimo pezzo numerico è un IP scritto in forma abbreviata (es. 127.1).
        return "." in host and not re.search(r"(\.(local|internal|localhost|lan|home|arpa)|\.(0x)?[0-9a-f]*\d)$", host)


# --------------------------------------------------------------- estrazione annunci

def _text(value) -> str:
    if isinstance(value, dict):
        value = value.get("text")
    if not isinstance(value, str) or "{{" in value:  # {{product.name}}: segnaposto di Meta
        return ""
    return value.strip()


def _parse_start(value) -> date | None:
    if type(value) in (int, float) and value > 0:
        return datetime.fromtimestamp(value, tz=timezone.utc).date()
    if isinstance(value, str):
        for fmt in ("%b %d, %Y", "%B %d, %Y", "%d %b %Y", "%d %B %Y", "%Y-%m-%d"):
            try:
                return datetime.strptime(value.strip(), fmt).date()
            except ValueError:
                pass
    return None


def normalize_ad(raw: dict) -> dict | None:
    """Converte un annuncio grezzo della Ad Library nel formato interno."""
    ad_id = str(raw.get("ad_archive_id") or "")
    start = _parse_start(raw.get("start_date"))
    if not ad_id.isdigit() or start is None or raw.get("is_active") is False:
        return None
    snap = raw.get("snapshot") if isinstance(raw.get("snapshot"), dict) else {}
    cards = [c for c in (snap.get("cards") or []) if isinstance(c, dict)]
    sources = [snap, *cards]

    def first(key, convert=_text):
        return next((v for v in (convert(s.get(key)) for s in sources) if v), "")

    likes = snap.get("page_like_count")
    platforms = raw.get("publisher_platform") or []
    if isinstance(platforms, str):
        platforms = [platforms]
    return {
        "ad_id": ad_id,
        "page_id": str(raw.get("page_id") or ""),
        "page_name": _text(raw.get("page_name")) or _text(snap.get("page_name")) or "Sconosciuto",
        "page_like_count": likes if type(likes) is int else None,
        "start_date": start,
        "platforms": sorted({str(p).lower() for p in platforms}),
        "title": first("title"),
        "body": first("body"),
        "cta": first("cta_text"),
        "landing_url": first("link_url", unwrap_url),
    }


def find_raw_ads(node) -> list[dict]:
    """Cerca gli annunci ovunque nel JSON: non dipende dalla struttura esterna."""
    found, stack = [], [node]
    while stack:
        current = stack.pop()
        if isinstance(current, dict):
            if current.get("ad_archive_id") and current.get("start_date"):
                found.append(current)
            else:
                stack.extend(current.values())
        elif isinstance(current, list):
            stack.extend(current)
    return found


def parse_json_payload(text: str) -> list[dict]:
    """Legge risposte JSON singole o con un documento per riga."""
    text = text.strip().removeprefix("for (;;);")
    if "ad_archive_id" not in text:
        return []
    try:
        return find_raw_ads(json.loads(text))
    except json.JSONDecodeError:
        found = []
        for line in text.splitlines():
            try:
                found.extend(find_raw_ads(json.loads(line)))
            except json.JSONDecodeError:
                continue
        return found


# ----------------------------------------------------------------- candidati grezzi

def _tokens(text: str) -> set[str]:
    words = re.findall(r"\w+", text.lower())
    return {w[:-1] if len(w) > 3 and w.endswith("s") else w for w in words}


def keyword_match(ad: dict, query: str) -> float:
    """Quota di parole della keyword presenti nell'annuncio (0-1). Stima preliminare."""
    wanted = _tokens(query)
    wanted = (wanted - STOPWORDS) or wanted
    found = _tokens(f"{ad['title']} {ad['body']} {ad['page_name']} {ad['landing_url']}")
    return len(wanted & found) / len(wanted) if wanted else 0.0


def rank_candidates(ads: list[dict], query: str, today: date) -> list[dict]:
    """Un candidato per inserzionista, ordinato per keyword, durata e numero di varianti."""
    groups: dict[str, list[dict]] = {}
    for ad in ads:
        groups.setdefault(ad["page_id"] or ad["page_name"].lower(), []).append(ad)
    candidates = []
    for group in groups.values():
        best = max(group, key=lambda a: (keyword_match(a, query), bool(a["landing_url"]), -a["start_date"].toordinal()))
        match = keyword_match(best, query)
        days = max(0, (today - min(a["start_date"] for a in group)).days)
        score = match * 10 + math.log1p(days) + math.log1p(len(group)) + (2 if best["landing_url"] else 0)
        candidates.append({
            "sample": best,
            "ads": group,
            "score": round(score, 2),
            # Senza testo leggibile non si può escludere: decide la lettura della scheda.
            "likely_relevant": match >= 0.5 or not (best["title"] or best["body"]),
        })
    return sorted(candidates, key=lambda c: c["score"], reverse=True)


def age_fields(ads: list[dict], verified: bool, cfg: dict, today: date) -> dict:
    """Inserzione attiva più vecchia dell'inserzionista tra quelle lette."""
    pool = {a["ad_id"]: a for a in ads}
    oldest = min(pool.values(), key=lambda a: a["start_date"])
    days = (today - oldest["start_date"]).days
    return {
        "oldest_ad_id": oldest["ad_id"],
        "oldest_ad_url": ad_url(oldest["ad_id"]),
        "oldest_ad_start_date": oldest["start_date"].isoformat(),
        "days_active": days,
        "age_ok": days > cfg["min_age_days"],
        "active_ads_found": len(pool),
        "verification_scope": "inserzionista" if verified else "solo_ricerca",
    }


def new_record(candidate: dict, cfg: dict, today: date, report: dict) -> dict:
    ad = candidate["sample"]
    return {
        "run_id": report["run_id"],
        "query": report["query"],
        "dry_run": report["dry_run"],
        "id": ad["ad_id"],
        "page_name": ad["page_name"],
        "page_like_count": ad["page_like_count"],
        "title": ad["title"],
        "copy": ad["body"],
        "cta": ad["cta"],
        "platforms": ad["platforms"],
        "ad_library_url": ad_url(ad["ad_id"]),
        "ad_start_date": ad["start_date"].isoformat(),
        **age_fields(candidate["ads"], False, cfg, today),
        "ad_landing_url": ad["landing_url"],
        "landing_url": ad["landing_url"],
        "landing_status": "non_aperta",
        "likely_relevant": candidate["likely_relevant"],
        "preliminary_score": candidate["score"],
        "files": {"ad_card": None, "landing_top": None, "landing_text": None},
    }


def prepare_folder(folder: Path) -> None:
    """Toglie i file di una ricerca precedente sulla stessa inserzione."""
    folder.mkdir(parents=True, exist_ok=True)
    for name in ("ad_card.png", "meta.json", "landing_top.png", "landing_text.txt", "classification.json"):
        (folder / name).unlink(missing_ok=True)


def run_pipeline(source, cfg: dict, query: str, today: date, report: dict, output_dir: Path) -> None:
    """Raccolta comune a modalità reale e dry-run. Aggiorna `report` passo passo."""
    blocked = None
    try:
        ads = source.search(report["search_url"])
    except BlockedError as exc:
        blocked, ads = exc, exc.ads
    ads = list({ad["ad_id"]: ad for ad in ads}.values())
    report["ads_scanned"] = len(ads)
    small = [ad for ad in ads if not host_in(ad["landing_url"], GIANT_HOSTS)]
    report["ads_excluded_marketplaces"] = len(ads) - len(small)
    ranked = rank_candidates(small, query, today)
    report["advertisers_found"] = len(ranked)
    candidates = ranked[:cfg["max_candidates"]]
    log(f"Trovate {len(ads)} inserzioni di {len(ranked)} inserzionisti. Candidati grezzi: {len(candidates)}.")

    def save(record: dict) -> None:
        write_atomic(output_dir / "candidates" / record["id"] / "meta.json", to_json(record))

    # Le schede si fotografano subito, finché la pagina dei risultati è aperta.
    for candidate in candidates:
        record = new_record(candidate, cfg, today, report)
        folder = output_dir / "candidates" / record["id"]
        prepare_folder(folder)
        report["candidates"].append(record)
        save(record)
        if source.capture_card(record["id"], folder / "ad_card.png"):
            record["files"]["ad_card"] = "ad_card.png"
            save(record)
    if blocked:
        raise blocked

    for number, (candidate, record) in enumerate(zip(candidates, report["candidates"]), 1):
        folder = output_dir / "candidates" / record["id"]
        page_id = candidate["sample"]["page_id"]
        log(f"[{number}/{len(candidates)}] {record['page_name']}")
        if record["likely_relevant"] and page_id:
            seen = source.advertiser(build_advertiser_url(cfg, page_id))
            record.update(age_fields([*candidate["ads"], *seen], bool(seen), cfg, today))
            if not record["files"]["ad_card"] and source.capture_card(record["id"], folder / "ad_card.png"):
                record["files"]["ad_card"] = "ad_card.png"
            save(record)
        url = record["ad_landing_url"]
        if url and is_public_url(url) and not host_in(url, SOCIAL_HOSTS):
            if record["likely_relevant"] and record["age_ok"]:
                source.landing(url, folder, record)
            else:
                record["landing_url"] = source.resolve(url)
        save(record)
    report["status"] = "da_classificare"


# ------------------------------------------------------ classificazione e selezione

def read_classification(path: Path) -> dict:
    """Legge il giudizio di Claude su un candidato e ne controlla il formato."""
    data = read_json(path)
    relevance = data.get("keyword_relevance")
    if type(relevance) is not int or not 0 <= relevance <= 100:
        raise ConfigError(f"{path}: 'keyword_relevance' deve essere un intero tra 0 e 100")
    for key in ("is_small_or_mid_store", "has_real_offer"):
        if type(data.get(key)) is not bool:
            raise ConfigError(f"{path}: '{key}' deve essere true o false")
    if data.get("product_type") not in PRODUCT_TYPES:
        raise ConfigError(f"{path}: 'product_type' deve essere uno tra {', '.join(PRODUCT_TYPES)}")
    reason = data.get("reason_keep_or_drop")
    if not isinstance(reason, str) or not reason.strip():
        raise ConfigError(f"{path}: 'reason_keep_or_drop' non può essere vuoto")
    return data


def drop_cause(record: dict, verdict: dict, filters: dict) -> str | None:
    if not record["days_active"] > filters["min_age_days"]:
        return "inserzione troppo recente"
    if not verdict["is_small_or_mid_store"]:
        return "grande azienda o catalogo generico"
    if verdict["product_type"] == "other":
        return "né fisico né digitale"
    if not verdict["has_real_offer"]:
        return "nessuna offerta reale"
    if verdict["keyword_relevance"] < filters["min_keyword_relevance"]:
        return "poco coerente con la keyword"
    return None


def finalize(raw_path: Path) -> int:
    raw = read_json(raw_path)
    if raw.get("kind") != "raccolta_grezza":
        raise ConfigError(f"{raw_path} non è una raccolta grezza (serve il file che finisce con -raw.json)")
    if raw["status"] == "in_corso":
        raise ConfigError("la raccolta non è terminata")
    if raw["status"] == "da_leggere":
        raise ConfigError("screenshot non ancora trascritti: scrivi ads.json ed esegui --import-ads")

    verdicts, problems = {}, []
    for record in raw["candidates"]:
        folder = raw_path.parent / "candidates" / record["id"]
        try:
            if read_json(folder / "meta.json").get("run_id") != raw["run_id"]:
                raise ConfigError(f"{folder}: sovrascritta da una ricerca più recente, ripeti la ricerca")
            verdicts[record["id"]] = read_classification(folder / "classification.json")
        except ConfigError as exc:
            problems.append(str(exc))
    if problems:
        raise ConfigError("classificazione incompleta:\n  - " + "\n  - ".join(problems))

    filters, dropped, kept = raw["filters"], {}, []
    for record in raw["candidates"]:
        verdict = verdicts[record["id"]]
        cause = drop_cause(record, verdict, filters)
        if cause:
            dropped[cause] = dropped.get(cause, 0) + 1
        else:
            kept.append((record, verdict))
    kept.sort(key=lambda item: (item[1]["keyword_relevance"], item[0]["days_active"]), reverse=True)
    best = kept[:filters["target_ads"]]

    report = {k: raw[k] for k in ("run_id", "query", "dry_run", "stop_reason", "generated_at", "search_url",
                                  "filters", "ads_scanned", "ads_excluded_marketplaces")}
    report.update({
        "status": "completato" if raw["status"] == "da_classificare" else raw["status"],
        "candidates_classified": len(raw["candidates"]),
        "candidates_valid": len(kept),
        "dropped": dropped,
        "products": [
            build_product(rank, record, verdict, raw_path.parent, filters)
            for rank, (record, verdict) in enumerate(best, 1)
        ],
    })
    json_path, md_path = (raw_path.parent / f"{raw['run_id']}{ext}" for ext in (".json", ".md"))
    write_atomic(json_path, to_json(report))
    write_atomic(md_path, render_markdown(report))

    print(f"Stato: {report['status']}" + (" (DRY-RUN, dati fittizi)" if report["dry_run"] else ""))
    print(f"Prodotti: {len(best)}/{filters['target_ads']} (validi: {len(kept)}, classificati: {len(verdicts)})")
    for p in report["products"]:
        print(f"  {p['rank']}. [{p['product_type']}] {p['product_name']} | {p['advertiser']} | "
              f"coerenza {p['keyword_relevance']} | {p['days_active']} giorni")
    print(f"JSON: {json_path}\nMarkdown: {md_path}")
    return EXIT_OK


def build_product(rank: int, record: dict, verdict: dict, output_dir: Path, filters: dict) -> dict:
    folder = output_dir / "candidates" / record["id"]
    landing_text = ""
    if record["files"]["landing_text"]:
        landing_text = (folder / record["files"]["landing_text"]).read_text(encoding="utf-8")
    product = {
        "rank": rank,
        "product_type": verdict["product_type"],
        "product_name": " ".join(record["title"].split()) or f"Prodotto di {record['page_name']}",
        "advertiser": record["page_name"],
        "keyword_relevance": verdict["keyword_relevance"],
        "reason": " ".join(verdict["reason_keep_or_drop"].split()),
        "ad_id": record["id"],
        "ad_library_url": record["ad_library_url"],
        "platforms": record["platforms"],
        "oldest_ad_url": record["oldest_ad_url"],
        "oldest_ad_start_date": record["oldest_ad_start_date"],
        "days_active": record["days_active"],
        "active_ads_found": record["active_ads_found"],
        "verification_scope": record["verification_scope"],
        "landing_url": record["landing_url"],
        # La Ad Library non espone i commenti: vanno controllati a mano.
        "comments_status": "da_verificare_commenti",
        "comments_check_url": record["ad_library_url"],
        "min_comments": filters["min_comments"],
        "ad_text": record["copy"][:1200],
        "cta": record["cta"],
        "candidate_dir": str(folder),
    }
    product["brief"] = build_brief(product, landing_text)
    return product


def build_brief(product: dict, landing_text: str) -> dict:
    price_re = r"\$\s?\d+(?:,\d{3})*(?:\.\d{2})?"
    in_ad = re.search(price_re, f"{product['product_name']} {product['ad_text']}")
    in_landing = re.search(price_re, landing_text)
    seen = " / ".join(f"{where}: {m.group(0).replace(' ', '')}"
                      for where, m in (("annuncio", in_ad), ("landing", in_landing)) if m)
    price = f"Prezzo: da definire (primo visto in {seen}; da verificare)" if seen else \
        "Prezzo: da definire (nessuno rilevato in automatico; verificare sulla landing)"
    brief = {
        "reference": f"{product['product_name']} ({product['advertiser']})",
        "price_seen": seen or None,
        "constraints": "Non copiare testi, immagini, marchi o file dell'inserzionista. Usare solo recensioni reali.",
    }
    if product["product_type"] == "physical":
        brief.update({
            "objective": "Vendere un prodotto fisico della stessa nicchia con marchio e contenuti propri, "
                         "landing page e checkout Stripe.",
            "site_sections": [
                "Hero: beneficio principale, foto proprie del prodotto, pulsante di acquisto",
                "Problema risolto e dimostrazione d'uso",
                "Caratteristiche, materiali, misure e varianti",
                "Tempi e costi di spedizione, resi e garanzia",
                "Prezzo e pulsante di acquisto",
                "FAQ, privacy, termini e contatti",
            ],
            "stripe_checkout": [
                "Stripe Checkout con mode=payment e valuta USD",
                price,
                "Un Price per variante; shipping_address_collection e shipping_options attivi",
                "Pagine success_url e cancel_url",
                "Ordine da evadere solo dopo il webhook checkout.session.completed con firma verificata",
                "Prima del lancio: fornitore, campione, scorte, costi di spedizione, tasse e margine",
            ],
        })
    else:
        brief.update({
            "objective": "Creare un prodotto digitale originale nella stessa nicchia, con landing page e checkout Stripe.",
            "site_sections": [
                "Hero: promessa principale, anteprima del prodotto, pulsante di acquisto",
                "Problema e risultato atteso per il cliente",
                "Contenuto del pacchetto, con anteprime reali",
                "Come funziona: acquisto, email, accesso o download",
                "Prezzo e pulsante di acquisto",
                "FAQ, politica di rimborso, privacy, termini e contatti",
            ],
            "stripe_checkout": [
                "Stripe Checkout con mode=payment (pagamento singolo) e valuta USD",
                price,
                "Pagine success_url e cancel_url",
                "Consegna solo dopo il webhook checkout.session.completed con firma verificata",
                "Link di download o accesso con scadenza, inviato via email; prova completa in modalità test",
            ],
        })
    return brief


# --------------------------------------------------------------------------- dry-run

def placeholder_png(width: int = 320, height: int = 180) -> bytes:
    """PNG grigio valido, generato senza librerie esterne."""
    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
    rows = (b"\0" + b"\xc8" * width) * height
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 0, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b""))


class DryRunSource:
    """Dati fittizi nello stesso formato grezzo di Meta: nessun accesso alla rete."""

    # nome, titolo, landing, giorni nella ricerca, giorni della più vecchia, classificazione
    # (coerenza, piccolo store, tipo, offerta reale, motivo)
    SAMPLES = (
        ("Demo Casa Verde", "{q} Kit", "example.com/kit", 20, 61, (92, True, "physical", True, "Store di nicchia, carrello e spedizione")),
        ("Demo Creator", "{q} Template", "example.com/template", 33, 33, (95, True, "digital", True, "Creator, download immediato a pagamento")),
        ("Demo Bottega", "{q} Classic", "example.com/classic", 9, 27, (81, True, "physical", True, "Prodotto singolo con varianti e checkout")),
        ("Demo Studio", "{q} Course", "example.com/course", 15, 15, (78, True, "digital", True, "Corso con accesso dopo il pagamento")),
        ("Demo Nicchia", "{q} Pro", "example.com/pro", 45, 80, (88, True, "physical", True, "Piccolo e-commerce, prezzo chiaro")),
        ("Demo Sesto", "{q} Guide", "example.com/guide", 40, 40, (66, True, "digital", True, "Valido, ma fuori dai primi 5")),
        ("Demo Soglia", "{q} Limit", "example.com/limite", 14, 14, (90, True, "physical", True, "Offerta valida, da scartare per età")),
        ("Demo Recente", "{q} New", "example.com/recente", 3, 6, (90, True, "digital", True, "Offerta valida, da scartare per età")),
        ("Demo Catena", "{q} Deals", "example.com/catena", 50, 300, (85, False, "physical", True, "Grande catena")),
        ("Demo Gratis", "Free {q} PDF", "example.com/gratis", 30, 30, (80, True, "digital", False, "Lead magnet gratuito")),
        ("Demo Consulenza", "{q} Coaching", "example.com/call", 30, 50, (70, True, "other", False, "Consulenza generica")),
        ("Demo Lontano", "{q} Alternative", "example.com/altro", 30, 50, (40, True, "physical", True, "Prodotto diverso dalla keyword")),
        ("Demo Fuori Tema", "Unrelated", "example.com/fuori", 30, 50, (5, True, "physical", False, "Non riguarda la keyword")),
        ("Demo Marketplace", "{q} Listing", "www.amazon.com/dp/demo", 60, 60, None),
    )

    def __init__(self, query: str, today: date):
        self.query = query
        self.today = today

    def _raw(self, index: int, days: int, offset: int) -> dict:
        name, title, landing = self.SAMPLES[index][:3]
        start = datetime.combine(self.today - timedelta(days=days), datetime.min.time(), timezone.utc)
        return {
            "ad_archive_id": str(100000 + index * 10 + offset),
            "page_id": str(9000 + index),
            "page_name": name,
            "is_active": True,
            "start_date": int(start.timestamp()),
            "publisher_platform": ["FACEBOOK", "INSTAGRAM"],
            "snapshot": {
                "title": title.replace("{q}", self.query.title()),
                "body": {"text": "Annuncio fittizio (dry-run). Only $19."},
                "cta_text": "Shop Now",
                "link_url": f"https://{landing}?utm_source=dryrun",
                "page_like_count": 1200,
            },
        }

    def _load(self, raws: list[dict]) -> list[dict]:
        payload = json.dumps({"data": {"results": raws}})
        return [ad for ad in map(normalize_ad, parse_json_payload(payload)) if ad]

    def search(self, url: str) -> list[dict]:
        return self._load([self._raw(i, s[3], 0) for i, s in enumerate(self.SAMPLES)])

    def advertiser(self, url: str) -> list[dict]:
        index = int(parse_qs(urlsplit(url).query)["view_all_page_id"][0]) - 9000
        sample = self.SAMPLES[index]
        return self._load([self._raw(index, sample[3], 0), self._raw(index, sample[4], 1)])

    def capture_card(self, ad_id: str, path: Path) -> bool:
        path.write_bytes(placeholder_png())
        return True

    def landing(self, url: str, folder: Path, record: dict) -> None:
        (folder / "landing_top.png").write_bytes(placeholder_png())
        write_atomic(folder / "landing_text.txt", "Landing fittizia (dry-run). Add to cart. $19.00")
        record["landing_status"] = "letta"
        record["files"].update(landing_top="landing_top.png", landing_text="landing_text.txt")

    def resolve(self, url: str) -> str:
        return url

    def classify(self, records: list[dict], output_dir: Path) -> None:
        """Nel dry-run sostituisce la lettura di Claude con giudizi già pronti."""
        keys = ("keyword_relevance", "is_small_or_mid_store", "product_type", "has_real_offer", "reason_keep_or_drop")
        for record in records:
            verdict = self.SAMPLES[(int(record["id"]) - 100000) // 10][5]
            write_atomic(output_dir / "candidates" / record["id"] / "classification.json",
                         to_json(dict(zip(keys, verdict))))


# -------------------------------------------------------------------------- browser

# Piano B se il JSON non è leggibile: ricava i dati dalle schede visibili.
DOM_CARDS_JS = r"""
() => {
  const idRe = /Library ID:?\s*(\d+)/g;
  const count = el => new Set([...(el.innerText || '').matchAll(idRe)].map(m => m[1])).size;
  const cards = new Map();
  const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
  while (walker.nextNode()) {
    const match = /Library ID:?\s*(\d+)/.exec(walker.currentNode.textContent || '');
    if (!match || cards.has(match[1])) continue;
    let el = walker.currentNode.parentElement;
    while (el.parentElement && el.parentElement !== document.body && count(el.parentElement) === 1)
      el = el.parentElement;
    el.setAttribute('data-scout-id', match[1]);
    const links = [...el.querySelectorAll('a[href]')];
    const out = links.find(a => /\/\/lm?\.facebook\.com\/l\.php/.test(a.href));
    const page = links.find(a => /facebook\.com\//.test(a.href) && !/l\.php|\/ads\/library/.test(a.href)
      && a.innerText.trim());
    cards.set(match[1], {id: match[1], text: el.innerText, landing: out ? out.href : '',
      title: out ? out.innerText : '', page: page ? page.innerText : ''});
  }
  return [...cards.values()];
}
"""


def raw_from_dom(card: dict) -> dict | None:
    started = re.search(r"Started running on ([A-Za-z]+ \d{1,2}, \d{4}|\d{1,2} [A-Za-z]+ \d{4})", card["text"])
    if not started:
        return None
    lines = [line.strip() for line in card["title"].splitlines() if line.strip()]
    # La prima riga del link è di solito il dominio in maiuscolo.
    title = next((line for line in lines if not re.fullmatch(r"[A-Z0-9.\-/]+", line)), "")
    return {
        "ad_archive_id": card["id"],
        "page_name": card["page"].strip(),
        "start_date": started.group(1),
        "snapshot": {"title": title, "body": {"text": card["text"]}, "link_url": card["landing"]},
    }


class BrowserSource:
    """Un browser, una tab, navigazione sequenziale con pause casuali."""

    def __init__(self, cfg: dict, headless: bool):
        self.cfg = cfg
        self.headless = headless
        self.visits = 0
        self.responses: list = []
        self.browser = None  # resta None con il profilo persistente

    def __enter__(self):
        try:
            from playwright.sync_api import Error, sync_playwright
        except ImportError as exc:
            raise ConfigError("Playwright non è installato: esegui ./install.sh") from exc
        self.playwright_error = Error
        self.playwright = sync_playwright().start()
        try:
            options = {"viewport": {"width": 1366, "height": 768}, "locale": "en-US", "accept_downloads": False}
            if self.cfg["user_data_dir"].strip():
                profile = Path(self.cfg["user_data_dir"].strip()).expanduser().resolve()
                profile.mkdir(mode=0o700, parents=True, exist_ok=True)
                self.context = self.playwright.chromium.launch_persistent_context(
                    str(profile), headless=self.headless, **options)
                self.page = self.context.pages[0] if self.context.pages else self.context.new_page()
            else:
                self.browser = self.playwright.chromium.launch(headless=self.headless)
                self.context = self.browser.new_context(**options)
                self.page = self.context.new_page()
        except BaseException as exc:
            self.playwright.stop()
            if isinstance(exc, (Error, OSError)):
                raise ConfigError(f"impossibile avviare Chromium: {exc}") from exc
            raise
        self.page.on("response", self._on_response)
        return self

    def __exit__(self, *_):
        try:
            (self.browser or self.context).close()
        except self.playwright_error:
            pass
        finally:
            self.playwright.stop()

    def check(self, url: str) -> tuple[int | None, str | None]:
        """Apre la pagina una volta, senza pause né scroll: status HTTP ed eventuale blocco."""
        response = self.page.goto(url, wait_until="domcontentloaded", timeout=60_000)
        try:
            self._check_status(response)
            self._check_blocked(has_ads=bool(self.page.evaluate(DOM_CARDS_JS)))
        except BlockedError as exc:
            return response and response.status, str(exc)
        return response and response.status, None

    def search(self, url: str) -> list[dict]:
        return self._collect(url, SEARCH_SCROLLS)

    def advertiser(self, url: str) -> list[dict]:
        return self._collect(url, ADVERTISER_SCROLLS)

    def capture_card(self, ad_id: str, path: Path) -> bool:
        """Fotografa la scheda nella pagina aperta (per i video, il fotogramma visibile)."""
        try:
            self.page.evaluate(DOM_CARDS_JS)
            card = self.page.locator(f"[data-scout-id='{ad_id}']")
            if not card.count():
                return False
            card.first.scroll_into_view_if_needed(timeout=10_000)
            self._wait(random.uniform(0.8, 2.0))  # lascia caricare immagine o anteprima video
            card.first.screenshot(path=str(path), timeout=15_000)
            return True
        except self.playwright_error as exc:
            log(f"  scheda {ad_id} non fotografata: {str(exc).splitlines()[0]}")
            return False

    def landing(self, url: str, folder: Path, record: dict) -> None:
        """Legge la parte alta della landing. Se il sito rifiuta l'accesso, non insiste."""
        self._pause()
        try:
            response = self.page.goto(url, wait_until="domcontentloaded", timeout=45_000)
            self._pause()
            final = self.page.url
            if not is_public_url(final):
                raise ValueError("redirect verso un indirizzo non pubblico")
            record["landing_url"] = final
            text = self.page.locator("body").inner_text(timeout=10_000).strip()[:LANDING_TEXT_CHARS]
            write_atomic(folder / "landing_text.txt", text)
            record["files"]["landing_text"] = "landing_text.txt"
            self.page.screenshot(path=str(folder / "landing_top.png"), timeout=20_000)
            record["files"]["landing_top"] = "landing_top.png"
            refused = response is not None and response.status >= 400
            record["landing_status"] = f"errore_http_{response.status}" if refused else "letta"
        except (self.playwright_error, ValueError) as exc:
            record["landing_status"] = "errore"
            log(f"  landing non letta: {str(exc).splitlines()[0]}")

    def resolve(self, url: str) -> str:
        """Segue solo i redirect HTTP, senza aprire la pagina."""
        self._pause()
        try:
            response = self.context.request.get(url, timeout=20_000)
            final = response.url
            response.dispose()
            return final if is_public_url(final) else url
        except self.playwright_error:
            return url

    def _on_response(self, response) -> None:
        # Solo le chiamate della Ad Library: i pixel Meta nelle landing non contano.
        parts = urlsplit(response.url)
        if (parts.hostname or "").endswith("facebook.com") and parts.path.startswith(("/api/graphql", "/ads/library")):
            self.responses.append(response)

    def _pause(self, prefix: str = "delay") -> None:
        self._wait(random.uniform(self.cfg[f"{prefix}_min_sec"], self.cfg[f"{prefix}_max_sec"]))

    def _wait(self, seconds: float) -> None:
        # Non time.sleep: bloccherebbe gli eventi di rete di Playwright.
        self.page.wait_for_timeout(seconds * 1000)

    def _collect(self, url: str, max_scrolls: int) -> list[dict]:
        if self.visits:
            self._pause("pause_between_ads")
        self.visits += 1
        self.responses.clear()
        response = self.page.goto(url, wait_until="domcontentloaded", timeout=60_000)

        ads: dict[str, dict] = {}
        try:
            self._check_status(response)  # subito: su una pagina bloccata non si interagisce
            self._pause()
            self._dismiss_cookies()
            self._read_page(ads, max_scrolls)
        except BlockedError as exc:
            exc.ads = list(ads.values())
            exc.url = url
            raise
        return list(ads.values())

    @staticmethod
    def _check_status(response) -> None:
        if response is None:
            return
        if response.status == 403:
            raise BlockedError("risposta HTTP 403")
        if response.status == 429:
            raise BlockedError("rate limit (HTTP 429)", "interrotto_blocco")

    def _read_page(self, ads: dict, max_scrolls: int) -> None:
        self._harvest_embedded(ads)
        self._harvest(ads)
        idle = 0
        for _ in range(max_scrolls):
            before = len(ads)
            self._scroll()
            self._pause()
            self._harvest(ads)
            idle = idle + 1 if len(ads) == before else 0
            if idle == 2:  # fine dei risultati
                break

    def _scroll(self) -> None:
        self.page.mouse.move(random.uniform(500, 860), random.uniform(300, 500))
        for _ in range(random.randint(5, 9)):
            self.page.mouse.wheel(0, random.uniform(180, 420))
            self._wait(random.uniform(0.3, 1.1))

    def _dismiss_cookies(self) -> None:
        pattern = re.compile(r"^(Decline optional cookies|Rifiuta cookie facoltativi)$", re.I)
        button = self.page.get_by_role("button", name=pattern)
        if button.count() and button.first.is_visible():
            button.first.click(timeout=10_000)
            self._pause()

    def _harvest_embedded(self, ads: dict) -> None:
        for text in self.page.locator("script[type='application/json']").all_text_contents():
            self._add(ads, parse_json_payload(text))

    def _harvest(self, ads: dict) -> None:
        pending, self.responses = self.responses, []
        for response in pending:
            self._check_status(response)
            try:
                text = response.text()
            except self.playwright_error:
                continue  # corpo non più disponibile: resta il piano B sul DOM
            if "ad_archive_id" not in text and "rate limit exceeded" in text.lower():
                raise BlockedError("rate limit segnalato da Meta", "interrotto_blocco")
            self._add(ads, parse_json_payload(text))
        cards = self.page.evaluate(DOM_CARDS_JS)
        self._check_blocked(has_ads=bool(cards))
        self._add(ads, [raw for raw in map(raw_from_dom, cards) if raw], overwrite=False)

    @staticmethod
    def _add(ads: dict, raws: list[dict], overwrite: bool = True) -> None:
        for ad in filter(None, map(normalize_ad, raws)):
            if overwrite or ad["ad_id"] not in ads:
                ads[ad["ad_id"]] = ad

    def _check_blocked(self, has_ads: bool) -> None:
        path = urlsplit(self.page.url).path
        if path.startswith(("/checkpoint", "/login")):
            raise BlockedError(f"Meta ha reindirizzato a {path}")
        captcha = self.page.locator(CAPTCHA_SELECTOR)
        if any(captcha.nth(i).is_visible() for i in range(captcha.count())):
            raise BlockedError("captcha rilevato")
        # Con gli annunci visibili si guardano solo le finestre di dialogo, perché
        # il testo di un annuncio può contenere le stesse frasi.
        texts = self.page.locator("[role='dialog']" if has_ads else "body").all_inner_texts()
        visible = " ".join(texts).lower()
        phrase = next((p for p in BLOCK_PHRASES if p in visible), None)
        if phrase:
            raise BlockedError(f"messaggio di blocco: '{phrase}'")


# --------------------------------------------------------------- browser dell'utente

class RealBrowserSource:
    """Apre le pagine nel Brave dell'utente e fotografa solo quella finestra.

    Niente Playwright né porte di debug: lo script non legge la pagina, la scorre
    soltanto con la rotella del mouse. I dati li trascrive Claude dagli screenshot.

    Con isolated_display usa un secondo Brave, con profilo proprio, su uno schermo
    virtuale Xvfb: mouse, tastiera, schermo e account dell'utente restano fuori.
    """

    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.command = next(filter(None, map(shutil.which, BRAVE_COMMANDS)), None)
        self.isolated = cfg["isolated_display"]
        self.env = dict(os.environ)
        self.processes: list = []  # avviati qui: [Xvfb, Brave]
        self.wayland = bool(os.environ.get("WAYLAND_DISPLAY")) and not self.isolated
        if self.isolated:
            self.tool = shutil.which("maim") or shutil.which("scrot")
        elif self.wayland:
            self.tool = shutil.which("grim")
        elif shutil.which("xprop") and shutil.which("xdotool"):  # servono per isolare la finestra
            self.tool = shutil.which("maim") or shutil.which("scrot")
        else:
            self.tool = None
        self.window: str | None = None
        self.title = ""
        self.ads: list[dict] = []
        self.cards: dict[str, Path] = {}

    def require(self) -> None:
        if not self.command:
            raise ConfigError(f"Brave non trovato (cercati: {', '.join(BRAVE_COMMANDS)})")
        if self.isolated:
            missing = [name for name in ("Xvfb", "xdotool") if not shutil.which(name)]
            missing += [] if self.tool else ["maim (o scrot)"]
            if missing:
                raise ConfigError(f"per lo schermo isolato installa: {', '.join(missing)}. In alternativa "
                                  "imposta 'isolated_display': false (userà il tuo schermo e il tuo mouse)")
        elif not (self.wayland or os.environ.get("DISPLAY")):
            raise ConfigError("browser_mode 'real_browser' richiede una sessione grafica")

    def __enter__(self):
        return self

    def __exit__(self, *_) -> None:
        # Solo i processi avviati da questo script: prima Brave, poi lo schermo.
        for process in reversed(self.processes):
            for sig in (signal.SIGTERM, signal.SIGKILL):
                try:
                    os.killpg(process.pid, sig)
                    process.wait(timeout=10)
                    break
                except ProcessLookupError:
                    break
                except subprocess.TimeoutExpired:
                    continue
        self.processes.clear()

    def _spawn(self, command: list[str], **options):
        return subprocess.Popen(command, env=self.env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL, start_new_session=True, **options)

    def _start_display(self) -> None:
        # Anche se il comando viene fermato, __exit__ deve chiudere Brave e Xvfb.
        signal.signal(signal.SIGTERM, signal.default_int_handler)
        read_end, write_end = os.pipe()
        with os.fdopen(read_end) as reader:
            try:
                self.processes.append(self._spawn(
                    ["Xvfb", "-displayfd", str(write_end), "-nolisten", "tcp",
                     "-screen", "0", "{}x{}x24".format(*ISOLATED_SCREEN)], pass_fds=(write_end,)))
            finally:
                os.close(write_end)
            number = reader.readline().strip()  # vuoto se Xvfb non parte
        if not number:
            raise ConfigError("impossibile avviare lo schermo virtuale Xvfb")
        self.env["DISPLAY"] = f":{number}"
        self.env["XDG_SESSION_TYPE"] = "x11"
        self.env.pop("WAYLAND_DISPLAY", None)

    def _open_isolated(self, url: str) -> None:
        first = not self.processes
        if first:
            self._start_display()
        ISOLATED_PROFILE.mkdir(mode=0o700, parents=True, exist_ok=True)
        state = ISOLATED_PROFILE / "Local State"
        if "origin" in self.command and not state.exists():
            # Brave Origin: sceglie la versione gratuita per Linux, altrimenti il benvenuto blocca le pagine.
            write_atomic(state, to_json({"brave": {"origin": {"free_tier_accepted": True}}}))
        process = self._spawn([
            self.command, f"--user-data-dir={ISOLATED_PROFILE}", "--no-first-run", "--no-default-browser-check",
            "--password-store=basic",  # non aprire il portachiavi dell'utente
            "--window-position=0,0", "--window-size={},{}".format(*ISOLATED_SCREEN), url])
        if first:
            self.processes.append(process)
        self._pause()
        self._pause()
        if first and process.poll() is not None:
            raise ConfigError("il Brave isolato si è chiuso subito: forse un'altra ricerca è in corso")

    def _pause(self) -> None:
        time.sleep(random.uniform(self.cfg["delay_min_sec"], self.cfg["delay_max_sec"]))

    def _run(self, *command: str) -> str:
        try:
            done = subprocess.run(command, env=self.env, capture_output=True, text=True, errors="replace", timeout=20)
        except (OSError, subprocess.TimeoutExpired):
            return ""
        return done.stdout if done.returncode == 0 else ""

    def _windows(self) -> dict[str, str]:
        """Finestre di Brave (id -> titolo), se possibile dalla più in basso alla più in alto."""
        found = {}
        # Alcuni window manager espongono solo _NET_CLIENT_LIST, senza ordine di sovrapposizione.
        ids = next(filter(None, (re.findall(r"0x[0-9a-f]+", self._run("xprop", "-root", name))
                                 for name in ("_NET_CLIENT_LIST_STACKING", "_NET_CLIENT_LIST"))), [])
        for window in ids:
            info = self._run("xprop", "-id", window, "WM_CLASS", "_NET_WM_NAME")
            if re.search(r"^WM_CLASS.*brave", info, re.I | re.M):
                title = re.search(r'^_NET_WM_NAME.*? = "(.*)"$', info, re.M)
                # Senza il contatore delle notifiche: "(2) Ad Library".
                found[window] = re.sub(r"^\(\d+\)\s*", "", title.group(1)) if title else ""
        return found

    def open(self, url: str, library: bool = False) -> None:
        """Apre l'URL e individua la finestra: è quella nuova o che ha cambiato titolo."""
        if self.isolated:
            self._open_isolated(url)
            return
        isolate = bool(self.tool) and not self.wayland
        before = self._windows() if isolate else {}
        self.window = None
        self._spawn([self.command, url])
        self._pause()
        if not isolate:
            return
        for _ in range(WINDOW_TRIES):
            now = self._windows()
            changed = [w for w, title in now.items() if before.get(w) != title]
            named = [w for w, title in now.items() if library and LIBRARY_TITLE.search(title)]
            if named or changed:
                self.window = (named or changed)[-1]
                break
            time.sleep(1)
        else:
            return
        self._run("xdotool", "windowactivate", "--sync", self.window)
        self._pause()  # caricamento
        self.title = self._windows().get(self.window, "")

    def shot(self, path: Path) -> bool:
        path.unlink(missing_ok=True)
        if not self.tool:
            return False
        if self.wayland or self.isolated:
            # Schermo isolato: contiene solo Brave. Wayland: grim non isola la finestra.
            self._run(self.tool, str(path))
        else:
            # Se l'utente ha cambiato scheda, non fotografare altre sue pagine.
            if not self.window or self._windows().get(self.window) != self.title:
                log("  la scheda aperta dallo script non è più in primo piano: screenshot saltato")
                return False
            if Path(self.tool).name == "maim":
                self._run(self.tool, "-i", str(int(self.window, 16)), str(path))
            else:
                self._run("xdotool", "windowactivate", "--sync", self.window)
                self._run(self.tool, "-u", str(path))
        return path.exists() and path.stat().st_size > 0

    def scroll(self) -> bool:
        """Scorre di quasi una schermata, solo se la finestra attiva è quella giusta."""
        if self.isolated:
            self._wheel((), *ISOLATED_SCREEN)
            return True
        if self.wayland or not self.window or self._windows().get(self.window) != self.title:
            return False
        self._run("xdotool", "windowactivate", "--sync", self.window)
        if self._run("xdotool", "getactivewindow").strip() != str(int(self.window, 16)):
            return False
        size = dict(re.findall(r"(WIDTH|HEIGHT)=(\d+)", self._run("xdotool", "getwindowgeometry", "--shell", self.window)))
        if len(size) != 2:
            return False
        self._wheel(("--window", self.window), int(size["WIDTH"]), int(size["HEIGHT"]))
        return True

    def _wheel(self, target: tuple, width: int, height: int) -> None:
        # Rotella e non tastiera: i tasti finirebbero nella barra degli indirizzi se ha il focus.
        self._run("xdotool", "mousemove", *target, str(width // 2), str(height // 2))
        notches = max(1, int((height - 150) * 0.8 / WHEEL_PIXELS))
        self._run("xdotool", "click", "--repeat", str(notches), "--delay", "80", "5")

    # Interfaccia usata da run_pipeline, dopo la trascrizione di Claude.

    def search(self, url: str) -> list[dict]:
        return self.ads

    def capture_card(self, ad_id: str, path: Path) -> bool:
        """Riusa lo screenshot della ricerca: nessuna altra richiesta a Meta."""
        if ad_id not in self.cards:
            return False
        shutil.copyfile(self.cards[ad_id], path)
        return True

    def landing(self, url: str, folder: Path, record: dict) -> None:
        self.open(url)
        path = folder / "landing_top.png"
        if self.shot(path):
            record["files"]["landing_top"] = path.name
            record["landing_status"] = "screenshot"
        else:
            record["landing_status"] = "screenshot_manuale"
            log(f"  screenshot da fare a mano: {url}\n  salvalo come {path}")

    def resolve(self, url: str) -> str:
        return url


def read_transcription(path: Path, screens: Path) -> tuple[str | None, list[dict], dict[str, Path]]:
    """Legge le inserzioni che Claude ha trascritto dagli screenshot."""
    data = read_json(path)
    blocked, rows = data.get("blocked"), data.get("ads")
    if blocked is not None and (not isinstance(blocked, str) or not blocked.strip()):
        raise ConfigError(f"{path}: 'blocked' deve essere null o il motivo del blocco")
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        raise ConfigError(f"{path}: 'ads' deve essere una lista di oggetti")
    ads, cards, problems = [], {}, []
    for number, row in enumerate(rows, 1):
        link = _text(row.get("landing"))
        if link and "://" not in link:  # la scheda mostra spesso solo il dominio
            link = f"https://{link.lower()}"
        ad = normalize_ad({
            "ad_archive_id": row.get("ad_id"),
            "page_name": row.get("page_name"),
            "start_date": row.get("start_date"),
            "publisher_platform": row.get("platforms"),
            "snapshot": {"title": row.get("title"), "body": row.get("body"), "cta_text": row.get("cta"),
                         "link_url": link},
        })
        name = row.get("screenshot")
        if ad is None:
            problems.append(f"inserzione {number}: 'ad_id' (solo cifre) o 'start_date' (AAAA-MM-GG) non validi")
        elif not isinstance(name, str) or Path(name).name != name or not (screens / name).is_file():
            problems.append(f"inserzione {number}: 'screenshot' non trovato in {screens}")
        else:
            ads.append(ad)
            cards[ad["ad_id"]] = screens / name
    if problems:
        raise ConfigError(f"{path}:\n  - " + "\n  - ".join(problems))
    return blocked, ads, cards


# --------------------------------------------------------------------------- report

def md(text) -> str:
    """Testo di terzi su una riga, senza formattazione Markdown attiva."""
    return re.sub(r"([\\`*_\[\]<>|#])", r"\\\1", " ".join(str(text).split()))


def md_link(url: str) -> str:
    clean = re.sub(r"[<>\s]", "", url)
    return f"<{clean}>" if clean else "non rilevata"


def render_markdown(report: dict) -> str:
    f = report["filters"]
    dropped = "; ".join(f"{cause}: {n}" for cause, n in report["dropped"].items()) or "nessuno"
    lines = [f"# Ad Library Scout: {md(report['query'])}", ""]
    if report["dry_run"]:
        lines += ["> **DRY-RUN: dati fittizi, nessuna ricerca reale eseguita.**", ""]
    lines += [
        f"- Stato: `{report['status']}`" + (f" ({md(report['stop_reason'])})" if report["stop_reason"] else ""),
        f"- Data: {report['generated_at']}",
        f"- Filtri: {f['country']}, lingua {f['language']}, {', '.join(f['platforms'])}, "
        f"{f['active_status']}, dal {f['start_date_min']}",
        f"- Soglie: inserzione più vecchia attiva da più di {f['min_age_days']} giorni, "
        f"coerenza con la keyword almeno {f['min_keyword_relevance']}/100",
        f"- Inserzioni lette: {report['ads_scanned']}; candidati classificati: {report['candidates_classified']}; "
        f"validi: {report['candidates_valid']}",
        f"- Scartati: {dropped}",
        f"- [Apri la ricerca]({report['search_url']})",
        "",
    ]
    if not report["products"]:
        lines += ["Nessun prodotto ha superato i controlli.", ""]
    elif len(report["products"]) < f["target_ads"]:
        lines += [f"Trovati {len(report['products'])} prodotti su {f['target_ads']} richiesti.", ""]
    labels = {"physical": "FISICO (`physical`)", "digital": "DIGITALE (`digital`)"}
    for p in report["products"]:
        brief = p["brief"]
        lines += [
            f"## {p['rank']}. {md(p['product_name'])}",
            "",
            f"- **Tipo: {labels[p['product_type']]}**",
            f"- Coerenza con la keyword: {p['keyword_relevance']}/100",
            f"- Motivo: {md(p['reason'])}",
            f"- Inserzionista: {md(p['advertiser'])}",
            f"- Ad Library: {md_link(p['ad_library_url'])}",
            f"- Piattaforme: {md(', '.join(p['platforms']) or 'non rilevate')}",
            f"- Inserzione più vecchia dell'inserzionista: {p['oldest_ad_start_date']} ({p['days_active']} giorni "
            f"attivi, verifica: `{p['verification_scope']}`): {md_link(p['oldest_ad_url'])}",
            f"- Landing: {md_link(p['landing_url'])}",
            f"- Commenti: `{p['comments_status']}`, controllare che siano almeno {p['min_comments']}: "
            f"{md_link(p['comments_check_url'])}",
            f"- Screenshot e testi: `{p['candidate_dir']}`",
            "",
            "### Brief: sito + checkout Stripe",
            "",
            f"**Obiettivo:** {brief['objective']}",
            "",
            f"**Riferimento:** {md(brief['reference'])}",
            "",
            f"**Testo dell'annuncio:** {md(p['ad_text']) or 'non rilevato'}",
            "",
            "**Sezioni del sito:**",
            "",
            *[f"- {item}" for item in brief["site_sections"]],
            "",
            "**Checkout Stripe:**",
            "",
            *[f"- {item}" for item in brief["stripe_checkout"]],
            "",
            f"**Vincoli:** {brief['constraints']}",
            "",
        ]
    return "\n".join(lines)


# ----------------------------------------------------------------------------- main

def new_report(cfg: dict, query: str, today: date, dry_run: bool) -> dict:
    slug = re.sub(r"[^a-z0-9]+", "-", query.lower()).strip("-")[:50] or "ricerca"
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    return {
        "kind": "raccolta_grezza",
        "run_id": f"{stamp}-{slug}" + ("-dry-run" if dry_run else ""),
        "query": query,
        "dry_run": dry_run,
        "status": "in_corso",
        "stop_reason": None,
        "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "search_url": build_search_url(cfg, query, today),
        "attempted_url": None,  # in caso di blocco, la pagina rifiutata
        "filters": {
            **{k: cfg[k] for k in ("country", "language", "active_status", "platforms", "lookback_days",
                                   "target_ads", "min_age_days", "min_comments", "max_candidates",
                                   "min_keyword_relevance")},
            "start_date_min": (today - timedelta(days=cfg["lookback_days"])).isoformat(),
        },
        "ads_scanned": 0,
        "ads_excluded_marketplaces": 0,
        "advertisers_found": 0,
        "candidates": [],
    }


def check_only(cfg: dict, query: str, headless: bool) -> int:
    """Diagnosi: una sola richiesta alla Ad Library, nessun file di raccolta."""
    url = build_search_url(cfg, query, date.today())
    print(f"URL: {url}")
    print(f"Output: {Path(cfg['output_dir']).expanduser().resolve()}")
    if cfg["browser_mode"] == "real_browser":
        real = RealBrowserSource(cfg)
        real.require()
        print(f"Browser: {real.command}\nScreenshot: {real.tool or 'nessuno strumento, da fare a mano'}")
        print(f"Schermo: {'isolato (Xvfb), profilo ' + str(ISOLATED_PROFILE) if real.isolated else 'quello in uso'}")
        print("Status HTTP: non disponibile con real_browser (nessuna pagina aperta)")
        return EXIT_OK
    print(f"Profilo browser: {cfg['user_data_dir'].strip() or 'temporaneo'}", flush=True)
    try:
        with BrowserSource(cfg, headless) as source:
            status, block = source.check(url)
    except ConfigError:
        raise
    except KeyboardInterrupt:
        return EXIT_INTERRUPTED
    except Exception as exc:
        log(f"Errore: {type(exc).__name__}: {exc}")
        return EXIT_ERROR
    print(f"Status HTTP: {status if status is not None else 'nessuna risposta'}")
    print(f"Esito: {'BLOCCATO, ' + block if block else 'nessun blocco rilevato nella risposta iniziale'}")
    if block:
        return EXIT_BLOCKED
    return EXIT_OK if status is not None and status < 400 else EXIT_ERROR


def open_search(cfg: dict, query: str) -> int:
    """real_browser, fase 1: apre la ricerca, la scorre e la fotografa."""
    source = RealBrowserSource(cfg)
    source.require()
    report = new_report(cfg, query, date.today(), False)
    output_dir = Path(cfg["output_dir"]).expanduser().resolve()
    screens = output_dir / "screens" / report["run_id"]
    screens.mkdir(parents=True, exist_ok=True)
    report.update(browser_mode="real_browser", screenshots=[])
    log(f"URL: {report['search_url']}")
    if source.wayland and source.tool:
        log("Avviso: su Wayland viene fotografato tutto lo schermo. Chiudi le finestre private.")
    code = EXIT_OK
    try:
        source.open(report["search_url"], library=True)
        log("Scorro i risultati nel Brave isolato: puoi continuare a usare il PC." if source.isolated else
            "Scorro i risultati in Brave: non usare mouse e tastiera fino alla fine.")
        for number in range(1, SEARCH_SHOTS + 1):
            name = f"search_{number:02d}.png"
            if source.shot(screens / name):
                report["screenshots"].append(name)
                log(f"  screenshot {number}/{SEARCH_SHOTS}")
            elif not source.tool or not (source.wayland or source.isolated or source.window):
                break  # nessuno strumento o finestra non trovata: si passa a mano
            if number < SEARCH_SHOTS:
                if not source.scroll():
                    log("  scorrimento automatico non riuscito: scorri a mano di una schermata")
                source._pause()
        report["status"] = "da_leggere"
    except KeyboardInterrupt:
        report.update(status="interrotto_utente", stop_reason="interruzione manuale")
        code = EXIT_INTERRUPTED
    finally:
        source.__exit__()
    raw_path = output_dir / f"{report['run_id']}-raw.json"
    write_atomic(raw_path, to_json(report))
    print(f"Raccolta: {report['status']}, {len(report['screenshots'])} screenshot")
    print(f"Screenshot: {screens}\nRaccolta grezza: {raw_path}")
    if not report["screenshots"]:
        print("SCREENSHOT MANUALI: fotografa i risultati in Brave e salvali nella cartella sopra "
              "come search_01.png, search_02.png, ...")
    print(f"Prossimo passo: trascrivi le inserzioni in {screens / 'ads.json'}, poi esegui --import-ads.")
    return code


def import_ads(cfg: dict, raw_path: Path) -> int:
    """real_browser, fase 2: inserzioni trascritte -> candidati e screenshot delle landing."""
    report = read_json(raw_path)
    if report.get("kind") != "raccolta_grezza" or report.get("browser_mode") != "real_browser":
        raise ConfigError(f"{raw_path} non è una raccolta fatta con browser_mode 'real_browser'")
    output_dir = raw_path.parent
    screens = output_dir / "screens" / report["run_id"]
    source = RealBrowserSource(cfg)
    blocked, source.ads, source.cards = read_transcription(screens / "ads.json", screens)
    if not blocked:
        source.require()
    report.update(status="in_corso", stop_reason=None, attempted_url=None, candidates=[])

    def job() -> None:
        if blocked:
            error = BlockedError(blocked)
            error.url = report["search_url"]
            raise error
        with source:
            run_pipeline(source, cfg, report["query"], date.today(), report, output_dir)

    return collect(report, output_dir, job)[0]


def collect(report: dict, output_dir: Path, job) -> tuple[int, Path]:
    """Esegue la raccolta e salva sempre il file grezzo, anche se si interrompe."""
    code = EXIT_OK
    try:
        job()
    except ConfigError:
        raise
    except BlockedError as exc:
        report.update(status=exc.status, stop_reason=str(exc), attempted_url=exc.url)
        log(f"STOP: {exc}. Salvo i risultati parziali ed esco. Riprova tra alcune ore.")
        code = EXIT_BLOCKED
    except KeyboardInterrupt:
        report.update(status="interrotto_utente", stop_reason="interruzione manuale")
        code = EXIT_INTERRUPTED
    except Exception as exc:  # i risultati già raccolti vanno salvati comunque
        report.update(status="errore", stop_reason=f"{type(exc).__name__}: {exc}")
        log(f"Errore: {type(exc).__name__}: {exc}")
        code = EXIT_ERROR

    raw_path = output_dir / f"{report['run_id']}-raw.json"
    write_atomic(raw_path, to_json(report))
    print(f"Raccolta: {report['status']}, {len(report['candidates'])} candidati")
    print(f"Cartelle: {output_dir / 'candidates'}\nRaccolta grezza: {raw_path}")
    if report["candidates"] and not report["dry_run"]:
        print("Prossimo passo: classifica ogni candidato, poi esegui --finalize con la raccolta grezza.")
    return code, raw_path


def execute(cfg: dict, query: str, dry_run: bool, headless: bool) -> int:
    today = date.today()
    report = new_report(cfg, query, today, dry_run)
    output_dir = Path(cfg["output_dir"]).expanduser().resolve()
    demo = DryRunSource(query, today) if dry_run else None
    log(f"URL: {report['search_url']}")

    def job() -> None:
        if demo:
            run_pipeline(demo, cfg, query, today, report, output_dir)
        else:
            with BrowserSource(cfg, headless) as source:
                run_pipeline(source, cfg, query, today, report, output_dir)

    code, raw_path = collect(report, output_dir, job)
    if demo and code == EXIT_OK:
        demo.classify(report["candidates"], output_dir)
        return finalize(raw_path)
    return code


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Trova prodotti fisici e digitali attivi nella Meta Ad Library.")
    parser.add_argument("--query", help="keyword o nicchia da cercare")
    parser.add_argument("--finalize", metavar="RACCOLTA",
                        help="crea il report finale da un file -raw.json già classificato")
    parser.add_argument("--import-ads", metavar="RACCOLTA",
                        help="real_browser: crea i candidati dalle inserzioni trascritte in ads.json")
    parser.add_argument("--config", help=f"config alternativa (predefinita: {DEFAULT_CONFIG})")
    parser.add_argument("--dry-run", action="store_true", help="prova la pipeline con dati fittizi, senza browser")
    parser.add_argument("--check-only", action="store_true",
                        help="apre una volta la ricerca e stampa URL, status HTTP e output_dir, senza raccolta")
    parser.add_argument("--headless", action="store_true", help="browser senza finestra (automatico se manca il display)")
    parser.add_argument("--set-name", metavar="NOME", help="salva user_name nella config ed esce")
    args = parser.parse_args(argv)
    if args.set_name is None and args.finalize is None and args.import_ads is None and not (args.query or "").strip():
        parser.error("serve --query (oppure --import-ads, --finalize o --set-name)")
    if args.check_only and (args.dry_run or args.finalize is not None or args.set_name is not None
                            or args.import_ads is not None):
        parser.error("--check-only si usa solo con --query")

    try:
        if args.set_name is not None:
            print(f"Nome salvato in {set_user_name(args.config, args.set_name)}")
            return EXIT_OK
        if args.finalize is not None:
            return finalize(Path(args.finalize).expanduser().resolve())
        cfg = load_config(resolve_config_path(args.config))
        if args.import_ads is not None:
            return import_ads(cfg, Path(args.import_ads).expanduser().resolve())
        no_display = sys.platform.startswith("linux") and not (
            os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))
        headless = args.headless or no_display
        if args.check_only:
            return check_only(cfg, args.query.strip(), headless)
        if cfg["browser_mode"] == "real_browser" and not args.dry_run:
            return open_search(cfg, args.query.strip())
        return execute(cfg, args.query.strip(), args.dry_run, headless)
    except ConfigError as exc:
        log(f"Errore: {exc}")
        return EXIT_CONFIG


if __name__ == "__main__":
    sys.exit(main())
