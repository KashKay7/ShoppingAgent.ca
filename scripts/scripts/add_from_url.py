#!/usr/bin/env python3
"""
Add a wardrobe item from a product link.

    python3 scripts/add_from_url.py https://kotn.com/products/... [--size M]

Reads the product page (schema.org JSON-LD, falling back to OpenGraph tags), downloads
the main photo to database/images/, and appends one line to database/wardrobe.jsonl
with the same fields, in the same order, as the photo-based items. The product link
goes in "source_photo" (it is where the photo came from); price and the store's
material wording go in "notes".

On GitHub this is run by .github/workflows/add-to-wardrobe.yml, which the site's
"Add by link" box starts directly. There the link and size come from the
PRODUCT_URL / PRODUCT_SIZE environment variables.

Standard library only.
"""

import argparse
import html as htmllib
import json
import os
import re
import sys
import urllib.request
from pathlib import Path
from typing import List, Optional
from urllib.parse import urljoin, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent))
from fetch_products import (USER_AGENT, composition, fetch, fibres,  # noqa: E402
                            json_ld_blocks, safe_url, to_price)

ROOT = Path(__file__).resolve().parent.parent
DB = ROOT / "database"
WARDROBE_FILE = DB / "wardrobe.jsonl"
IMAGES_DIR = DB / "images"
MAX_IMAGE_BYTES = 8 * 1024 * 1024
IMAGE_TYPES = {"image/jpeg": ".jpg", "image/png": ".png", "image/webp": ".webp", "image/avif": ".avif"}

# (words in the name, category, subcategory, id prefix, usual formality). First match wins.
KINDS = [
    (["overshirt", "shacket"], "top", "overshirt", "shirt", "casual"),
    (["flannel"], "top", "flannel shirt", "shirt", "casual"),
    (["popover"], "top", "popover shirt", "shirt", "casual"),
    (["denim shirt", "chambray"], "top", "denim shirt", "shirt", "casual"),
    (["oxford"], "top", "oxford shirt", "shirt", "smart-casual"),
    (["button-down", "button down"], "top", "button-down shirt", "shirt", "smart-casual"),
    (["polo"], "top", "polo shirt", "shirt", "casual"),
    (["t-shirt", "tee"], "top", "t-shirt", "tee", "casual"),
    (["henley"], "top", "henley", "tee", "casual"),
    (["hoodie", "sweatshirt"], "top", "sweatshirt", "sweater", "casual"),
    (["cardigan"], "top", "cardigan", "sweater", "smart-casual"),
    (["sweater", "crewneck", "knit", "pullover", "turtleneck"], "top", "sweater", "sweater", "smart-casual"),
    (["shirt"], "top", "button-up shirt", "shirt", "smart-casual"),
    (["blazer", "sport coat"], "outerwear", "blazer", "jacket", "formal"),
    (["jacket", "coat", "parka", "vest"], "outerwear", "jacket", "jacket", "casual"),
    (["jeans"], "bottom", "jeans", "pants", "casual"),
    (["chino", "trouser", "pant"], "bottom", "trousers", "pants", "smart-casual"),
    (["shorts"], "bottom", "shorts", "pants", "casual"),
    (["sneaker", "boot", "loafer", "shoe"], "footwear", "shoes", "shoes", None),
]
PATTERNS = [
    (["plaid", "tartan", "check", "gingham", "buffalo"], "plaid"),
    (["stripe"], "striped"),
    (["paisley"], "paisley"),
    (["floral", "flower"], "floral"),
    (["camo"], "camouflage"),
    (["print"], "printed"),
]
# Longest first so "off-white" wins over "white" and "dark blue" over "blue".
COLOURS = ["off-white", "dark blue", "light blue", "dark green", "black", "white", "navy", "blue", "indigo", "green", "olive", "red", "burgundy",
           "maroon", "brown", "tan", "beige", "khaki", "camel", "grey", "gray", "charcoal", "cream",
           "ivory", "ecru", "pink", "purple", "yellow", "mustard", "orange", "teal"]
