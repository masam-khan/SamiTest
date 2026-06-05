import csv
import io
import json
import os
import sys
import threading
from datetime import datetime, timezone
from pathlib import Path

from flask import Flask, Response, jsonify, render_template, request, stream_with_context
from apscheduler.schedulers.background import BackgroundScheduler

app = Flask(__name__)

BASE           = Path(__file__).parent
OVERRIDES_FILE = BASE / 'config' / 'sku_overrides.csv'
ENV_FILE       = BASE / '.env'
STATS_FILE     = BASE / 'config' / 'last_sync.json'
LISTINGS_CACHE = BASE / 'config' / 'listings_cache.json'
INVENTORY_FILE = BASE / 'config' / 'amazon_inventory.json'

_sync_lock    = threading.Lock()
_refresh_lock = threading.Lock()

MARKETPLACE_PAIRS = [('US', 'US'), ('UK', 'UK'), ('AU', 'AU')]

# ── Column name candidates for Excel/CSV parsing ───────────────────────────────
SKU_COLS = ['seller-sku', 'sku', 'amazon_sku', 'merchant-sku', 'sellersku', 'msku']
QTY_COLS = [
    'afn-fulfillable-quantity', 'fulfillable-quantity', 'fulfillable quantity',
    'available-quantity', 'available quantity', 'quantity', 'qty',
    'available', 'stock', 'afn-total-quantity',
]


# ── .env helpers ───────────────────────────────────────────────────────────────

def read_env() -> dict:
    env = {}
    if ENV_FILE.exists():
        with open(ENV_FILE) as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith('#') and '=' in line:
                    k, v = line.split('=', 1)
                    env[k.strip()] = v.strip()
    return env


def write_env(updates: dict):
    lines, updated = [], set()
    if ENV_FILE.exists():
        with open(ENV_FILE) as f:
            for raw in f:
                stripped = raw.rstrip()
                if '=' in stripped and not stripped.lstrip().startswith('#'):
                    k = stripped.split('=', 1)[0].strip()
                    if k in updates:
                        lines.append(f"{k}={updates[k]}")
                        updated.add(k)
                        continue
                lines.append(stripped)
    for k, v in updates.items():
        if k not in updated:
            lines.append(f"{k}={v}")
    with open(ENV_FILE, 'w') as f:
        f.write('\n'.join(lines) + '\n')


# ── Overrides helpers ──────────────────────────────────────────────────────────

def load_overrides() -> dict[str, str]:
    result = {}
    if OVERRIDES_FILE.exists():
        with open(OVERRIDES_FILE, newline='') as f:
            for row in csv.DictReader(f):
                iid = row.get('ebay_item_id', '').strip()
                sku = row.get('amazon_sku', '').strip()
                if iid and sku:
                    result[iid] = sku
    return result


def save_overrides(data: list[dict]):
    OVERRIDES_FILE.parent.mkdir(exist_ok=True)
    with open(OVERRIDES_FILE, 'w', newline='') as f:
        writer = csv.DictWriter(f, fieldnames=['ebay_item_id', 'amazon_sku'])
        writer.writeheader()
        for row in data:
            if row.get('ebay_item_id') and row.get('amazon_sku'):
                writer.writerow({'ebay_item_id': row['ebay_item_id'], 'amazon_sku': row['amazon_sku']})


# ── Amazon inventory JSON helpers ──────────────────────────────────────────────

def load_amazon_inventory() -> dict:
    """Returns {marketplace: {inventory: {sku: qty}, uploaded_at: str, ...}}."""
    if not INVENTORY_FILE.exists():
        return {}
    with open(INVENTORY_FILE) as f:
        try:
            return json.load(f)
        except Exception:
            return {}


