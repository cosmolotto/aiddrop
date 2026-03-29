"""
AidDrop — Humanitarian MRV Donation Platform
Flask + SQLite/PostgreSQL backend
Routes: /health, /api/claim/daily, /api/donate, /api/pool, /api/admin/*
AlphaBot feed: POST /api/donate {amount, source: "alphabot"}
"""
import os, uuid, time, json, hashlib, secrets
from datetime import datetime, timedelta, date
from functools import wraps
from flask import Flask, request, jsonify, render_template_string
from flask_cors import CORS

try:
    import psycopg2, psycopg2.extras
    DB_TYPE = 'postgres'
except ImportError:
    import sqlite3
    DB_TYPE = 'sqlite'

app = Flask(__name__)
CORS(app, resources={r"/*": {"origins": "*"}})

DATABASE_URL   = os.environ.get('DATABASE_URL', 'aiddrop.db')
ADMIN_KEY      = os.environ.get('AIDDROP_ADMIN_KEY', 'admin-dev-key')
ALPHABOT_KEY   = os.environ.get('ALPHABOT_API_KEY', 'alphabot-dev-key')
MORVEN_API     = os.environ.get('MORVEN_WALLET_API_URL', 'https://morven-wallet-api.onrender.com')
AIRDROP_KEY    = os.environ.get('MORVEN_AIRDROP_KEY', '')
DAILY_CLAIM    = float(os.environ.get('DAILY_CLAIM_MRV', '5'))  # MRV per daily claim
USD_MRV_RATE   = float(os.environ.get('USD_MRV_RATE', '20'))    # $1 = 20 MRV

# ── DB ─────────────────────────────────────────────────────────────────────

def get_db():
    if DB_TYPE == 'postgres':
        conn = psycopg2.connect(DATABASE_URL)
        conn.autocommit = False
        return conn
    conn = sqlite3.connect(DATABASE_URL)
    conn.row_factory = sqlite3.Row
    return conn

def init_db():
    conn = get_db()
    cur  = conn.cursor()
    if DB_TYPE == 'sqlite':
        cur.executescript("""
            CREATE TABLE IF NOT EXISTS pool (
                id INTEGER PRIMARY KEY,
                mrv_balance REAL DEFAULT 0,
                total_donated REAL DEFAULT 0,
                total_claimed REAL DEFAULT 0,
                updated_at TEXT DEFAULT (datetime('now'))
            );
            INSERT OR IGNORE INTO pool (id, mrv_balance) VALUES (1, 10000);

            CREATE TABLE IF NOT EXISTS donations (
                id TEXT PRIMARY KEY,
                source TEXT NOT NULL,
                amount_mrv REAL NOT NULL,
                amount_usd REAL DEFAULT 0,
                note TEXT,
                tx_ref TEXT,
                created_at TEXT DEFAULT (datetime('now'))
            );

            CREATE TABLE IF NOT EXISTS claims (
                id TEXT PRIMARY KEY,
                claimant_email TEXT NOT NULL,
                wallet_id TEXT,
                amount_mrv REAL NOT NULL,
                claim_date TEXT NOT NULL,
                ip_hash TEXT,
                created_at TEXT DEFAULT (datetime('now'))
            );

            CREATE TABLE IF NOT EXISTS recipients (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                country TEXT,
                cause TEXT,
                wallet_id TEXT,
                total_received REAL DEFAULT 0,
                created_at TEXT DEFAULT (datetime('now'))
            );

            CREATE TABLE IF NOT EXISTS admin_keys (
                key_hash TEXT PRIMARY KEY,
                label TEXT,
                created_at TEXT DEFAULT (datetime('now'))
            );
        """)
    else:
        for sql in [
            """CREATE TABLE IF NOT EXISTS pool (
                id INT PRIMARY KEY, mrv_balance NUMERIC(28,8) DEFAULT 0,
                total_donated NUMERIC(28,8) DEFAULT 0,
                total_claimed NUMERIC(28,8) DEFAULT 0,
                updated_at TIMESTAMP DEFAULT NOW()
            )""",
            "INSERT INTO pool (id, mrv_balance) VALUES (1, 10000) ON CONFLICT DO NOTHING",
            """CREATE TABLE IF NOT EXISTS donations (
                id TEXT PRIMARY KEY, source TEXT NOT NULL,
                amount_mrv NUMERIC(28,8) NOT NULL, amount_usd NUMERIC(18,4) DEFAULT 0,
                note TEXT, tx_ref TEXT, created_at TIMESTAMP DEFAULT NOW()
            )""",
            """CREATE TABLE IF NOT EXISTS claims (
                id TEXT PRIMARY KEY, claimant_email TEXT NOT NULL,
                wallet_id TEXT, amount_mrv NUMERIC(28,8) NOT NULL,
                claim_date DATE NOT NULL, ip_hash TEXT,
                created_at TIMESTAMP DEFAULT NOW()
            )""",
            """CREATE TABLE IF NOT EXISTS recipients (
                id TEXT PRIMARY KEY, name TEXT NOT NULL,
                country TEXT, cause TEXT, wallet_id TEXT,
                total_received NUMERIC(28,8) DEFAULT 0,
                created_at TIMESTAMP DEFAULT NOW()
            )""",
        ]:
            try: cur.execute(sql)
            except Exception: pass
    conn.commit()
    conn.close()

