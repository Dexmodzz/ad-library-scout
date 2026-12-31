#!/usr/bin/env python3
"""Ad Library Scout: trova prodotti fisici e digitali attivi nella Meta Ad Library.

Due modalità (browser_mode): "real_browser", un browser normale su un display virtuale che lo
script scorre e fotografa mentre Claude legge (--import-ads), e "playwright", automatica.

Due fasi:
1. --query     raccoglie i candidati grezzi (scheda, testi, landing) in output_dir/candidates/;
2. --finalize  legge le classificazioni scritte da Claude e crea il report con i migliori.

Con Playwright: un solo browser, una sola tab, nessun login. Se Meta mostra un captcha, un blocco
o un rate limit, lo script salva quanto raccolto ed esce senza insistere.
"""
from __future__ import annotations

import argparse
import ctypes
import ipaddress
import json
import math
import os
import random
import re
import select
import shutil
import signal
import struct
import subprocess
import sys
import threading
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
SEARCH_SHOTS, SEARCH_SHOTS_SMALL = 10, 18  # schermo alto, schermo basso
HIDDEN_SCREEN, VISUAL_SCREEN, CAGE_SCREEN = (1600, 1800), (1280, 800), (1280, 720)
# Pagina di un'inserzione: basso, così il pulsante della scheda sta sempre nello stesso punto; largo, perché
# il browser accorcia l'indirizzo mostrato in basso.
DETAIL_SCREEN = (1900, 800)
LOADED_BYTES = 0.09  # peso del PNG per pixel: una pagina ancora vuota sta sotto (circa 0,05), una caricata sopra (0,16)
LOAD_CHECKS = 8
PROFILES_DIR = Path("~/.local/share/ad-library-scout").expanduser()
# Gli stessi nomi sono in mod/hooks/progress.ts. I passi 3 e 6 li svolge Claude.
STEPS = ("Apro la libreria", "Scorro i risultati", "Leggo gli screenshot", "Preparo i candidati",
         "Apro le landing", "Valuto i candidati", "Applico i filtri", "Creo il report")
TOTAL_STEPS = len(STEPS)
HEARTBEAT_SEC = 5

# nome, famiglia, comandi: in ordine di preferenza.
BROWSERS = (
    ("firefox", "firefox", ("firefox", "firefox-esr")),
    ("brave", "chromium", ("brave-browser", "brave-browser-stable", "brave", "brave-origin-stable", "brave-origin")),
    ("chromium", "chromium", ("chromium", "chromium-browser")),
    ("chrome", "chromium", ("google-chrome", "google-chrome-stable")),
    ("edge", "chromium", ("microsoft-edge", "microsoft-edge-stable")),
)
BROWSER_DIRS = ("/usr/local/bin", "/snap/bin", "/usr/lib64/firefox", "/usr/lib/firefox", "/opt/firefox",
                "/opt/brave.com/brave", "/opt/google/chrome", "/opt/microsoft/msedge")
FIREFOX_PREFS = {
    "browser.aboutwelcome.enabled": False, "browser.preonboarding.enabled": False,
    "browser.shell.checkDefaultBrowser": False, "browser.sessionstore.resume_from_crash": False,
    "toolkit.startup.max_resumed_crashes": -1, "datareporting.policy.dataSubmissionEnabled": False,
    "intl.accept_languages": "en-US, en", "media.volume_scale": "0.0",
}
# Su Wayland niente ydotool, gnome-screenshot o spectacle: agirebbero sulla sessione reale dell'utente.
INSTALL_COMMANDS = {
    "pacman": ["-S", "--needed", "--noconfirm"], "apt-get": ["install", "-y"], "dnf": ["install", "-y"],
}
PACKAGES = {  # solo dove il pacchetto ha un nome diverso dal comando
    "Xvfb": {"pacman": "xorg-server-xvfb", "apt-get": "xvfb", "dnf": "xorg-x11-server-Xvfb"},
    "Xephyr": {"pacman": "xorg-server-xephyr", "apt-get": "xserver-xephyr", "dnf": "xorg-x11-server-Xephyr"},
}
WHEEL_PIXELS = 132  # scorrimento massimo per scatto della rotella (Firefox; Chromium 120)
PRODUCT_TYPES = ("physical", "digital", "other")
MIN_ACTIVE_ADS = 2  # una pagina con una sola inserzione attiva non è un prodotto collaudato
LIBRARY_TITLE = "Ad Library"
RELATED_MATCH = 0.8  # un equivalente stretto vale un po' meno della keyword esatta
# Perché manca il sito del prodotto. Quelli di DETAIL_ISSUES li scrive Claude in details.json.
DETAIL_ISSUES = ("no_cta_visible", "link_not_readable", "auth_wall", "ad_page_not_loaded")

# Mai piccoli store: esclusi prima della raccolta. Gli altri casi li valuta Claude.
# Pagine e chat di Meta: non sono il sito del prodotto.
META_HOSTS = ("facebook.com", "fb.com", "fb.me", "instagram.com", "messenger.com", "m.me", "whatsapp.com", "wa.me")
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

    for key in ("user_name", "country", "language", "active_status", "output_dir", "preferred_browser"):
        if not isinstance(cfg[key], str) or (key != "user_name" and not cfg[key].strip()):
            raise ConfigError(f"'{key}' deve essere un testo")
    if not isinstance(cfg["user_data_dir"], str):
        raise ConfigError("'user_data_dir' deve essere un testo (vuoto = profilo temporaneo)")
    if cfg["browser_mode"] not in BROWSER_MODES:
        raise ConfigError(f"'browser_mode' deve essere uno tra {', '.join(BROWSER_MODES)}")
    if type(cfg["auto_install_deps"]) is not bool:
        raise ConfigError("'auto_install_deps' deve essere true o false")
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


def ad_detail_url(cfg: dict, ad_id: str) -> str:
    """Pagina della singola inserzione: mostra il sito e quante inserzioni attive ha il venditore."""
    return f"{LIBRARY_URL}?{urlencode({'active_status': 'active', 'ad_type': 'all', 'country': cfg['country'], 'id': ad_id})}"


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


def full_url(link: str) -> str:
    """La scheda mostra spesso solo il dominio, in maiuscolo."""
    return f"https://{link.lower()}" if link and "://" not in link else link


def pick_landing(sources: list[dict]) -> tuple[str, str]:
    """Sito di destinazione e, se manca, il motivo. Un link esterno vale più di uno verso Meta."""
    links = [s.get("link_url") for s in sources]
    links += [link for s in sources for link in (s.get("extra_links") or []) if isinstance(link, str)]
    links = [link for link in links if isinstance(link, str) and link and "{{" not in link]
    urls = [url for url in map(unwrap_url, links) if url]
    external = next((url for url in urls if not host_in(url, META_HOSTS)), "")
    if not external:
        captions = (_text(s.get("caption")) for s in sources)
        shown = next((c for c in captions if re.fullmatch(r"(https?://)?([\w-]+\.)+[a-z]{2,}(/\S*)?", c, re.I)), "")
        if shown and not host_in(full_url(shown), META_HOSTS):
            external = full_url(shown)
    if external:
        return external, ""
    if urls:
        return urls[0], "meta_destination"
    return "", "redirect_blocked" if links else "no_cta_in_dom"


def normalize_ad(raw: dict) -> dict | None:
    """Converte un annuncio grezzo della Ad Library nel formato interno."""
    ad_id = str(raw.get("ad_archive_id") or "")
    start = _parse_start(raw.get("start_date"))
    if not ad_id.isdigit() or start is None or raw.get("is_active") is False:
        return None
    snap = raw.get("snapshot") if isinstance(raw.get("snapshot"), dict) else {}
    cards = [c for c in (snap.get("cards") or []) if isinstance(c, dict)]
    sources = [snap, *cards]

    def first(key):
        return next((v for v in (_text(s.get(key)) for s in sources) if v), "")

    landing, issue = pick_landing(sources)
    copies = raw.get("collation_count")  # Meta mostra una volta sola le inserzioni con lo stesso contenuto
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
        "landing_url": landing,
        "link_issue": issue,
        "same_creative_ads": copies if type(copies) is int and copies > 0 else 1,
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


def keyword_match(ad: dict, query: str, related: list[str]) -> float:
    """Quota di parole della keyword presenti nell'annuncio (0-1). Un equivalente conta solo se c'è per intero."""
    found = _tokens(f"{ad['title']} {ad['body']} {ad['page_name']} {ad['landing_url']}")

    def share(term: str) -> float:
        wanted = _tokens(term)
        wanted = (wanted - STOPWORDS) or wanted
        return len(wanted & found) / len(wanted) if wanted else 0.0

    return max(share(query), RELATED_MATCH if any(share(term) == 1 for term in related) else 0.0)


def on_topic(ad: dict, query: str, related: list[str]) -> bool:
    """Falso solo per le inserzioni chiaramente fuori tema."""
    if ad.get("on_topic") or not (ad["title"] or ad["body"]):
        return True  # già scelta da Claude, oppure senza testo: decide la lettura della scheda
    match = keyword_match(ad, query, related)
    return match >= RELATED_MATCH if related else match >= 0.5