FITS = ["slim", "relaxed", "oversized", "regular", "classic", "boxy"]
_COLOUR_RE = re.compile(r"\b(" + "|".join(sorted(COLOURS, key=len, reverse=True)) + r")\b")
NOT_COLOUR = re.compile(r"\b(plaid|tartan|check|checks|stripe|stripes|striped|print|heather|melange|marl)\b")
# (phrases to look for, neckline value). Checked against the name, description and page text.
NECKLINES = [
    (["button-down collar", "button down collar", "button-down"], "button-down collar"),
    (["spread collar", "cutaway collar"], "spread collar"),
    (["point collar"], "point collar"),
    (["band collar", "mandarin collar", "grandad collar"], "band collar"),
    (["camp collar", "cuban collar", "resort collar"], "camp collar"),
    (["shawl collar"], "shawl collar"),
    (["polo collar"], "polo collar"),
    (["half-zip", "quarter-zip", "quarter zip"], "half-zip collar"),
    (["mock neck", "mockneck"], "mock neck"),
    (["turtleneck", "roll neck"], "turtleneck"),
    (["v-neck"], "v-neck"),
    (["crew neck", "crewneck"], "crew neck"),
    (["hooded", "hoodie"], "hood"),
]
DEFAULT_NECKLINE = {"polo shirt": "polo collar with button placket", "t-shirt": "crew neck", "sweatshirt": "crew neck"}
WARM = {"wool", "cashmere", "alpaca", "mohair"}


# ----------------------------------------------------------------------- reading the page

def meta_tags(page: str) -> dict:
    """<meta property="og:title" content="..."> -> {"og:title": "..."}"""
    out = {}
    for tag in re.findall(r"<meta\b[^>]*>", page, re.I):
        key = re.search(r'(?:property|name)\s*=\s*["\']([^"\']+)["\']', tag, re.I)
        val = re.search(r'content\s*=\s*["\']([^"\']*)["\']', tag, re.I)
        if key and val:
            out.setdefault(key.group(1).lower(), htmllib.unescape(val.group(1)).strip())
    return out


def first(v):
    """JSON-LD values can be a string, a list, or an object with a name/url."""
    if isinstance(v, list):
        v = v[0] if v else None
    if isinstance(v, dict):
        v = v.get("name") or v.get("url") or v.get("contentUrl")
    return v.strip() if isinstance(v, str) and v.strip() else None


def read_product(url: str) -> dict:
    page = fetch(url)
    ld = next((d for d in json_ld_blocks(page)
               if d.get("@type") in ("Product", "ProductGroup")
               or (isinstance(d.get("@type"), list) and "Product" in d["@type"])), {})
    variant = (ld.get("hasVariant") or [{}])[0] if ld.get("@type") == "ProductGroup" else {}
    meta = meta_tags(page)
    offers = ld.get("offers") or variant.get("offers") or {}
    if isinstance(offers, list):
        offers = offers[0] if offers else {}

    name = first(ld.get("name")) or meta.get("og:title") or meta.get("twitter:title")
    image = first(ld.get("image")) or first(variant.get("image")) or meta.get("og:image")
    return {
        "name": htmllib.unescape(name) if name else None,
        "brand": first(ld.get("brand")) or meta.get("product:brand") or meta.get("og:site_name"),
        "image": safe_url(urljoin(url, image)) if image else None,
        "color": first(ld.get("color")) or first(variant.get("color")) or meta.get("product:color"),
        "material_raw": first(ld.get("material")) or first(variant.get("material")),
        "composition": composition(page),
        "page_text": re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", page)).lower(),
        "description": first(ld.get("description")) or meta.get("og:description") or meta.get("description"),
        "price": to_price(offers.get("price") or meta.get("product:price:amount") or meta.get("og:price:amount")),
        "currency": offers.get("priceCurrency") or meta.get("product:price:currency"),
    }


def download_image(url: str, stem: str) -> Optional[str]:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "image/*"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        ctype = resp.headers.get_content_type()
        if ctype not in IMAGE_TYPES:
            print(f"  image skipped: {ctype} is not a photo type")
            return None
        data = resp.read(MAX_IMAGE_BYTES + 1)
    if len(data) > MAX_IMAGE_BYTES:
        print("  image skipped: larger than 8 MB")
        return None
    IMAGES_DIR.mkdir(parents=True, exist_ok=True)
    path = IMAGES_DIR / (stem + IMAGE_TYPES[ctype])
    path.write_bytes(data)
    return "images/" + path.name