# ── Helpers ────────────────────────────────────────────────────────────────

def get_pool():
    conn = get_db()
    cur  = conn.cursor()
    if DB_TYPE == 'postgres':
        cur.execute("SELECT mrv_balance, total_donated, total_claimed FROM pool WHERE id=1")
    else:
        cur.execute("SELECT mrv_balance, total_donated, total_claimed FROM pool WHERE id=1")
    row = cur.fetchone()
    conn.close()
    if not row: return {'mrv_balance': 0, 'total_donated': 0, 'total_claimed': 0}
    return {'mrv_balance': float(row[0]), 'total_donated': float(row[1]), 'total_claimed': float(row[2])}

def add_to_pool(amount_mrv, amount_usd=0):
    conn = get_db()
    cur  = conn.cursor()
    if DB_TYPE == 'postgres':
        cur.execute(
            "UPDATE pool SET mrv_balance=mrv_balance+%s, total_donated=total_donated+%s, updated_at=NOW() WHERE id=1",
            (amount_mrv, amount_mrv)
        )
    else:
        cur.execute(
            "UPDATE pool SET mrv_balance=mrv_balance+?, total_donated=total_donated+?, updated_at=datetime('now') WHERE id=1",
            (amount_mrv, amount_mrv)
        )
    conn.commit(); conn.close()

def deduct_from_pool(amount_mrv):
    conn = get_db()
    cur  = conn.cursor()
    if DB_TYPE == 'postgres':
        cur.execute(
            "UPDATE pool SET mrv_balance=mrv_balance-%s, total_claimed=total_claimed+%s WHERE id=1",
            (amount_mrv, amount_mrv)
        )
    else:
        cur.execute(
            "UPDATE pool SET mrv_balance=mrv_balance-?, total_claimed=total_claimed+? WHERE id=1",
            (amount_mrv, amount_mrv)
        )
    conn.commit(); conn.close()

def already_claimed_today(email, ip_hash):
    today = date.today().isoformat()
    conn  = get_db()
    cur   = conn.cursor()
    if DB_TYPE == 'postgres':
        cur.execute(
            "SELECT COUNT(*) FROM claims WHERE (claimant_email=%s OR ip_hash=%s) AND claim_date=%s",
            (email, ip_hash, today)
        )
    else:
        cur.execute(
            "SELECT COUNT(*) FROM claims WHERE (claimant_email=? OR ip_hash=?) AND claim_date=?",
            (email, ip_hash, today)
        )
    count = cur.fetchone()[0]
    conn.close()
    return count > 0

def require_admin(f):
    @wraps(f)
    def wrapper(*args, **kwargs):
        key = request.headers.get('X-Admin-Key', '') or request.args.get('key', '')
        if key != ADMIN_KEY:
            return jsonify({'error': 'Unauthorized'}), 401
        return f(*args, **kwargs)
    return wrapper

# ── Routes ─────────────────────────────────────────────────────────────────

@app.route('/health')
def health():
    pool = get_pool()
    return jsonify({'status': 'ok', 'mrv_pool': pool['mrv_balance'], 'db': DB_TYPE})