def rank_candidates(ads: list[dict], query: str, related: list[str], today: date) -> list[dict]:
    """Un candidato per inserzionista, ordinato per keyword, durata e numero di varianti."""
    groups: dict[str, list[dict]] = {}
    for ad in ads:
        groups.setdefault(ad["page_id"] or ad["page_name"].lower(), []).append(ad)
    candidates = []
    for group in groups.values():
        best = max(group, key=lambda a: (a.get("checked", False), keyword_match(a, query, related), bool(a["landing_url"]), -a["start_date"].toordinal()))
        match = keyword_match(best, query, related)
        days = max(0, (today - min(a["start_date"] for a in group)).days)
        score = match * 10 + math.log1p(days) + math.log1p(len(group)) + (2 if best["landing_url"] else 0)
        candidates.append({
            "sample": best,
            "ads": group,
            "score": round(score, 2),
        })
    return sorted(candidates, key=lambda c: c["score"], reverse=True)


def candidate_folder(output_dir: Path, record: dict) -> Path:
    """Una cartella per ricerca: la stessa inserzione trovata di nuovo non sovrascrive i file precedenti."""
    folder = output_dir / "candidates" / record["run_id"] / record["id"]
    old = output_dir / "candidates" / record["id"]  # raccolte fatte prima di questa struttura
    return old if not folder.exists() and (old / "meta.json").exists() else folder


def product_site_url(landing_url: str) -> str:
    """Sito dell'inserzionista, oppure N/D. Un indirizzo di Meta non è mai il sito del prodotto."""
    try:
        parts = urlsplit(landing_url)
        valid = parts.scheme in ("http", "https") and parts.hostname and not host_in(landing_url, META_HOSTS)
    except ValueError:
        valid = False
    return landing_url if valid else "N/D"


def free_name(taken, name: str) -> str:
    """Aggiunge -2, -3... finché il nome è libero."""
    number, candidate = 1, name
    while taken(candidate):
        number += 1
        candidate = f"{name}-{number}"
    return candidate


def site_fields(item: dict) -> dict:
    url = product_site_url(item["landing_url"])
    issue = None
    if url == "N/D":
        issue = "meta_destination" if item["landing_url"] else item.get("link_issue") or "not_recorded"
    return {"product_site_url": url, "product_site_issue": issue}


def count_ads(ads: list[dict], verified: bool) -> tuple[int, bool]:
    """Inserzioni attive del venditore: quelle lette oppure, se è più alto, il totale mostrato da Meta."""
    seen = sum(ad.get("same_creative_ads", 1) for ad in {a["ad_id"]: a for a in ads}.values())
    total = max(ad.get("page_active_ads") or 0 for ad in ads)
    return max(seen, total), verified or total > 0


def single_ad_cause(count: int, verified: bool) -> str | None:
    if count >= MIN_ACTIVE_ADS:
        return None
    return "una sola inserzione attiva" if verified else "una sola inserzione vista, totale non verificato"


def load_history(output_dir: Path, run_id: str) -> list[dict]:
    """Prodotti già mostrati nei report delle ricerche precedenti (esclusi i dry-run)."""
    shown = []
    for path in sorted(output_dir.glob("*.json")):
        if path.name.endswith("-raw.json"):
            continue
        try:
            report = read_json(path)
            if report.get("dry_run") is False and report["run_id"] != run_id:
                shown += [{**{k: p[k] for k in ("ad_id", "product_name", "advertiser", "landing_url", "ad_library_url")},
                           "query": report["query"], "date": report["generated_at"][:10], "run_id": report["run_id"]} for p in report["products"]]
        except (ConfigError, KeyError, TypeError) as exc:
            log(f"Avviso: report precedente ignorato, {path.name}: {exc}")
    return shown


def _landing_key(url: str) -> tuple[str, str]:
    parts = urlsplit(url)
    return (parts.hostname or "").lower().removeprefix("www."), parts.path.rstrip("/").lower()


def split_seen(ads: list[dict], history: list[dict]) -> tuple[list[dict], list[tuple[dict, dict]]]:
    """Separa le inserzioni nuove da quelle che portano a un prodotto già mostrato con certezza."""
    ids = {p["ad_id"]: p for p in history}
    pages = {key: p for p in history if (key := _landing_key(p["landing_url"]))[1]}  # la sola home non basta
    fresh, seen = [], []
    for ad in ads:
        match = ids.get(ad["ad_id"]) or pages.get(_landing_key(ad["landing_url"]))
        if match:
            seen.append((ad, match))
        else:
            fresh.append(ad)
    return fresh, seen


def same_seller(record: dict, history: list[dict]) -> list[dict]:
    """Prodotti già mostrati dello stesso venditore: decide Claude se è lo stesso prodotto."""
    host = _landing_key(record["ad_landing_url"])[0]
    return [p for p in history if p["advertiser"].lower() == record["page_name"].lower()
            or (host and host == _landing_key(p["landing_url"])[0])]


def excluded_row(ad: dict, cause: str, reason: str) -> dict:
    return {"product_name": " ".join(ad["title"].split()) or f"Prodotto di {ad['page_name']}",
            "advertiser": ad["page_name"], "ad_library_url": ad_url(ad["ad_id"]), "landing_url": ad["landing_url"],
            "link_issue": ad.get("link_issue"), "cause": cause, "reason": reason}


def age_fields(ads: list[dict], verified: bool, cfg: dict, today: date) -> dict:
    """Inserzione attiva più vecchia dell'inserzionista tra quelle lette."""
    pool = {a["ad_id"]: a for a in ads}
    oldest = min(pool.values(), key=lambda a: a["start_date"])
    days = (today - oldest["start_date"]).days
    count, count_verified = count_ads(ads, verified)
    return {
        "oldest_ad_id": oldest["ad_id"],
        "oldest_ad_url": ad_url(oldest["ad_id"]),
        "oldest_ad_start_date": oldest["start_date"].isoformat(),
        "days_active": days,
        "age_ok": days > cfg["min_age_days"],
        "active_ads_found": count,
        "active_ads_verified": count_verified,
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
        "link_issue": ad.get("link_issue"),
        "landing_status": "non_aperta",
        "preliminary_score": candidate["score"],
        "files": {"ad_card": None, "landing_top": None, "landing_text": None},
    }


def prepare_folder(folder: Path) -> None:
    """Toglie i file di una ricerca precedente sulla stessa inserzione."""
    folder.mkdir(parents=True, exist_ok=True)
    for name in ("ad_card.png", "meta.json", "landing_top.png", "landing_text.txt", "classification.json"):
        (folder / name).unlink(missing_ok=True)


def select_ads(ads: list[dict], query: str, related: list[str], today: date,
               history: list[dict]) -> tuple[list[dict], list]:
    """Candidati in tema, in ordine, senza marketplace né inserzioni già mostrate; poi le inserzioni già mostrate."""
    small = [ad for ad in ads if not host_in(ad["landing_url"], GIANT_HOSTS)]
    fresh, seen = split_seen(small, history)
    ranked = rank_candidates(fresh, query, related, today)
    return [c for c in ranked if on_topic(c["sample"], query, related)], seen


