#!/usr/bin/env python3
"""
Add a wardrobe item from a product link.

    python3 scripts/add_from_url.py https://kotn.com/products/... [--size M]

Reads the product page (schema.org JSON-LD, falling back to OpenGraph tags), downloads
the main photo to database/images/, and appends one line to database/wardrobe.jsonl.
The site shows it as a My Wardrobe card on its next load.

On GitHub this is run by .github/workflows/add-to-wardrobe.yml when you submit the
"Add to wardrobe" issue form (the site's "Add by link" box opens it for you). In that
case the link and size are read from the ISSUE_BODY environment variable instead.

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

# (words in the product name, category, subcategory). First match wins, so specific first.
KINDS = [
    (["overshirt", "shacket"], "top", "overshirt"),
    (["flannel"], "top", "flannel shirt"),
    (["popover"], "top", "popover shirt"),
    (["denim shirt", "chambray"], "top", "denim shirt"),
    (["oxford"], "top", "oxford shirt"),
    (["polo"], "top", "polo shirt"),
    (["t-shirt", "tee"], "top", "t-shirt"),
    (["henley"], "top", "henley"),
    (["hoodie", "sweatshirt"], "top", "sweatshirt"),
    (["cardigan"], "top", "cardigan"),
    (["sweater", "crewneck", "knit", "pullover", "turtleneck"], "top", "sweater"),
    (["shirt"], "top", "button-up shirt"),
    (["jacket", "blazer", "coat", "parka", "vest"], "outerwear", "jacket"),
    (["jeans"], "bottom", "jeans"),
    (["chino", "trouser", "pant"], "bottom", "trousers"),
    (["short"], "bottom", "shorts"),
    (["sneaker", "boot", "loafer", "shoe"], "footwear", "shoes"),
]
PATTERNS = [
    (["plaid", "tartan", "check", "gingham", "buffalo"], "plaid"),
    (["stripe"], "striped"),
    (["paisley"], "paisley"),
    (["floral", "flower"], "floral"),
    (["camo"], "camouflage"),
    (["print"], "printed"),
]
COLOURS = ["off-white", "black", "white", "navy", "blue", "indigo", "green", "olive", "red", "burgundy",
           "maroon", "brown", "tan", "beige", "khaki", "camel", "grey", "gray", "charcoal", "cream",
           "ivory", "ecru", "pink", "purple", "yellow", "mustard", "orange", "teal"]
FITS = ["slim", "relaxed", "oversized", "regular", "classic", "boxy"]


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


def guess_colour(info: dict) -> Optional[str]:
    if info.get("color"):
        return info["color"].lower()
    # Kotn style: "Men's Shadow Plaid Shirt in Persimmon Plaid"
    m = re.search(r"\bin ([A-Za-z /&-]+)$", info.get("name") or "")
    if m:
        return m.group(1).strip().lower()
    # SSENSE style: "Blue Social Sculpture Denim Shirt"
    name = (info.get("name") or "").lower()
    found = [(m.start(), c) for c in COLOURS if (m := re.search(rf"\b{c}\b", name))]
    return min(found)[1] if found else None


def load_items() -> List[dict]:
    if not WARDROBE_FILE.exists():
        return []
    return [json.loads(line) for line in WARDROBE_FILE.read_text().splitlines() if line.strip()]


def next_id(items: List[dict]) -> str:
    nums = [int(m.group(1)) for it in items if (m := re.search(r"-(\d+)$", str(it.get("item_id", ""))))]
    return f"item-{max(nums, default=0) + 1:03d}"


def build_item(url: str, size: Optional[str], items: List[dict]) -> dict:
    info = read_product(url)
    if not info["name"]:
        raise ValueError("couldn't find a product name on that page")
    item_id = next_id(items)
    name = info["name"].lower()

    category, subcategory = "top", None
    for words, cat, sub in KINDS:
        if has_word(name, words):
            category, subcategory = cat, sub
            break
    pattern = next((p for words, p in PATTERNS if has_word(name, words)), None)
    fit = next((f for f in FITS if has_word(name, [f])), None)
    material_text = info["composition"] or info["material_raw"]
    material = fibres(material_text) if material_text else fibres(info["name"])

    file_name = None
    if info["image"]:
        try:
            file_name = download_image(info["image"], item_id)
        except Exception as e:  # still add the item; the card just has no photo
            print(f"  image download failed: {e}")

    notes = ["Added from a product link; details read from the store page, please check."]
    if not material:
        notes.append("Material not listed on the page.")
    if not size:
        notes.append("Size not given; please add.")

    return {
        "item_id": item_id,
        "file_name": file_name,
        "source_url": url,
        "category": category,
        "subcategory": subcategory,
        "color_primary": guess_colour(info),
        "color_secondary": [],
        "pattern": pattern,
        "material": material or None,
        "material_text": material_text,
        "fit": fit,
        "brand": info["brand"],
        "size": size.upper() if size else None,
        "name": info["name"],
        "description": (info["description"] or info["name"])[:300],
        "price_paid": info["price"],
        "currency": info["currency"],
        "added_via": "url",
        "human_verified": False,
        "notes": " ".join(notes),
    }


# ---------------------------------------------------------------------------------- input

def from_issue_body(body: str):
    """Issue forms arrive as '### Product link\\n\\nhttps://...\\n\\n### Size (optional)\\n\\nM'."""
    sections = dict(re.findall(r"^###\s*(.+?)\s*$\n+(.*?)(?=^###|\Z)", body, re.M | re.S))
    link = next((v for k, v in sections.items() if "link" in k.lower()), body)
    size = next((v for k, v in sections.items() if "size" in k.lower()), "")
    m = re.search(r"https://[^\s<>()\"']+", link)
    size = size.strip()
    size = None if not size or size == "_No response_" else size[:10]
    return (m.group(0) if m else None), size


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("url", nargs="?")
    ap.add_argument("--size")
    args = ap.parse_args()

    url, size = args.url, args.size
    if not url and os.environ.get("ISSUE_BODY"):
        url, size = from_issue_body(os.environ["ISSUE_BODY"])
    if not url or not url.startswith("https://") or not urlsplit(url).hostname:
        print("Need a product link that starts with https://")
        return 1
    if size and not re.fullmatch(r"[A-Za-z0-9 ./-]{1,10}", size):
        print(f"Ignoring size {size!r}: use something like S, M, L, 32 or 15.5/34")
        size = None

    items = load_items()
    if any(it.get("source_url") == url for it in items):
        print(f"Already in your wardrobe: {url}")
        return 0

    item = build_item(url, size, items)
    with WARDROBE_FILE.open("a") as f:
        if WARDROBE_FILE.stat().st_size and not WARDROBE_FILE.read_text().endswith("\n"):
            f.write("\n")
        f.write(json.dumps(item, ensure_ascii=False) + "\n")

    label = " ".join(x for x in [item["brand"], item["name"]] if x)
    extra = ", ".join(x for x in [item["size"] and "size " + item["size"],
                                  item["material"] and "/".join(item["material"]),
                                  None if item["file_name"] else "no photo"] if x)
    print(f"Added {item['item_id']}: {label}" + (f" ({extra})" if extra else ""))
    return 0


if __name__ == "__main__":
    sys.exit(main())