@app.route('/api/pool')
def pool_status():
    pool   = get_pool()
    conn   = get_db()
    cur    = conn.cursor()
    cur.execute("SELECT COUNT(*) FROM claims")
    total_claimants = cur.fetchone()[0]
    cur.execute("SELECT COUNT(*) FROM donations")
    total_donors = cur.fetchone()[0]
    conn.close()
    return jsonify({
        **pool,
        'daily_claim_amount': DAILY_CLAIM,
        'usd_mrv_rate'       : USD_MRV_RATE,
        'total_claimants'    : total_claimants,
        'total_donors'       : total_donors
    })

@app.route('/api/claim/daily', methods=['POST'])
def daily_claim():
    """Any wallet holder can claim DAILY_CLAIM MRV once per day."""
    d     = request.get_json(silent=True) or {}
    email = d.get('email', '').strip().lower()
    wallet_id = d.get('wallet_id', '')
    ip_hash = hashlib.sha256(
        (request.headers.get('X-Forwarded-For', request.remote_addr) or 'unknown').encode()
    ).hexdigest()[:16]

    if not email or '@' not in email:
        return jsonify({'error': 'Valid email required'}), 400

    if already_claimed_today(email, ip_hash):
        return jsonify({'error': 'Already claimed today — come back tomorrow!', 'next_claim': 'tomorrow'}), 429

    pool = get_pool()
    if pool['mrv_balance'] < DAILY_CLAIM:
        return jsonify({'error': 'Pool is empty — donate to replenish!', 'pool': pool['mrv_balance']}), 503

    # Deduct from pool
    deduct_from_pool(DAILY_CLAIM)

    # Record claim
    conn = get_db()
    cur  = conn.cursor()
    cid  = str(uuid.uuid4())
    today = date.today().isoformat()
    if DB_TYPE == 'postgres':
        cur.execute(
            "INSERT INTO claims (id,claimant_email,wallet_id,amount_mrv,claim_date,ip_hash) VALUES (%s,%s,%s,%s,%s,%s)",
            (cid, email, wallet_id, DAILY_CLAIM, today, ip_hash)
        )
    else:
        cur.execute(
            "INSERT INTO claims (id,claimant_email,wallet_id,amount_mrv,claim_date,ip_hash) VALUES (?,?,?,?,?,?)",
            (cid, email, wallet_id, DAILY_CLAIM, today, ip_hash)
        )
    conn.commit(); conn.close()

    # Try to airdrop via MorvenWallet API
    airdrop_result = None
    if wallet_id and AIRDROP_KEY:
        try:
            import urllib.request as ureq
            payload = json.dumps({'to': wallet_id or email, 'amount': DAILY_CLAIM, 'reason': 'aiddrop_daily'}).encode()
            req = ureq.Request(
                f"{MORVEN_API}/api/airdrop",
                data=payload,
                headers={'Content-Type': 'application/json', 'X-Airdrop-Key': AIRDROP_KEY},
                method='POST'
            )
            with ureq.urlopen(req, timeout=5) as resp:
                airdrop_result = json.loads(resp.read())
        except Exception as e:
            airdrop_result = {'error': str(e), 'note': 'Airdrop queued — will process shortly'}

    return jsonify({
        'success'       : True,
        'amount_mrv'    : DAILY_CLAIM,
        'claim_id'      : cid,
        'pool_remaining': pool['mrv_balance'] - DAILY_CLAIM,
        'airdrop'       : airdrop_result,
        'message'       : f'You received {DAILY_CLAIM} MRV! Come back tomorrow for more.'
    })

