"""
Amazon inventory reader — reads from a locally uploaded Excel/CSV file.

Flow:
  1. Go to Seller Central > Reports > Fulfillment > All Inventory
  2. Download the report (tab-separated .txt or export to Excel)
  3. Upload it in the dashboard for each marketplace (US / UK / AU)
  4. This module reads from the saved JSON cache for the sync engine

Supported column names (case-insensitive):
  SKU:      seller-sku, sku, amazon_sku, merchant-sku, msku
  Quantity: afn-fulfillable-quantity, fulfillable-quantity,
            available, quantity, qty, stock, available-quantity
"""

import json
from pathlib import Path

INVENTORY_FILE = Path(__file__).parent.parent / 'config' / 'amazon_inventory.json'


def get_fba_inventory(skus: list[str], marketplace: str) -> dict[str, int]:
    """
    Returns {sku: fulfillable_quantity} for the given SKUs and marketplace.
    Reads from the uploaded inventory JSON cache.
    SKUs not in the file are returned with qty=0.
    """
    mp = marketplace.upper()

    if not INVENTORY_FILE.exists():
        print(
            f"  [Amazon/{mp}] ⚠ No inventory file found. "
            "Upload your Amazon FBA inventory Excel in the dashboard."
        )
        return {sku: 0 for sku in skus}

    with open(INVENTORY_FILE) as f:
        data = json.load(f)

    mp_data = data.get(mp, {})
    inventory: dict[str, int] = mp_data.get('inventory', {})

    if not inventory:
        print(
            f"  [Amazon/{mp}] ⚠ No inventory uploaded for {mp}. "
            "Upload your Amazon FBA inventory Excel in the dashboard."
        )
        return {sku: 0 for sku in skus}

    uploaded_at = mp_data.get('uploaded_at', 'unknown')
    sku_count   = mp_data.get('sku_count', len(inventory))
    print(f"  [Amazon/{mp}] Reading local inventory — {sku_count} SKUs (uploaded {uploaded_at[:10]})")

    result = {}
    for sku in skus:
        result[sku] = inventory.get(sku, 0)
    return result