# -------------------------------------------------------------------- turning it into an item

def has_word(text: str, words: List[str]) -> bool:
    return any(re.search(rf"\b{re.escape(w)}", text) for w in words)


def colours(info: dict) -> List[str]:
    """Primary colour first, then the others, e.g. 'Gypsum/Black Plaid' -> ['gypsum', 'black']."""
    raw = info.get("color")
    if not raw:  # Kotn style: "Men's Shadow Plaid Shirt in Persimmon Plaid"
        m = re.search(r"\bin ([A-Za-z /&-]+)$", info.get("name") or "")
        raw = m.group(1) if m else None
    if raw:
        raw = re.sub(r"#?\d+", "", raw.lower())           # "Brown Check #785" -> "brown check"
        parts = [re.sub(r"\s+", " ", NOT_COLOUR.sub("", x)).strip(" -") for x in re.split(r"/|&|,|\band\b", raw)]
        return [x for x in dict.fromkeys(parts) if x]
    # SSENSE style: "Blue & Off-White Woolen Shirt"
    return list(dict.fromkeys(m.group(1) for m in _COLOUR_RE.finditer((info.get("name") or "").lower())))


def guess_sleeves(text: str, subcategory: Optional[str], category: str) -> Optional[str]:
    if re.search(r"\bsleeveless\b", text):
        return "sleeveless"
    if re.search(r"\bshort[- ]sleeved?\b", text):
        return "short"
    if re.search(r"\blong[- ]sleeved?\b", text):
        return "long"
    if subcategory in ("t-shirt", "polo shirt"):
        return "short"
    return "long" if category in ("top", "outerwear") else None


def guess_neckline(name_desc: str, page_text: str, subcategory: Optional[str]) -> Optional[str]:
    for text in (name_desc, page_text):
        for words, value in NECKLINES:
            if has_word(text, words):
                return value
    return DEFAULT_NECKLINE.get(subcategory)


def guess_season(material: List[str], subcategory: Optional[str], name: str) -> List[str]:
    if WARM & set(material) or subcategory in ("flannel shirt", "sweater", "cardigan") or has_word(name, ["corduroy", "fleece"]):
        return ["fall", "winter"]
    if "linen" in material or subcategory in ("t-shirt", "shorts"):
        return ["spring", "summer"]
    if subcategory == "denim shirt" or has_word(name, ["denim", "chambray"]):
        return ["spring", "summer", "fall"]
    return ["fall", "winter", "spring"]


def describe(colour: Optional[str], fit: Optional[str], brand: Optional[str], pattern: Optional[str],
             subcategory: Optional[str], name: str, material_text: Optional[str]) -> str:
    """Same style as the photo items: 'Dark blue relaxed-fit BOSS flannel shirt in 100% cotton.'"""
    shown_pattern = pattern if pattern and pattern != "solid" and pattern not in (subcategory or "") else None
    kind = " ".join(x for x in [shown_pattern,
                                subcategory] if x) or name
    words = " ".join(x for x in [colour, fit and fit + "-fit", brand, kind] if x)
    if material_text and re.match(r"\d", material_text):
        words += " in " + material_text
    return words[:1].upper() + words[1:] + "."


def load_items() -> List[dict]:
    if not WARDROBE_FILE.exists():
        return []
    return [json.loads(line) for line in WARDROBE_FILE.read_text().splitlines() if line.strip()]


def next_id(items: List[dict], prefix: str) -> str:
    """shirt-001 ... shirt-004 already exist -> shirt-005."""
    nums = [int(m.group(1)) for it in items
            if (m := re.fullmatch(re.escape(prefix) + r"-(\d+)", str(it.get("item_id", ""))))]
    return f"{prefix}-{max(nums, default=0) + 1:03d}"