def run_pipeline(source, cfg: dict, query: str, today: date, report: dict, output_dir: Path) -> None:
    """Raccolta comune a modalità reale e dry-run. Aggiorna `report` passo passo."""
    blocked = None
    try:
        ads = source.search(report["search_url"])
    except BlockedError as exc:
        blocked, ads = exc, exc.ads
    ads = list({ad["ad_id"]: ad for ad in ads}.values())
    related, off_topic = report.get("related_terms", []), report.get("off_topic_ids", [])
    report["ads_scanned"] = len(ads) + len(off_topic)
    history = [] if report["dry_run"] else load_history(output_dir, report["run_id"])
    ranked, seen = select_ads(ads, query, related, today, history)
    # Fuori tema: solo il conteggio e gli ID nella raccolta, nessuna scheda e nessuna riga nel report.
    kept = {ad["ad_id"] for c in ranked for ad in c["ads"]}
    dropped = {ad["ad_id"] for ad in ads if ad["ad_id"] not in kept and not on_topic(ad, query, related)}
    report["off_topic_ids"] = [*off_topic, *sorted(dropped)]
    log(f"Scartate fuori tema: {len(report['off_topic_ids'])}")
    ads = [ad for ad in ads if ad["ad_id"] not in dropped]
    seen = [(ad, p) for ad, p in seen if ad["ad_id"] not in dropped]
    report["ads_excluded_marketplaces"] = sum(host_in(ad["landing_url"], GIANT_HOSTS) for ad in ads)
    report["excluded"] = [excluded_row(ad, "marketplace o grande catena", "venduto su un marketplace")
                          for ad in ads if host_in(ad["landing_url"], GIANT_HOSTS)]
    report["excluded"] += [excluded_row(ad, "già mostrato", f"nella ricerca \"{p['query']}\" del {p['date']}")
                           for ad, p in seen]
    report["advertisers_found"] = len(ranked)
    if source.counts_ready:  # altrimenti il totale si conosce solo dopo aver aperto la pagina del venditore
        single = [(c, cause) for c in ranked if (cause := single_ad_cause(*count_ads(c["ads"], False)))]
        report["excluded"] += [excluded_row(c["sample"], cause, "pagina con una sola inserzione attiva trovata")
                               for c, cause in single]
        ranked = [c for c in ranked if not single_ad_cause(*count_ads(c["ads"], False))]
        log(f"Escluse {len(single)} pagine con una sola inserzione.")
    candidates = ranked[:cfg["max_candidates"]]
    report["excluded"] += [excluded_row(c["sample"], "non valutato", f"oltre i primi {len(candidates)} candidati")
                           for c in ranked[len(candidates):]]
    log(f"In tema {len(ads)} inserzioni su {report['ads_scanned']}, di {report['advertisers_found']} inserzionisti. Candidati grezzi: {len(candidates)}.")

    def save(record: dict) -> None:
        write_atomic(output_dir / "candidates" / record["run_id"] / record["id"] / "meta.json", to_json(record))

    # Le schede si fotografano subito, finché la pagina dei risultati è aperta.
    for candidate in candidates:
        record = new_record(candidate, cfg, today, report)
        record["previous_products"] = same_seller(record, history)
        folder = output_dir / "candidates" / record["run_id"] / record["id"]
        prepare_folder(folder)
        report["candidates"].append(record)
        save(record)
        if source.capture_card(record["id"], folder / "ad_card.png"):
            record["files"]["ad_card"] = "ad_card.png"
            save(record)
    if blocked:
        raise blocked

    for number, (candidate, record) in enumerate(zip(candidates, report["candidates"]), 1):
        folder = output_dir / "candidates" / record["run_id"] / record["id"]
        page_id = candidate["sample"]["page_id"]
        source.position = (number, len(candidates))
        log(f"  candidato {number}/{len(candidates)}: {record['page_name']}")
        if page_id:
            seen = source.advertiser(build_advertiser_url(cfg, page_id))
            record.update(age_fields([*candidate["ads"], *seen], bool(seen), cfg, today))
            same = next((ad for ad in seen if ad["ad_id"] == record["id"] and ad["landing_url"]), None)
            if same and product_site_url(record["ad_landing_url"]) == "N/D":
                record.update(ad_landing_url=same["landing_url"], landing_url=same["landing_url"],
                              link_issue=same["link_issue"])
            if not record["files"]["ad_card"] and source.capture_card(record["id"], folder / "ad_card.png"):
                record["files"]["ad_card"] = "ad_card.png"
            save(record)
        url = record["ad_landing_url"]
        if url and is_public_url(url) and not host_in(url, SOCIAL_HOSTS):
            single = single_ad_cause(record["active_ads_found"], record["active_ads_verified"])
            if record["age_ok"] and not single:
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
    if type(data.get("already_shown", False)) is not bool:
        raise ConfigError(f"{path}: 'already_shown' deve essere true o false")
    if not isinstance(data.get("product_name", ""), str):
        raise ConfigError(f"{path}: 'product_name' deve essere un testo")
    reason = data.get("reason_keep_or_drop")
    if not isinstance(reason, str) or not reason.strip():
        raise ConfigError(f"{path}: 'reason_keep_or_drop' non può essere vuoto")
    return data


def drop_cause(record: dict, verdict: dict, filters: dict) -> str | None:
    if verdict.get("already_shown"):
        return "già mostrato o doppione"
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
    return single_ad_cause(record["active_ads_found"], record.get("active_ads_verified", False))


def finalize(raw_path: Path) -> int:
    raw = read_json(raw_path)
    if raw.get("kind") != "raccolta_grezza":
        raise ConfigError(f"{raw_path} non è una raccolta grezza (serve il file che finisce con -raw.json)")
    if raw["status"] == "in_corso":
        raise ConfigError("la raccolta non è terminata")
    if raw["status"] in ("da_leggere", "dettagli_da_leggere"):
        raise ConfigError("screenshot non ancora trascritti: completa --ad-details e --import-ads")

    verdicts, problems = {}, []
    for record in raw["candidates"]:
        folder = candidate_folder(raw_path.parent, record)
        try:
            if read_json(folder / "meta.json").get("run_id") != raw["run_id"]:
                raise ConfigError(f"{folder}: sovrascritta da una ricerca più recente, ripeti la ricerca")
            verdict = verdicts[record["id"]] = read_classification(folder / "classification.json")
            if record.get("previous_products") and "already_shown" not in verdict:
                raise ConfigError(f"{folder}: manca 'already_shown', confronta con 'previous_products' in meta.json")
        except ConfigError as exc:
            problems.append(str(exc))
    if problems:
        raise ConfigError("classificazione incompleta:\n  - " + "\n  - ".join(problems))

    progress = Progress(progress_path(raw_path.parent, raw["run_id"]))
    progress.state["screenshots_count"] = len(raw.get("screenshots", []))
    progress.resume(7, "selezione")
    progress.update(f"filtro e ordino {len(verdicts)} candidati")
    filters, dropped, kept, discarded = raw["filters"], {}, [], []
    for record in raw["candidates"]:
        verdict = verdicts[record["id"]]
        cause = drop_cause(record, verdict, filters)
        if cause:
            dropped[cause] = dropped.get(cause, 0) + 1
            discarded.append(discarded_row(record, verdict, cause))
        else:
            kept.append((record, verdict))
    kept.sort(key=lambda item: (item[1]["keyword_relevance"], item[0]["days_active"]), reverse=True)
    best = kept[:filters["target_ads"]]
    discarded = [discarded_row(record, verdict, f"idoneo, ma oltre i primi {len(best)}")
                 for record, verdict in kept[len(best):]] + discarded + raw.get("excluded", [])

    progress.update("scrivo JSON e Markdown", 8, "report")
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
        "discarded": discarded,
    })
    for item in report["products"] + report["discarded"]:
        item.update(site_fields(item))
        item.pop("link_issue", None)
    report["related_terms"] = raw.get("related_terms", [])
    report["off_topic_excluded"] = len(raw.get("off_topic_ids", []))
    report["single_ad_pages_excluded"] = sum(d["cause"].startswith("una sola inserzione") for d in discarded)
    folder = raw_path.parent
    name = free_name(lambda n: any((folder / f"{n}{ext}").exists() for ext in (".json", ".md")), raw["run_id"])
    json_path, md_path = folder / f"{name}.json", folder / f"{name}.md"
    report["files"] = {"markdown": str(md_path), "json": str(json_path)}
    write_atomic(json_path, to_json(report))
    write_atomic(md_path, render_markdown(report))

    progress.update(f"{len(best)} prodotti idonei, {len(discarded)} scartati", done=1, status=report["status"])
    print(f"Stato: {report['status']}" + (" (DRY-RUN, dati fittizi)" if report["dry_run"] else ""))
    print(f"Prodotti: {len(best)}/{filters['target_ads']} (validi: {len(kept)}, classificati: {len(verdicts)})")
    for p in report["products"]:
        print(f"  {p['rank']}. [{p['product_type']}] {p['product_name']} | {p['advertiser']} | "
              f"coerenza {p['keyword_relevance']} | {p['days_active']} giorni")
    print(f"Scartati: {len(discarded)} (motivi e link nel report), "
          f"di cui {report['single_ad_pages_excluded']} pagine con una sola inserzione")
    print(f"Scartate fuori tema: {report['off_topic_excluded']} (non elencate)")
    print(f"JSON: {json_path}\nMarkdown: {md_path}")
    return EXIT_OK


def product_name(record: dict, verdict: dict) -> str:
    return " ".join((verdict.get("product_name") or record["title"]).split()) or f"Prodotto di {record['page_name']}"


def discarded_row(record: dict, verdict: dict, cause: str) -> dict:
    return {"product_name": product_name(record, verdict), "advertiser": record["page_name"],
            "ad_library_url": record["ad_library_url"], "landing_url": record["landing_url"],
            "link_issue": record.get("link_issue"), "cause": cause,
            "reason": " ".join(verdict["reason_keep_or_drop"].split())}