def _parse_inventory_file(file_storage) -> tuple[dict, str]:
    """
    Parse an uploaded .xlsx / .csv / .txt file.
    Returns (inventory_dict, error_message).
    inventory_dict = {sku: qty}
    """
    filename = (file_storage.filename or '').lower()

    if filename.endswith(('.xlsx', '.xls')):
        try:
            import openpyxl
            wb = openpyxl.load_workbook(file_storage, read_only=True, data_only=True)
            ws = wb.active
            rows_iter = ws.iter_rows(values_only=True)
            raw_headers = next(rows_iter, None)
            if not raw_headers:
                return {}, 'File is empty'
            headers = [str(h).strip().lower() if h is not None else '' for h in raw_headers]

            sku_h = next((h for h in SKU_COLS if h in headers), None)
            qty_h = next((h for h in QTY_COLS if h in headers), None)
            if not sku_h:
                return {}, (
                    f'No SKU column found. Detected columns: {headers[:12]}. '
                    f'Expected one of: {SKU_COLS[:4]}'
                )
            if not qty_h:
                return {}, (
                    f'No quantity column found. Detected columns: {headers[:12]}. '
                    f'Expected one of: {QTY_COLS[:4]}'
                )

            si, qi = headers.index(sku_h), headers.index(qty_h)
            inventory: dict[str, int] = {}
            for row in rows_iter:
                sku = str(row[si]).strip() if row[si] is not None else ''
                if not sku or sku.lower() in ('none', 'nan', ''):
                    continue
                try:
                    qty = max(0, int(float(str(row[qi] or 0))))
                except (ValueError, TypeError):
                    qty = 0
                inventory[sku] = qty
            return inventory, ''

        except ImportError:
            return {}, 'openpyxl not installed. Run: pip3 install openpyxl'
        except Exception as e:
            return {}, f'Excel parse error: {e}'

    elif filename.endswith(('.csv', '.txt', '.tsv')):
        try:
            content = file_storage.read().decode('utf-8-sig')  # handle BOM
            sample = content[:4096]
            try:
                dialect = csv.Sniffer().sniff(sample, delimiters=',\t|;')
            except csv.Error:
                dialect = csv.excel

            reader = csv.DictReader(io.StringIO(content), dialect=dialect)
            raw_headers = reader.fieldnames or []
            headers_map = {h.strip().lower(): h for h in raw_headers}

            sku_h_lower = next((h for h in SKU_COLS if h in headers_map), None)
            qty_h_lower = next((h for h in QTY_COLS if h in headers_map), None)
            if not sku_h_lower:
                return {}, (
                    f'No SKU column found. Detected columns: {list(headers_map.keys())[:12]}. '
                    f'Expected one of: {SKU_COLS[:4]}'
                )
            if not qty_h_lower:
                return {}, (
                    f'No quantity column found. Detected columns: {list(headers_map.keys())[:12]}. '
                    f'Expected one of: {QTY_COLS[:4]}'
                )

            sku_orig = headers_map[sku_h_lower]
            qty_orig = headers_map[qty_h_lower]

            inventory: dict[str, int] = {}
            for row in reader:
                sku = str(row.get(sku_orig, '')).strip()
                if not sku:
                    continue
                try:
                    qty = max(0, int(float(str(row.get(qty_orig, '0') or '0'))))
                except (ValueError, TypeError):
                    qty = 0
                inventory[sku] = qty
            return inventory, ''

        except Exception as e:
            return {}, f'CSV parse error: {e}'

    else:
        return {}, 'Unsupported file type. Please use .xlsx, .csv, or .txt'


# ── Routes: settings, credentials & status ────────────────────────────────────

@app.route('/')
def index():
    return render_template('index.html')


@app.route('/api/settings', methods=['GET'])
def get_settings():
    env = read_env()
    return jsonify({
        'buffer': env.get('SYNC_BUFFER', '0.9'),
        'has_ebay_us': bool(env.get('EBAY_USER_TOKEN_US')),
        'has_ebay_uk': bool(env.get('EBAY_USER_TOKEN_UK')),
        'has_ebay_au': bool(env.get('EBAY_USER_TOKEN_AU')),
    })


@app.route('/api/settings', methods=['POST'])
def save_settings():
    data = request.json or {}
    updates = {}
    if 'buffer' in data:
        updates['SYNC_BUFFER'] = str(round(float(data['buffer']), 2))
    if updates:
        write_env(updates)
    return jsonify({'status': 'ok'})


CRED_KEYS = [
    'EBAY_APP_ID', 'EBAY_DEV_ID', 'EBAY_CERT_ID',
    'EBAY_USER_TOKEN_US', 'EBAY_USER_TOKEN_UK', 'EBAY_USER_TOKEN_AU',
]

HINTABLE = {'EBAY_APP_ID', 'EBAY_DEV_ID', 'EBAY_CERT_ID'}


def _mask(val: str, key: str) -> str | None:
    if not val:
        return None
    if key in HINTABLE:
        return val[:10] + '••••' if len(val) > 10 else val
    return None


@app.route('/api/credentials', methods=['GET'])
def get_credentials():
    env = read_env()
    return jsonify({
        k: {'set': bool(env.get(k)), 'hint': _mask(env.get(k, ''), k)}
        for k in CRED_KEYS
    })


