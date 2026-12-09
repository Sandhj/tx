# ============================================================
#  APLIKASI BISNIS v3.3 — Flask + SQLite
#  Fitur: Kasir Terpisah, HPP Average Cost, Role Kasir,
#         Filter Laporan, Batasan Kategori per Kasir,
#         Pelanggan Otomatis (Hutang Only), Kasir Bisa Hapus
# ============================================================
from flask import (Flask, request, jsonify, session, redirect,
                   url_for, send_from_directory, g)
from werkzeug.security import generate_password_hash, check_password_hash
from functools import wraps
from datetime import datetime, timedelta, date
import os, sqlite3, threading, tempfile, hashlib, json, math, time, calendar
import requests

# ============ KONFIGURASI ============
app = Flask(__name__)
app.secret_key = os.environ.get('APP_SECRET', 'BISNIS-SECRET-KEY-GANTI-DENGAN-RANDOM-STRING-PANJANG')
app.permanent_session_lifetime = timedelta(days=7)

DATA_DIR = 'data'
DB_FILE = os.path.join(DATA_DIR, 'bisnis.db')
TELEGRAM_TOKEN = os.environ.get('TG_TOKEN', '8750135615:AAFZF-xcNW_wB49CxO_Lc_vvwSAb76sepAY')
TELEGRAM_CHAT_ID = os.environ.get('TG_CHAT', '7051115490')
EDIT_LOCK_SECONDS = 3600
BACKUP_DEBOUNCE = 8
ADMIN_USERNAME = '@adminsandi'
ADMIN_DEFAULT_PASSWORD = 'admin123'
NAMA_TOKO = os.environ.get('NAMA_TOKO', 'Aplikasi Bisnis')
ALAMAT_TOKO = os.environ.get('ALAMAT_TOKO', '')
TELP_TOKO = os.environ.get('TELP_TOKO', '')

JENIS_BARANG = ['Pembelian', 'Penjualan']
JENIS_PENGELUARAN = ['Operasional', 'Administrasi', 'Lain-lain']
SEMUA_JENIS = JENIS_BARANG + JENIS_PENGELUARAN
os.makedirs(DATA_DIR, exist_ok=True)

# ============ DATABASE SCHEMA ============
SCHEMA = """
CREATE TABLE IF NOT EXISTS users(
  id INTEGER PRIMARY KEY AUTOINCREMENT, username TEXT UNIQUE NOT NULL,
  password TEXT NOT NULL, nama TEXT NOT NULL,
  role TEXT NOT NULL DEFAULT 'pegawai', created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE IF NOT EXISTS categories(
  id INTEGER PRIMARY KEY AUTOINCREMENT, nama TEXT UNIQUE NOT NULL, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS products(
  id INTEGER PRIMARY KEY AUTOINCREMENT, kode TEXT UNIQUE, barcode TEXT, nama TEXT NOT NULL,
  kategori_id INTEGER REFERENCES categories(id) ON DELETE SET NULL,
  satuan TEXT NOT NULL DEFAULT 'pcs', harga_beli INTEGER NOT NULL DEFAULT 0,
  harga_jual INTEGER NOT NULL DEFAULT 0, hpp_avg REAL NOT NULL DEFAULT 0,
  stok REAL NOT NULL DEFAULT 0, stok_min REAL NOT NULL DEFAULT 5, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS contacts(
  id INTEGER PRIMARY KEY AUTOINCREMENT, nama TEXT NOT NULL,
  tipe TEXT NOT NULL DEFAULT 'pelanggan', telepon TEXT DEFAULT '',
  alamat TEXT DEFAULT '', created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS transactions(
  id INTEGER PRIMARY KEY AUTOINCREMENT, kode TEXT UNIQUE, tanggal TEXT NOT NULL,
  jenis TEXT NOT NULL, contact_id INTEGER REFERENCES contacts(id) ON DELETE RESTRICT,
  keterangan TEXT DEFAULT '', subtotal INTEGER NOT NULL DEFAULT 0,
  diskon INTEGER NOT NULL DEFAULT 0, total INTEGER NOT NULL,
  dibayar INTEGER NOT NULL DEFAULT 0, dibayar_awal INTEGER NOT NULL DEFAULT 0,
  diterima INTEGER NOT NULL DEFAULT 0, kembalian INTEGER NOT NULL DEFAULT 0,
  sumber TEXT NOT NULL DEFAULT 'form',
  created_by TEXT NOT NULL, created_at TEXT NOT NULL, edited_by TEXT, edited_at TEXT);
CREATE TABLE IF NOT EXISTS transaction_items(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  transaksi_id INTEGER NOT NULL REFERENCES transactions(id) ON DELETE CASCADE,
  product_id INTEGER NOT NULL REFERENCES products(id) ON DELETE RESTRICT,
  nama_produk TEXT NOT NULL, qty REAL NOT NULL, harga INTEGER NOT NULL, total INTEGER NOT NULL,
  hpp INTEGER NOT NULL DEFAULT 0, hpp_total INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS payments(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  contact_id INTEGER REFERENCES contacts(id) ON DELETE RESTRICT,
  transaksi_id INTEGER, tanggal TEXT NOT NULL, jumlah INTEGER NOT NULL,
  keterangan TEXT DEFAULT '', created_by TEXT NOT NULL, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS audit_logs(
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT NOT NULL, username TEXT NOT NULL,
  action TEXT NOT NULL, target TEXT DEFAULT '', detail TEXT DEFAULT '');
CREATE TABLE IF NOT EXISTS user_categories(
  user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  category_id INTEGER NOT NULL REFERENCES categories(id) ON DELETE CASCADE,
  PRIMARY KEY (user_id, category_id));
CREATE INDEX IF NOT EXISTS idx_trx_tanggal ON transactions(tanggal);
CREATE INDEX IF NOT EXISTS idx_trx_jenis ON transactions(jenis);
CREATE INDEX IF NOT EXISTS idx_trx_contact ON transactions(contact_id);
CREATE INDEX IF NOT EXISTS idx_items_trx ON transaction_items(transaksi_id);
CREATE INDEX IF NOT EXISTS idx_items_prod ON transaction_items(product_id);
"""

SALDO_SQL = """
SELECT c.*,
  COALESCE((SELECT SUM(t.total - t.dibayar) FROM transactions t
            WHERE t.contact_id = c.id AND t.jenis = 'Penjualan'), 0) AS saldo,
  (SELECT COUNT(*) FROM transactions t WHERE t.contact_id = c.id) AS trx_count,
  (SELECT COUNT(*) FROM payments p WHERE p.contact_id = c.id) AS pay_count
FROM contacts c
"""


# ============ DATABASE CONNECTION ============
def get_db():
    if 'db' not in g:
        g.db = sqlite3.connect(DB_FILE, timeout=15)
        g.db.row_factory = sqlite3.Row
        g.db.execute('PRAGMA foreign_keys = ON')
        g.db.execute('PRAGMA journal_mode = WAL')
    return g.db


@app.teardown_appcontext
def close_db(exc):
    db = g.pop('db', None)
    if db is not None:
        db.close()


# ============ HELPERS ============
def now_iso():
    return datetime.now().isoformat(timespec='seconds')


def rows(cur):
    return [dict(r) for r in cur.fetchall()]


def fmt_rp(n):
    return f"Rp {n:,.0f}".replace(',', '.')


def hitung_total(q, h):
    return int(math.floor(q * h + 0.5))


def parse_int(v, d=0):
    try:
        return int(round(float(v)))
    except (TypeError, ValueError):
        return d


