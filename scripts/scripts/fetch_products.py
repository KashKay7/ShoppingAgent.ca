#!/usr/bin/env python3
"""
Daily product fetch for shoppingagent.ca

Reads   database/sources.json   (which stores to check)
Writes  database/products.json  (what the website shows under "New Finds")

Matching against your wardrobe happens in the browser (index.html), using the
settings in database/preferences.json, so you can tweak price / size / material
on the site without waiting for the next run.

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


# Canonical fibre -> words that mean it. Used to read material out of product text.
FIBRES = {
    "cotton": ["cotton"], "linen": ["linen", "flax"], "wool": ["wool", "woolen", "woollen", "merino", "lambswool"],
    "cashmere": ["cashmere"], "silk": ["silk"], "polyester": ["polyester"],
    "nylon": ["nylon", "polyamide"], "elastane": ["elastane", "spandex", "lycra"],
    "viscose": ["viscose", "rayon"], "lyocell": ["lyocell", "tencel"], "modal": ["modal"],
    "acrylic": ["acrylic"], "hemp": ["hemp"], "leather": ["leather"],
    "alpaca": ["alpaca"], "mohair": ["mohair"],
}
_FIBRE_WORDS = "|".join(w for ws in FIBRES.values() for w in ws)
_FIBRE_RE = re.compile(rf"\b({_FIBRE_WORDS})\b", re.I)
# "100% cotton", "98% organic cotton", "70% extra-fine merino wool": a percentage, up to two
# describing words, then a fibre.
_COMPOSITION_RE = re.compile(rf"\d{{1,3}}\s*%\s*(?:[A-Za-z-]+\s+){{0,2}}?(?:{_FIBRE_WORDS})\b(?:\s+(?:{_FIBRE_WORDS})\b)?", re.I)
_WORD_TO_FIBRE = {w: f for f, ws in FIBRES.items() for w in ws}


def fibres(text) -> List[str]:
    """'98% organic cotton, 2% elastane' -> ['cotton', 'elastane'] (in order of appearance)."""
    out = []
    for m in _FIBRE_RE.finditer(str(text or "")):
        f = _WORD_TO_FIBRE[m.group(1).lower()]
        if f not in out:
            out.append(f)
    return out


def composition(text) -> Optional[str]:
    """Pull the fabric-content line(s) out of a description, e.g. '100% cotton'."""
    text = re.sub(r"<[^>]+>", " ", str(text or ""))
    parts, total = [], 0
    for m in _COMPOSITION_RE.finditer(text):
        part = re.sub(r"\s+", " ", m.group(0)).strip()
        if part not in parts:
            parts.append(part)
            total += int(re.match(r"\d+", part).group(0))
        # Pages often list other products' fabrics further down; stop at the first full 100%.
        if total >= 100:
            break
    return ", ".join(parts) or None


def material_fields(composition_text, *fallback_text) -> dict:
    """material = fibres we found, material_text = where they came from (for transparency)."""
    if composition_text:
        return {"material": fibres(composition_text), "material_text": composition_text}
    found = fibres(" ".join(str(t or "") for t in fallback_text))
    return {"material": found, "material_text": "from product name" if found else None}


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
        "material": extra.get("material") or [],
        "material_text": extra.get("material_text"),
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
        body = p.get("body_html") or ""
        tags = p.get("tags") or []
        tags = " ".join(tags) if isinstance(tags, list) else str(tags)
        out.append(product(
            cfg["name"], p["id"], p.get("title"), p.get("vendor") or cfg["name"],
            variants[0].get("price") if variants else None,
            cfg.get("currency", "CAD"),
            cfg["product_base"] + p["handle"],
            images[0]["src"] if images else None,
            category=p.get("product_type") or None,
            sizes_in_stock=[str(v.get("title", "")).split(" / ")[-1] for v in variants if v.get("available")],
            **material_fields(composition(body), p.get("title"), body, tags),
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
                **material_fields(composition(d.get("description")), d.get("name"), d.get("material")),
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
        if old and old.get("price") is not None and "material_text" in old:
            out.append(old)                       # already have the details
            continue
        item = product(cfg["name"], pid, name, None, None, "CAD", url,
                       f"https://cdn.media.amplience.net/i/harryrosen/{pid}?w=600",
                       **material_fields(None, name))
        if budget > 0:
            budget -= 1
            try:
                html = fetch(url)
                # Fabric content is only in the page's description bullets ("<li> 100% cotton").
                item.update(material_fields(composition(html), name))
                for d in json_ld_blocks(html):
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


def norm(s) -> str:
    return re.sub(r"[^a-z0-9]+", "", str(s).lower())


# --------------------------------------------------------------------------- main

def main() -> int:
    cfg = json.loads(SOURCES_FILE.read_text())
    keep_days = cfg.get("keep_days", 14)
    old = json.loads(OUTPUT_FILE.read_text()) if OUTPUT_FILE.exists() else {"products": []}
    previous = {p["id"]: p for p in old.get("products", [])}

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
    products.sort(key=lambda p: p["first_seen"], reverse=True)   # the site re-sorts by match score

    OUTPUT_FILE.write_text(json.dumps({
        "updated": NOW.isoformat(timespec="seconds"),
        "stores": status,
        "products": products,
    }, indent=1, ensure_ascii=False) + "\n")
    print(f"Wrote {len(products)} products to {OUTPUT_FILE.relative_to(ROOT)}")
    return 0 if any(s["ok"] for s in status.values()) else 1


if __name__ == "__main__":
    sys.exit(main())
