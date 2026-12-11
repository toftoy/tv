"""Spill-prisvakt: henter Switch 2-spill (og populære Switch-spill, som også kjører på Switch 2)
fra Prisjakt.no, med aldersgrense, flerspiller, prishistorikk og Metacritic-karakter.

Bruk:  python scraper/spill.py
Skriver data/spill/products.json og data/spill/history.json (+ data/spill/metacritic.json som hurtiglager).
"""
import datetime as dt
import json
import os
import re
import sys
import time
import unicodedata
import urllib.parse
import urllib.request

sys.path.insert(0, os.path.dirname(__file__))
import prisjakt  # noqa: E402
import bf_model  # noqa: E402  (feilpris-filter)

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA = os.path.join(ROOT, "data", "spill")
NOW = dt.datetime.now(dt.timezone.utc)
TODAY = NOW.date().isoformat()
CFG = json.load(open(os.path.join(ROOT, "spill_config.json"), encoding="utf-8"))
NOTES = CFG.get("notes", {})

# Kategorier: (slug, plattform, maks antall sider à 44 spill, sortert etter popularitet)
CATS = [("nintendo-switch-2-spill", "Switch 2", 99), ("nintendo-switch-spill", "Switch", CFG.get("switch1_pages", 5))]
MAIN_SHOPS = {v: k for k, v in CFG["shops"].items()}  # Prisjakt-butikk-ID -> navn


def load(name, default):
    p = os.path.join(DATA, name)
    return json.load(open(p, encoding="utf-8")) if os.path.exists(p) else default