def build_product(rank: int, record: dict, verdict: dict, output_dir: Path, filters: dict) -> dict:
    folder = candidate_folder(output_dir, record)
    landing_text = ""
    if record["files"]["landing_text"]:
        landing_text = (folder / record["files"]["landing_text"]).read_text(encoding="utf-8")
    product = {
        "rank": rank,
        "product_type": verdict["product_type"],
        "product_name": product_name(record, verdict),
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
        "active_ads_verified": record.get("active_ads_verified", False),
        "verification_scope": record["verification_scope"],
        "landing_url": record["landing_url"],
        "link_issue": record.get("link_issue"),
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
        ("Demo Singola", "{q} Solo", "example.com/singola", 30, None, (90, True, "physical", True, "Offerta valida, ma una sola inserzione")),
        ("Demo Marketplace", "{q} Listing", "www.amazon.com/dp/demo", 60, 60, None),
    )

    counts_ready = False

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
        return self._load([self._raw(index, days, i) for i, days in enumerate(sample[3:5]) if days])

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
            write_atomic(output_dir / "candidates" / record["run_id"] / record["id"] / "classification.json",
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

    counts_ready = False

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


# ------------------------------------------------------------------- avanzamento

def step_row(step: int, percent: int, seconds: float, detail: str = "") -> str:
    """Riga in stile gestore di pacchetti: [1/8] Apro la libreria  45% |█████░░░| 00m12s  14:03:27."""
    bar = "█" * (percent // 5) + "░" * (20 - percent // 5)
    row = f"[{step}/{TOTAL_STEPS}] {STEPS[step - 1]:<26}{percent:3d}% |{bar}| {int(seconds) // 60:02d}m{int(seconds) % 60:02d}s"
    return f"{row}  {datetime.now():%H:%M:%S}  {detail}".rstrip()


# Letto ogni secondo dal mod ad-library-progress, che disegna la barra fissa in Claude Code.
LIVE_PATH = Path.home() / ".local/share/ad-library-scout/progress.json"


class Progress:
    """Righe di avanzamento su stdout, progress.json aggiornato e heartbeat nelle attese lunghe."""

    def __init__(self, path: Path):
        self.path = path
        self.state = {"phase": "avvio", "step": 0, "total_steps": TOTAL_STEPS, "detail": "", "percent": 0,
                      "step_percent": 0, "screenshots_count": 0, "updated_at": "", "status": "in_corso",
                      "started": time.time(), "completed": [], "run_started": time.time(),
                      "changed": time.time(), "step_unit": 1.0}
        self.lock = threading.Lock()
        self.stop = threading.Event()
        self.last = time.monotonic()

    def resume(self, step: int, phase: str) -> None:
        """Continua una ricerca già iniziata: il passo prima di `step` lo ha appena svolto Claude."""
        try:
            before = read_json(self.path)
            completed, ended = list(before["completed"]), datetime.fromisoformat(before["updated_at"]).timestamp()
        except (ConfigError, KeyError, ValueError, TypeError):
            completed, ended = [], time.time()
            before = {}
        self.state["run_started"] = before.get("run_started", self.state["run_started"])
        # Il passo 4 è diviso tra script e Claude: i due tempi si sommano.
        seconds = time.time() - ended + sum(row["seconds"] for row in completed if row["step"] == step - 1)
        completed = [row for row in completed if row["step"] < step - 1]
        completed.append({"step": step - 1, "seconds": seconds, "detail": ""})
        print(step_row(step - 1, 100, seconds), flush=True)
        self.state.update(completed=completed, step=step, phase=phase, started=time.time(),
                          changed=time.time())

    def __enter__(self):
        threading.Thread(target=self._beat, daemon=True).start()
        return self

    def __exit__(self, *_) -> None:
        self.stop.set()

    def _emit(self) -> None:
        state = self.state
        state["updated_at"] = datetime.now().astimezone().isoformat(timespec="seconds")
        state["percent"] = int(100 * (max(0, state["step"] - 1) + state["step_percent"] / 100) / TOTAL_STEPS)
        if state["step"]:
            print(step_row(state["step"], state["step_percent"], time.time() - state["started"], state["detail"]),
                  flush=True)
        try:
            write_atomic(self.path, to_json(state))
        except OSError as exc:
            log(f"Avviso: {self.path} non aggiornato: {exc}")
        live = {k: state[k] for k in ("run_started", "changed", "step", "step_percent", "step_unit", "detail", "status")}
        try:
            write_atomic(LIVE_PATH, to_json({**live, "run_id": self.path.parent.name, "updated": time.time()}))
        except OSError as exc:
            log(f"Avviso: {LIVE_PATH} non aggiornato: {exc}")

    def _beat(self) -> None:
        while not self.stop.wait(1):
            with self.lock:
                if time.monotonic() - self.last >= HEARTBEAT_SEC and not self.stop.is_set():
                    self.last = time.monotonic()
                    self._emit()

    def _close_step(self) -> None:
        state = self.state
        if state["step"] and all(row["step"] != state["step"] for row in state["completed"]):
            state["completed"].append({"step": state["step"], "seconds": time.time() - state["started"],
                                       "detail": state["detail"]})

    def update(self, detail: str, step: int | None = None, phase: str | None = None, done: float | None = None,
               parts: int = 1, **state) -> None:
        """`done` è la quota completata del passo corrente, da 0 a 1; `parts` in quante parti è diviso."""
        with self.lock:
            self.last = time.monotonic()
            if step is not None and step != self.state["step"]:
                self._close_step()
                self.state.update(step=step, phase=phase, started=time.time(), changed=time.time(), step_percent=0,
                                  step_unit=1.0)
            self.state.update(detail=detail, **state)
            if done is not None:
                self.state.update(step_percent=int(100 * done), step_unit=1 / parts, changed=time.time())
                if done >= 1:
                    self._close_step()
            self._emit()


def progress_path(output_dir: Path, run_id: str) -> Path:
    return output_dir / "screens" / run_id / "progress.json"


# ------------------------------------------------- browser, display virtuale, pacchetti

class SetupError(ConfigError):
    """Ambiente isolato non disponibile. `status` finisce nel JSON della raccolta."""

    def __init__(self, status: str, message: str):
        super().__init__(message)
        self.status = status


def find_browser(preferred: str) -> tuple[str, str, str] | None:
    """(nome, famiglia, percorso) del primo browser presente, partendo da quello preferito."""
    folders = os.pathsep.join(BROWSER_DIRS)
    options = sorted(BROWSERS, key=lambda b: preferred != b[0] and preferred not in b[2])
    if not any(preferred == b[0] or preferred in b[2] for b in BROWSERS):  # comando o percorso personalizzato
        family = "firefox" if "firefox" in Path(preferred).name else "chromium"
        options.insert(0, (re.sub(r"\W+", "-", Path(preferred).name), family, (preferred,)))
    for name, family, commands in options:
        for command in commands:
            path = shutil.which(command) or shutil.which(command, path=folders)
            if path:
                return name, family, path
    return None


def detect_session() -> str:
    declared = os.environ.get("XDG_SESSION_TYPE", "").lower()
    if declared in ("wayland", "x11"):
        return declared
    return "wayland" if os.environ.get("WAYLAND_DISPLAY") else "x11"


def plan_environment(cfg: dict, visual: bool, session: str | None = None) -> dict:
    """Cosa c'è e cosa manca per il server grafico indicato. Non modifica nulla."""
    session = session or detect_session()
    if session == "wayland":
        display, shots, scroll = "cage", ("grim",), "wtype"
    else:
        display, shots, scroll = "Xephyr" if visual else "Xvfb", ("scrot", "maim", "import"), "xdotool"
    found = [tool for tool in shots if shutil.which(tool)]
    browser = find_browser(cfg["preferred_browser"])
    missing = [tool for tool in (display, scroll) if not shutil.which(tool)]
    missing += [] if found else [shots[0]]
    missing += [] if browser else ["firefox"]
    manager = next((m for m in INSTALL_COMMANDS if shutil.which(m)), None)
    return {
        "session": session, "visual": visual, "display": display, "shots": found, "scroll": scroll,
        "browser": browser, "missing": missing, "manager": manager,
        "packages": [package_name(tool, manager) for tool in missing],
    }


def package_name(tool: str, manager: str | None) -> str:
    if tool == "firefox" and manager == "apt-get":
        try:  # Debian ha solo firefox-esr
            release = Path("/etc/os-release").read_text(encoding="utf-8")
        except OSError:
            release = ""
        return "firefox-esr" if re.search(r'^ID="?debian"?$', release, re.M) else "firefox"
    return PACKAGES.get(tool, {}).get(manager, tool)


def install_reason(plan: dict) -> str:
    mode = "visibile" if plan["visual"] else "invisibile"
    return (f"ad-library-scout richiede i privilegi di amministratore per installare {', '.join(plan['packages'])} "
            f"necessari a eseguire il browser nel display virtuale ({mode}), catturare screenshot e scorrere "
            f"Meta Ad Library su {plan['session']}.")


def confirm_install(reason: str) -> bool:
    """Spiega il motivo prima della richiesta di password. Senza finestre di dialogo basta pkexec."""
    title = "ad-library-scout"
    if shutil.which("zenity"):
        command = ["zenity", "--question", "--no-markup", "--width=480", f"--title={title}", f"--text={reason}"]
    elif shutil.which("kdialog"):
        command = ["kdialog", "--title", title, "--yesno", reason]
    else:
        return True
    return subprocess.run(command, stdin=subprocess.DEVNULL, capture_output=True).returncode == 0


def ensure_environment(cfg: dict, visual: bool, progress: Progress) -> dict:
    """Rileva i componenti e installa in un colpo solo quelli mancanti."""
    if not sys.platform.startswith("linux"):
        raise SetupError("unsupported_platform", "il display virtuale richiede Linux: imposta 'browser_mode': "
                                                 "'playwright'")
    plan = plan_environment(cfg, visual)
    if visual and not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
        raise SetupError("no_graphical_session", "--visual true richiede una sessione grafica aperta")
    if not plan["missing"]:
        return plan
    wanted = ", ".join(plan["packages"])
    if not cfg["auto_install_deps"]:
        raise SetupError("dependencies_missing", f"mancano: {wanted} ('auto_install_deps' è false)")
    if not plan["manager"]:
        raise SetupError("package_manager_unavailable", f"installa a mano: {wanted}")
    pkexec = shutil.which("pkexec")
    if not pkexec:
        raise SetupError("pkexec_unavailable", f"pkexec non trovato. Installa a mano: {wanted}")
    reason = install_reason(plan)
    progress.update(reason)
    if not confirm_install(reason):
        raise SetupError("auth_cancelled", f"installazione annullata. Mancano: {wanted}")
    progress.update(f"In attesa di autorizzazione e installazione: {wanted}")
    # Senza l'agente testuale: la password si chiede solo nella finestra di sistema.
    done = subprocess.run([pkexec, "--disable-internal-agent", shutil.which(plan["manager"]),
                           *INSTALL_COMMANDS[plan["manager"]], *plan["packages"]],
                          stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                          text=True, errors="replace")
    if done.returncode == 126:
        raise SetupError("auth_cancelled", f"autorizzazione annullata. Mancano: {wanted}")
    if done.returncode == 127:
        raise SetupError("pkexec_unavailable", f"autorizzazione non ottenuta da pkexec. Mancano: {wanted}")
    plan = plan_environment(cfg, visual)
    if not plan["missing"]:
        progress.update(f"Installati: {wanted}")
        return plan
    if plan["session"] == "wayland" and plan["display"] in plan["missing"]:
        raise SetupError("virtual_display_unsupported_on_wayland", "cage non è disponibile: impossibile isolare "
                                                                   "un display su Wayland")
    detail = (done.stdout.strip().splitlines() or ["nessun dettaglio"])[-1]
    raise SetupError("install_failed", f"mancano ancora {', '.join(plan['packages'])}: {detail}")


def print_plan(cfg: dict, visual: bool, progress_file: Path) -> None:
    """Controllo simulato: nessuna finestra, nessuna installazione, nessuna pagina aperta."""
    plan = plan_environment(cfg, visual)
    wanted, browser = cfg["preferred_browser"], plan["browser"]
    if not browser:
        fallback = "nessun browser presente: verrebbe installato firefox"
    else:
        matches = wanted == browser[0] or wanted == browser[2] or wanted == Path(browser[2]).name
        fallback = "non necessario" if matches else f"attivo, '{wanted}' non trovato: uso {browser[0]}"
    print(f"Modalità: {'visual (visibile, sola anteprima)' if visual else 'hidden (invisibile)'}")
    print(f"Browser: {f'{browser[0]} ({browser[2]})' if browser else 'nessuno'}")
    print(f"Fallback browser: {fallback}")
    print(f"Server grafico: {plan['session']}")
    print(f"Display isolato previsto: {plan['display']} (numero libero scelto all'avvio)")
    print(f"Strumenti trovati: screenshot {', '.join(plan['shots']) or 'nessuno'}; "
          f"scroll {plan['scroll'] if plan['scroll'] not in plan['missing'] else 'nessuno'}")
    print(f"Installazione automatica: {'attiva' if cfg['auto_install_deps'] else 'disattivata'} "
          f"(gestore pacchetti: {plan['manager'] or 'non trovato'})")
    for session in ("x11", "wayland"):
        other = plan_environment(cfg, visual, session)
        current = ", in uso" if session == plan["session"] else ""
        print(f"Pacchetti da installare ({session}{current}): {', '.join(other['packages']) or 'nessuno'}")
        if other["packages"]:
            print(f"  Motivo pkexec: {install_reason(other)}")
    print(f"Avanzamento: {progress_file}", flush=True)


def stop_group(process) -> None:
    """Chiude un processo avviato da questo script e i suoi figli."""
    for sig in (signal.SIGTERM, signal.SIGKILL):
        deadline = time.monotonic() + 8
        try:
            os.killpg(process.pid, sig)
            while time.monotonic() < deadline:
                process.poll()
                os.killpg(process.pid, 0)
                time.sleep(0.1)
        except ProcessLookupError:
            return


class PreviewWindow:
    """Finestra X11 per l'anteprima che non può prendere il focus né ricevere clic.

    Con override_redirect il window manager non la gestisce; l'area di input vuota
    lascia passare i clic a ciò che sta sotto. Xephyr ci disegna dentro (-parent).
    """

    class Attributes(ctypes.Structure):  # XSetWindowAttributes
        _fields_ = [(name, kind) for kind, names in (
            (ctypes.c_ulong, "background_pixmap background_pixel border_pixmap border_pixel"),
            (ctypes.c_int, "bit_gravity win_gravity backing_store"),
            (ctypes.c_ulong, "backing_planes backing_pixel"), (ctypes.c_int, "save_under"),
            (ctypes.c_long, "event_mask do_not_propagate_mask"), (ctypes.c_int, "override_redirect"),
            (ctypes.c_ulong, "colormap cursor")) for name in names.split()]

    def __init__(self, width: int, height: int):
        self.x11, xext = ctypes.CDLL("libX11.so.6"), ctypes.CDLL("libXext.so.6")
        self.x11.XOpenDisplay.restype = ctypes.c_void_p
        self.x11.XDefaultRootWindow.restype = self.x11.XCreateSimpleWindow.restype = ctypes.c_ulong
        connection = self.x11.XOpenDisplay(None)
        if not connection:
            raise OSError("display dell'utente non raggiungibile")
        self.connection = ctypes.c_void_p(connection)
        screen = self.x11.XDefaultScreen(self.connection)
        area = (self.x11.XDisplayWidth(self.connection, screen), self.x11.XDisplayHeight(self.connection, screen), 0, 0)
        try:  # con più monitor, l'angolo in basso a destra di quello principale
            monitors = subprocess.run(["xrandr", "--query"], capture_output=True, text=True, timeout=5).stdout
            primary = re.search(r" primary (\d+)x(\d+)\+(\d+)\+(\d+)", monitors)
            area = tuple(map(int, primary.groups())) if primary else area
        except (OSError, subprocess.TimeoutExpired):
            pass
        x, y = area[2] + max(0, area[0] - width - 20), area[3] + max(0, area[1] - height - 20)
        root = ctypes.c_ulong(self.x11.XDefaultRootWindow(self.connection))
        self.id = self.x11.XCreateSimpleWindow(self.connection, root, x, y, width, height, 0,
                                               ctypes.c_ulong(0), ctypes.c_ulong(0))
        window, cw_override_redirect = ctypes.c_ulong(self.id), 1 << 9
        self.x11.XChangeWindowAttributes(self.connection, window, ctypes.c_ulong(cw_override_redirect),
                                         ctypes.byref(self.Attributes(override_redirect=1)))
        shape_input, shape_set = 2, 0
        xext.XShapeCombineRectangles(self.connection, window, shape_input, 0, 0, None, 0, shape_set, 0)
        self.x11.XStoreName(self.connection, window, b"ad-library-scout (anteprima)")
        self.x11.XMapRaised(self.connection, window)
        self.x11.XSync(self.connection, 0)

    def close(self) -> None:
        self.x11.XCloseDisplay(self.connection)


class RealBrowserSource:
    """Browser normale, con profilo proprio, su un display virtuale.

    Niente Playwright né porte di debug: lo script non legge la pagina, la scorre e la
    fotografa soltanto. I dati li trascrive Claude. L'ambiente isolato è una copia passata
    ai sottoprocessi: os.environ e il display dell'utente non vengono mai toccati.
    """

    counts_ready = True

    def __init__(self, cfg: dict, visual: bool, progress: Progress):
        self.cfg = cfg
        self.visual = visual
        self.progress = progress
        self.plan: dict = {}
        self.env: dict = {}
        self.display = None
        self.browser = None
        self.preview: PreviewWindow | None = None
        self.size = VISUAL_SCREEN if visual else HIDDEN_SCREEN
        self.ads: list[dict] = []
        self.cards: dict[str, Path] = {}
        self.position = (0, 0)  # candidato corrente e totale, aggiornati da run_pipeline

    def __enter__(self):
        # Se il comando viene fermato, __exit__ deve comunque chiudere browser e display.
        signal.signal(signal.SIGTERM, signal.default_int_handler)
        first = self.progress.state["step"] == 0  # nella fase delle landing il passo è già impostato
        self.progress.update("preparo browser e schermo virtuale", *((1, "apertura") if first else ()))
        self.plan = ensure_environment(self.cfg, self.visual, self.progress)
        try:
            self._start_display()
        except BaseException:
            self.__exit__()
            raise
        return self

    def __exit__(self, *_) -> None:
        for process in (self.browser, self.display):
            if process:
                stop_group(process)
        if self.preview:
            self.preview.close()
        self.browser = self.display = self.preview = None

    @property
    def shots_wanted(self) -> int:
        return SEARCH_SHOTS if self.size == HIDDEN_SCREEN else SEARCH_SHOTS_SMALL

    @staticmethod
    def _spawn(command: list[str], env: dict, **options):
        return subprocess.Popen(command, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL, start_new_session=True, **options)

    def _run(self, *command: str) -> bool:
        try:
            return subprocess.run(command, env=self.env, stdin=subprocess.DEVNULL, capture_output=True,
                                  timeout=30).returncode == 0
        except (OSError, subprocess.TimeoutExpired):
            return False

    def _start_display(self) -> None:
        wayland = self.plan["session"] == "wayland"
        read_end, write_end = os.pipe()
        host_env = dict(os.environ)
        if wayland:
            self.size = CAGE_SCREEN
            if self.visual:
                host_env["WLR_BACKENDS"] = "wayland" if os.environ.get("WAYLAND_DISPLAY") else "x11"
            else:
                host_env.update(WLR_BACKENDS="headless", WLR_LIBINPUT_NO_DEVICES="1", WLR_RENDERER="pixman")
            command = ["cage", "--", "sh", "-c",
                       f'echo "$WAYLAND_DISPLAY" > /dev/fd/{write_end}; exec sleep infinity']
        else:
            command = [self.plan["display"], "-displayfd", str(write_end), "-nolisten", "tcp"]
            screen = "{}x{}".format(*self.size)
            if self.visual:
                try:
                    self.preview = PreviewWindow(*self.size)
                except OSError as exc:
                    raise SetupError("virtual_display_failed", f"anteprima non disponibile: {exc}") from exc
                # -parent va prima di -screen, altrimenti Xephyr apre una finestra propria.
                command += ["-parent", str(self.preview.id), "-screen", screen, "-no-host-grab"]
            else:
                command += ["-screen", "0", f"{screen}x24"]
        with os.fdopen(read_end) as reader:
            try:
                self.display = self._spawn(command, host_env, pass_fds=(write_end,))
            finally:
                os.close(write_end)
            ready = select.select([reader], [], [], 20)[0]
            name = reader.readline().strip() if ready else ""
        if not wayland and name:
            name = f":{name}"
        real = os.environ.get("WAYLAND_DISPLAY" if wayland else "DISPLAY")
        if not name or name == real:
            status = "virtual_display_unsupported_on_wayland" if wayland else "virtual_display_failed"
            raise SetupError(status, f"{self.plan['display']} non ha avviato un display isolato")

        # Senza bus di sessione il browser non può parlare con quello dell'utente né con le sue notifiche.
        self.env = {k: v for k, v in os.environ.items() if k not in ("DISPLAY", "WAYLAND_DISPLAY", "XAUTHORITY")}
        self.env.update({
            "WAYLAND_DISPLAY" if wayland else "DISPLAY": name, "XDG_SESSION_TYPE": self.plan["session"],
            "GDK_BACKEND": self.plan["session"], "MOZ_ENABLE_WAYLAND": str(int(wayland)),
            "DBUS_SESSION_BUS_ADDRESS": "disabled:", "NO_AT_BRIDGE": "1",
        })
        self.progress.update(f"Display {name} pronto ({self.plan['display']})")

    def _pause(self) -> None:
        time.sleep(random.uniform(self.cfg["delay_min_sec"], self.cfg["delay_max_sec"]))

    def _browser_command(self, url: str) -> list[str]:
        name, family, path = self.plan["browser"]
        profile = PROFILES_DIR / f"{name}-profile"
        profile.mkdir(mode=0o700, parents=True, exist_ok=True)
        width, height = map(str, self.size)
        if family == "firefox":
            write_atomic(profile / "user.js", "".join(
                f"user_pref({json.dumps(key)}, {json.dumps(value)});\n" for key, value in FIREFOX_PREFS.items()))
            return [path, "--new-instance", "--profile", str(profile), "--width", width, "--height", height, url]
        state = profile / "Local State"
        if "brave-origin" in path and not state.exists():
            # Brave Origin: sceglie la versione gratuita per Linux, altrimenti il benvenuto blocca le pagine.
            write_atomic(state, to_json({"brave": {"origin": {"free_tier_accepted": True}}}))
        return [path, f"--user-data-dir={profile}", "--no-first-run", "--no-default-browser-check", "--mute-audio",
                "--password-store=basic",  # non aprire il portachiavi dell'utente
                "--lang=en-US", f"--ozone-platform={self.plan['session']}",
                "--window-position=0,0", f"--window-size={width},{height}", url]

    def _check_alive(self) -> None:
        if self.display.poll() is not None:
            raise SetupError("virtual_display_closed", "il display virtuale è stato chiuso")
        if self.browser.poll() is not None:
            raise SetupError("browser_closed", "il browser isolato si è chiuso: forse un'altra ricerca è in corso")

    def open(self, url: str) -> None:
        # Un browser per pagina: mai una seconda istanza che possa finire nel browser dell'utente.
        first = self.browser is None
        if self.browser:
            stop_group(self.browser)
        self.browser = self._spawn(self._browser_command(url), self.env)
        if first:
            self._pause()  # il primo avvio, con un profilo nuovo, è più lento
        self._pause()
        self._pause()
        self._check_alive()

    def shot(self, path: Path) -> bool:
        self._check_alive()
        path.unlink(missing_ok=True)
        options = {"scrot": ["-o"], "import": ["-window", "root"]}
        for tool in self.plan["shots"]:
            if self._run(tool, *options.get(tool, []), str(path)) and path.exists() and path.stat().st_size:
                return True
        return False

    def scroll(self) -> None:
        """Scorre di quasi una schermata, solo dentro il display virtuale."""
        self._check_alive()
        if self.plan["session"] == "wayland":
            # Le attese danno al compositor il tempo di riconoscere la tastiera virtuale.
            self._run("wtype", "-s", "300", "-k", "Next", "-s", "300")
            return
        width, height = self.size
        # Rotella e non tastiera: i tasti finirebbero nella barra degli indirizzi se ha il focus.
        self._run("xdotool", "mousemove", str(width // 2), str(height // 2))
        notches = max(1, int((height - 150) * 0.8 / WHEEL_PIXELS))
        self._run("xdotool", "click", "--repeat", str(notches), "--delay", "80", "5")

    def on_library(self) -> bool:
        """Dal titolo della finestra: dopo un blocco o una richiesta di login è diverso. Su Wayland non è leggibile."""
        return self.plan["session"] == "wayland" or self._run("xdotool", "search", "--name", LIBRARY_TITLE)

    def shot_when_ready(self, path: Path) -> None:
        """Ripete lo scatto finché la pagina è piena e non cambia più, altrimenti tiene l'ultimo."""
        wanted, before = self.size[0] * self.size[1] * LOADED_BYTES, 0
        for _ in range(LOAD_CHECKS):
            size = path.stat().st_size if self.shot(path) else 0
            if size > wanted and abs(size - before) < size * 0.02:
                return
            before = size
            time.sleep(3)

    def detail(self, url: str, first: Path, second: Path) -> bool:
        """Fotografa la pagina di un'inserzione, poi il fondo della scheda con il mouse sul pulsante.

        Non clicca: con il puntatore sopra, il browser mostra in basso l'indirizzo di destinazione.
        """
        self.open(url)
        if not self.on_library():
            self._pause()
        loaded = self.on_library()
        self.shot_when_ready(first)
        if loaded:
            self.scroll()
            self.scroll()
            time.sleep(1.5)
            if self.plan["session"] != "wayland":
                width, height = self.size
                self._run("xdotool", "mousemove", str(width // 2 + 187), str(height - 168))
                time.sleep(1)
            self.shot(second)
        return loaded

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
        number, total = self.position
        self.progress.update(f"{number}/{total} {urlsplit(url).hostname}", 5, "landing",
                             done=(number - 1) / total, parts=total)
        self.open(url)
        path = folder / "landing_top.png"
        if self.shot(path):
            record["files"]["landing_top"] = path.name
            record["landing_status"] = "screenshot"
        else:
            record["landing_status"] = "errore"

    def resolve(self, url: str) -> str:
        return url


def read_transcription(path: Path, screens: Path, filtered: bool = True) -> tuple[str | None, list[dict], dict[str, Path], list[str]]:
    """Legge le inserzioni in tema che Claude ha trascritto dagli screenshot e gli ID di quelle fuori tema."""
    data = read_json(path)
    blocked, rows = data.get("blocked"), data.get("ads")
    if blocked is not None and (not isinstance(blocked, str) or not blocked.strip()):
        raise ConfigError(f"{path}: 'blocked' deve essere null o il motivo del blocco")
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        raise ConfigError(f"{path}: 'ads' deve essere una lista di oggetti")
    off_topic = data.get("off_topic_ids", None if filtered and not blocked else [])
    if not isinstance(off_topic, list) or not all(re.fullmatch(r"\d+", str(i)) for i in off_topic):
        raise ConfigError(f"{path}: 'off_topic_ids' deve essere la lista dei Library ID fuori tema (vuota se non ce ne sono)")
    ads, cards, problems = [], {}, []
    for number, row in enumerate(rows, 1):
        ad = normalize_ad({
            "ad_archive_id": row.get("ad_id"),
            "page_name": row.get("page_name"),
            "start_date": row.get("start_date"),
            "publisher_platform": row.get("platforms"),
            "collation_count": row.get("same_creative_ads"),
            "snapshot": {"title": row.get("title"), "body": row.get("body"), "cta_text": row.get("cta"),
                         "link_url": full_url(_text(row.get("landing")))},
        })
        name = row.get("screenshot")
        if ad is None:
            problems.append(f"inserzione {number}: 'ad_id' (solo cifre) o 'start_date' (AAAA-MM-GG) non validi")
        elif not isinstance(name, str) or Path(name).name != name or not (screens / name).is_file():
            problems.append(f"inserzione {number}: 'screenshot' non trovato in {screens}")
        else:
            if ad["link_issue"] == "no_cta_in_dom":
                ad["link_issue"] = "ad_page_not_opened"  # finché non si apre la pagina dell'inserzione
            ad["on_topic"] = True
            ads.append(ad)
            cards[ad["ad_id"]] = screens / name
    off_topic = sorted({str(i) for i in off_topic})
    problems += [f"{i}: è sia in 'ads' sia in 'off_topic_ids'" for i in off_topic if i in cards]
    if problems:
        raise ConfigError(f"{path}:\n  - " + "\n  - ".join(problems))
    return blocked, ads, cards, off_topic


def merge_details(path: Path, wanted: list[str], ads: list[dict]) -> str | None:
    """Aggiunge alle inserzioni ciò che Claude ha letto nelle loro pagine. Restituisce l'eventuale blocco."""
    if not wanted:
        return None
    if not path.exists():
        raise ConfigError(f"manca {path}: leggi gli screenshot detail_*.png e scrivilo")
    data = read_json(path)
    blocked, rows = data.get("blocked"), data.get("ads")
    if blocked is not None and (not isinstance(blocked, str) or not blocked.strip()):
        raise ConfigError(f"{path}: 'blocked' deve essere null o il motivo del blocco")
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        raise ConfigError(f"{path}: 'ads' deve essere una lista di oggetti")
    found, problems = {str(row.get("ad_id")): row for row in rows}, []
    by_id = {ad["ad_id"]: ad for ad in ads}
    for ad_id in wanted:
        row, ad = found.get(ad_id), by_id.get(ad_id)
        if ad is None:
            continue  # ads.json corretto dopo il controllo
        if row is None:
            if not blocked:
                problems.append(f"{ad_id}: manca")
            continue
        total, issue = row.get("page_active_ads"), row.get("link_issue")
        link = _text(row.get("landing"))
        url, reason = pick_landing([{"link_url": full_url(link)}])
        if total is not None and (type(total) is not int or total < 0):
            problems.append(f"{ad_id}: 'page_active_ads' deve essere un numero intero o null")
        if not link and issue not in DETAIL_ISSUES:
            problems.append(f"{ad_id}: senza 'landing' serve 'link_issue', uno tra {', '.join(DETAIL_ISSUES)}")
        ad.update(checked=True, page_active_ads=total)
        if url:
            ad.update(landing_url=url, link_issue=reason)
        elif not ad["landing_url"]:
            ad["link_issue"] = issue or reason
    if problems:
        raise ConfigError(f"{path}:\n  - " + "\n  - ".join(problems))
    return blocked


# --------------------------------------------------------------------------- report

def md(text) -> str:
    """Testo di terzi su una riga, senza formattazione Markdown attiva."""
    return re.sub(r"([\\`*_\[\]<>|#])", r"\\\1", " ".join(str(text).split()))


def md_link(url: str) -> str:
    clean = re.sub(r"[<>\s]", "", url)
    return f"<{clean}>" if clean else "non rilevata"


def link_cells(item: dict) -> str:
    """Le due colonne finali delle tabelle: inserzione e sito del prodotto, mai mescolati."""
    site = item["product_site_url"]
    missing = "N/D" + (f" (`{item['product_site_issue']}`)" if item["product_site_issue"] else "")
    pairs = (("inserzione", item["ad_library_url"]), (urlsplit(site).hostname or "", site))
    return " | ".join(missing if url == "N/D" else f"[{label}](<{re.sub(r'[<>|]|[^!-~]', '', url)}>)"
                      for label, url in pairs)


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
        f"- Scartate fuori tema: {report['off_topic_excluded']}"
        + (f" (termini inerenti: {md(', '.join([report['query'], *report['related_terms']]))})"
           if report["related_terms"] else ""),
        f"- Pagine con una sola inserzione, escluse: {report['single_ad_pages_excluded']}",
        f"- [Apri la ricerca]({report['search_url']})",
        "",
    ]
    if not report["products"]:
        lines += ["Nessun prodotto ha superato i controlli.", ""]
    elif len(report["products"]) < f["target_ads"]:
        lines += [f"Trovati {len(report['products'])} prodotti su {f['target_ads']} richiesti.", ""]
    if report["products"]:
        lines += ["## Prodotti idonei", "", "| # | Prodotto | Venditore | Perché | Link Ad Library | Link Sito Prodotto |",
                  "|---|---|---|---|---|---|"]
        lines += [f"| {p['rank']} | {md(p['product_name'])} | {md(p['advertiser'])} | {md(p['reason'])} | "
                  f"{link_cells(p)} |" for p in report["products"]]
        lines.append("")
    lines += [f"**File salvati:** `{report['files']['markdown']}` e `{report['files']['json']}`", ""]
    lines += ["## Scartati", ""]
    if report["discarded"]:
        lines += ["| Prodotto | Venditore | Motivo | Link Ad Library | Link Sito Prodotto |", "|---|---|---|---|---|"]
        lines += [f"| {md(d['product_name'])} | {md(d['advertiser'])} | **{md(d['cause'])}**: {md(d['reason'])} | "
                  f"{link_cells(d)} |" for d in report["discarded"]]
    else:
        lines.append("Nessuno.")
    lines += ["", "# Schede dei prodotti idonei", ""]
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
            f"- Link Ad Library: {md_link(p['ad_library_url'])}",
            f"- Piattaforme: {md(', '.join(p['platforms']) or 'non rilevate')}",
            f"- Inserzione più vecchia dell'inserzionista: {p['oldest_ad_start_date']} ({p['days_active']} giorni "
            f"attivi, verifica: `{p['verification_scope']}`): {md_link(p['oldest_ad_url'])}",
            f"- Inserzioni attive del venditore: {p['active_ads_found']}"
            + ("" if p["active_ads_verified"] else " (solo quelle viste nella ricerca)"),
            "- Link Sito Prodotto: " + (f"N/D (`{p['product_site_issue']}`)" if p["product_site_issue"]
                                        else md_link(p["product_site_url"])),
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

def new_report(cfg: dict, query: str, today: date, dry_run: bool, related: list[str] = ()) -> dict:
    slug = re.sub(r"[^a-z0-9]+", "-", query.lower()).strip("-")[:50] or "ricerca"
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    output_dir = Path(cfg["output_dir"]).expanduser().resolve()
    run_id = free_name(lambda n: (output_dir / "screens" / n).exists() or any(output_dir.glob(f"{n}*.*")),
                       f"{stamp}-{slug}" + ("-dry-run" if dry_run else ""))
    return {
        "kind": "raccolta_grezza",
        "run_id": run_id,
        "query": query,
        "related_terms": list(related),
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


def check_only(cfg: dict, query: str, headless: bool, visual: bool) -> int:
    """Diagnosi senza raccolta. Solo con playwright fa una richiesta alla Ad Library."""
    report = new_report(cfg, query, date.today(), False)
    url, output_dir = report["search_url"], Path(cfg["output_dir"]).expanduser().resolve()
    print(f"URL: {url}")
    print(f"Output: {output_dir}")
    if cfg["browser_mode"] == "real_browser":
        print_plan(cfg, visual, progress_path(output_dir, report["run_id"]))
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


def open_search(cfg: dict, query: str, related: list[str], visual: bool) -> int:
    """real_browser, fase 1: apre la ricerca, la scorre e la fotografa."""
    report = new_report(cfg, query, date.today(), False, related)
    report.update(browser_mode="real_browser", visual=visual, screenshots=[])
    output_dir = Path(cfg["output_dir"]).expanduser().resolve()
    screens = output_dir / "screens" / report["run_id"]
    # Keyword già cercata: scorre un po' di più per trovare prodotti nuovi.
    repeated = {p["run_id"] for p in load_history(output_dir, report["run_id"]) if p["query"].lower() == query.lower()}
    extra = 5 * min(len(repeated), 2)
    log(f"URL: {report['search_url']}")

    def job(progress: Progress) -> None:
        with RealBrowserSource(cfg, visual, progress) as source:
            progress.update(f"con {source.plan['browser'][0]}")
            source.open(report["search_url"])
            total = source.shots_wanted + extra
            progress.update("puoi continuare a usare il PC", 2, "scroll", done=0, parts=total)
            for number in range(1, total + 1):
                name = f"shot_{number:02d}.png"
                if source.shot(screens / name):
                    report["screenshots"].append(name)
                    outcome = f"salvato {name}"
                else:
                    outcome = "screenshot non riuscito"
                progress.update(f"{number}/{total} {outcome}", done=number / total, parts=total,
                                screenshots_count=len(report["screenshots"]))
                if number < total:
                    source.scroll()
                    source._pause()
        if not report["screenshots"]:
            raise SetupError("screenshot_failed", "nessuno screenshot riuscito")
        report["status"] = "da_leggere"

    code, _ = collect(report, output_dir, job)
    print(f"Screenshot: {len(report['screenshots'])} in {screens}")
    if code == EXIT_OK:
        print(f"Prossimo passo: trascrivi solo le inserzioni in tema in {screens / 'ads.json'}, poi esegui --ad-details.")
    return code


def load_transcribed(raw_path: Path) -> tuple[dict, Path, str | None, list[dict], dict[str, Path]]:
    report = read_json(raw_path)
    if report.get("kind") != "raccolta_grezza" or report.get("browser_mode") != "real_browser":
        raise ConfigError(f"{raw_path} non è una raccolta fatta con browser_mode 'real_browser'")
    screens = raw_path.parent / "screens" / report["run_id"]
    # Le raccolte iniziate prima del filtro di pertinenza non hanno 'related_terms' né 'off_topic_ids'.
    blocked, ads, cards, report["off_topic_ids"] = read_transcription(screens / "ads.json", screens,
                                                                      "related_terms" in report)
    return report, screens, blocked, ads, cards


def ad_details(cfg: dict, raw_path: Path, visual: bool) -> int:
    """real_browser, fase 2: apre la pagina delle inserzioni promettenti per leggere sito e totale del venditore."""
    report, screens, blocked, ads, _ = load_transcribed(raw_path)
    if blocked:
        raise ConfigError("Meta ha bloccato la ricerca: non aprire altre pagine")
    today = date.today()
    log(f"In tema: {len(ads)} inserzioni. Scartate fuori tema: {len(report['off_topic_ids'])}")
    ranked, _ = select_ads(ads, report["query"], report.get("related_terms", []), today,
                           load_history(raw_path.parent, report["run_id"]))
    wanted = []
    for candidate in ranked[:cfg["max_candidates"]]:
        ad = candidate["sample"]
        site = product_site_url(ad["landing_url"])
        complete = site != "N/D" and len(urlsplit(site).path) > 1 and count_ads(candidate["ads"], False)[0] >= MIN_ACTIVE_ADS
        if age_fields(candidate["ads"], False, cfg, today)["age_ok"] and not complete:
            wanted.append(ad["ad_id"])
    report.update(status="in_corso", stop_reason=None, details=[], candidates=[])

    def job(progress: Progress) -> None:
        progress.resume(4, "dettagli")
        progress.update(f"{len(wanted)} inserzioni da aprire", done=0)
        if wanted:
            source = RealBrowserSource(cfg, visual, progress)
            source.size = VISUAL_SCREEN if visual else DETAIL_SCREEN
            with source:
                for number, ad_id in enumerate(wanted, 1):
                    progress.update(f"{number}/{len(wanted)} inserzione {ad_id}", done=(number - 1) / len(wanted),
                                    parts=len(wanted))
                    loaded = source.detail(ad_detail_url(cfg, ad_id), screens / f"detail_{ad_id}_1.png",
                                           screens / f"detail_{ad_id}_2.png")
                    report["details"].append(ad_id)
                    if not loaded:
                        log("STOP: la pagina non è quella della Ad Library. Non ne apro altre: controlla lo screenshot.")
                        break
        report["status"] = "dettagli_da_leggere"

    code, _ = collect(report, raw_path.parent, job)
    print(f"Pagine aperte: {len(report['details'])} su {len(wanted)}, in {screens}")
    if code == EXIT_OK:
        print(f"Prossimo passo: scrivi {screens / 'details.json'} (se le pagine aperte sono 0 non serve), "
              "poi esegui --import-ads.")
    return code


def import_ads(cfg: dict, raw_path: Path, visual: bool) -> int:
    """real_browser, fase 3: inserzioni trascritte -> candidati e screenshot delle landing."""
    report, screens, blocked, ads, cards = load_transcribed(raw_path)
    if not blocked and "details" not in report:
        raise ConfigError("esegui prima --ad-details con la stessa raccolta")
    detail_block = None if blocked else merge_details(screens / "details.json", report["details"], ads)
    report.update(status="in_corso", stop_reason=None, attempted_url=None, candidates=[])

    def job(progress: Progress) -> None:
        if blocked:
            error = BlockedError(blocked)
            error.url = report["search_url"]
            raise error
        progress.resume(5, "landing")
        progress.update(f"{len(ads)} inserzioni trascritte")
        with RealBrowserSource(cfg, visual, progress) as source:
            source.ads, source.cards = ads, cards
            run_pipeline(source, cfg, report["query"], date.today(), report, raw_path.parent)
        if detail_block:  # i candidati restano utilizzabili, ma i risultati sono parziali
            raise BlockedError(detail_block, "interrotto_blocco")

    return collect(report, raw_path.parent, job)[0]


def collect(report: dict, output_dir: Path, job) -> tuple[int, Path]:
    """Esegue la raccolta e salva sempre il file grezzo, anche se si interrompe."""
    with Progress(progress_path(output_dir, report["run_id"])) as progress:
        progress.state["screenshots_count"] = len(report.get("screenshots", []))
        code = run_job(report, job, progress)
        if code == EXIT_OK:
            progress.update(progress.state["detail"], done=1, status=report["status"])
        else:
            progress.update(f"{report['status']}: {report['stop_reason']}", status=report["status"])

    raw_path = output_dir / f"{report['run_id']}-raw.json"
    write_atomic(raw_path, to_json(report))
    print(f"Raccolta: {report['status']}, {len(report['candidates'])} candidati")
    print(f"Cartelle: {output_dir / 'candidates' / report['run_id']}\nRaccolta grezza: {raw_path}")
    if report["candidates"] and not report["dry_run"]:
        print("Prossimo passo: classifica ogni candidato, poi esegui --finalize con la raccolta grezza.")
    return code, raw_path


def run_job(report: dict, job, progress: Progress) -> int:
    code = EXIT_OK
    try:
        job(progress)
    except SetupError as exc:
        report.update(status=exc.status, stop_reason=str(exc))
        log(f"Errore: {exc}")
        code = EXIT_CONFIG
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
    return code


def execute(cfg: dict, query: str, related: list[str], dry_run: bool, headless: bool, visual: bool) -> int:
    today = date.today()
    report = new_report(cfg, query, today, dry_run, related)
    output_dir = Path(cfg["output_dir"]).expanduser().resolve()
    demo = DryRunSource(query, today) if dry_run else None
    log(f"URL: {report['search_url']}")
    if demo:
        print_plan(cfg, visual, progress_path(output_dir, report["run_id"]))

    def job(progress: Progress) -> None:
        if demo:
            progress.update("Raccolta simulata (dry-run)", 5, "landing")
            run_pipeline(demo, cfg, query, today, report, output_dir)
        else:
            progress.update("Raccolta automatica con Playwright", 5, "landing")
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
    parser.add_argument("--related", metavar="TERMINI",
                        help="con --query: equivalenti stretti della keyword, separati da virgole")
    parser.add_argument("--finalize", metavar="RACCOLTA",
                        help="crea il report finale da un file -raw.json già classificato")
    parser.add_argument("--ad-details", metavar="RACCOLTA",
                        help="real_browser: apre le pagine delle inserzioni trascritte per sito e numero di inserzioni")
    parser.add_argument("--import-ads", metavar="RACCOLTA",
                        help="real_browser: crea i candidati dalle inserzioni trascritte in ads.json")
    parser.add_argument("--config", help=f"config alternativa (predefinita: {DEFAULT_CONFIG})")
    parser.add_argument("--dry-run", action="store_true", help="prova la pipeline con dati fittizi, senza browser")
    parser.add_argument("--check-only", action="store_true",
                        help="controlla browser, display, strumenti e pacchetti mancanti, senza raccolta")
    parser.add_argument("--visual", "--virt", choices=("true", "false"), nargs="?", const="true", default="false",
                        help="true = mostra il display virtuale in una finestra di anteprima (predefinito: false)")
    parser.add_argument("--headless", action="store_true", help="browser senza finestra (automatico se manca il display)")
    parser.add_argument("--set-name", metavar="NOME", help="salva user_name nella config ed esce")
    args = parser.parse_args(argv)
    other = (args.set_name, args.finalize, args.import_ads, args.ad_details)
    if all(value is None for value in other) and not (args.query or "").strip():
        parser.error("serve --query (oppure --ad-details, --import-ads, --finalize o --set-name)")
    if args.check_only and (args.dry_run or any(value is not None for value in other)):
        parser.error("--check-only si usa solo con --query")

    if args.related is not None and not (args.query or "").strip():
        parser.error("--related si usa solo con --query")

    visual = args.visual == "true"
    related = [term.strip() for term in (args.related or "").split(",") if term.strip()]
    try:
        if args.set_name is not None:
            print(f"Nome salvato in {set_user_name(args.config, args.set_name)}")
            return EXIT_OK
        if args.finalize is not None:
            return finalize(Path(args.finalize).expanduser().resolve())
        cfg = load_config(resolve_config_path(args.config))
        if args.ad_details is not None:
            return ad_details(cfg, Path(args.ad_details).expanduser().resolve(), visual)
        if args.import_ads is not None:
            return import_ads(cfg, Path(args.import_ads).expanduser().resolve(), visual)
        no_display = sys.platform.startswith("linux") and not (
            os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))
        headless = args.headless or no_display
        if args.check_only:
            return check_only(cfg, args.query.strip(), headless, visual)
        if cfg["browser_mode"] == "real_browser" and not args.dry_run:
            return open_search(cfg, args.query.strip(), related, visual)
        return execute(cfg, args.query.strip(), related, args.dry_run, headless, visual)
    except ConfigError as exc:
        log(f"Errore: {exc}")
        return EXIT_CONFIG


if __name__ == "__main__":
    sys.exit(main())