def parse_qty(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


def valid_date(s):
    try:
        datetime.strptime(s, '%Y-%m-%d')
        return True
    except (ValueError, TypeError):
        return False


def audit(db, action, target='', detail=''):
    db.execute("INSERT INTO audit_logs(ts,username,action,target,detail) VALUES(?,?,?,?,?)",
               (now_iso(), session.get('username', 'sistem'), action, str(target), detail))


# ============ DECORATORS ============
def login_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if 'username' not in session:
            return jsonify({'error': 'Silakan login'}), 401
        return f(*args, **kwargs)
    return decorated


def admin_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if session.get('role') != 'admin':
            return jsonify({'error': 'Akses ditolak (admin saja).'}), 403
        return f(*args, **kwargs)
    return decorated


def staff_required(f):
    """Akses untuk admin, pegawai, DAN kasir"""
    @wraps(f)
    def decorated(*args, **kwargs):
        if session.get('role') not in ('admin', 'pegawai', 'kasir'):
            return jsonify({'error': 'Akses ditolak.'}), 403
        return f(*args, **kwargs)
    return decorated


# ============ HPP AVERAGE COST ============
def rebuild_hpp(db):
    """Replay kronologis seluruh transaksi -> HPP rata-rata & HPP per item penjualan."""
    prods = {r['id']: {'avg': 0.0, 'qty': 0.0} for r in db.execute("SELECT id FROM products")}
    trs = db.execute("SELECT id,jenis FROM transactions ORDER BY tanggal,id").fetchall()
    by = {}
    for it in db.execute("SELECT id,transaksi_id,product_id,qty,harga FROM transaction_items"):
        by.setdefault(it['transaksi_id'], []).append(it)
    upd = []
    for t in trs:
        for it in by.get(t['id'], []):
            p = prods.get(it['product_id'])
            if not p:
                continue
            if t['jenis'] == 'Pembelian':
                tot = p['qty'] + it['qty']
                p['avg'] = ((p['qty'] * p['avg']) + (it['qty'] * it['harga'])) / tot if tot > 0 else float(it['harga'])
                p['qty'] = tot
                upd.append((0, 0, it['id']))
            elif t['jenis'] == 'Penjualan':
                h = int(math.floor(p['avg'] + 0.5))
                upd.append((h, hitung_total(it['qty'], h), it['id']))
                p['qty'] = max(0.0, p['qty'] - it['qty'])
    if upd:
        db.executemany("UPDATE transaction_items SET hpp=?,hpp_total=? WHERE id=?", upd)
    db.executemany("UPDATE products SET hpp_avg=? WHERE id=?",
                   [(round(p['avg'], 2), pid) for pid, p in prods.items()])


# ============ INIT DATABASE ============
def init_db():
    conn = sqlite3.connect(DB_FILE)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    now = now_iso()

    def cols(t):
        return [r[1] for r in conn.execute(f'PRAGMA table_info({t})')]

    # Migration kolom baru
    adds = [
        ('products', 'barcode', 'TEXT'),
        ('products', 'hpp_avg', 'REAL NOT NULL DEFAULT 0'),
        ('transaction_items', 'hpp', 'INTEGER NOT NULL DEFAULT 0'),
        ('transaction_items', 'hpp_total', 'INTEGER NOT NULL DEFAULT 0'),
        ('transactions', 'dibayar_awal', 'INTEGER NOT NULL DEFAULT 0'),
        ('transactions', 'diterima', 'INTEGER NOT NULL DEFAULT 0'),
        ('transactions', 'kembalian', 'INTEGER NOT NULL DEFAULT 0'),
        ('transactions', 'sumber', "TEXT NOT NULL DEFAULT 'form'"),
        ('payments', 'transaksi_id', 'INTEGER')
    ]
    for t, c, typ in adds:
        if c not in cols(t):
            conn.execute(f'ALTER TABLE {t} ADD COLUMN {c} {typ}')

    # Migration tabel payments (contact_id nullable)
    if any(r[1] == 'contact_id' and r[3] == 1 for r in conn.execute('PRAGMA table_info(payments)')):
        conn.executescript("""
        CREATE TABLE payments_mig(
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          contact_id INTEGER REFERENCES contacts(id) ON DELETE RESTRICT,
          transaksi_id INTEGER, tanggal TEXT NOT NULL, jumlah INTEGER NOT NULL,
          keterangan TEXT DEFAULT '', created_by TEXT NOT NULL, created_at TEXT NOT NULL);
        INSERT INTO payments_mig(id,contact_id,transaksi_id,tanggal,jumlah,keterangan,created_by,created_at)
          SELECT id,contact_id,transaksi_id,tanggal,jumlah,keterangan,created_by,created_at FROM payments;
        DROP TABLE payments; ALTER TABLE payments_mig RENAME TO payments;""")

    conn.execute('CREATE INDEX IF NOT EXISTS idx_pay_contact ON payments(contact_id)')
    conn.execute('CREATE INDEX IF NOT EXISTS idx_pay_trx ON payments(transaksi_id)')
    conn.execute('CREATE UNIQUE INDEX IF NOT EXISTS idx_prod_barcode ON products(barcode) WHERE barcode IS NOT NULL')
    conn.execute("UPDATE contacts SET tipe='pelanggan' WHERE tipe<>'pelanggan'")

    # Alokasi pembayaran lama (FIFO)
    for p in conn.execute("SELECT * FROM payments WHERE transaksi_id IS NULL ORDER BY tanggal,id").fetchall():
        rem, first = p['jumlah'], True
        for t in [dict(r) for r in conn.execute(
                "SELECT id,total,dibayar FROM transactions WHERE contact_id=? AND total>dibayar ORDER BY tanggal,id",
                (p['contact_id'],))]:
            if rem <= 0:
                break
            take = min(rem, t['total'] - t['dibayar'])
            if take <= 0:
                continue
            if first:
                conn.execute("UPDATE payments SET jumlah=?,transaksi_id=? WHERE id=?", (take, t['id'], p['id']))
                first = False
            else:
                conn.execute("""INSERT INTO payments(contact_id,transaksi_id,tanggal,jumlah,keterangan,created_by,created_at)
                                VALUES(?,?,?,?,?,?,?)""",
                             (p['contact_id'], t['id'], p['tanggal'], take, p['keterangan'], p['created_by'], p['created_at']))
            conn.execute("UPDATE transactions SET dibayar=dibayar+? WHERE id=?", (take, t['id']))
            rem -= take

    conn.execute("""UPDATE transactions SET dibayar_awal = MAX(0, dibayar -
                    COALESCE((SELECT SUM(jumlah) FROM payments WHERE transaksi_id=transactions.id),0))
                    WHERE dibayar_awal=0 AND dibayar>0""")
    conn.execute('UPDATE transactions SET dibayar = MIN(total, dibayar)')

    # Seed admin default
    if conn.execute("SELECT COUNT(*) FROM users WHERE username=?", (ADMIN_USERNAME,)).fetchone()[0] == 0:
        conn.execute("INSERT INTO users(username,password,nama,role,created_at) VALUES(?,?,?,?,?)",
                     (ADMIN_USERNAME, generate_password_hash(ADMIN_DEFAULT_PASSWORD), 'Administrator', 'admin', now))

    # Seed akun kasir contoh
    if conn.execute("SELECT COUNT(*) FROM users WHERE username='kasir1'").fetchone()[0] == 0:
        conn.execute("INSERT INTO users(username,password,nama,role,created_at) VALUES(?,?,?,?,?)",
                     ('kasir1', generate_password_hash('1234'), 'Kasir Contoh', 'kasir', now))

    # Seed kategori default
    if conn.execute("SELECT COUNT(*) FROM categories").fetchone()[0] == 0:
        for n in ['Umum', 'Sembako', 'Minuman', 'Makanan', 'Elektronik', 'ATK']:
            conn.execute("INSERT INTO categories(nama,created_at) VALUES(?,?)", (n, now))

    conn.commit()

    # Rebuild HPP sekali saat pertama kali
    if not conn.execute("SELECT v FROM meta WHERE k='hpp_v1'").fetchone():
        conn.execute("UPDATE products SET hpp_avg=harga_beli WHERE hpp_avg=0 AND stok>0")
        conn.commit()
        rebuild_hpp(conn)
        conn.execute("INSERT OR REPLACE INTO meta(k,v) VALUES('hpp_v1','1')")
        conn.commit()

    conn.close()


# ============ CORE HELPERS ============
def attach_items(db, tr):
    ids = [r['id'] for r in tr]
    by = {}
    if ids:
        q = ','.join('?' * len(ids))
        for it in rows(db.execute(f"SELECT * FROM transaction_items WHERE transaksi_id IN ({q}) ORDER BY id", ids)):
            it['laba'] = it['total'] - it['hpp_total']
            by.setdefault(it['transaksi_id'], []).append(it)
    for r in tr:
        r['items'] = by.get(r['id'], [])
        r['sisa'] = r['total'] - r['dibayar']
        r['hpp'] = sum(i['hpp_total'] for i in r['items'])
        r['laba'] = (r['total'] - r['hpp']) if r['jenis'] == 'Penjualan' else 0
    return tr


def apply_stock(db, jenis, items, sign):
    if jenis not in JENIS_BARANG:
        return
    f = 1 if jenis == 'Pembelian' else -1
    for it in items:
        db.execute("UPDATE products SET stok = stok + ? WHERE id=?", (sign * f * it['qty'], it['product_id']))


def recalc_paid(db, tid):
    db.execute("""UPDATE transactions SET dibayar = MIN(total, dibayar_awal +
                  COALESCE((SELECT SUM(jumlah) FROM payments WHERE transaksi_id=transactions.id),0))
                  WHERE id=?""", (tid,))


def get_or_create_pelanggan(db, nama):
    """Hanya dipanggil jika transaksi BELUM LUNAS (hutang/bayar sebagian)"""
    nama = (nama or '').strip()
    if not nama:
        return None
    hit = db.execute("SELECT id FROM contacts WHERE lower(nama)=lower(?)", (nama,)).fetchone()
    if hit:
        return hit['id']
    cur = db.execute("INSERT INTO contacts(nama,tipe,telepon,alamat,created_at) VALUES(?,?,?,?,?)",
                     (nama, 'pelanggan', '', '', now_iso()))
    audit(db, 'Tambah Pelanggan', nama, 'otomatis dari transaksi belum lunas')
    return cur.lastrowid


def build_items(db, raw):
    if not isinstance(raw, list) or not raw:
        raise ValueError('Minimal satu item barang')
    out = []
    for r in raw:
        pid = parse_int(r.get('product_id'))
        p = db.execute("SELECT * FROM products WHERE id=?", (pid,)).fetchone()
        if not p:
            raise ValueError('Produk tidak ditemukan')
        qty, harga = parse_qty(r.get('qty')), parse_int(r.get('harga'))
        if qty <= 0:
            raise ValueError(f'Qty {p["nama"]} harus lebih dari 0')
        if harga < 0:
            raise ValueError('Harga tidak boleh negatif')
        out.append({'product_id': pid, 'nama_produk': p['nama'], 'qty': qty,
                    'harga': harga, 'total': hitung_total(qty, harga)})
    return out


def check_stock(db, items):
    need = {}
    for it in items:
        need[it['product_id']] = need.get(it['product_id'], 0) + it['qty']
    for pid, q in need.items():
        p = db.execute("SELECT nama,stok FROM products WHERE id=?", (pid,)).fetchone()
        if p['stok'] < q:
            raise ValueError(f'Stok {p["nama"]} tidak cukup (sisa {p["stok"]:g}, butuh {q:g})')


def validate_payment(total, metode, raw):
    if metode not in ('tunai', 'kredit', 'sebagian'):
        raise ValueError('Metode pembayaran tidak valid')
    if metode == 'tunai':
        return total
    if metode == 'kredit':
        return 0
    d = parse_int(raw)
    if d <= 0 or d >= total:
        raise ValueError('Bayar sebagian harus di antara 0 dan total')
    return d


def can_edit(t):
    if session.get('role') == 'admin':
        return True, ''
    if session.get('role') == 'kasir':
        return False, 'Kasir tidak dapat mengubah transaksi'
    if t['created_by'] != session.get('username'):
        return False, 'Hanya bisa edit transaksi sendiri'
    try:
        if (datetime.now() - datetime.fromisoformat(t['created_at'])).total_seconds() > EDIT_LOCK_SECONDS:
            return False, 'Transaksi sudah terkunci (>1 jam)'
    except (ValueError, KeyError):
        return False, 'Data waktu tidak valid'
    return True, ''


def can_delete(t):
    """Aturan hapus: admin bebas, kasir hanya transaksi sendiri (Penjualan) dalam 1 jam"""
    role = session.get('role')
    if role == 'admin':
        return True, ''
    if role == 'kasir':
        if t['created_by'] != session.get('username'):
            return False, 'Kasir hanya bisa hapus transaksi sendiri'
        if t['jenis'] != 'Penjualan':
            return False, 'Kasir hanya bisa hapus transaksi Penjualan'
        try:
            if (datetime.now() - datetime.fromisoformat(t['created_at'])).total_seconds() > EDIT_LOCK_SECONDS:
                return False, 'Transaksi sudah terkunci (>1 jam)'
        except (ValueError, KeyError):
            return False, 'Data waktu tidak valid'
        return True, ''
    # Pegawai biasa
    if t['created_by'] != session.get('username'):
        return False, 'Hanya bisa hapus transaksi sendiri'
    try:
        if (datetime.now() - datetime.fromisoformat(t['created_at'])).total_seconds() > EDIT_LOCK_SECONDS:
            return False, 'Transaksi sudah terkunci (>1 jam)'
    except (ValueError, KeyError):
        return False, 'Data waktu tidak valid'
    return True, ''


def trx_filter():
    """Filter transaksi: tanggal, jenis, kategori_id, search, role kasir."""
    w, p = ['1=1'], []
    dari = request.args.get('dari', '')
    sampai = request.args.get('sampai', '')
    jenis = request.args.get('jenis', '')
    q = request.args.get('q', '').strip()
    kat_id = request.args.get('kategori_id', '').strip()

    if valid_date(dari):
        w.append('t.tanggal>=?')
        p.append(dari)
    if valid_date(sampai):
        w.append('t.tanggal<=?')
        p.append(sampai)
    if jenis in SEMUA_JENIS:
        w.append('t.jenis=?')
        p.append(jenis)
    if kat_id:
        try:
            kid = int(kat_id)
            w.append("""t.id IN (
                SELECT DISTINCT transaksi_id FROM transaction_items
                WHERE product_id IN (SELECT id FROM products WHERE kategori_id=?)
            )""")
            p.append(kid)
        except ValueError:
            pass
    if q:
        w.append('(t.kode LIKE ? OR t.keterangan LIKE ? OR c.nama LIKE ?)')
        like = f'%{q}%'
        p += [like, like, like]

    # Role kasir: hanya lihat transaksi Penjualan miliknya sendiri
    if session.get('role') == 'kasir':
        w.append('t.created_by=?')
        w.append("t.jenis='Penjualan'")
        p.append(session['username'])

    return ' AND '.join(w), p


def ringkas(db, where='1=1', params=()):
    r = db.execute(f"""SELECT
        COALESCE(SUM(CASE WHEN jenis='Penjualan' THEN total ELSE 0 END),0) penjualan,
        COALESCE(SUM(CASE WHEN jenis='Pembelian' THEN total ELSE 0 END),0) pembelian,
        COALESCE(SUM(CASE WHEN jenis IN ('Operasional','Administrasi','Lain-lain') THEN total ELSE 0 END),0) pengeluaran,
        COUNT(*) jumlah FROM transactions t WHERE {where}""", params).fetchone()
    h = db.execute(f"""SELECT COALESCE(SUM(i.hpp_total),0) hpp FROM transaction_items i
        JOIN transactions t ON t.id=i.transaksi_id WHERE {where} AND t.jenis='Penjualan'""", params).fetchone()
    kotor = r['penjualan'] - h['hpp']
    return {
        'penjualan': r['penjualan'], 'pembelian': r['pembelian'], 'pengeluaran': r['pengeluaran'],
        'hpp': h['hpp'], 'laba_kotor': kotor, 'laba_bersih': kotor - r['pengeluaran'],
        'profit': kotor - r['pengeluaran'], 'count': r['jumlah']
    }


def piutang_hutang(db):
    r = db.execute("""SELECT
        COALESCE(SUM(CASE WHEN jenis='Penjualan' THEN total-dibayar ELSE 0 END),0) piutang,
        COALESCE(SUM(CASE WHEN jenis='Pembelian' THEN total-dibayar ELSE 0 END),0) hutang
        FROM transactions""").fetchone()
    return r['piutang'], r['hutang']


# ============ ANTI TRANSAKSI GANDA ============
_TTL, _cache, _clock = 10, {}, threading.Lock()


def submit_key(u, payload):
    return hashlib.sha256((u + '|' + json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str)).encode()).hexdigest()