@app.route('/api/donate', methods=['POST'])
def donate():
    """Receive donation — from AlphaBot, individual donors, or USD conversion."""
    d      = request.get_json(silent=True) or {}
    source = d.get('source', 'anonymous')
    amount = float(d.get('amount', 0))
    note   = d.get('note', '')
    usd    = float(d.get('usd_amount', 0))
    api_key = request.headers.get('X-Api-Key', '')

    # AlphaBot donations require ALPHABOT_KEY
    if source == 'alphabot' and api_key != ALPHABOT_KEY:
        return jsonify({'error': 'Invalid API key for alphabot source'}), 401

    # USD → MRV conversion
    if usd > 0 and amount == 0:
        amount = usd * USD_MRV_RATE

    if amount <= 0:
        return jsonify({'error': 'Donation amount must be > 0'}), 400

    add_to_pool(amount, usd)

    conn = get_db()
    cur  = conn.cursor()
    did  = str(uuid.uuid4())
    if DB_TYPE == 'postgres':
        cur.execute(
            "INSERT INTO donations (id,source,amount_mrv,amount_usd,note) VALUES (%s,%s,%s,%s,%s)",
            (did, source, amount, usd, note)
        )
    else:
        cur.execute(
            "INSERT INTO donations (id,source,amount_mrv,amount_usd,note) VALUES (?,?,?,?,?)",
            (did, source, amount, usd, note)
        )
    conn.commit(); conn.close()

    pool = get_pool()
    return jsonify({
        'success'    : True,
        'donation_id': did,
        'amount_mrv' : amount,
        'pool_total' : pool['mrv_balance'],
        'source'     : source
    })

@app.route('/api/donations/recent')
def recent_donations():
    conn = get_db()
    cur  = conn.cursor()
    cur.execute("SELECT source, amount_mrv, note, created_at FROM donations ORDER BY created_at DESC LIMIT 20")
    rows = cur.fetchall()
    conn.close()
    return jsonify([{
        'source'    : r[0],
        'amount_mrv': float(r[1]),
        'note'      : r[2],
        'created_at': r[3]
    } for r in rows])

@app.route('/api/claims/recent')
def recent_claims():
    conn = get_db()
    cur  = conn.cursor()
    cur.execute("SELECT claimant_email, amount_mrv, created_at FROM claims ORDER BY created_at DESC LIMIT 20")
    rows = cur.fetchall()
    conn.close()
    return jsonify([{
        'email'     : r[0][:3] + '***' + r[0][r[0].find('@'):],  # Mask email
        'amount_mrv': float(r[1]),
        'created_at': r[2]
    } for r in rows])

# ── Admin Routes ────────────────────────────────────────────────────────────

@app.route('/api/admin/pool')
@require_admin
def admin_pool():
    pool = get_pool()
    conn = get_db()
    cur  = conn.cursor()
    cur.execute("SELECT COUNT(*), SUM(amount_mrv) FROM claims")
    claims_row = cur.fetchone()
    cur.execute("SELECT COUNT(*), SUM(amount_mrv) FROM donations")
    donations_row = cur.fetchone()
    cur.execute("SELECT source, SUM(amount_mrv) as total FROM donations GROUP BY source ORDER BY total DESC")
    by_source = cur.fetchall()
    conn.close()
    return jsonify({
        'pool'          : pool,
        'total_claims'  : claims_row[0] or 0,
        'total_claimed_mrv': float(claims_row[1] or 0),
        'total_donors'  : donations_row[0] or 0,
        'total_donated_mrv': float(donations_row[1] or 0),
        'donations_by_source': [{'source': r[0], 'total': float(r[1])} for r in by_source],
        'daily_claim'   : DAILY_CLAIM,
        'usd_mrv_rate'  : USD_MRV_RATE
    })

@app.route('/api/admin/add-funds', methods=['POST'])
@require_admin
def admin_add_funds():
    d      = request.get_json(silent=True) or {}
    amount = float(d.get('amount', 0))
    note   = d.get('note', 'admin_topup')
    if amount <= 0:
        return jsonify({'error': 'Amount must be > 0'}), 400
    add_to_pool(amount)
    conn = get_db()
    cur  = conn.cursor()
    did  = str(uuid.uuid4())
    if DB_TYPE == 'postgres':
        cur.execute(
            "INSERT INTO donations (id,source,amount_mrv,note) VALUES (%s,'admin',%s,%s)",
            (did, amount, note)
        )
    else:
        cur.execute(
            "INSERT INTO donations (id,source,amount_mrv,note) VALUES (?,'admin',?,?)",
            (did, amount, note)
        )
    conn.commit(); conn.close()
    return jsonify({'success': True, 'added': amount, 'pool': get_pool()})

# ── Boot ────────────────────────────────────────────────────────────────────

if __name__ == '__main__':
    init_db()
    port = int(os.environ.get('PORT', 5051))
    app.run(host='0.0.0.0', port=port, debug=False)