def save(name, obj):
    with open(os.path.join(DATA, name), "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, separators=(",", ":"))


def parse_dt(s):
    return dt.datetime.fromisoformat(s.replace("Z", "+00:00"))


# ---------- Prisjakt-kategorien ----------
def category(slug, platform, max_pages):
    rows, offset, page = [], 0, 0
    while page < max_pages:
        html = prisjakt.fetch(f"/c/{slug}" + (f"?offset={offset}" if offset else ""))
        d = prisjakt.js_state(html, "__REACT_QUERY_STATE__")
        slices = d["queries"][0]["state"]["data"]["productCollection"]["slices"]
        n, pages = 0, None
        for s in slices:
            if s["__typename"] == "HeaderBlockSlice":
                pages = s["pagination"]["pages"]
            if s["__typename"] != "ProductsSlice":
                continue
            for p in s["products"]:
                n += 1
                pr = {x["id"]: x for x in p["properties"]["nodes"]}
                g = lambda k, f="pretty": (pr.get(k) or {}).get(f)  # noqa: E731
                rows.append(dict(
                    id=p["id"], name=p["name"], platform=platform, stock=p["stockStatus"],
                    age=g("1033", "number"), genre=g("1022", "values") or [], series=g("113308", "pretty"),
                    local_mp=g("9121", "boolean"), online_mp=g("1032", "boolean"), year=g("197", "value"),
                    publisher=g("8941", "value"), img=(p.get("media") or {}).get("first"),
                    price=p["priceSummary"].get("regular"), offers=p["priceSummary"].get("count") or 0,
                    user_rating=(p.get("userReviewSummary") or {}).get("rating"),
                    user_count=(p.get("userReviewSummary") or {}).get("count"),
                    rank=len(rows) + 1,
                ))
        page += 1
        offset += 44
        if n == 0 or (pages and page >= pages):
            break
    return rows


# ---------- Produktside: butikkpriser ----------
_REF = re.compile(r"^\$[0-9a-z]+:.*?offerRows:(\d+)((?::[^:]+)*)$")


def _d(x):
    """Prisjakt (React Server Components) kan sende "$undefined" eller henvisninger i stedet for objekter."""
    return x if isinstance(x, dict) else {}


def _resolve_refs(r, rows):
    """Bytter ut henvisninger som "$90:props:children:0:props:offerRows:9:shop" med verdien de peker på
    (samme butikk/pris som står fullt ut i en tidligere rad). Ukjente henvisninger blir None."""
    if not isinstance(r, dict):
        return r
    out = {}
    for k, v in r.items():
        if isinstance(v, str) and v.startswith("$"):
            m = _REF.match(v)
            v = None
            if m and int(m.group(1)) < len(rows):
                v = rows[int(m.group(1))]
                for part in m.group(2).split(":")[1:]:
                    v = v.get(part) if isinstance(v, dict) else None
                if isinstance(v, str) and v.startswith("$"):
                    v = None
        out[k] = v
    return out


def shop_link(name, r, pid, title):
    """Lenke som faktisk virker fra en vanlig nettleser (Prisjakts /go-to-shop-videresending gjør ikke det).
    Testet 29.11.2026: Elkjøp og Obs har direkte produktlenker via varenummer, Power og NetOnNet har
    søkesider. Butikker vi ikke kan sjekke (Cloudflare o.l.) får lenke til spillets side på Prisjakt."""
    sku = str(r.get("shopOfferId") or "")
    q = urllib.parse.quote(re.split(r"\s+\+\s+", base_title(title))[0])
    if name == "Elkjøp" and sku.isdigit():
        return f"https://www.elkjop.no/product/{sku}/{sku}", "direct"
    if name == "Obs" and sku.isdigit():
        return f"https://www.obs.no/p/{sku}", "direct"
    if name == "Power":
        return f"https://www.power.no/search/?q={q}", "search"
    if name == "NetOnNet":
        return f"https://www.netonnet.no/search?query={q}", "search"
    return f"https://www.prisjakt.no/product.php?p={pid}", "prisjakt"


def offers(pid, game_name):
    html = prisjakt.fetch(f"/product.php?p={pid}")
    t = prisjakt.flight(html)
    rows = prisjakt.find_obj(t, "offerRows")
    rows = rows[0] if rows and isinstance(rows[0], list) else []
    ph = prisjakt.find_obj(t, "priceHistory")
    ph = ph[0] if ph and isinstance(ph[0], dict) else {}
    hist = [[x["date"], x["price"] / 100, x["shopName"]] for x in ph.get("historyItems", [])]
    rows = [_resolve_refs(r, rows) for r in rows]
    shops, best, best_any = {}, None, None
    for r in rows:
        if not isinstance(r, dict) or r.get("condition") not in (None, "New"):
            continue
        p = _d(r.get("price")).get("amount")
        if p is None:
            continue
        name = MAIN_SHOPS.get(r.get("shopId")) or _d(r.get("shop")).get("name") or str(r.get("shopId"))
        op = r.get("originalPrice")
        op = op.get("amount") if isinstance(op, dict) else None
        o = dict(price=p, before=op if op and op > p else None, shop=name,
                 member=r.get("priceType") == "MemberPrice", stock=r.get("stockStatus"),
                 title=r.get("name"), sku=r.get("shopOfferId"))
        o["url"], o["link"] = shop_link(name, r, pid, game_name)
        if r.get("shopId") in MAIN_SHOPS and (name not in shops or p < shops[name]["price"]):
            shops[name] = o
        if best_any is None or p < best_any["price"]:
            best_any = o
        if o["stock"] == "InStock" and (best is None or p < best["price"]):
            best = o
    return dict(shops=shops, best=best or best_any, history=hist, n_offers=len(rows))


# ---------- Laveste pris i et tidsvindu (før i dag) ----------
def lowest(series, days):
    start = NOW - dt.timedelta(days=days)
    today0 = NOW.replace(hour=0, minute=0, second=0, microsecond=0) - dt.timedelta(hours=1)
    s = sorted(bf_model.clean([x for x in series if x[1]]), key=lambda x: x[0])  # fjerner feilpriser (< 30 % av median)
    s = [x for x in s if parse_dt(x[0]) < today0]
    before = [x for x in s if parse_dt(x[0]) < start]
    vals = ([before[-1]] if before else []) + [x for x in s if parse_dt(x[0]) >= start]
    if not vals:
        return None
    m = min(vals, key=lambda x: x[1])
    return {"price": m[1], "shop": m[2], "date": m[0][:10]}


# ---------- Metacritic ----------
def slugify(s):
    s = unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode().lower()
    s = s.replace("&", " ").replace("'", "").replace("’", "")
    return re.sub(r"[^a-z0-9]+", "-", s).strip("-")


def base_title(name):
    t = re.sub(r"\s*\((Switch 2|Switch)\)\s*$", "", name)
    return t.strip()


def mc_candidates(name, platform):
    t = base_title(name)
    over = CFG.get("metacritic_slugs", {}).get(t)
    if over:
        return [over]
    core = re.split(r"\s+\+\s+|\s+[–-]\s+(?:Nintendo Switch 2 Edition|Deluxe|Complete)", t)[0]
    out = []
    if platform == "Switch 2":
        out.append(slugify(core) + "-nintendo-switch-2-edition")
    out += [slugify(t), slugify(core)]
    return list(dict.fromkeys(out))


def mc_fetch(slug):
    url = f"https://www.metacritic.com/game/{slug}/"
    req = urllib.request.Request(url, headers={"User-Agent": prisjakt.UA})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            h = r.read().decode("utf-8", "replace")
    except Exception:
        return None
    for m in re.finditer(r'<script[^>]*type="application/ld\+json"[^>]*>(.*?)</script>', h, re.S):
        try:
            d = json.loads(m.group(1))
        except Exception:
            continue
        if isinstance(d, dict) and d.get("@type") == "VideoGame":
            ar = d.get("aggregateRating") or {}
            plats = d.get("gamePlatform") or []
            return dict(score=ar.get("ratingValue"), count=ar.get("reviewCount"), name=d.get("name"),
                        url=url, platforms=plats if isinstance(plats, list) else [plats])
    return None


def metacritic(cache, pid, name, platform):
    c = cache.get(str(pid))
    if c:  # karakter: sjekk på nytt etter 30 dager; ikke funnet: prøv igjen etter 7 dager
        age = (NOW - parse_dt(c["checked"] + "T00:00:00Z")).days
        if age < (30 if c.get("score") else 7):
            return c
    res = None
    for slug in mc_candidates(name, platform):
        time.sleep(1.0)
        r = mc_fetch(slug)
        if r and r.get("score") and any("Switch" in x for x in r.get("platforms") or []):
            res = r
            break
    c = dict(res or {}, checked=TODAY)
    cache[str(pid)] = c
    return c


def notes_for(name):
    t = base_title(name).lower()
    best = None
    for k, v in NOTES.items():
        if k.lower() in t and (best is None or len(k) > len(best[0])):
            best = (k, v)
    return best[1] if best else None


def main():
    os.makedirs(DATA, exist_ok=True)
    history = load("history.json", {})
    mc = load("metacritic.json", {})
    max_age = CFG.get("max_age", 12)
    cand = []
    for slug, plat, pages in CATS:
        rows = category(slug, plat, pages)
        print(f"{slug}: {len(rows)} spill", flush=True)
        cand += [r for r in rows if (r["age"] is None or r["age"] <= max_age) and r["offers"] > 0]
    skip = re.compile(CFG.get("skip_regex", r"$^"), re.I)
    cand = [r for r in cand if not skip.search(r["name"])]
    print(f"Kandidater (≤ {max_age} år): {len(cand)}", flush=True)

    out, fails = [], 0
    for i, r in enumerate(cand):
        try:
            d = offers(r["id"], r["name"])
        except Exception as e:
            print("FEIL", r["id"], e, flush=True)
            fails += 1
            if fails >= 25:
                print("Avbryter: for mange feil – lagrer ingenting.", flush=True)
                sys.exit(1)
            continue
        if i % 25 == 0:
            print(f"  {i}/{len(cand)}", flush=True)
        h = history.setdefault(str(r["id"]), {"market": [], "shops": {}})
        seen = {x[0] for x in h["market"]}
        new = list(d["history"])
        if not h.get("long"):
            try:
                new += [[x["date"], x["price"], x["shop"]] for x in prisjakt.price_history(r["id"])]
                h["long"] = TODAY
            except Exception as e:
                print("historikk feilet", r["id"], e, flush=True)
        for x in new:
            if x[0] not in seen:
                h["market"].append(x)
                seen.add(x[0])
        h["market"].sort(key=lambda x: x[0])
        for s, o in d["shops"].items():
            lst = h["shops"].setdefault(s, [])
            if not lst or lst[-1][1] != o["price"]:
                lst.append([NOW.strftime("%Y-%m-%dT%H:%MZ"), o["price"]])
        meta = metacritic(mc, r["id"], r["name"], r["platform"])
        ser = h["market"] + [[x[0], x[1], s] for s, l in h["shops"].items() for x in l]
        out.append(dict(
            r, title=base_title(r["name"]), url=f"https://www.prisjakt.no/product.php?p={r['id']}",
            shops=d["shops"], best=d["best"], n_offers=d["n_offers"],
            low30=lowest(ser, 30), low60=lowest(ser, 60), low90=lowest(ser, 90), low365=lowest(ser, 365),
            meta={k: meta.get(k) for k in ("score", "count", "url", "name")} if meta.get("score") else None,
            notes=notes_for(r["name"]),
        ))
    since = min((l[0][0][:10] for h in history.values() if isinstance(h, dict) for l in h.get("shops", {}).values() if l), default=TODAY)
    save("products.json", {"updated": NOW.isoformat(), "shop_history_since": since,
                          "shops": list(CFG["shops"]), "default_shops": CFG.get("default_shops", list(CFG["shops"])),
                          "campaigns": CFG.get("campaigns", []), "products": out})
    save("history.json", history)
    save("metacritic.json", mc)
    print(f"Ferdig: {len(out)} spill, {fails} feil", flush=True)
    try:
        alerts(out, history)
    except Exception:  # en feil i varslingen skal ikke stoppe lagring av prisene
        import traceback
        traceback.print_exc()


# ---------- Prisvarsler (GitHub-issue med etiketten «spillvarsel» → e-post) ----------
def typical(series, days=60):
    """Median av daglig laveste markedspris siste `days` dager (trinnvis serie)."""
    s = sorted(bf_model.clean([x for x in series if x[1]]), key=lambda x: x[0])
    if not s:
        return None
    vals, i, cur = [], 0, None
    for d in range(days, 0, -1):
        day = (NOW - dt.timedelta(days=d)).date().isoformat()
        while i < len(s) and s[i][0][:10] <= day:
            cur = s[i][1]
            i += 1
        if cur is not None:
            vals.append(cur)
    vals.sort()
    return vals[len(vals) // 2] if vals else None


def watched(p, a):
    """Spill som overvåkes: populære barnespill (etter Prisjakt-rangering og karakter) + egen ønskeliste."""
    t = p["title"].lower()
    for w in a.get("watch", []):
        if w["contains"].lower() in t and (not w.get("platform") or w["platform"] == p["platform"]):
            return w
    score = (p.get("meta") or {}).get("score")
    if p["rank"] <= a.get("top_rank", 60) and (score is None or score >= a.get("min_metacritic", 75)):
        return {}
    return None


def active_campaign(shop):
    """Kampanje (f.eks. DNB Supertilbud hos Power) som gjelder i dag, norsk tid."""
    today = NOW.astimezone(__import__("zoneinfo").ZoneInfo("Europe/Oslo")).date().isoformat()
    for c in CFG.get("campaigns", []):
        if c["shop"] == shop and c["from"] <= today <= c["to"]:
            return c
    return None


def effective(o):
    c = active_campaign(o["shop"])
    return round(o["price"] * (1 - c["discount"])) if c else o["price"]


def alerts(products, history):
    a = CFG.get("alerts", {})
    if not a.get("enabled", True):
        return
    first_run = not os.path.exists(os.path.join(DATA, "alert_state.json"))
    old = load("alert_state.json", {})
    state = dict(old)
    shops = a.get("shops") or CFG.get("default_shops") or list(CFG["shops"])
    hits = []
    for p in products:
        w = watched(p, a)
        if w is None:
            continue
        offers = [o for s, o in p["shops"].items() if s in shops and o.get("stock") == "InStock"]
        if not offers:
            continue
        o = min(offers, key=effective)
        price, k = effective(o), str(p["id"])
        camp = active_campaign(o["shop"]) if price != o["price"] else None
        last = state.get(k)
        if last is not None and price > last * 1.03:
            state.pop(k)  # prisen har steget igjen: nytt varsel neste gang den faller
            last = None
        if last is not None and price >= last * 0.98:
            continue  # allerede varslet om denne prisen (eller nesten like lav)
        why = []
        if w.get("max_price") and price <= w["max_price"]:
            why.append(f"under grensen din på {w['max_price']} kr")
        l60 = (p.get("low60") or {}).get("price")
        typ = typical((history.get(k) or {}).get("market", []))
        if l60 and typ and price <= l60 and price <= typ * (1 - a.get("min_discount", 0.08)):
            why.append(f"laveste pris siste 60 dager, {round((1 - price / typ) * 100)} % under vanlig pris ({typ:.0f} kr)")
        if why and camp:
            why.append(f"med {camp['label']} ({round(camp['discount'] * 100)} % hos {o['shop']} t.o.m. {camp['to'][8:10]}.{camp['to'][5:7]}.; "
                       f"ordinær pris {o['price']} kr)")
        if why:
            state[k] = price
            hits.append((p, dict(o, price=price), why, typ))
    save("alert_state.json", state)
    if not hits:
        print("Ingen nye spillvarsler", flush=True)
        return
    if first_run and not a.get("alert_on_first_run", True):
        print(f"Første kjøring: {len(hits)} treff registrert uten varsel", flush=True)
        return
    body = ["Nye tilbud fra spill-prisvakta (barnespill, PEGI ≤ 12):\n"]
    for p, o, why, typ in sorted(hits, key=lambda x: x[0]["rank"]):
        n = p.get("notes") or {}
        meta = f", Metacritic {p['meta']['score']}" if p.get("meta") else ""
        before = f" (førpris {o['before']} kr)" if o.get("before") else ""
        mem = " – medlemspris" if o.get("member") else ""
        body.append(f"- **{p['title']}** ({p['platform']}, PEGI {p['age'] or '?'}{meta}) – {o['shop']}: "
                    f"**{o['price']} kr**{before}{mem}  \n  {'; '.join(why)}. "
                    + (f"[Til butikken]({o['url']}) · " if o['url'] != p['url'] else "") + f"[Prisjakt]({p['url']})")
    site = a.get("site_url")
    if site:
        body.append(f"\nOversikt: {site}")
    text = "\n".join(body)
    print(text, flush=True)
    try:
        create_issue(f"Spilltilbud {TODAY}: {len(hits)} spill", text)
    except Exception as e:  # ikke levert: prøv igjen neste kjøring
        print("Klarte ikke opprette varsel:", e, flush=True)
        save("alert_state.json", old)


def gh(method, path, data=None):
    token, repo = os.environ["GITHUB_TOKEN"], os.environ["GITHUB_REPOSITORY"]
    req = urllib.request.Request(f"https://api.github.com/repos/{repo}{path}", method=method,
                                 data=json.dumps(data).encode() if data is not None else None,
                                 headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.load(r)


def create_issue(title, body):
    if not os.environ.get("GITHUB_TOKEN") or not os.environ.get("GITHUB_REPOSITORY"):
        print("(Ikke i GitHub Actions – oppretter ikke issue)")
        return
    owner = os.environ["GITHUB_REPOSITORY"].split("/")[0]
    new = gh("POST", "/issues", {"title": title, "body": body + f"\n\n@{owner}", "labels": ["spillvarsel"]})
    print("Opprettet issue:", new.get("html_url"))
    try:  # lukk eldre spillvarsler
        for old in gh("GET", "/issues?labels=spillvarsel&state=open&per_page=50"):
            if old["number"] != new["number"]:
                gh("PATCH", f"/issues/{old['number']}", {"state": "closed", "state_reason": "completed"})
    except Exception as e:
        print("Klarte ikke lukke gamle varsler:", e, flush=True)


if __name__ == "__main__":
    main()