def submit_duplicate(k):
    now = time.time()
    with _clock:
        for x in [x for x, (ts, _) in _cache.items() if now - ts > _TTL]:
            _cache.pop(x, None)
        hit = _cache.get(k)
        return dict(hit[1]) if hit else None


def submit_remember(k, res):
    with _clock:
        _cache[k] = (time.time(), dict(res))


# ============ BACKUP TELEGRAM ============
_timer, _lock, _pending = None, threading.Lock(), []


def snapshot_db():
    fd, path = tempfile.mkstemp(suffix='.db', dir=DATA_DIR)
    os.close(fd)
    src, dst = sqlite3.connect(DB_FILE), sqlite3.connect(path)
    src.backup(dst)
    dst.close()
    src.close()
    return path


def send_telegram_backup_sync(desc=''):
    path = None
    try:
        path = snapshot_db()
        c = sqlite3.connect(DB_FILE)
        n = c.execute("SELECT COUNT(*) FROM transactions").fetchone()[0]
        c.close()
        cap = (f"🗄️ Backup Aplikasi Bisnis\n🔄 {desc}\n"
               f"🕐 {datetime.now().strftime('%d/%m/%Y %H:%M:%S')}\n📋 Transaksi: {n}")
        with open(path, 'rb') as f:
            r = requests.post(f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendDocument",
                              files={'document': ('bisnis.db', f, 'application/octet-stream')},
                              data={'chat_id': TELEGRAM_CHAT_ID, 'caption': cap}, timeout=60)
        if r.status_code == 200 and r.json().get('ok'):
            return True, 'OK'
        return False, r.text[:200]
    except Exception as e:
        return False, str(e)
    finally:
        if path and os.path.exists(path):
            try:
                os.remove(path)
            except OSError:
                pass


