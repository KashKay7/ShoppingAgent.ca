# ShoppingAgent.ca
This repo is for both shop and shopping agent domains.
shoppingagent.ca

## How it works

Everything is a static site on GitHub Pages plus two GitHub Actions. There is no server or MCP involved.

| What | How |
|---|---|
| **New Finds feed** | `.github/workflows/daily-products.yml` runs every day at 11:00 UTC (6 am Toronto). It runs `scripts/fetch_products.py`, which reads each store in `database/sources.json` (Kotn's public Shopify feed, SSENSE and Harry Rosen product pages) and commits `database/products.json`. You can also run it any time from the Actions tab ("Run workflow"). |
| **My Wardrobe** | `database/wardrobe.jsonl`, one item per line, photos in `database/images/`. |
| **Add by link** | In the wardrobe drawer, paste a product link and press *Add to wardrobe*. A pre-filled GitHub issue opens; press *Create*. `.github/workflows/add-to-wardrobe.yml` reads the product page, saves the photo and adds the item, then closes the issue. The card appears about a minute later. Only issues opened by the repo owner are processed. Locally: `python3 scripts/add_from_url.py <link> --size M`. |
| **Matching** | Runs in the browser. Defaults are in `database/preferences.json`, and *Match settings* on the site changes them for your browser only. |

## Matching formula

Must-haves (an item that fails one is hidden):
price range, your sizes (only when the store says what is in stock), materials to avoid, brands to avoid, and optionally "hide items whose material isn't listed".

Nice-to-haves (points; weights in `preferences.json`):

```
score = brand    × [a brand you own or like]
      + style    × [looks like something you own, counted up to twice]
      + material × [a fibre you like, or one your wardrobe already has]
      + colour   × [a colour you wear or like]
      + size     × [your size in stock]
      + price    × [share of your max budget left over, 0–1]
```

Material is read from the store's fabric-content line ("98% cotton, 2% elastane") when there is one, otherwise from the product name. SSENSE and Kotn listings often don't say, so those show as "material not listed".
