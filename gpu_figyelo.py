#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
RTX 5070 árfigyelő – magyar webshopok + Hardverapró.

Háttérben fut, magától nézi a boltokat, és értesít ha:
  - új RTX 5070 ajánlat jelenik meg (a maximális áron belül),
  - egy már ismert ajánlat ára csökken,
  - egy elfogyott termék újra kapható lesz.

Értesítés: Windows felugró ablak (kattintásra megnyitja a boltot), hang,
opcionálisan Discord webhook és ntfy.sh (telefonos push).

Használat:
  python gpu_figyelo.py            -> folyamatos figyelés
  python gpu_figyelo.py --once     -> egyszeri ellenőrzés
  python gpu_figyelo.py --test     -> boltonként kiírja mit talál (nem értesít, nem ment)
  python gpu_figyelo.py --notify-test -> próbaértesítés küldése
"""

import argparse
import base64
import csv
import json
import os
import random
import re
import shutil
import subprocess
import sys
import time
from datetime import datetime
from urllib.parse import quote, quote_plus, urljoin, urlsplit, urlunsplit, parse_qsl, urlencode

try:
    import requests
    from bs4 import BeautifulSoup
except ImportError:
    print("Hiányzó csomag. Telepítsd:  pip install requests beautifulsoup4")
    sys.exit(1)

if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(BASE_DIR, "config.json")
STATE_PATH = os.path.join(BASE_DIR, "allapot.json")
HISTORY_PATH = os.path.join(BASE_DIR, "artortenet.csv")

HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "hu-HU,hu;q=0.9,en;q=0.6",
}

PRICE_RE = re.compile(r"(\d{1,3}(?:[ \u00a0\u202f.]\d{3})+|\d{5,7})\s*(?:,-\s*)?(?:Ft|HUF)\b", re.I)
OUT_OF_STOCK_WORDS = [
    "elfogyott", "nincs készleten", "nincs raktáron", "nem elérhető", "nem rendelhető",
    "jelenleg nem kapható", "értesítést kérek", "értesítsen", "out of stock",
]
SANE_MIN, SANE_MAX = 100_000, 2_000_000  # ezen kívül biztos nem videokártya-ár


# ---------------------------------------------------------------- segédek

def now():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def log(msg):
    print(f"[{now()}] {msg}", flush=True)


def fmt_ft(n):
    return f"{n:,.0f}".replace(",", " ") + " Ft"


def load_json(path, default):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return default


def save_json(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def parse_price(text):
    """Szövegből forint árak listája (szűrve az értelmes tartományra)."""
    out = []
    for m in PRICE_RE.finditer(text or ""):
        n = int(re.sub(r"\D", "", m.group(1)))
        if SANE_MIN <= n <= SANE_MAX:
            out.append(n)
    return out


def to_number(v):
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return float(v)
    if isinstance(v, str):
        s = v.replace("\u00a0", "").replace(" ", "")
        s = re.sub(r"(Ft|HUF|,-)", "", s, flags=re.I)
        if re.fullmatch(r"\d+([.,]\d{1,2})?", s):
            return float(s.replace(",", "."))
        if re.fullmatch(r"\d{1,3}(\.\d{3})+", s):
            return float(s.replace(".", ""))
    if isinstance(v, dict):
        for k in ("value", "amount", "gross", "grossPrice", "price", "current"):
            if k in v:
                n = to_number(v[k])
                if n:
                    return n
    return None


def clean_url(url):
    p = urlsplit(url)
    q = [(k, v) for k, v in parse_qsl(p.query) if not k.lower().startswith(("utm_", "gclid", "fbclid"))]
    return urlunsplit((p.scheme, p.netloc, p.path, urlencode(q), ""))


# ---------------------------------------------------------------- szűrés

class Matcher:
    def __init__(self, cfg):
        self.model_re = re.compile(cfg.get("model_regex", r"rtx[\s\-]*5070"), re.I)
        self.exclude_re = [re.compile(p, re.I) for p in cfg.get("exclude_regex", [])]

    def ok(self, title):
        if not title or not self.model_re.search(title):
            return False
        return not any(r.search(title) for r in self.exclude_re)


# ---------------------------------------------------------------- kinyerés

def extract_from_json(soup, base_url, matcher):
    """Beágyazott JSON (JSON-LD, __NEXT_DATA__ stb.) bejárása termékekért."""
    items = []

    def walk(o, depth=0):
        if depth > 40:
            return
        if isinstance(o, dict):
            title = None
            for k in ("name", "title", "productName", "displayName"):
                if isinstance(o.get(k), str):
                    title = o[k]
                    break
            if title and matcher.ok(title):
                price = None
                for k in ("price", "lowPrice", "finalPrice", "grossPrice", "priceValue",
                          "salePrice", "actualPrice", "currentPrice", "priceGross"):
                    if k in o:
                        price = to_number(o[k])
                        if price:
                            break
                offers = o.get("offers")
                if not price and offers:
                    for off in (offers if isinstance(offers, list) else [offers]):
                        if isinstance(off, dict):
                            price = to_number(off.get("price")) or to_number(off.get("lowPrice"))
                            if price:
                                break
                url = None
                for k in ("url", "link", "href", "canonicalUrl", "productUrl"):
                    if isinstance(o.get(k), str) and o[k]:
                        url = urljoin(base_url, o[k])
                        break
                avail = json.dumps(o.get("availability", "") or (offers or ""), ensure_ascii=False).lower()
                in_stock = not ("outofstock" in avail or "soldout" in avail)
                if price and SANE_MIN <= price <= SANE_MAX:
                    items.append({"title": title.strip(), "price": int(price),
                                  "url": clean_url(url or base_url), "in_stock": in_stock})
            for v in o.values():
                walk(v, depth + 1)
        elif isinstance(o, list):
            for v in o:
                walk(v, depth + 1)

    for s in soup.find_all("script"):
        t = (s.get("type") or "").lower()
        if "json" not in t and s.get("id") != "__NEXT_DATA__":
            continue
        raw = s.string or s.get_text() or ""
        if "5070" not in raw:
            continue
        try:
            walk(json.loads(raw))
        except Exception:
            continue
    return items


def extract_from_html(soup, base_url, matcher):
    """Bolt-független heurisztika: '5070'-es termékhivatkozás + legközelebbi Ft ár."""
    items = []
    for a in soup.find_all("a", href=True):
        href = a["href"]
        if href.startswith(("javascript:", "#", "mailto:")):
            continue
        title = (a.get("title") or "").strip()
        text = a.get_text(" ", strip=True)
        if not matcher.ok(title):
            title = text if matcher.ok(text) else ""
            if not title:
                img = a.find("img", alt=True)
                title = img["alt"].strip() if img and matcher.ok(img["alt"]) else ""
        if not title:
            continue
        url = clean_url(urljoin(base_url, href))

        node, found = a, None
        for _ in range(8):
            node = node.parent
            if node is None or node.name in ("body", "html"):
                break
            # ha a konténerben már több különböző termék van, túl magasra mentünk
            links = set()
            for a2 in node.find_all("a", href=True):
                t2 = a2.get("title") or a2.get_text(" ", strip=True)
                if "5070" in t2:
                    links.add(clean_url(urljoin(base_url, a2["href"])))
                    if len(links) > 1:
                        break
            if len(links) > 1:
                break
            ctext = node.get_text(" ", strip=True)
            prices = parse_price(ctext)
            if prices:
                low = ctext.lower()
                found = {"title": title, "price": min(prices), "url": url,
                         "in_stock": not any(w in low for w in OUT_OF_STOCK_WORDS)}
                break
        if found:
            items.append(found)
    return items


def scrape_site(site, query, matcher, session):
    url = site["url"].replace("{q}", quote(query)).replace("{q+}", quote_plus(query))
    r = session.get(url, headers=HEADERS, timeout=25)
    if r.status_code != 200:
        raise RuntimeError(f"HTTP {r.status_code}")
    soup = BeautifulSoup(r.text, "html.parser")
    items = extract_from_json(soup, r.url, matcher) + extract_from_html(soup, r.url, matcher)

    # duplikátumok: URL szerint, a hosszabb címet és az alacsonyabb árat tartjuk
    by_url = {}
    for it in items:
        old = by_url.get(it["url"])
        if old is None:
            by_url[it["url"]] = it
        else:
            if len(it["title"]) > len(old["title"]):
                old["title"] = it["title"]
            old["price"] = min(old["price"], it["price"])
            old["in_stock"] = old["in_stock"] and it["in_stock"]
    for it in by_url.values():
        it["site"] = site["name"]
        it["used"] = bool(site.get("used"))
    return list(by_url.values())


# ---------------------------------------------------------------- értesítés

class Notifier:
    def __init__(self, cfg):
        self.cfg = cfg.get("notify", {})

    def send(self, title, body, url=None):
        log(f"🔔 {title} | {body}" + (f" | {url}" if url else ""))
        if self.cfg.get("windows_toast", True) and os.name == "nt":
            self._toast(title, body, url)
        if self.cfg.get("sound", True) and os.name == "nt":
            try:
                import winsound
                winsound.MessageBeep(winsound.MB_ICONEXCLAMATION)
            except Exception:
                pass
        if self.cfg.get("android", True) and shutil.which("termux-notification"):
            self._termux(title, body, url)
        if self.cfg.get("discord_webhook"):
            try:
                requests.post(self.cfg["discord_webhook"], timeout=15,
                              json={"content": f"**{title}**\n{body}" + (f"\n{url}" if url else "")})
            except Exception as e:
                log(f"Discord hiba: {e}")
        if self.cfg.get("ntfy_topic"):
            try:
                h = {"Tags": "rotating_light"}
                if url:
                    h["Click"] = url
                requests.post(f"https://ntfy.sh/{self.cfg['ntfy_topic']}", timeout=15,
                              data=f"{title}\n{body}".encode("utf-8"), headers=h)
            except Exception as e:
                log(f"ntfy hiba: {e}")

    @staticmethod
    def _termux(title, body, url):
        cmd = ["termux-notification", "--title", title, "--content", body,
               "--priority", "high", "--vibrate", "300,200,300", "--sound"]
        if url:
            cmd += ["--action", f"termux-open-url '{url}'"]
        try:
            subprocess.run(cmd, timeout=20, capture_output=True)
        except Exception as e:
            log(f"Android értesítés hiba: {e}")

    @staticmethod
    def _toast(title, body, url):
        def esc(s):
            return (s or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;").replace("'", "&apos;")
        launch = f' activationType="protocol" launch="{esc(url)}"' if url else ""
        xml = (f'<toast{launch} duration="long"><visual><binding template="ToastGeneric">'
               f'<text>{esc(title)}</text><text>{esc(body)}</text></binding></visual></toast>')
        ps = (
            "[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] | Out-Null;"
            "[Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime] | Out-Null;"
            "$x = New-Object Windows.Data.Xml.Dom.XmlDocument;"
            f"$x.LoadXml('{xml.replace(chr(39), chr(39) * 2)}');"
            "$t = [Windows.UI.Notifications.ToastNotification]::new($x);"
            "[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier("
            "'{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\\WindowsPowerShell\\v1.0\\powershell.exe').Show($t)"
        )
        enc = base64.b64encode(ps.encode("utf-16-le")).decode()
        try:
            subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-EncodedCommand", enc],
                           timeout=20, capture_output=True,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except Exception as e:
            log(f"Windows értesítés hiba: {e}")


# ---------------------------------------------------------------- fő logika

def append_history(rows):
    new = not os.path.exists(HISTORY_PATH)
    with open(HISTORY_PATH, "a", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f, delimiter=";")
        if new:
            w.writerow(["idő", "esemény", "bolt", "termék", "ár", "készleten", "link"])
        w.writerows(rows)


def max_price_for(item, cfg):
    site_cfg = next((s for s in cfg["sites"] if s["name"] == item["site"]), {})
    return site_cfg.get("max_price") or cfg.get("max_price") or SANE_MAX


def run_check(cfg, state, notifier, session, test=False):
    matcher = Matcher(cfg)
    all_items, errors = [], []
    sites = [s for s in cfg["sites"] if s.get("enabled", True)]
    for site in sites:
        got = []
        for q in cfg.get("queries", ["rtx 5070"]):
            try:
                got += scrape_site(site, q, matcher, session)
            except Exception as e:
                errors.append(f"{site['name']}: {e}")
            time.sleep(random.uniform(1.5, 4))
        # több keresőszó miatti duplikátumok
        uniq = {it["url"]: it for it in got}
        got = list(uniq.values())
        if test:
            print(f"\n=== {site['name']} – {len(got)} találat ===")
            for it in sorted(got, key=lambda x: x["price"]):
                print(f"  {fmt_ft(it['price']):>12}  {'✔' if it['in_stock'] else '✖ nincs készleten'}  {it['title'][:80]}")
                print(f"               {it['url']}")
        all_items += got

    if test:
        if errors:
            print("\nHibák / letiltott oldalak:\n  " + "\n  ".join(errors))
        return

    first_run = not state.get("items")
    items_state = state.setdefault("items", {})
    hist, alerts = [], []
    ts = now()

    for it in all_items:
        key = it["url"]
        old = items_state.get(key)
        limit = max_price_for(it, cfg)
        cheap_enough = it["price"] <= limit
        tag = " (használt)" if it["used"] else ""

        if old is None:
            hist.append([ts, "új", it["site"], it["title"], it["price"], it["in_stock"], key])
            if not first_run and it["in_stock"] and cheap_enough:
                alerts.append((it["price"], f"ÚJ RTX 5070 – {it['site']}{tag}",
                               f"{it['title']}\n{fmt_ft(it['price'])}", key))
        else:
            drop = old["price"] - it["price"]
            if drop > 0 and drop >= old["price"] * cfg.get("min_drop_percent", 1) / 100:
                hist.append([ts, "áresés", it["site"], it["title"], it["price"], it["in_stock"], key])
                if it["in_stock"] and cheap_enough:
                    alerts.append((it["price"], f"ÁRESÉS – {it['site']}{tag}",
                                   f"{it['title']}\n{fmt_ft(old['price'])} → {fmt_ft(it['price'])} (-{fmt_ft(drop)})", key))
            elif drop < 0:
                hist.append([ts, "áremelés", it["site"], it["title"], it["price"], it["in_stock"], key])
            if it["in_stock"] and not old.get("in_stock", True):
                hist.append([ts, "újra kapható", it["site"], it["title"], it["price"], True, key])
                if cheap_enough:
                    alerts.append((it["price"], f"ÚJRA KAPHATÓ – {it['site']}{tag}",
                                   f"{it['title']}\n{fmt_ft(it['price'])}", key))

        items_state[key] = {
            "title": it["title"], "site": it["site"], "price": it["price"], "in_stock": it["in_stock"],
            "used": it["used"], "first_seen": (old or {}).get("first_seen", ts), "last_seen": ts,
            "lowest": min(it["price"], (old or {}).get("lowest", it["price"])),
        }

    # legolcsóbbak elöl, egyszerre max 5 értesítés, a többi összesítve
    alerts.sort(key=lambda a: a[0])
    for _, title, body, url in alerts[:5]:
        notifier.send(title, body, url)
    if len(alerts) > 5:
        notifier.send("RTX 5070 figyelő", f"+{len(alerts) - 5} további változás – lásd artortenet.csv")

    if hist:
        append_history(hist)
    state["last_run"] = ts
    save_json(STATE_PATH, state)

    in_stock = [i for i in all_items if i["in_stock"] and not i["used"]]
    summary = f"{len(all_items)} ajánlat ({len(in_stock)} bolti, készleten)"
    if in_stock:
        c = min(in_stock, key=lambda x: x["price"])
        summary += f" | legolcsóbb bolti: {fmt_ft(c['price'])} – {c['site']} – {c['title'][:60]}"
    log(summary)
    if first_run:
        log("Első futás: alapállapot elmentve, mostantól csak a változásokról szól.")
    for e in errors:
        log(f"⚠ {e}")


def main():
    ap = argparse.ArgumentParser(description="RTX 5070 árfigyelő")
    ap.add_argument("--once", action="store_true", help="egyszeri ellenőrzés")
    ap.add_argument("--test", action="store_true", help="boltonkénti találatok kiírása, értesítés nélkül")
    ap.add_argument("--notify-test", action="store_true", help="próbaértesítés küldése")
    args = ap.parse_args()

    cfg = load_json(CONFIG_PATH, None)
    if cfg is None:
        print(f"Nincs config.json itt: {CONFIG_PATH}")
        sys.exit(1)
    # GitHubon a titkos beállításokból (Secrets) jön az ntfy név és a Discord webhook
    notify_cfg = cfg.setdefault("notify", {})
    if os.environ.get("NTFY_TOPIC"):
        notify_cfg["ntfy_topic"] = os.environ["NTFY_TOPIC"].strip()
    if os.environ.get("DISCORD_WEBHOOK"):
        notify_cfg["discord_webhook"] = os.environ["DISCORD_WEBHOOK"].strip()
    notifier = Notifier(cfg)
    session = requests.Session()

    if args.notify_test:
        notifier.send("RTX 5070 figyelő – teszt", "Ha ezt látod, működik az értesítés.", "https://ipon.hu")
        return
    if args.test:
        run_check(cfg, {}, notifier, session, test=True)
        return

    state = load_json(STATE_PATH, {})
    interval = max(3, float(cfg.get("interval_minutes", 10)))
    log(f"RTX 5070 figyelő indul – {interval:g} percenként, max ár: {fmt_ft(cfg.get('max_price', SANE_MAX))}")
    while True:
        try:
            run_check(cfg, state, notifier, session)
        except Exception as e:
            log(f"Váratlan hiba: {e}")
        if args.once:
            break
        time.sleep(interval * 60 * random.uniform(0.85, 1.15))


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        log("Leállítva.")