def _flush():
    global _timer
    with _lock:
        acts = _pending.copy()
        _pending.clear()
        _timer = None
    desc = '; '.join(acts[-5:]) + (f' (+{len(acts)-5} lainnya)' if len(acts) > 5 else '')
    ok, msg = send_telegram_backup_sync(desc)
    print(f"[{datetime.now():%H:%M:%S}] {'✅ Backup' if ok else '❌ Backup gagal: ' + msg}")


def trigger_backup(desc):
    global _timer
    with _lock:
        _pending.append(desc)
        if _timer:
            _timer.cancel()
        _timer = threading.Timer(BACKUP_DEBOUNCE, _flush)
        _timer.daemon = True
        _timer.start()


# ============ HALAMAN ============
@app.route('/')
def index():
    if 'username' not in session:
        return redirect(url_for('login_page'))
    if session.get('role') == 'kasir':
        return redirect(url_for('kasir_page'))
    return redirect(url_for('dashboard'))


@app.route('/login')
def login_page():
    return send_from_directory('.', 'login.html')


@app.route('/dashboard')
def dashboard():
    if 'username' not in session:
        return redirect(url_for('login_page'))
    if session.get('role') == 'kasir':
        return redirect(url_for('kasir_page'))
    return send_from_directory('.', 'bisnis.html')


@app.route('/kasir')
def kasir_page():
    if 'username' not in session:
        return redirect(url_for('login_page'))
    return send_from_directory('.', 'kasir.html')


@app.route('/export.js')
def export_js():
    return send_from_directory('.', 'export.js')


@app.route('/api/info')
def info():
    return jsonify({'toko': NAMA_TOKO, 'alamat': ALAMAT_TOKO, 'telepon': TELP_TOKO})


# ============ AUTH ============
@app.route('/api/login', methods=['POST'])
def login():
    d = request.get_json(silent=True) or {}
    u = d.get('username', '').strip()
    if not u:
        return jsonify({'error': 'Username wajib diisi'}), 400
    db = get_db()
    row = db.execute("SELECT * FROM users WHERE username=?", (u,)).fetchone()
    if not row or not check_password_hash(row['password'], d.get('password', '')):
        return jsonify({'error': 'Username atau password salah'}), 401
    session.permanent = True
    session['username'] = row['username']
    session['role'] = row['role']
    session['nama'] = row['nama']
    audit(db, 'Login', u, row['role'])
    db.commit()
    return jsonify({'success': True, 'role': row['role'], 'nama': row['nama']})


@app.route('/api/logout', methods=['POST'])
def logout():
    if 'username' in session:
        db = get_db()
        audit(db, 'Logout', session['username'])
        db.commit()
    session.clear()
    return jsonify({'success': True})


@app.route('/api/me')
@login_required
def me():
    return jsonify({
        'username': session['username'],
        'role': session.get('role', 'pegawai'),
        'nama': session.get('nama', session['username'])
    })


@app.route('/api/change-password', methods=['POST'])
@login_required
def change_password():
    d = request.get_json(silent=True) or {}
    new = d.get('new', '')
    if len(new) < 4:
        return jsonify({'error': 'Password baru minimal 4 karakter'}), 400
    db = get_db()
    u = db.execute("SELECT * FROM users WHERE username=?", (session['username'],)).fetchone()
    if not u or not check_password_hash(u['password'], d.get('old', '')):
        return jsonify({'error': 'Password lama salah'}), 400
    db.execute("UPDATE users SET password=? WHERE id=?", (generate_password_hash(new), u['id']))
    audit(db, 'Ganti Password', u['username'])
    db.commit()
    trigger_backup(f"Ganti password {u['username']}")
    return jsonify({'success': True})


# ============ USER MANAGEMENT ============
@app.route('/api/users', methods=['GET'])
@admin_required
def get_users():
    db = get_db()
    users = rows(db.execute("""SELECT u.username,u.nama,u.role,u.created_at,
        (SELECT GROUP_CONCAT(c.id||':'||c.nama, ',') FROM user_categories uc 
         JOIN categories c ON c.id=uc.category_id WHERE uc.user_id=u.id) AS allowed_categories
        FROM users u WHERE u.role<>'admin' ORDER BY u.nama"""))
    # Parse allowed_categories dari string "id:nama,id:nama" ke list
    for u in users:
        if u['allowed_categories']:
            u['allowed_categories'] = [
                {'id': int(x.split(':')[0]), 'nama': x.split(':', 1)[1]}
                for x in u['allowed_categories'].split(',')
            ]
        else:
            u['allowed_categories'] = []  # Kosong = akses semua
    return jsonify({'pegawai': users})


@app.route('/api/users', methods=['POST'])
@admin_required
def create_user():
    d = request.get_json(silent=True) or {}
    u = d.get('username', '').strip().lower()
    pw = d.get('password', '')
    nama = d.get('nama', '').strip() or u
    role = d.get('role', 'pegawai')
    allowed_categories = d.get('allowed_categories', [])  # List of category IDs
    
    if role not in ('pegawai', 'kasir'):
        return jsonify({'error': 'Role tidak valid'}), 400
    if not u or not pw or u == ADMIN_USERNAME or len(u) < 3 or len(pw) < 4:
        return jsonify({'error': 'Data tidak valid'}), 400
    
    db = get_db()
    try:
        cur = db.execute("INSERT INTO users(username,password,nama,role,created_at) VALUES(?,?,?,?,?)",
                         (u, generate_password_hash(pw), nama, role, now_iso()))
        user_id = cur.lastrowid
        
        # Simpan allowed_categories (hanya untuk kasir)
        if role == 'kasir' and allowed_categories:
            for cat_id in allowed_categories:
                try:
                    cat_id = int(cat_id)
                    db.execute("INSERT INTO user_categories(user_id,category_id) VALUES(?,?)",
                               (user_id, cat_id))
                except (ValueError, sqlite3.IntegrityError):
                    pass
        
        audit(db, 'Tambah Akun', u, f'{nama} ({role})')
        db.commit()
    except sqlite3.IntegrityError:
        db.rollback()
        return jsonify({'error': 'Username sudah terdaftar'}), 400
    
    trigger_backup(f'Tambah {role} @{u}')
    return jsonify({'success': True})


@app.route('/api/users/<username>', methods=['PUT'])
@admin_required
def update_user(username):
    d = request.get_json(silent=True) or {}
    db = get_db()
    u = db.execute("SELECT * FROM users WHERE username=? AND role<>'admin'", (username,)).fetchone()
    if not u:
        return jsonify({'error': 'Akun tidak ditemukan'}), 404
    
    nama = d.get('nama', '').strip() or u['nama']
    role = d.get('role', u['role'])
    allowed_categories = d.get('allowed_categories', None)  # None = tidak diupdate
    
    if role not in ('pegawai', 'kasir'):
        return jsonify({'error': 'Role tidak valid'}), 400
    
    db.execute("UPDATE users SET nama=?,role=? WHERE id=?", (nama, role, u['id']))
    
    pw = d.get('password', '')
    if pw:
        if len(pw) < 4:
            return jsonify({'error': 'Password minimal 4 karakter'}), 400
        db.execute("UPDATE users SET password=? WHERE id=?", (generate_password_hash(pw), u['id']))
    
    # Update allowed_categories jika disediakan
    if allowed_categories is not None:
        # Hapus semua kategori lama
        db.execute("DELETE FROM user_categories WHERE user_id=?", (u['id'],))
        # Tambahkan kategori baru (hanya untuk kasir)
        if role == 'kasir':
            for cat_id in allowed_categories:
                try:
                    cat_id = int(cat_id)
                    db.execute("INSERT INTO user_categories(user_id,category_id) VALUES(?,?)",
                               (u['id'], cat_id))
                except (ValueError, sqlite3.IntegrityError):
                    pass
    
    audit(db, 'Edit Akun', username, f'{nama} ({role})')
    db.commit()
    trigger_backup(f'Edit akun @{username}')
    return jsonify({'success': True})