@app.route('/api/credentials', methods=['POST'])
def save_credentials():
    data = request.json or {}
    updates = {
        k: v.strip()
        for k, v in data.items()
        if k in CRED_KEYS and v and v.strip()
    }
    if updates:
        write_env(updates)
    return jsonify({'status': 'ok', 'updated': len(updates)})


@app.route('/api/status', methods=['GET'])
def get_status():
    if STATS_FILE.exists():
        with open(STATS_FILE) as f:
            return jsonify(json.load(f))
    return jsonify({'last_run': None, 'success': None, 'totals': {}, 'by_marketplace': {}})


# ── Routes: Amazon inventory upload ───────────────────────────────────────────

@app.route('/api/inventory', methods=['GET'])
def get_inventory_status():
    """Return metadata for each marketplace's uploaded inventory (no raw qty data)."""
    data = load_amazon_inventory()
    result = {}
    for mp in ('US', 'UK', 'AU'):
        mp_data = data.get(mp, {})
        result[mp] = {
            'uploaded_at': mp_data.get('uploaded_at'),
            'filename':    mp_data.get('filename'),
            'sku_count':   mp_data.get('sku_count', 0),
        }
    return jsonify(result)


@app.route('/api/inventory/upload', methods=['POST'])
def upload_inventory():
    """Accept an Excel/CSV file and save inventory for a given marketplace."""
    marketplace = request.form.get('marketplace', '').upper()
    if marketplace not in ('US', 'UK', 'AU'):
        return jsonify({'error': 'marketplace must be US, UK, or AU'}), 400

    file = request.files.get('file')
    if not file or not file.filename:
        return jsonify({'error': 'No file provided'}), 400

    inventory, error = _parse_inventory_file(file)
    if error:
        return jsonify({'error': error}), 422

    if not inventory:
        return jsonify({'error': 'File parsed but no inventory rows found. Check the column names.'}), 422

    # Merge into existing JSON
    INVENTORY_FILE.parent.mkdir(exist_ok=True)
    existing = load_amazon_inventory()
    existing[marketplace] = {
        'uploaded_at': datetime.now(timezone.utc).isoformat(),
        'filename':    file.filename,
        'sku_count':   len(inventory),
        'inventory':   inventory,
    }
    with open(INVENTORY_FILE, 'w') as f:
        json.dump(existing, f, indent=2)

    return jsonify({
        'status':      'ok',
        'marketplace': marketplace,
        'sku_count':   len(inventory),
        'filename':    file.filename,
    })


# ── Routes: listings ───────────────────────────────────────────────────────────

@app.route('/api/listings', methods=['GET'])
def get_listings():
    """Return cached eBay listings enriched with current overrides + Amazon inventory."""
    if not LISTINGS_CACHE.exists():
        return jsonify({'fetched_at': None, 'marketplaces': {}})

    with open(LISTINGS_CACHE) as f:
        cache = json.load(f)

    overrides      = load_overrides()
    amazon_inv_all = load_amazon_inventory()  # {mp: {inventory: {sku: qty}, ...}}

    for mp, listings in cache.get('marketplaces', {}).items():
        mp_inventory = amazon_inv_all.get(mp, {}).get('inventory', {})
        for item in listings:
            item_id = item['item_id']

            # Apply override if present
            if item_id in overrides:
                item['amazon_sku']  = overrides[item_id]
                item['match_type'] = 'override'
            elif not item.get('amazon_sku'):
                item['match_type'] = 'none'

            # Enrich with current Amazon inventory (always live from JSON)
            sku = item.get('amazon_sku')
            if sku and mp_inventory:
                qty = mp_inventory.get(sku)
                item['amazon_qty'] = qty
                if qty is None and item['match_type'] not in ('none',):
                    item['match_type'] = 'not_found'
                elif qty is not None and item['match_type'] == 'not_found':
                    item['match_type'] = 'override' if item_id in overrides else 'auto'
            elif not sku:
                item['amazon_qty'] = None

    return jsonify(cache)


