import csv
import json
import math
import os
from datetime import datetime, timezone
from pathlib import Path

from .amazon_client import get_fba_inventory
from .ebay_client import bulk_update_quantities, get_active_listings

MARKETPLACE_PAIRS = [
    ('US', 'US'),
    ('UK', 'UK'),
    ('AU', 'AU'),
]

BUFFER = float(os.environ.get('SYNC_BUFFER', '0.9'))
OVERRIDES_PATH = Path(__file__).parent.parent / 'config' / 'sku_overrides.csv'
STATS_PATH     = Path(__file__).parent.parent / 'config' / 'last_sync.json'


def _load_overrides() -> dict[str, str]:
    """
    Returns {ebay_item_id: amazon_sku} from the overrides CSV.
    Only needed for listings where the eBay SKU doesn't match the Amazon SKU.
    """
    overrides: dict[str, str] = {}
    if not OVERRIDES_PATH.exists():
        return overrides
    with open(OVERRIDES_PATH, newline='') as f:
        for row in csv.DictReader(f):
            item_id    = row.get('ebay_item_id', '').strip()
            amazon_sku = row.get('amazon_sku', '').strip()
            if item_id and amazon_sku:
                overrides[item_id] = amazon_sku
    return overrides


def _buffered_qty(amazon_qty: int) -> int:
    return max(0, math.floor(amazon_qty * BUFFER))


def run_sync():
    overrides = _load_overrides()
    ts = datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')

    print(f"\n[{ts}] MagnetRX inventory sync started")
    print(f"  Buffer: {BUFFER:.0%}  Overrides: {len(overrides)}  Pairs: {len(MARKETPLACE_PAIRS)}")

    totals = {'ok': 0, 'skipped': 0, 'failed': 0}
    by_marketplace: dict[str, dict] = {}

    for amazon_mp, ebay_mp in MARKETPLACE_PAIRS:
        print(f"\n── Amazon {amazon_mp} → eBay {ebay_mp} ──")
        mp_stats = {'ok': 0, 'failed': 0, 'skipped': 0}

        # Step 1: pull live eBay listings
        try:
            listings = get_active_listings(ebay_mp)
            print(f"  {len(listings)} active eBay {ebay_mp} listings found")
        except Exception as e:
            print(f"  ABORT: Could not fetch eBay {ebay_mp} listings: {e}")
            by_marketplace[ebay_mp] = mp_stats
            continue

        # Step 2: resolve Amazon SKU for each listing
        amazon_sku_to_items: dict[str, list[str]] = {}  # {amazon_sku: [item_id, ...]}
        for listing in listings:
            item_id = listing['item_id']
            if item_id in overrides:
                amazon_sku = overrides[item_id]
            elif listing['ebay_sku']:
                amazon_sku = listing['ebay_sku']
            else:
                print(f"  ↷ {item_id} "{listing['title'][:40]}" — no SKU, skipping")
                totals['skipped'] += 1
                mp_stats['skipped'] += 1
                continue
            amazon_sku_to_items.setdefault(amazon_sku, []).append(item_id)

        if not amazon_sku_to_items:
            print(f"  No matched listings for eBay {ebay_mp}")
            by_marketplace[ebay_mp] = mp_stats
            continue

        # Step 3: fetch Amazon FBA inventory
        try:
            inventory = get_fba_inventory(list(amazon_sku_to_items.keys()), amazon_mp)
        except Exception as e:
            print(f"  ABORT: Could not fetch Amazon {amazon_mp} inventory: {e}")
            by_marketplace[ebay_mp] = mp_stats
            continue

        # Step 4: build update list
        updates = []
        for amazon_sku, item_ids in amazon_sku_to_items.items():
            amazon_qty = inventory.get(amazon_sku, 0)
            ebay_qty   = _buffered_qty(amazon_qty)
            for item_id in item_ids:
                updates.append({'item_id': item_id, 'quantity': ebay_qty,
                                 '_sku': amazon_sku, '_amazon_qty': amazon_qty})

        # Step 5: push to eBay
        results = bulk_update_quantities(
            [{'item_id': u['item_id'], 'quantity': u['quantity']} for u in updates],
            ebay_mp,
        )

        for u in updates:
            ok = results.get(u['item_id'], False)
            marker = '✓' if ok else '✗'
            print(f"  {marker} {u['_sku']}  amazon={u['_amazon_qty']} → ebay={u['quantity']}")
            if ok:
                totals['ok']     += 1
                mp_stats['ok']   += 1
            else:
                totals['failed']       += 1
                mp_stats['failed']     += 1

        by_marketplace[ebay_mp] = mp_stats

    print(f"\n[Done] ✓ {totals['ok']} updated  ↷ {totals['skipped']} skipped  ✗ {totals['failed']} failed")

    STATS_PATH.parent.mkdir(exist_ok=True)
    with open(STATS_PATH, 'w') as f:
        json.dump({
            'last_run': datetime.now(timezone.utc).isoformat(),
            'success': totals['failed'] == 0,
            'totals': totals,
            'by_marketplace': by_marketplace,
        }, f, indent=2)

    if totals['failed'] > 0:
        raise SystemExit(1)