@app.route('/api/users/<username>', methods=['DELETE'])
@admin_required
def delete_user(username):
    if username == ADMIN_USERNAME:
        return jsonify({'error': 'Tidak bisa menghapus admin'}), 400
    db = get_db()
    if db.execute("DELETE FROM users WHERE username=? AND role<>'admin'", (username,)).rowcount == 0:
        return jsonify({'error': 'Akun tidak ditemukan'}), 404
    # Hapus juga user_categories
    user = db.execute("SELECT id FROM users WHERE username=?", (username,)).fetchone()
    if user:
        db.execute("DELETE FROM user_categories WHERE user_id=?", (user['id'],))
    audit(db, 'Hapus Akun', username)
    db.commit()
    trigger_backup(f'Hapus akun @{username}')
    return jsonify({'success': True})


# ============ KATEGORI ============
@app.route('/api/categories', methods=['GET'])
@login_required
def get_categories():
    db = get_db()
    
    # Untuk kasir, hanya tampilkan kategori yang diizinkan
    if session.get('role') == 'kasir':
        allowed = rows(db.execute("""SELECT category_id FROM user_categories WHERE user_id=(
            SELECT id FROM users WHERE username=?)""", (session['username'],)))
        if allowed:  # Kasir punya batasan
            cat_ids = [a['category_id'] for a in allowed]
            placeholders = ','.join('?' * len(cat_ids))
            return jsonify(rows(db.execute(f"""SELECT c.id,c.nama,
                (SELECT COUNT(*) FROM products p WHERE p.kategori_id=c.id) AS jumlah
                FROM categories c WHERE c.id IN ({placeholders})
                ORDER BY c.nama COLLATE NOCASE""", cat_ids)))
        # else: kasir tidak punya batasan → tampilkan semua
    
    # Admin/Pegawai/Kasir tanpa batasan → tampilkan semua
    return jsonify(rows(db.execute("""SELECT c.id,c.nama,
        (SELECT COUNT(*) FROM products p WHERE p.kategori_id=c.id) AS jumlah
        FROM categories c ORDER BY c.nama COLLATE NOCASE""")))


@app.route('/api/categories', methods=['POST'])
@admin_required
def create_category():
    nama = (request.get_json(silent=True) or {}).get('nama', '').strip()
    if not nama:
        return jsonify({'error': 'Nama kategori wajib'}), 400
    db = get_db()
    try:
        db.execute("INSERT INTO categories(nama,created_at) VALUES(?,?)", (nama, now_iso()))
        audit(db, 'Tambah Kategori', nama)
        db.commit()
    except sqlite3.IntegrityError:
        db.rollback()
        return jsonify({'error': 'Kategori sudah ada'}), 400
    trigger_backup(f'Tambah kategori {nama}')
    return jsonify({'success': True})


@app.route('/api/categories/<int:cid>', methods=['PUT'])
@admin_required
def update_category(cid):
    nama = (request.get_json(silent=True) or {}).get('nama', '').strip()
    if not nama:
        return jsonify({'error': 'Nama kategori wajib'}), 400
    db = get_db()
    try:
        if db.execute("UPDATE categories SET nama=? WHERE id=?", (nama, cid)).rowcount == 0:
            return jsonify({'error': 'Kategori tidak ditemukan'}), 404
        audit(db, 'Edit Kategori', nama)
        db.commit()
    except sqlite3.IntegrityError:
        db.rollback()
        return jsonify({'error': 'Nama kategori sudah dipakai'}), 400
    return jsonify({'success': True})


@app.route('/api/categories/<int:cid>', methods=['DELETE'])
@admin_required
def delete_category(cid):
    db = get_db()
    c = db.execute("SELECT nama FROM categories WHERE id=?", (cid,)).fetchone()
    if not c:
        return jsonify({'error': 'Kategori tidak ditemukan'}), 404
    db.execute("DELETE FROM categories WHERE id=?", (cid,))
    audit(db, 'Hapus Kategori', c['nama'])
    db.commit()
    return jsonify({'success': True})


# ============ PRODUK ============
@app.route('/api/products', methods=['GET'])
@login_required
def get_products():
    db = get_db()
    q = request.args.get('q', '').strip()
    
    # Base query
    sql = "SELECT p.*,c.nama AS kategori_nama FROM products p LEFT JOIN categories c ON c.id=p.kategori_id"
    where_clauses = []
    params = []
    
    # Filter pencarian
    if q:
        where_clauses.append("(p.nama LIKE ? OR p.kode LIKE ? OR p.barcode LIKE ?)")
        params.extend([f'%{q}%'] * 3)
    
    # Filter kategori untuk kasir
    if session.get('role') == 'kasir':
        allowed = rows(db.execute("""SELECT category_id FROM user_categories WHERE user_id=(
            SELECT id FROM users WHERE username=?)""", (session['username'],)))
        if allowed:  # Jika kasir punya batasan kategori
            cat_ids = [a['category_id'] for a in allowed]
            placeholders = ','.join('?' * len(cat_ids))
            where_clauses.append(f"(p.kategori_id IN ({placeholders}) OR p.kategori_id IS NULL)")
            params.extend(cat_ids)
    
    if where_clauses:
        sql += " WHERE " + " AND ".join(where_clauses)
    
    sql += " ORDER BY p.nama COLLATE NOCASE"
    return jsonify(rows(db.execute(sql, params)))


