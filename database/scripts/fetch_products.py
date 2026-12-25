#!/usr/bin/env python3
"""
Daily product fetch for shoppingagent.ca

Reads   database/sources.json   (which stores to check)
        database/wardrobe.jsonl (your clothes, used to explain matches)
Writes  database/products.json  (what the website shows under "New Finds")

Standard library only, so it runs on GitHub Actions without installing anything.
Run locally with:  python3 scripts/fetch_products.py
"""

import json
import re
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, List, Optional

ROOT = Path(__file__).resolve().parent.parent
DB = ROOT / "database"
SOURCES_FILE = DB / "sources.json"
WARDROBE_FILE = DB / "wardrobe.jsonl"
OUTPUT_FILE = DB / "products.json"

USER_AGENT = "ShoppingAgentBot/0.1 (+https://shoppingagent.ca)"
REQUEST_DELAY_SEC = 1.5     # pause between requests to the same site (be polite)
MAX_RETRIES = 3
MAX_RETRY_WAIT_SEC = 90

NOW = datetime.now(timezone.utc)
TODAY = NOW.strftime("%Y-%m-%d")


# --------------------------------------------------------------------------- HTTP

def fetch(url: str) -> str:
    """GET a URL politely. Retries on 429 / 5xx, honouring Retry-After."""
    last_err = None
    for attempt in range(1, MAX_RETRIES + 1):
        req = urllib.request.Request(url, headers={
            "User-Agent": USER_AGENT,
            "Accept": "text/html,application/json;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-CA,en;q=0.9",
        })
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                body = resp.read().decode("utf-8", errors="replace")
            time.sleep(REQUEST_DELAY_SEC)
            return body
        except urllib.error.HTTPError as e:
            last_err = e
            if e.code == 429 or e.code >= 500:
                wait = e.headers.get("Retry-After")
                wait = int(wait) if wait and wait.isdigit() else 20 * attempt
                wait = min(wait, MAX_RETRY_WAIT_SEC)
                print(f"    {e.code} from {url} - waiting {wait}s (attempt {attempt}/{MAX_RETRIES})")
                time.sleep(wait)
                continue
            raise
        except urllib.error.URLError as e:
            last_err = e
            time.sleep(5 * attempt)
    raise RuntimeError(f"giving up on {url}: {last_err}")


def json_ld_blocks(html: str) -> List[dict]:
    """Return every schema.org JSON-LD object on a page (flattening @graph / lists)."""
    out = []
    for raw in re.findall(r'<script[^>]*application/ld\+json[^>]*>(.*?)</script>', html, re.S):
        try:
            data = json.loads(raw)
        except ValueError:
            continue
        items = data if isinstance(data, list) else data.get("@graph", [data])
        out.extend(x for x in items if isinstance(x, dict))
    return out


def safe_url(u) -> Optional[str]:
    return u if isinstance(u, str) and u.startswith("https://") else None


def to_price(v) -> Optional[float]:
    try:
        return round(float(v), 2)
    except (TypeError, ValueError):
        return None


def product(store, pid, name, brand, price, currency, url, image, **extra) -> dict:
    return {
        "id": f"{store}:{pid}",
        "store": store,
        "brand": brand,
        "name": name,
        "price": to_price(price),
        "currency": currency,
        "url": safe_url(url),
        "image": safe_url(image),
        "colors": extra.get("colors") or [],
        "material": extra.get("material"),
        "category": extra.get("category"),
        "sizes_in_stock": extra.get("sizes_in_stock") or [],
    }


# ----------------------------------------------------------------------- stores

def fetch_shopify(cfg: dict, previous: Dict[str, dict]) -> List[dict]:
    """Shopify stores (Kotn): the public /products.json feed."""
    data = json.loads(fetch(cfg["url"]))
    items = sorted(data.get("products", []), key=lambda p: p.get("published_at") or "", reverse=True)
    out = []
    for p in items[: cfg.get("max_items", 30)]:
        variants = p.get("variants") or []
        images = p.get("images") or []
        out.append(product(
            cfg["name"], p["id"], p.get("title"), p.get("vendor") or cfg["name"],
            variants[0].get("price") if variants else None,
            cfg.get("currency", "CAD"),
            cfg["product_base"] + p["handle"],
            images[0]["src"] if images else None,
            category=p.get("product_type") or None,
            sizes_in_stock=[str(v.get("title", "")).split(" / ")[-1] for v in variants if v.get("available")],
        ))
    return out


