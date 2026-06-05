import os
import requests
from xml.etree import ElementTree as ET

EBAY_API_URL = 'https://api.ebay.com/ws/api.dll'
EBAY_NS = 'urn:ebay:apis:eBLBaseComponents'

SITE_IDS = {
    'US': '0', 'CA': '2', 'UK': '3', 'AU': '15',
    'DE': '77', 'FR': '71', 'IT': '101', 'ES': '186',
}

BATCH_SIZE = 4  # ReviseInventoryStatus allows max 4 items per call


def _user_token(marketplace: str) -> str:
    key = f'EBAY_USER_TOKEN_{marketplace.upper()}'
    token = os.environ.get(key, '').strip()
    if not token:
        raise ValueError(f"Missing env var: {key}")
    return token


def _api_headers(marketplace: str, call_name: str) -> dict:
    site_id = SITE_IDS.get(marketplace.upper())
    if not site_id:
        raise ValueError(f"Unknown eBay marketplace: {marketplace}")
    return {
        'X-EBAY-API-SITEID': site_id,
        'X-EBAY-API-COMPATIBILITY-LEVEL': '1155',
        'X-EBAY-API-CALL-NAME': call_name,
        'X-EBAY-API-APP-NAME': os.environ['EBAY_APP_ID'],
        'X-EBAY-API-DEV-NAME': os.environ.get('EBAY_DEV_ID', ''),
        'X-EBAY-API-CERT-NAME': os.environ['EBAY_CERT_ID'],
        'Content-Type': 'text/xml',
    }


def _parse_errors(root: ET.Element) -> list[str]:
    errors = []
    for err in root.findall(f'.//{{{EBAY_NS}}}Errors'):
        if (err.findtext(f'{{{EBAY_NS}}}SeverityCode') or '') == 'Error':
            code = err.findtext(f'{{{EBAY_NS}}}ErrorCode') or ''
            msg  = err.findtext(f'{{{EBAY_NS}}}LongMessage') or ''
            errors.append(f"Error {code}: {msg}")
    return errors


# ── Fetch active listings ──────────────────────────────────────────────────────

def get_active_listings(marketplace: str) -> list[dict]:
    """
    Returns all active fixed-price listings for a marketplace via GetMyeBaySelling.
    Each item: {item_id, title, ebay_sku, ebay_qty}
    ebay_sku is empty string if not set on the listing.
    Handles pagination automatically.
    """
    token = _user_token(marketplace)
    headers = _api_headers(marketplace, 'GetMyeBaySelling')

    all_items: list[dict] = []
    page, total_pages = 1, 1

    while page <= total_pages:
        xml = f"""<?xml version="1.0" encoding="utf-8"?>
<GetMyeBaySellingRequest xmlns="{EBAY_NS}">
  <RequesterCredentials>
    <eBayAuthToken>{token}</eBayAuthToken>
  </RequesterCredentials>
  <ActiveList>
    <Include>true</Include>
    <Pagination>
      <EntriesPerPage>200</EntriesPerPage>
      <PageNumber>{page}</PageNumber>
    </Pagination>
  </ActiveList>
  <ErrorLanguage>en_US</ErrorLanguage>
  <WarningLevel>High</WarningLevel>
</GetMyeBaySellingRequest>"""

        resp = requests.post(EBAY_API_URL, data=xml.encode('utf-8'), headers=headers, timeout=30)
        resp.raise_for_status()
        root = ET.fromstring(resp.text)

        ack = root.findtext(f'{{{EBAY_NS}}}Ack') or ''
        if ack not in ('Success', 'Warning'):
            errs = _parse_errors(root)
            raise RuntimeError(f"GetMyeBaySelling [{marketplace}] failed: {'; '.join(errs)}")

        active_list = root.find(f'{{{EBAY_NS}}}ActiveList')
        if active_list is None:
            break

        item_array = active_list.find(f'{{{EBAY_NS}}}ItemArray')
        if item_array is not None:
            for item in item_array.findall(f'{{{EBAY_NS}}}Item'):
                item_id  = item.findtext(f'{{{EBAY_NS}}}ItemID') or ''
                title    = item.findtext(f'{{{EBAY_NS}}}Title') or ''
                sku      = item.findtext(f'{{{EBAY_NS}}}SKU') or ''
                qty_avail = item.findtext(f'{{{EBAY_NS}}}QuantityAvailable')
                qty_total = item.findtext(f'{{{EBAY_NS}}}Quantity')
                ebay_qty  = int(qty_avail or qty_total or 0)
                if item_id:
                    all_items.append({
                        'item_id': item_id,
                        'title':   title,
                        'ebay_sku': sku,
                        'ebay_qty': ebay_qty,
                    })

        pagination = active_list.find(f'{{{EBAY_NS}}}PaginationResult')
        if pagination is not None:
            total_pages = int(pagination.findtext(f'{{{EBAY_NS}}}TotalNumberOfPages') or 1)

        page += 1

    return all_items


# ── Update quantities ──────────────────────────────────────────────────────────

def bulk_update_quantities(updates: list[dict], marketplace: str) -> dict[str, bool]:
    """
    updates: list of {'item_id': str, 'quantity': int}
    Returns {item_id: success_bool}
    """
    token   = _user_token(marketplace)
    headers = _api_headers(marketplace, 'ReviseInventoryStatus')
    results: dict[str, bool] = {}

    for i in range(0, len(updates), BATCH_SIZE):
        batch = updates[i:i + BATCH_SIZE]
        blocks = ''.join(
            f"  <InventoryStatus><ItemID>{u['item_id']}</ItemID>"
            f"<Quantity>{u['quantity']}</Quantity></InventoryStatus>"
            for u in batch
        )
        xml = f"""<?xml version="1.0" encoding="utf-8"?>
<ReviseInventoryStatusRequest xmlns="{EBAY_NS}">
  <RequesterCredentials><eBayAuthToken>{token}</eBayAuthToken></RequesterCredentials>
{blocks}
  <ErrorLanguage>en_US</ErrorLanguage><WarningLevel>High</WarningLevel>
</ReviseInventoryStatusRequest>"""

        try:
            resp = requests.post(EBAY_API_URL, data=xml.encode('utf-8'), headers=headers, timeout=30)
            resp.raise_for_status()
            root = ET.fromstring(resp.text)
            ack = root.findtext(f'{{{EBAY_NS}}}Ack') or ''
            success = ack in ('Success', 'Warning')
            if not success:
                for err in _parse_errors(root):
                    print(f"    [eBay/{marketplace}] {err}")
            for u in batch:
                results[u['item_id']] = success
        except Exception as e:
            print(f"    [eBay/{marketplace}] Batch {i // BATCH_SIZE + 1} failed: {e}")
            for u in batch:
                results[u['item_id']] = False

    return results