@app.route('/api/products', methods=['POST'])
@admin_required
def create_product():
    d = request.get_json(silent=True) or {}
    nama = d.get('nama', '').strip()
    if not nama:
        return jsonify({'error': 'Nama produk wajib'}), 400
    db = get_db()
    kat = parse_int(d.get('kategori_id')) or None
    stok, smin = parse_qty(d.get('stok')), parse_qty(d.get('stok_min', 5))
    hb, hj = parse_int(d.get('harga_beli')), parse_int(d.get('harga_jual'))
    barcode = (d.get('barcode') or '').strip() or None
    if min(stok, smin, hb, hj) < 0:
        return jsonify({'error': 'Nilai tidak boleh negatif'}), 400
    kode = (d.get('kode') or '').strip() or None
    try:
        cur = db.execute("""INSERT INTO products(kode,barcode,nama,kategori_id,satuan,harga_beli,harga_jual,hpp_avg,stok,stok_min,created_at)
                            VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                         (kode, barcode, nama, kat, d.get('satuan', '').strip() or 'pcs',
                          hb, hj, hb if stok > 0 else 0, stok, smin, now_iso()))
        pid = cur.lastrowid
        if not kode:
            db.execute("UPDATE products SET kode=? WHERE id=?", (f'PRD-{pid:05d}', pid))
        audit(db, 'Tambah Produk', nama, f'Stok awal {stok:g}')
        db.commit()
    except sqlite3.IntegrityError:
        db.rollback()
        return jsonify({'error': 'Kode / barcode sudah dipakai'}), 400
    trigger_backup(f'Tambah produk {nama}')
    return jsonify({'success': True, 'id': pid})


@app.route('/api/products/<int:pid>', methods=['PUT'])
@admin_required
def update_product(pid):
    d = request.get_json(silent=True) or {}
    db = get_db()
    p = db.execute("SELECT * FROM products WHERE id=?", (pid,)).fetchone()
    if not p:
        return jsonify({'error': 'Produk tidak ditemukan'}), 404
    nama = d.get('nama', '').strip() or p['nama']
    kat = parse_int(d.get('kategori_id')) or None
    sat = d.get('satuan', '').strip() or p['satuan']
    hb = parse_int(d.get('harga_beli'), p['harga_beli'])
    hj = parse_int(d.get('harga_jual'), p['harga_jual'])
    stok = parse_qty(d.get('stok', p['stok']))
    smin = parse_qty(d.get('stok_min', p['stok_min']))
    barcode = (d.get('barcode') or '').strip() or None
    if min(hb, hj, stok, smin) < 0:
        return jsonify({'error': 'Nilai tidak boleh negatif'}), 400
    try:
        db.execute("""UPDATE products SET barcode=?,nama=?,kategori_id=?,satuan=?,harga_beli=?,harga_jual=?,
                      stok=?,stok_min=? WHERE id=?""", (barcode, nama, kat, sat, hb, hj, stok, smin, pid))
        if stok != p['stok']:
            audit(db, 'Sesuaikan Stok', nama, f'{p["stok"]:g} → {stok:g}')
        audit(db, 'Edit Produk', nama)
        db.commit()
    except sqlite3.IntegrityError:
        db.rollback()
        return jsonify({'error': 'Barcode sudah dipakai produk lain'}), 400
    trigger_backup(f'Edit produk {nama}')
    return jsonify({'success': True})


@app.route('/api/products/<int:pid>', methods=['DELETE'])
@admin_required
def delete_product(pid):
    db = get_db()
    p = db.execute("SELECT nama FROM products WHERE id=?", (pid,)).fetchone()
    if not p:
        return jsonify({'error': 'Produk tidak ditemukan'}), 404
    try:
        db.execute("DELETE FROM products WHERE id=?", (pid,))
        audit(db, 'Hapus Produk', p['nama'])
        db.commit()
    except sqlite3.IntegrityError:
        db.rollback()
        return jsonify({'error': 'Produk sudah dipakai di transaksi'}), 400
    trigger_backup(f'Hapus produk {p["nama"]}')
    return jsonify({'success': True})


@app.route('/api/products/<int:pid>/kartu', methods=['GET'])
@staff_required
def kartu_stok(pid):
    db = get_db()
    p = db.execute("SELECT * FROM products WHERE id=?", (pid,)).fetchone()
    if not p:
        return jsonify({'error': 'Produk tidak ditemukan'}), 404
    mv = rows(db.execute("""SELECT t.tanggal,t.kode,t.jenis,t.created_by,i.qty,i.harga,i.hpp,i.total
        FROM transaction_items i JOIN transactions t ON t.id=i.transaksi_id
        WHERE i.product_id=? AND t.jenis IN ('Pembelian','Penjualan')
        ORDER BY t.tanggal,t.id""", (pid,)))
    saldo = 0.0
    for m in mv:
        masuk = m['qty'] if m['jenis'] == 'Pembelian' else 0
        keluar = m['qty'] if m['jenis'] == 'Penjualan' else 0
        saldo += masuk - keluar
        m.update(masuk=masuk, keluar=keluar, saldo=saldo)
    return jsonify({'produk': dict(p), 'mutasi': mv[::-1], 'saldo_transaksi': saldo,
                    'selisih': round(p['stok'] - saldo, 4)})


# ============ BUKU CATATAN (PELANGGAN) ============
@app.route('/api/contacts', methods=['GET'])
@login_required
def get_contacts():
    show_lunas = request.args.get('tampilkan_lunas', '0') == '1'
    sql = SALDO_SQL
    if not show_lunas:
        sql += " WHERE saldo > 0"
    sql += " ORDER BY c.nama COLLATE NOCASE"
    return jsonify(rows(get_db().execute(sql)))


@app.route('/api/contacts', methods=['POST'])
@login_required
def create_contact():
    d = request.get_json(silent=True) or {}
    nama = d.get('nama', '').strip()
    if not nama:
        return jsonify({'error': 'Nama pelanggan wajib'}), 400
    db = get_db()
    if db.execute("SELECT id FROM contacts WHERE lower(nama)=lower(?)", (nama,)).fetchone():
        return jsonify({'error': 'Nama pelanggan sudah ada'}), 400
    cur = db.execute("INSERT INTO contacts(nama,tipe,telepon,alamat,created_at) VALUES(?,?,?,?,?)",
                     (nama, 'pelanggan', d.get('telepon', '').strip(), d.get('alamat', '').strip(), now_iso()))
    audit(db, 'Tambah Pelanggan', nama)
    db.commit()
    trigger_backup(f'Tambah pelanggan {nama}')
    return jsonify({'success': True, 'id': cur.lastrowid})


@app.route('/api/contacts/<int:cid>', methods=['PUT'])
@staff_required
def update_contact(cid):
    d = request.get_json(silent=True) or {}
    db = get_db()
    c = db.execute("SELECT * FROM contacts WHERE id=?", (cid,)).fetchone()
    if not c:
        return jsonify({'error': 'Pelanggan tidak ditemukan'}), 404
    nama = d.get('nama', '').strip() or c['nama']
    db.execute("UPDATE contacts SET nama=?,telepon=?,alamat=? WHERE id=?",
               (nama, d.get('telepon', '').strip(), d.get('alamat', '').strip(), cid))
    audit(db, 'Edit Pelanggan', nama)
    db.commit()
    return jsonify({'success': True})


@app.route('/api/contacts/<int:cid>', methods=['DELETE'])
@admin_required
def delete_contact(cid):
    db = get_db()
    c = db.execute("SELECT nama FROM contacts WHERE id=?", (cid,)).fetchone()
    if not c:
        return jsonify({'error': 'Pelanggan tidak ditemukan'}), 404
    try:
        db.execute("DELETE FROM contacts WHERE id=?", (cid,))
        audit(db, 'Hapus Pelanggan', c['nama'])
        db.commit()
    except sqlite3.IntegrityError:
        db.rollback()
        return jsonify({'error': 'Pelanggan punya riwayat transaksi'}), 400
    return jsonify({'success': True})


@app.route('/api/contacts/<int:cid>/ledger', methods=['GET'])
@login_required
def contact_ledger(cid):
    db = get_db()
    c = db.execute(SALDO_SQL + " WHERE c.id=?", (cid,)).fetchone()
    if not c:
        return jsonify({'error': 'Pelanggan tidak ditemukan'}), 404
    all_trx = rows(db.execute("""SELECT id,kode,tanggal,jenis,total,dibayar,(total-dibayar) AS sisa,keterangan
        FROM transactions WHERE contact_id=? AND jenis='Penjualan' ORDER BY tanggal DESC,id DESC""", (cid,)))
    all_trx = attach_items(db, all_trx)
    pays = rows(db.execute("""SELECT p.*,t.kode FROM payments p LEFT JOIN transactions t ON t.id=p.transaksi_id
        WHERE p.contact_id=? ORDER BY p.tanggal DESC,p.id DESC""", (cid,)))
    return jsonify({
        'contact': dict(c),
        'saldo': c['saldo'],
        'all_transactions': all_trx,
        'payments': pays
    })


@app.route('/api/contacts/<int:cid>/payments', methods=['POST'])
@login_required
def add_contact_payment(cid):
    d = request.get_json(silent=True) or {}
    db = get_db()
    c = db.execute(SALDO_SQL + " WHERE c.id=?", (cid,)).fetchone()
    if not c:
        return jsonify({'error': 'Pelanggan tidak ditemukan'}), 404
    jumlah = parse_int(d.get('jumlah'))
    tgl = d.get('tanggal') or date.today().isoformat()
    if jumlah <= 0 or not valid_date(tgl) or jumlah > c['saldo']:
        return jsonify({'error': 'Data tidak valid'}), 400
    rem, touched = jumlah, []
    for t in rows(db.execute("""SELECT id,kode,total,dibayar FROM transactions
            WHERE contact_id=? AND jenis='Penjualan' AND total>dibayar ORDER BY tanggal,id""", (cid,))):
        if rem <= 0:
            break
        take = min(rem, t['total'] - t['dibayar'])
        db.execute("""INSERT INTO payments(contact_id,transaksi_id,tanggal,jumlah,keterangan,created_by,created_at)
                      VALUES(?,?,?,?,?,?,?)""",
                   (cid, t['id'], tgl, take, d.get('keterangan', '').strip(), session['username'], now_iso()))
        recalc_paid(db, t['id'])
        touched.append(t['kode'])
        rem -= take
    audit(db, 'Pelunasan Piutang', c['nama'], f'{fmt_rp(jumlah)} → {", ".join(touched)}')
    db.commit()
    trigger_backup(f'Pelunasan {c["nama"]} {fmt_rp(jumlah)}')
    return jsonify({'success': True, 'lunas': touched})


@app.route('/api/payments/<int:pid>', methods=['DELETE'])
@admin_required
def delete_payment(pid):
    db = get_db()
    p = db.execute("SELECT * FROM payments WHERE id=?", (pid,)).fetchone()
    if not p:
        return jsonify({'error': 'Pembayaran tidak ditemukan'}), 404
    db.execute("DELETE FROM payments WHERE id=?", (pid,))
    if p['transaksi_id']:
        recalc_paid(db, p['transaksi_id'])
    audit(db, 'Hapus Pembayaran', str(pid), fmt_rp(p['jumlah']))
    db.commit()
    return jsonify({'success': True})


# ============ TRANSAKSI ============
@app.route('/api/transaksi', methods=['GET'])
@login_required
def get_transaksi():
    db = get_db()
    w, p = trx_filter()
    data = rows(db.execute(f"""SELECT t.*,c.nama AS contact_nama FROM transactions t
        LEFT JOIN contacts c ON c.id=t.contact_id
        WHERE {w} ORDER BY t.tanggal DESC,t.id DESC LIMIT 1000""", p))
    return jsonify(attach_items(db, data))


def _parse_payload(db, d):
    tgl = d.get('tanggal') or date.today().isoformat()
    jenis = d.get('jenis', '')
    ket = d.get('keterangan', '').strip()
    if not valid_date(tgl) or jenis not in SEMUA_JENIS:
        raise ValueError('Data tidak valid')
    if session.get('role') == 'kasir' and jenis != 'Penjualan':
        raise ValueError('Kasir hanya dapat membuat transaksi Penjualan')
    if jenis in JENIS_PENGELUARAN:
        total = parse_int(d.get('total'))
        if total <= 0:
            raise ValueError('Total pengeluaran harus > 0')
        return dict(tanggal=tgl, jenis=jenis, keterangan=ket, contact_id=None, items=[],
                    subtotal=total, diskon=0, total=total, dibayar_awal=total, diterima=total, kembalian=0)
    items = build_items(db, d.get('items'))
    subtotal = sum(i['total'] for i in items)
    diskon = parse_int(d.get('diskon'))
    if diskon < 0 or diskon > subtotal:
        raise ValueError('Diskon tidak valid')
    total = subtotal - diskon
    if total <= 0:
        raise ValueError('Total harus > 0')
    awal = validate_payment(total, d.get('metode', 'tunai'), d.get('dibayar'))
    diterima = parse_int(d.get('diterima'), awal)
    if diterima < awal:
        diterima = awal
    kembalian = max(0, diterima - total) if awal >= total else 0

    # ===== Pelanggan hanya disimpan jika transaksi BELUM LUNAS =====
    cid = None
    if jenis == 'Penjualan':
        nama = (d.get('contact_nama') or '').strip()
        sisa = total - awal
        if sisa > 0:
            if not nama:
                raise ValueError('Isi nama pelanggan untuk transaksi belum lunas')
            cid = get_or_create_pelanggan(db, nama)
    elif jenis == 'Pembelian':
        cid = None

    return dict(tanggal=tgl, jenis=jenis, keterangan=ket, contact_id=cid, items=items,
                subtotal=subtotal, diskon=diskon, total=total, dibayar_awal=awal,
                diterima=diterima, kembalian=kembalian)


def _insert_items(db, tid, items):
    for it in items:
        db.execute("""INSERT INTO transaction_items(transaksi_id,product_id,nama_produk,qty,harga,total)
                      VALUES(?,?,?,?,?,?)""",
                   (tid, it['product_id'], it['nama_produk'], it['qty'], it['harga'], it['total']))


def _price_memory(db, jenis, items):
    col = 'harga_jual' if jenis == 'Penjualan' else 'harga_beli'
    for it in items:
        if it['harga'] > 0:
            db.execute(f"UPDATE products SET {col}=? WHERE id=?", (it['harga'], it['product_id']))


@app.route('/api/transaksi', methods=['POST'])
@login_required
def add_transaksi():
    db = get_db()
    payload = request.get_json(silent=True) or {}
    key = submit_key(session['username'], payload)
    dup = submit_duplicate(key)
    if dup:
        dup['duplicate'] = True
        return jsonify(dup)
    try:
        d = _parse_payload(db, payload)
        if d['jenis'] == 'Penjualan':
            check_stock(db, d['items'])
        sumber = 'kasir' if payload.get('sumber') == 'kasir' else 'form'
        cur = db.execute("""INSERT INTO transactions
            (tanggal,jenis,contact_id,keterangan,subtotal,diskon,total,dibayar,dibayar_awal,diterima,kembalian,sumber,created_by,created_at)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                         (d['tanggal'], d['jenis'], d['contact_id'], d['keterangan'], d['subtotal'],
                          d['diskon'], d['total'], d['dibayar_awal'], d['dibayar_awal'],
                          d['diterima'], d['kembalian'], sumber, session['username'], now_iso()))
        tid = cur.lastrowid
        kode = f'TRX-{tid:06d}'
        db.execute("UPDATE transactions SET kode=? WHERE id=?", (kode, tid))
        _insert_items(db, tid, d['items'])
        apply_stock(db, d['jenis'], d['items'], +1)
        _price_memory(db, d['jenis'], d['items'])
        rebuild_hpp(db)
        audit(db, 'Tambah Transaksi', kode, f"{d['jenis']} {fmt_rp(d['total'])}, {len(d['items'])} item")
        db.commit()
    except ValueError as e:
        db.rollback()
        return jsonify({'error': str(e)}), 400
    except Exception as e:
        db.rollback()
        return jsonify({'error': f'Gagal menyimpan: {e}'}), 500
    row = db.execute("SELECT * FROM transactions WHERE id=?", (tid,)).fetchone()
    res = {'success': True, 'id': tid, 'kode': kode, 'total': d['total'],
           'diterima': row['diterima'], 'kembalian': row['kembalian']}
    submit_remember(key, res)
    trigger_backup(f"{d['jenis']} {kode} {fmt_rp(d['total'])} oleh {session['username']}")
    return jsonify(res)


