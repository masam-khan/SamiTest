# MagnetRX — Amazon → eBay Inventory Sync

Auto-syncs FBA inventory from Amazon to eBay (US, UK, AU) every 30 minutes via GitHub Actions. No third-party tools. Credentials never leave your GitHub Secrets.

---

## How it works

1. Pulls FBA fulfillable quantity per SKU from Amazon SP-API
2. Applies a 90% buffer (e.g. Amazon=100 → eBay=90)
3. Updates eBay listings via the Trading API (`ReviseInventoryStatus`)
4. Runs on schedule; logs every update

Each Amazon marketplace feeds its matching eBay marketplace:

| Amazon | eBay |
|--------|------|
| US | US |
| UK | UK |
| AU | AU |

---

## Setup (one-time)

### 1. Fill in `config/sku_mapping.csv`

Replace the example rows with your real data:

```csv
amazon_sku,ebay_item_id_us,ebay_item_id_uk,ebay_item_id_au
MRX-COPPER-S,123456789012,234567890123,345678901234
MRX-COPPER-M,456789012345,,
```

- `amazon_sku` — your Amazon seller SKU (exact match, case-sensitive)
- `ebay_item_id_*` — the eBay Item ID for each marketplace listing (leave blank if no listing)

### 2. Get Amazon SP-API credentials

1. Go to Seller Central → Apps & Services → Develop Apps
2. Create an application (or use existing)
3. Note your **Client ID** and **Client Secret**
4. Generate a **Refresh Token** via the SP-API authorization flow

### 3. Get eBay credentials

1. Register at [developer.ebay.com](https://developer.ebay.com) (free)
2. Create an application → note **App ID**, **Dev ID**, **Cert ID** (use Production keys)
3. Get a **User Auth Token** for each eBay account (US, UK, AU):
   - Go to developer.ebay.com → User Tokens → Get a User Token
   - Select your eBay seller account for that marketplace
   - Tokens are valid for 18 months — set a calendar reminder to renew

### 4. Add GitHub Secrets

In your GitHub repo: **Settings → Secrets and variables → Actions → New repository secret**

| Secret name | Value |
|-------------|-------|
| `MAGNETRX_AMAZON_CLIENT_ID` | Amazon SP-API Client ID |
| `MAGNETRX_AMAZON_CLIENT_SECRET` | Amazon SP-API Client Secret |
| `MAGNETRX_AMAZON_REFRESH_TOKEN` | Amazon SP-API Refresh Token |
| `MAGNETRX_EBAY_APP_ID` | eBay App ID (Production) |
| `MAGNETRX_EBAY_DEV_ID` | eBay Dev ID |
| `MAGNETRX_EBAY_CERT_ID` | eBay Cert ID (Production) |
| `MAGNETRX_EBAY_USER_TOKEN_US` | eBay User Auth Token — US account |
| `MAGNETRX_EBAY_USER_TOKEN_UK` | eBay User Auth Token — UK account |
| `MAGNETRX_EBAY_USER_TOKEN_AU` | eBay User Auth Token — AU account |

### 5. Enable the GitHub Actions workflow

Push this repo to GitHub. Go to **Actions** tab → enable workflows if prompted. The sync will start automatically on schedule.

To trigger manually: **Actions → MagnetRX — Amazon → eBay Inventory Sync → Run workflow**

---

## Local testing

```bash
cd agents/amazon-ops/inventory-sync
cp .env.example .env
# Fill in real credentials in .env
pip install -r requirements.txt
python main.py
```

---

## Adding a new eBay marketplace

1. Add a column to `config/sku_mapping.csv`, e.g. `ebay_item_id_ca`
2. Add the marketplace pair to `src/sync.py`:
   ```python
   MARKETPLACE_PAIRS = [
       ('US', 'US'),
       ('UK', 'UK'),
       ('AU', 'AU'),
       ('CA', 'CA'),  # add this
   ]
   ```
3. Add `MAGNETRX_EBAY_USER_TOKEN_CA` to GitHub Secrets
4. Add the secret to `.github/workflows/magnetrx-inventory-sync.yml` under `env:`

---

## Monitoring

- All sync runs are logged in **GitHub Actions** under the Actions tab
- A failed run (any eBay update error) exits with code 1 — GitHub marks the run red
- Set up email notifications: GitHub → Settings → Notifications → Actions failures