@app.route('/api/listings/refresh', methods=['POST'])
def refresh_listings():
    """Fetch live eBay listings for all marketplaces. SSE stream."""
    if not _refresh_lock.acquire(blocking=False):
        return jsonify({'error': 'Refresh already in progress'}), 409

    def generate():
        try:
            env = os.environ.copy()
            env.update(read_env())

            sys.path.insert(0, str(BASE))
            from src.ebay_client import get_active_listings

            overrides = load_overrides()
            cache: dict = {
                'fetched_at': datetime.now(timezone.utc).isoformat(),
                'marketplaces': {},
            }

            for _amazon_mp, ebay_mp in MARKETPLACE_PAIRS:
                yield f"data: Fetching eBay {ebay_mp} listings...\n\n"

                try:
                    listings = get_active_listings(ebay_mp)
                except Exception as e:
                    yield f"data:   ✗ eBay {ebay_mp} failed: {e}\n\n"
                    cache['marketplaces'][ebay_mp] = []
                    continue

                yield f"data:   Found {len(listings)} active listings\n\n"

                resolved = []
                for listing in listings:
                    item_id = listing['item_id']
                    if item_id in overrides:
                        amazon_sku = overrides[item_id]
                        match_type = 'override'
                    elif listing['ebay_sku']:
                        amazon_sku = listing['ebay_sku']
                        match_type = 'auto'
                    else:
                        amazon_sku = ''
                        match_type = 'none'

                    resolved.append({
                        'item_id':    item_id,
                        'title':      listing['title'],
                        'ebay_sku':   listing['ebay_sku'],
                        'ebay_qty':   listing['ebay_qty'],
                        'amazon_sku': amazon_sku,
                        'amazon_qty': None,   # populated on-demand from inventory JSON
                        'match_type': match_type,
                    })

                cache['marketplaces'][ebay_mp] = resolved
                yield f"data:   ✓ {len(resolved)} listings resolved for {ebay_mp}\n\n"

            LISTINGS_CACHE.parent.mkdir(exist_ok=True)
            with open(LISTINGS_CACHE, 'w') as f:
                json.dump(cache, f, indent=2)

            total = sum(len(v) for v in cache['marketplaces'].values())
            yield f"data: ✓ Done — {total} listings cached across all marketplaces\n\n"
            yield f"data: __DONE__0\n\n"

        except Exception as e:
            yield f"data: ERROR: {e}\n\n"
            yield f"data: __DONE__1\n\n"
        finally:
            _refresh_lock.release()

    return Response(
        stream_with_context(generate()),
        mimetype='text/event-stream',
        headers={'Cache-Control': 'no-cache', 'X-Accel-Buffering': 'no'},
    )


# ── Routes: overrides ──────────────────────────────────────────────────────────

@app.route('/api/overrides', methods=['GET'])
def get_overrides():
    return jsonify(load_overrides())


@app.route('/api/overrides', methods=['POST'])
def post_overrides():
    data = request.json or []
    save_overrides(data)
    return jsonify({'status': 'ok', 'count': len(data)})


# ── Routes: sync ───────────────────────────────────────────────────────────────

@app.route('/api/sync', methods=['POST'])
def run_sync():
    if not _sync_lock.acquire(blocking=False):
        return jsonify({'error': 'Sync already running'}), 409

    def generate():
        try:
            env = os.environ.copy()
            env.update(read_env())
            env['PYTHONUNBUFFERED'] = '1'

            import subprocess
            process = subprocess.Popen(
                [sys.executable, 'main.py'],
                cwd=str(BASE),
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True, env=env, bufsize=1,
            )
            for line in process.stdout:
                yield f"data: {line.rstrip()}\n\n"
            process.wait()
            yield f"data: __DONE__{process.returncode}\n\n"
        except Exception as e:
            yield f"data: ERROR: {e}\n\n"
            yield f"data: __DONE__1\n\n"
        finally:
            _sync_lock.release()

    return Response(
        stream_with_context(generate()),
        mimetype='text/event-stream',
        headers={'Cache-Control': 'no-cache', 'X-Accel-Buffering': 'no'},
    )


def _scheduled_sync():
    if _sync_lock.acquire(blocking=False):
        try:
            sys.path.insert(0, str(BASE))
            from src.sync import run_sync
            run_sync()
        except Exception as e:
            print(f'[Scheduler] Sync error: {e}', flush=True)
        finally:
            _sync_lock.release()
    else:
        print('[Scheduler] Sync already running — skipped', flush=True)


if __name__ == '__main__':
    scheduler = BackgroundScheduler()
    scheduler.add_job(_scheduled_sync, 'interval', minutes=30, id='inventory_sync')
    scheduler.start()
    print('\n  MagnetRX Inventory Sync UI')
    port = int(os.environ.get('PORT', 5050))
    print(f'  Open → http://localhost:{port}\n')
    app.run(host='0.0.0.0', port=port, debug=False, threaded=True)