@app.route('/api/transaksi/<int:tid>', methods=['PUT'])
@staff_required
def edit_transaksi(tid):
    db = get_db()
    old = db.execute("SELECT * FROM transactions WHERE id=?", (tid,)).fetchone()
    if not old:
        return jsonify({'error': 'Transaksi tidak ditemukan'}), 404
    ok, msg = can_edit(old)
    if not ok:
        return jsonify({'error': msg}), 403
    oi = rows(db.execute("SELECT * FROM transaction_items WHERE transaksi_id=?", (tid,)))
    try:
        d = _parse_payload(db, request.get_json(silent=True) or {})
        apply_stock(db, old['jenis'], oi, -1)
        if d['jenis'] == 'Penjualan':
            check_stock(db, d['items'])
        db.execute("""UPDATE transactions SET tanggal=?,jenis=?,contact_id=?,keterangan=?,subtotal=?,diskon=?,
                      total=?,dibayar_awal=?,diterima=?,kembalian=?,edited_by=?,edited_at=? WHERE id=?""",
                   (d['tanggal'], d['jenis'], d['contact_id'], d['keterangan'], d['subtotal'], d['diskon'],
                    d['total'], d['dibayar_awal'], d['diterima'], d['kembalian'], session['username'], now_iso(), tid))
        db.execute("DELETE FROM transaction_items WHERE transaksi_id=?", (tid,))
        _insert_items(db, tid, d['items'])
        recalc_paid(db, tid)
        apply_stock(db, d['jenis'], d['items'], +1)
        _price_memory(db, d['jenis'], d['items'])
        rebuild_hpp(db)
        audit(db, 'Edit Transaksi', old['kode'], f"{d['jenis']} {fmt_rp(d['total'])}")
        db.commit()
    except ValueError as e:
        db.rollback()
        return jsonify({'error': str(e)}), 400
    except Exception as e:
        db.rollback()
        return jsonify({'error': f'Gagal menyimpan: {e}'}), 500
    trigger_backup(f"Edit {old['kode']} oleh {session['username']}")
    return jsonify({'success': True, 'kode': old['kode']})


@app.route('/api/transaksi/<int:tid>/payments', methods=['POST'])
@login_required
def add_trx_payment(tid):
    d = request.get_json(silent=True) or {}
    db = get_db()
    t = db.execute("SELECT * FROM transactions WHERE id=?", (tid,)).fetchone()
    if not t:
        return jsonify({'error': 'Transaksi tidak ditemukan'}), 404
    sisa = t['total'] - t['dibayar']
    if sisa <= 0:
        return jsonify({'error': 'Transaksi ini sudah lunas'}), 400
    jumlah = parse_int(d.get('jumlah'))
    tgl = d.get('tanggal') or date.today().isoformat()
    if jumlah <= 0 or jumlah > sisa or not valid_date(tgl):
        return jsonify({'error': 'Data tidak valid'}), 400
    db.execute("""INSERT INTO payments(contact_id,transaksi_id,tanggal,jumlah,keterangan,created_by,created_at)
                  VALUES(?,?,?,?,?,?,?)""",
               (t['contact_id'], tid, tgl, jumlah, d.get('keterangan', '').strip(), session['username'], now_iso()))
    recalc_paid(db, tid)
    b = db.execute("SELECT dibayar,total FROM transactions WHERE id=?", (tid,)).fetchone()
    status = 'Lunas' if b['dibayar'] >= b['total'] else 'Sebagian'
    audit(db, 'Pelunasan Transaksi', t['kode'], f'{fmt_rp(jumlah)} → {status}')
    db.commit()
    trigger_backup(f'Pelunasan {t["kode"]} {fmt_rp(jumlah)}')
    return jsonify({'success': True, 'status': status, 'sisa': b['total'] - b['dibayar']})