def fetch_jsonld_listing(cfg: dict, previous: Dict[str, dict]) -> List[dict]:
    """Listing pages that embed one schema.org Product per item (SSENSE)."""
    out, seen = [], set()
    for url in cfg["urls"]:
        for d in json_ld_blocks(fetch(url)):
            if d.get("@type") != "Product":
                continue
            offers = d.get("offers") or {}
            pid = d.get("productID") or d.get("sku") or d.get("url")
            if not pid or pid in seen:
                continue
            seen.add(pid)
            out.append(product(
                cfg["name"], pid, d.get("name"), (d.get("brand") or {}).get("name"),
                offers.get("price"), offers.get("priceCurrency", "CAD"),
                d.get("url") or offers.get("url"),
                d["image"][0] if isinstance(d.get("image"), list) else d.get("image"),
            ))
            if len(out) >= cfg.get("max_items", 30):
                return out
    return out


def fetch_harryrosen(cfg: dict, previous: Dict[str, dict]) -> List[dict]:
    """Harry Rosen: category page gives the list; product pages give price/brand/colour."""
    listed, seen = [], set()
    for url in cfg["urls"]:
        for block in json_ld_blocks(fetch(url)):
            if block.get("@type") != "CollectionPage":
                continue
            for el in (block.get("mainEntity") or {}).get("itemListElement", []):
                m = re.search(r"-(\d+)$", el.get("url", ""))
                if m and m.group(1) not in seen:
                    seen.add(m.group(1))
                    listed.append((m.group(1), el["url"], el.get("name")))
    listed = listed[: cfg.get("max_items", 30)]

    budget = cfg.get("max_new_details_per_run", 25)
    out = []
    for pid, url, name in listed:
        old = previous.get(f"{cfg['name']}:{pid}")
        if old and old.get("price") is not None:
            out.append(old)                       # already have the details
            continue
        item = product(cfg["name"], pid, name, None, None, "CAD", url,
                       f"https://cdn.media.amplience.net/i/harryrosen/{pid}?w=600")
        if budget > 0:
            budget -= 1
            try:
                for d in json_ld_blocks(fetch(url)):
                    if d.get("@type") != "ProductGroup":
                        continue
                    variants = d.get("hasVariant") or []
                    first = variants[0] if variants else {}
                    imgs = d.get("image") or []
                    item.update(
                        brand=(d.get("brand") or {}).get("name"),
                        name=d.get("name") or name,
                        price=to_price((first.get("offers") or {}).get("price")),
                        currency=(first.get("offers") or {}).get("priceCurrency", "CAD"),
                        category=d.get("category"),
                        material=first.get("material"),
                        colors=sorted({v.get("color") for v in variants if v.get("color")}),
                        sizes_in_stock=[v.get("size") for v in variants
                                        if "InStock" in str((v.get("offers") or {}).get("availability"))],
                    )
                    if imgs:
                        item["image"] = safe_url(imgs[0] + "?w=600") or item["image"]
            except Exception as e:                # keep the basic listing info if details fail
                print(f"    details failed for {url}: {e}")
        out.append(item)
    return out


FETCHERS = {"shopify": fetch_shopify, "jsonld_listing": fetch_jsonld_listing, "harryrosen": fetch_harryrosen}


# ------------------------------------------------------------- wardrobe matching

STOP = {"shirt", "top", "up", "down", "button", "solid", "cotton", "multi", "regular", "long",
        "short", "block", "with", "and", "the", "dark", "medium", "light", "n/a", "none"}


def norm(s) -> str:
    return re.sub(r"[^a-z0-9]+", "", str(s).lower())


def words(s) -> List[str]:
    return [w for w in re.findall(r"[a-z][a-z-]+", str(s).lower()) if w not in STOP]