def build_item(url: str, size: Optional[str], items: List[dict]) -> dict:
    info = read_product(url)
    if not info["name"]:
        raise ValueError("couldn't find a product name on that page")
    name = info["name"].lower()
    name_desc = name + " " + (info["description"] or "").lower()

    # Some stores name products like "Gael 8267"; the link ("...-jacket-brown-check-725")
    # or the description ("wool jacket") then says what it is.
    slug = re.sub(r"[-_/]+", " ", urlsplit(url).path.lower())
    category, subcategory, prefix, formality = "top", None, "item", None
    for text in (name, slug, (info["description"] or "").lower()):
        kind = next((k for k in KINDS if has_word(text, k[0])), None)
        if kind:
            _, category, subcategory, prefix, formality = kind
            break
    if has_word(name, ["dress shirt", "tuxedo", "suit"]):
        formality = "formal"
    pattern = next((p for words, p in PATTERNS if has_word(name + " " + slug + " " + (info["color"] or "").lower(), words)), None)
    if pattern is None and subcategory and category in ("top", "bottom"):
        pattern = "solid" if not has_word(name_desc, ["print", "pattern", "graphic"]) else None
    fit = next((f for f in FITS if has_word(name, [f])), None)
    material_text = info["composition"] or info["material_raw"]
    material = fibres(material_text) if material_text else fibres(info["name"])
    cols = colours(info)
    item_id = next_id(items, prefix)

    file_name = None
    if info["image"]:
        try:
            file_name = download_image(info["image"], item_id)
        except Exception as e:  # still add the item; the card just has no photo
            print(f"  image download failed: {e}")

    host = (urlsplit(url).hostname or "").removeprefix("www.")
    notes = [f'Added from a product link ({host}): "{info["name"]}".']
    if info["price"] is not None:
        notes.append(f"Price when added: {info['price']:.2f} {info['currency'] or 'CAD'}.")
    if material_text:
        notes.append(f"Material from store page: {material_text}.")
    else:
        notes.append("Material not listed on the store page; check care tag.")
    if not size:
        notes.append("Size not given; please add.")
    notes.append("Sleeves, neckline, season and formality are guessed from the listing; please check.")

    # Same keys, same order as the photo-based items in wardrobe.jsonl.
    return {
        "item_id": item_id,
        "file_name": file_name,
        "source_photo": url,
        "category": category,
        "subcategory": subcategory,
        "color_primary": cols[0] if cols else None,
        "color_secondary": cols[1:],
        "pattern": pattern,
        "material": material or None,
        "fit": fit,
        "sleeve_length": guess_sleeves(name_desc, subcategory, category),
        "neckline": guess_neckline(name_desc, info["page_text"], subcategory),
        "season": guess_season(material, subcategory, name),
        "formality": formality,
        "brand": info["brand"],
        "size": size.upper() if size else None,
        "description": describe(cols[0] if cols else None, fit, info["brand"], pattern,
                                subcategory, info["name"], material_text),
        "human_verified": False,
        "notes": " ".join(notes),
    }


# ---------------------------------------------------------------------------------- main

def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("url", nargs="?", default=os.environ.get("PRODUCT_URL", "").strip())
    ap.add_argument("--size", default=os.environ.get("PRODUCT_SIZE", "").strip())
    args = ap.parse_args()

    url, size = args.url, (args.size or None)
    if not url or not url.startswith("https://") or not urlsplit(url).hostname:
        print("Need a product link that starts with https://")
        return 1
    if size and not re.fullmatch(r"[A-Za-z0-9 ./-]{1,10}", size):
        print(f"Ignoring size {size!r}: use something like S, M, L, 32 or 15.5/34")
        size = None

    items = load_items()
    if any(it.get("source_photo") == url for it in items):
        print(f"Already in your wardrobe: {url}")
        return 0

    item = build_item(url, size, items)
    text = WARDROBE_FILE.read_text() if WARDROBE_FILE.exists() else ""
    with WARDROBE_FILE.open("a") as f:
        if text and not text.endswith("\n"):
            f.write("\n")
        f.write(json.dumps(item, ensure_ascii=False) + "\n")

    extra = ", ".join(x for x in [item["size"] and "size " + item["size"],
                                  item["material"] and "/".join(item["material"]),
                                  None if item["file_name"] else "no photo"] if x)
    print(f"Added {item['item_id']}: {item['description']}" + (f" ({extra})" if extra else ""))
    return 0


if __name__ == "__main__":
    sys.exit(main())