@app.route('/api/transaksi/<int:tid>', methods=['DELETE'])
@login_required
def delete_transaksi(tid):
    db = get_db()
    t = db.execute("SELECT * FROM transactions WHERE id=?", (tid,)).fetchone()
    if not t:
        return jsonify({'error': 'Transaksi tidak ditemukan'}), 404

    ok, msg = can_delete(t)
    if not ok:
        return jsonify({'error': msg}), 403

    items = rows(db.execute("SELECT * FROM transaction_items WHERE transaksi_id=?", (tid,)))
    apply_stock(db, t['jenis'], items, -1)
    db.execute("DELETE FROM payments WHERE transaksi_id=?", (tid,))
    db.execute("DELETE FROM transactions WHERE id=?", (tid,))
    rebuild_hpp(db)
    audit(db, 'Hapus Transaksi', t['kode'], fmt_rp(t['total']))
    db.commit()
    trigger_backup(f"Hapus {t['kode']} oleh {session['username']}")
    return jsonify({'success': True})


@app.route('/api/transaksi', methods=['DELETE'])
@admin_required
def reset_transaksi():
    db = get_db()
    allt = rows(db.execute("SELECT * FROM transactions"))
    for t in allt:
        items = rows(db.execute("SELECT * FROM transaction_items WHERE transaksi_id=?", (t['id'],)))
        apply_stock(db, t['jenis'], items, -1)
    db.execute("DELETE FROM transaction_items")
    db.execute("DELETE FROM payments")
    db.execute("DELETE FROM transactions")
    try:
        for n in ('transactions', 'transaction_items', 'payments'):
            db.execute("DELETE FROM sqlite_sequence WHERE name=?", (n,))
    except sqlite3.OperationalError:
        pass
    rebuild_hpp(db)
    audit(db, 'RESET DATA', 'semua', f'{len(allt)} transaksi dihapus')
    db.commit()
    trigger_backup(f'⚠️ RESET oleh {session["username"]}')
    return jsonify({'success': True})


# ============ DASHBOARD ============
@app.route('/api/dashboard', methods=['GET'])
@staff_required
def dashboard_data():
    db = get_db()
    try:
        hari = int(request.args.get('hari', 7))
    except ValueError:
        hari = 7
    s = ringkas(db)
    today = date.today().isoformat()
    td = db.execute("""SELECT COUNT(*) c,
        COALESCE(SUM(CASE WHEN jenis='Penjualan' THEN total ELSE 0 END),0) jual
        FROM transactions WHERE tanggal=?""", (today,)).fetchone()
    stok = db.execute("SELECT COALESCE(SUM(stok),0) s,COUNT(*) c FROM products").fetchone()
    nilai = db.execute("SELECT COALESCE(SUM(stok*hpp_avg),0) v FROM products").fetchone()
    low = rows(db.execute("SELECT id,nama,stok,stok_min,satuan FROM products WHERE stok<=stok_min ORDER BY stok LIMIT 8"))
    piutang, hutang = piutang_hutang(db)
    if hari > 0:
        start = date.today() - timedelta(days=hari - 1)
        dates = [(start + timedelta(days=i)).isoformat() for i in range(hari)]
        grp = rows(db.execute("""SELECT tanggal,jenis,SUM(total) s FROM transactions
            WHERE jenis IN ('Pembelian','Penjualan') AND tanggal>=? GROUP BY tanggal,jenis""", (dates[0],)))
    else:
        grp = rows(db.execute("""SELECT tanggal,jenis,SUM(total) s FROM transactions
            WHERE jenis IN ('Pembelian','Penjualan') GROUP BY tanggal,jenis ORDER BY tanggal"""))
        dates = sorted({r['tanggal'] for r in grp})[-90:]
    pj = {r['tanggal']: r['s'] for r in grp if r['jenis'] == 'Penjualan'}
    pb = {r['tanggal']: r['s'] for r in grp if r['jenis'] == 'Pembelian'}
    recent = rows(db.execute("""SELECT t.id,t.kode,t.tanggal,t.jenis,t.total,t.dibayar,t.created_by,c.nama AS contact_nama,
        (SELECT COUNT(*) FROM transaction_items i WHERE i.transaksi_id=t.id) AS item_count
        FROM transactions t LEFT JOIN contacts c ON c.id=t.contact_id ORDER BY t.id DESC LIMIT 8"""))
    top = rows(db.execute("""SELECT i.nama_produk,SUM(i.qty) qty,SUM(i.total) nilai,
        SUM(i.total-i.hpp_total) laba FROM transaction_items i JOIN transactions t ON t.id=i.transaksi_id
        WHERE t.jenis='Penjualan' GROUP BY i.product_id ORDER BY qty DESC LIMIT 5"""))
    return jsonify({
        'total_transaksi': s['count'], 'hari_ini_transaksi': td['c'],
        'penjualan': s['penjualan'], 'pembelian': s['pembelian'], 'pengeluaran': s['pengeluaran'],
        'hpp': s['hpp'], 'laba_kotor': s['laba_kotor'], 'laba': s['laba_bersih'],
        'hari_ini_penjualan': td['jual'], 'stok_total': stok['s'], 'produk_count': stok['c'],
        'nilai_stok': nilai['v'], 'low_stock': low, 'piutang': piutang, 'hutang': hutang,
        'chart': {
            'labels': [datetime.strptime(x, '%Y-%m-%d').strftime('%d/%m') for x in dates],
            'penjualan': [pj.get(x, 0) for x in dates],
            'pembelian': [pb.get(x, 0) for x in dates]
        },
        'recent': recent, 'top': top
    })


# ============ LAPORAN ============
@app.route('/api/laporan', methods=['GET'])
@staff_required
def laporan():
    db = get_db()
    w, p = trx_filter()
    s = ringkas(db, w, p)
    grp = rows(db.execute(f"SELECT jenis,COUNT(*) c,COALESCE(SUM(total),0) s FROM transactions t WHERE {w} GROUP BY jenis", p))
    per = {j: {'count': 0, 'total': 0} for j in SEMUA_JENIS}
    for r in grp:
        per[r['jenis']] = {'count': r['c'], 'total': r['s']}
    qty = db.execute(f"""SELECT
        COALESCE(SUM(CASE WHEN t.jenis='Penjualan' THEN i.qty ELSE 0 END),0) terjual,
        COALESCE(SUM(CASE WHEN t.jenis='Pembelian' THEN i.qty ELSE 0 END),0) dibeli
        FROM transaction_items i JOIN transactions t ON t.id=i.transaksi_id WHERE {w}""", p).fetchone()
    data = rows(db.execute(f"""SELECT t.*,c.nama AS contact_nama FROM transactions t
        LEFT JOIN contacts c ON c.id=t.contact_id WHERE {w} ORDER BY t.tanggal DESC,t.id DESC LIMIT 5000""", p))
    attach_items(db, data)
    dari = request.args.get('dari', '')
    sampai = request.args.get('sampai', '')
    pw, pp = ['1=1'], []
    if valid_date(dari):
        pw.append('p.tanggal>=?')
        pp.append(dari)
    if valid_date(sampai):
        pw.append('p.tanggal<=?')
        pp.append(sampai)
    pays = rows(db.execute(f"""SELECT p.*,c.nama AS contact_nama,t.kode,t.jenis FROM payments p
        LEFT JOIN contacts c ON c.id=p.contact_id LEFT JOIN transactions t ON t.id=p.transaksi_id
        WHERE {' AND '.join(pw)} ORDER BY p.tanggal,p.id""", pp))
    piutang, hutang = piutang_hutang(db)
    s.update(terjual=qty['terjual'], dibeli=qty['dibeli'], per_jenis=per)
    return jsonify({
        'summary': s, 'piutang': piutang, 'hutang': hutang,
        'payments': pays, 'transaksi': data
    })


# ============ AUDIT & BACKUP ============
@app.route('/api/audit', methods=['GET'])
@admin_required
def get_audit():
    try:
        limit = min(500, int(request.args.get('limit', 200)))
    except ValueError:
        limit = 200
    return jsonify(rows(get_db().execute("SELECT * FROM audit_logs ORDER BY id DESC LIMIT ?", (limit,))))


@app.route('/api/backup-now', methods=['POST'])
@admin_required
def backup_now():
    ok, msg = send_telegram_backup_sync(f'Backup manual oleh {session["username"]}')
    if ok:
        db = get_db()
        audit(db, 'Backup Manual', 'Telegram')
        db.commit()
        return jsonify({'success': True})
    return jsonify({'error': msg}), 500


# ============ START ============
init_db()

if __name__ == '__main__':
    print('=' * 62)
    print('🏢 APLIKASI BISNIS v3.3 — http://localhost:5009')
    print(f'👑 Admin: {ADMIN_USERNAME} / {ADMIN_DEFAULT_PASSWORD}')
    print(f'🛒 Kasir: kasir1 / 1234')
    print('📦 HPP Average Cost | 🧾 Struk Thermal')
    print('🔒 Batasan Kategori per Kasir')
    print('=' * 62)
    app.run(host='0.0.0.0', port=5009, debug=False, threaded=True)