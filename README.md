# ShoppingAgent.ca
This repo is for both shop and shopping agent domains.
shoppingagent.ca

## How it works

Everything is a static site on GitHub Pages plus two GitHub Actions. There is no server or MCP involved.

| What | How |
|---|---|
| **New Finds feed** | `.github/workflows/daily-products.yml` runs every day at 11:00 UTC (6 am Toronto). It runs `scripts/fetch_products.py`, which reads each store in `database/sources.json` (Kotn's public Shopify feed, SSENSE and Harry Rosen product pages) and commits `database/products.json`. You can also run it any time from the Actions tab ("Run workflow"). |
| **My Wardrobe** | `database/wardrobe.jsonl`, one item per line, photos in `database/images/`. |
| **Add by link** | In the wardrobe drawer, paste a product link (and size) and press *Add to wardrobe*. The site starts `.github/workflows/add-to-wardrobe.yml` directly, which reads the product page, saves the photo and adds the item to `wardrobe.jsonl` with the same fields as the other cards. The card appears in 1–2 minutes. Needs the one-time setup below. You can also run it from the Actions tab ("Run workflow"), or locally with `python3 scripts/add_from_url.py <link> --size M`. |
| **Matching** | Runs in the browser. Defaults are in `database/preferences.json`, and *Match settings* on the site changes them for your browser only. |

## Add by link setup

One time, in each browser you want to add from:

1. Open https://github.com/settings/personal-access-tokens/new (GitHub → Settings → Developer settings → Fine-grained tokens → Generate new token).
2. **Token name:** `ShoppingAgent add to wardrobe`. **Expiration:** your choice (for example 1 year).
3. **Repository access:** *Only select repositories* → `ShoppingAgent.ca`.
4. **Permissions → Repository permissions → Actions:** *Read and write*. Leave everything else as is.
5. Press *Generate token* and copy it.
6. On shoppingagent.ca open **My Wardrobe → Connect GitHub**, paste the key and press *Save key*.

The key is stored only in that browser, never in the site's code. It can only start jobs on this repo, not edit files. To stop it working, press *Remove key* on the site or delete the token on GitHub.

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