def load_wardrobe() -> dict:
    brands, styles, colors, sizes = {}, {}, set(), set()
    if WARDROBE_FILE.exists():
        for line in WARDROBE_FILE.read_text().splitlines():
            if not line.strip():
                continue
            it = json.loads(line)
            label = " ".join(x for x in [it.get("brand"), it.get("subcategory")] if x)
            if it.get("brand"):
                brands[norm(it["brand"])] = it["brand"]
            for src in [it.get("subcategory"), it.get("pattern")] + list(it.get("material") or []):
                for w in words(src or ""):
                    styles.setdefault(w, label)
            for w in words(it.get("color_primary") or ""):
                colors.add(w)
            if it.get("size"):
                sizes.add(str(it["size"]).upper())
    return {"brands": brands, "styles": styles, "colors": colors, "sizes": sizes}


def explain_match(p: dict, w: dict) -> dict:
    """Simple, transparent scoring: why might this go with what you already own?"""
    score, reasons = 0, []
    name = str(p.get("name") or "").lower()
    if p.get("brand") and norm(p["brand"]) in w["brands"]:
        score += 3
        reasons.append(f"Brand you own ({w['brands'][norm(p['brand'])]})")
    liked = []
    for k, label in w["styles"].items():
        if label not in liked and re.search(rf"\b{re.escape(k)}\b", name):
            liked.append(label)
    for label in liked[:2]:
        score += 2
        reasons.append(f"Like your {label}")
    text = name + " " + " ".join(p.get("colors") or []).lower()
    col = [c for c in w["colors"] if re.search(rf"\b{re.escape(c)}\b", text)]
    if col:
        score += 1
        reasons.append(f"Colour you wear ({col[0]})")
    stock = {str(s).upper() for s in p.get("sizes_in_stock") or []}
    mine = sorted(stock & w["sizes"])
    if mine:
        score += 1
        reasons.append(f"Your size in stock ({', '.join(mine)})")
    return {"score": score, "reasons": reasons}


# --------------------------------------------------------------------------- main

def main() -> int:
    cfg = json.loads(SOURCES_FILE.read_text())
    keep_days = cfg.get("keep_days", 14)
    old = json.loads(OUTPUT_FILE.read_text()) if OUTPUT_FILE.exists() else {"products": []}
    previous = {p["id"]: p for p in old.get("products", [])}
    wardrobe = load_wardrobe()

    merged: Dict[str, dict] = {}
    status = {}
    for store in cfg["stores"]:
        name = store["name"]
        print(f"- {name}")
        try:
            fresh = FETCHERS[store["type"]](store, previous)
            for p in fresh:
                before = previous.get(p["id"], {})
                p["first_seen"] = before.get("first_seen", TODAY)
                p["last_seen"] = TODAY
                merged[p["id"]] = p
            status[name] = {"ok": True, "count": len(fresh)}
            print(f"    {len(fresh)} products")
        except Exception as e:
            # Don't wipe a store's products just because one run failed.
            kept = [p for p in previous.values() if p["store"] == name]
            for p in kept:
                merged[p["id"]] = p
            status[name] = {"ok": False, "error": str(e)[:200], "kept_from_last_run": len(kept)}
            print(f"    FAILED ({e}); kept {len(kept)} from last run")

    # Keep recently-seen items that dropped off the listing, prune anything older.
    cutoff = (NOW - timedelta(days=keep_days)).strftime("%Y-%m-%d")
    for pid, p in previous.items():
        if pid not in merged and p.get("last_seen", "") >= cutoff:
            merged[pid] = p

    products, seen_names = [], set()
    for p in sorted(merged.values(), key=lambda p: p.get("price") is None):
        key = (p["store"], norm(p.get("brand")), norm(p.get("name")))
        if p.get("url") and p.get("name") and key not in seen_names:
            seen_names.add(key)
            products.append(p)
    for p in products:
        p["match"] = explain_match(p, wardrobe)
    products.sort(key=lambda p: (p["match"]["score"], p["first_seen"]), reverse=True)

    OUTPUT_FILE.write_text(json.dumps({
        "updated": NOW.isoformat(timespec="seconds"),
        "stores": status,
        "products": products,
    }, indent=1, ensure_ascii=False) + "\n")
    print(f"Wrote {len(products)} products to {OUTPUT_FILE.relative_to(ROOT)}")
    return 0 if any(s["ok"] for s in status.values()) else 1


if __name__ == "__main__":
    sys.exit(main())
