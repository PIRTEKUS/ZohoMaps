import sqlite3
import json
import os
from configparser import ConfigParser

config = ConfigParser()
config.read('config.ini')
# Safe section accessor — if config.ini is absent (AWS env-var-only deployments)
# this falls back to an empty dict so .get() returns '' gracefully.
_app_cfg = config['APP'] if config.has_section('APP') else {}
# Env var (injected by systemd) takes priority over config.ini
DB_URI = os.environ.get('DATABASE_URI') or _app_cfg.get('database_uri', 'sqlite:///database.db')

IS_POSTGRES = DB_URI.startswith('postgres')
if IS_POSTGRES:
    import pg8000.dbapi
    import ssl
    from urllib.parse import urlparse, parse_qs

def get_db_connection():
    if IS_POSTGRES:
        parsed = urlparse(DB_URI)
        # pg8000 does not parse sslmode from the URL automatically.
        # Build an ssl_context if sslmode=require is in the query string.
        qs = parse_qs(parsed.query)
        ssl_ctx = None
        if qs.get('sslmode', [''])[0] in ('require', 'verify-ca', 'verify-full'):
            ssl_ctx = ssl.create_default_context()
            ssl_ctx.check_hostname = False
            ssl_ctx.verify_mode = ssl.CERT_NONE
        conn = pg8000.dbapi.connect(
            user=parsed.username,
            password=parsed.password,
            host=parsed.hostname,
            port=parsed.port or 5432,
            database=parsed.path.lstrip('/'),
            ssl_context=ssl_ctx,
            timeout=60
        )
        conn.autocommit = True
        return conn
    else:
        conn = sqlite3.connect(DB_URI.replace('sqlite:///', ''), timeout=30.0) # Increase timeout
        conn.row_factory = sqlite3.Row
        # Enable WAL mode for better concurrency
        conn.execute('PRAGMA journal_mode=WAL;')
        return conn

def exec_query(conn, query, params=(), fetchone=False, fetchall=False):
    """Helper to execute queries compatibly across SQLite and Postgres."""
    if IS_POSTGRES:
        query = query.replace('?', '%s')
        
        # Dialect translation
        if 'INTEGER PRIMARY KEY AUTOINCREMENT' in query:
            query = query.replace('INTEGER PRIMARY KEY AUTOINCREMENT', 'SERIAL PRIMARY KEY')
            
        if 'INSERT OR REPLACE INTO global_settings' in query:
            query = query.replace('INSERT OR REPLACE INTO global_settings', 'INSERT INTO global_settings')
            if 'ON CONFLICT' not in query:
                query += ' ON CONFLICT(key) DO UPDATE SET value=EXCLUDED.value'
                
        if 'INSERT OR REPLACE INTO geocode_cache' in query:
            query = query.replace('INSERT OR REPLACE INTO geocode_cache', 'INSERT INTO geocode_cache')
            if 'ON CONFLICT' not in query:
                query += ' ON CONFLICT(address) DO UPDATE SET lat=EXCLUDED.lat, lng=EXCLUDED.lng'

    if IS_POSTGRES:
        c = conn.cursor()
    else:
        c = conn.cursor()
        
    c.execute(query, params)
    
    if IS_POSTGRES:
        if c.description:
            columns = [col[0] for col in c.description]
            if fetchone:
                row = c.fetchone()
                return dict(zip(columns, row)) if row else None
            if fetchall:
                return [dict(zip(columns, row)) for row in c.fetchall()]
        return c
    else:
        if fetchone:
            return c.fetchone()
        if fetchall:
            return c.fetchall()
        return c

def init_db():
    conn = get_db_connection()
    
    # Check current schema version
    exec_query(conn, "CREATE TABLE IF NOT EXISTS global_settings (key TEXT PRIMARY KEY, value TEXT)")
    row = exec_query(conn, "SELECT value FROM global_settings WHERE key = 'schema_version'", fetchone=True)
    schema_version = int(row['value']) if row else 0
    
    # Version 2 is the multi-tenant version
    if schema_version < 2:
        print("Migrating to schema version 2 (Multi-tenancy reset)...")
        # The user requested a clean start to fix constraint issues
        exec_query(conn, "DROP TABLE IF EXISTS module_config")
        exec_query(conn, "DROP TABLE IF EXISTS module_records")
        exec_query(conn, "DROP TABLE IF EXISTS module_config_old")
        exec_query(conn, "DROP TABLE IF EXISTS module_records_old")
        
        # Update version
        exec_query(conn, "INSERT OR REPLACE INTO global_settings (key, value) VALUES (?, ?)", ('schema_version', '2'))

    # Table for Module Configuration (Clean Slate)
    exec_query(conn, '''
        CREATE TABLE IF NOT EXISTS module_config (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id TEXT NOT NULL,
            module_name TEXT NOT NULL,
            location_type TEXT NOT NULL,
            field_mappings TEXT NOT NULL,
            marker_color TEXT NOT NULL,
            marker_icon TEXT NOT NULL DEFAULT 'pin',
            is_shared INTEGER NOT NULL DEFAULT 0,
            UNIQUE(user_id, module_name)
        )
    ''')

    if schema_version < 3:
        print("Migrating to schema version 3 (Shared Configs)...")
        try:
            if IS_POSTGRES:
                cols_data = exec_query(conn, "SELECT column_name FROM information_schema.columns WHERE table_name='module_config'", fetchall=True)
                cols = [col['column_name'] for col in cols_data]
            else:
                cols_data = exec_query(conn, "PRAGMA table_info(module_config)", fetchall=True)
                cols = [col[1] for col in cols_data]

            if 'is_shared' not in cols:
                exec_query(conn, "ALTER TABLE module_config ADD COLUMN is_shared INTEGER NOT NULL DEFAULT 0")
        except Exception as e:
            print(f"Migration error: {e}")
        exec_query(conn, "INSERT OR REPLACE INTO global_settings (key, value) VALUES (?, ?)", ('schema_version', '3'))

    # Table for Cached Zoho Records (Clean Slate)
    exec_query(conn, '''
        CREATE TABLE IF NOT EXISTS module_records (
            id TEXT,
            user_id TEXT NOT NULL,
            module_name TEXT,
            name TEXT,
            lat REAL,
            lng REAL,
            color TEXT,
            record_data TEXT,
            PRIMARY KEY (id, module_name, user_id)
        )
    ''')

    # Schema v4: add franchise_id column for global cache filtering
    if schema_version < 4:
        print("Migrating to schema version 4 (Global Nightly Cache)...")
        try:
            if IS_POSTGRES:
                cols_data = exec_query(conn, "SELECT column_name FROM information_schema.columns WHERE table_name='module_records'", fetchall=True)
                cols = [col['column_name'] for col in cols_data]
            else:
                cols_data = exec_query(conn, "PRAGMA table_info(module_records)", fetchall=True)
                cols = [col[1] for col in cols_data]

            if 'franchise_id' not in cols:
                exec_query(conn, "ALTER TABLE module_records ADD COLUMN franchise_id TEXT")
                print("  Added franchise_id column to module_records.")
        except Exception as e:
            print(f"Migration v4 error: {e}")
        # Create index for efficient global cache queries
        try:
            exec_query(conn, "CREATE INDEX IF NOT EXISTS idx_global_franchise ON module_records(user_id, franchise_id)")
        except Exception:
            pass
        exec_query(conn, "INSERT OR REPLACE INTO global_settings (key, value) VALUES (?, ?)", ('schema_version', '4'))

    # Table for Geocode Caching (Keep this, it's expensive to refill)
    exec_query(conn, '''
        CREATE TABLE IF NOT EXISTS geocode_cache (
            address TEXT PRIMARY KEY,
            lat REAL,
            lng REAL
        )
    ''')

    # Performance Monitoring Logs table
    exec_query(conn, '''
        CREATE TABLE IF NOT EXISTS performance_logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp REAL NOT NULL,
            endpoint TEXT NOT NULL,
            response_time_ms REAL NOT NULL,
            record_count INTEGER DEFAULT 0,
            user_id TEXT,
            status_code INTEGER DEFAULT 200
        )
    ''')

    # App Users table (records users who have logged into ZohoMap)
    exec_query(conn, '''
        CREATE TABLE IF NOT EXISTS app_users (
            id TEXT PRIMARY KEY,
            email TEXT,
            name TEXT,
            role TEXT,
            profile TEXT,
            last_login TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    ''')

    # Ensure unique index exists for safety and performance indexes
    try:
        exec_query(conn, "CREATE UNIQUE INDEX IF NOT EXISTS idx_user_module ON module_config (user_id, module_name)")
        exec_query(conn, "CREATE INDEX IF NOT EXISTS idx_mod_rec_user_module ON module_records(user_id, module_name)")
        exec_query(conn, "CREATE INDEX IF NOT EXISTS idx_mod_rec_spatial ON module_records(user_id, lat, lng)")
        exec_query(conn, "CREATE INDEX IF NOT EXISTS idx_mod_rec_franchise ON module_records(franchise_id)")
        exec_query(conn, "CREATE INDEX IF NOT EXISTS idx_perf_logs_ts ON performance_logs(timestamp)")
        exec_query(conn, "CREATE INDEX IF NOT EXISTS idx_perf_logs_ep ON performance_logs(endpoint)")
    except Exception as e:
        print(f"Index creation notice: {e}")

    # Prune old performance logs (older than 7 days)
    import time
    try:
        cutoff = time.time() - (7 * 86400)
        exec_query(conn, "DELETE FROM performance_logs WHERE timestamp < ?", (cutoff,))
    except Exception as e:
        print(f"Perf log prune notice: {e}")

    conn.commit()
    conn.close()

def repair_single_franchise_records(franchise_id):
    """Repair and ensure all records for a specific franchise are set to user_id='__global__' and have franchise_id populated."""
    conn = get_db_connection()
    repaired_counts = {}
    try:
        fid_str = str(franchise_id).strip()
        
        # Look up matching franchise names from cache
        cached_fr_raw = get_global_setting('cached_all_franchises', '[]')
        fid_names = {fid_str.lower()}
        try:
            for f in json.loads(cached_fr_raw):
                if str(f.get('id', '')) == fid_str:
                    if f.get('name'):
                        fid_names.add(str(f['name']).strip().lower())
        except Exception:
            pass

        # 1. Any record with franchise_id matching fid_str or one of its known names
        placeholders = ', '.join(['?' for _ in fid_names])
        rows = exec_query(conn, f"SELECT id, module_name, name, lat, lng, color, record_data, franchise_id FROM module_records WHERE franchise_id = ? OR LOWER(franchise_id) IN ({placeholders})", (fid_str,) + tuple(fid_names), fetchall=True) or []
        
        # 2. Also search for records where franchise_id IS NULL or empty but record_data contains this franchise ID or name
        null_rows = exec_query(conn, "SELECT id, module_name, name, lat, lng, color, record_data, franchise_id FROM module_records WHERE franchise_id IS NULL OR franchise_id = '' OR franchise_id = 'None'", fetchall=True) or []
        for nr in null_rows:
            try:
                rd = json.loads(nr['record_data']) if isinstance(nr['record_data'], str) else nr['record_data']
                found = False
                for ff in ['Franchise', 'Select_Your_Franchise1', 'Franchise_Name', 'Franchises', 'Assigned_Franchise', 'Franchise_Lookup']:
                    fval = rd.get(ff)
                    if isinstance(fval, list):
                        for item in fval:
                            if isinstance(item, dict):
                                if str(item.get('id', '')) == fid_str or str(item.get('name', '')).strip().lower() in fid_names:
                                    found = True
                                    break
                            elif str(item).strip().lower() in fid_names or str(item).strip() == fid_str:
                                found = True
                                break
                    elif isinstance(fval, dict):
                        if str(fval.get('id', '')) == fid_str or str(fval.get('name', '')).strip().lower() in fid_names:
                            found = True
                    elif fval and (str(fval).strip().lower() in fid_names or str(fval).strip() == fid_str):
                        found = True
                    if found:
                        break
                if found:
                    rows.append(nr)
            except Exception:
                pass

        if rows:
            if not IS_POSTGRES:
                exec_query(conn, 'BEGIN TRANSACTION')
            seen_tuples = set()
            unique_counts = {}
            for r in rows:
                key = (str(r['id']), r['module_name'])
                if key in seen_tuples:
                    continue
                seen_tuples.add(key)
                mod = r['module_name']
                unique_counts[mod] = unique_counts.get(mod, 0) + 1
                try:
                    rd = json.loads(r['record_data']) if isinstance(r['record_data'], str) else dict(r['record_data'])
                except Exception:
                    rd = {}
                rd['id'] = str(r['id'])
                rd['franchise_id'] = fid_str
                exec_query(conn, '''
                    INSERT INTO module_records (user_id, id, module_name, name, lat, lng, color, record_data, franchise_id)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(id, module_name, user_id) DO UPDATE SET
                        name=EXCLUDED.name,
                        lat=EXCLUDED.lat,
                        lng=EXCLUDED.lng,
                        color=EXCLUDED.color,
                        record_data=EXCLUDED.record_data,
                        franchise_id=EXCLUDED.franchise_id
                ''', (GLOBAL_USER, str(r['id']), r['module_name'], r['name'], r['lat'], r['lng'], r['color'],
                      json.dumps(rd), fid_str))
            if not IS_POSTGRES:
                conn.commit()
            repaired_counts = unique_counts
    except Exception as e:
        if not IS_POSTGRES:
            try:
                conn.rollback()
            except Exception:
                pass
        raise e
    finally:
        conn.close()

    return repaired_counts

def get_global_setting(key, default=None):
    conn = get_db_connection()
    row = exec_query(conn, 'SELECT value FROM global_settings WHERE key = ?', (key,), fetchone=True)
    conn.close()
    if row:
        return row['value']
    return default

def set_global_setting(key, value):
    conn = get_db_connection()
    exec_query(conn, '''
        INSERT INTO global_settings (key, value)
        VALUES (?, ?)
        ON CONFLICT(key) DO UPDATE SET value=EXCLUDED.value
    ''', (key, str(value)))
    conn.commit()
    conn.close()

def get_all_module_configs(user_id):
    conn = get_db_connection()
    configs = exec_query(conn, 'SELECT * FROM module_config WHERE user_id = ?', (str(user_id),), fetchall=True)
    conn.close()
    
    results = []
    for row in configs:
        r = dict(row)
        r['field_mappings'] = json.loads(r['field_mappings'])
        results.append(r)
    return results

def get_module_config(user_id, module_name):
    conn = get_db_connection()
    row = exec_query(conn, 'SELECT * FROM module_config WHERE user_id = ? AND module_name = ?', (str(user_id), module_name), fetchone=True)
    conn.close()
    if row:
        r = dict(row)
        r['field_mappings'] = json.loads(r['field_mappings'])
        return r
    return None

def save_module_config(user_id, module_name, location_type, field_mappings, marker_color, marker_icon='pin', is_shared=False):
    conn = get_db_connection()
    try:
        field_mappings_str = json.dumps(field_mappings)
        if is_shared:
            # Enforce at most ONE shared config per module_name across all users
            exec_query(
                conn,
                'UPDATE module_config SET is_shared = 0 WHERE module_name = ? AND user_id != ? AND is_shared = 1',
                (module_name, str(user_id))
            )

        exec_query(conn, '''
            INSERT INTO module_config (user_id, module_name, location_type, field_mappings, marker_color, marker_icon, is_shared)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(user_id, module_name) DO UPDATE SET
                location_type=EXCLUDED.location_type,
                field_mappings=EXCLUDED.field_mappings,
                marker_color=EXCLUDED.marker_color,
                marker_icon=EXCLUDED.marker_icon,
                is_shared=EXCLUDED.is_shared
        ''', (str(user_id), module_name, location_type, field_mappings_str, marker_color, marker_icon, 1 if is_shared else 0))

        if not IS_POSTGRES:
            conn.commit()
    finally:
        conn.close()


def _dedupe_shared_config_rows(rows, conn):
    """Deduplicate shared module_config rows by module_name, preferring Admin-owned rows."""
    if not rows:
        return []

    admin_uids = set()
    try:
        a_rows = exec_query(
            conn,
            "SELECT id FROM app_users WHERE LOWER(profile) IN ('administrator', 'admin') OR LOWER(role) IN ('administrator', 'admin')",
            fetchall=True
        )
        admin_uids = {str(r['id']).strip() for r in (a_rows or []) if r.get('id')}
    except Exception:
        admin_uids = set()

    chosen_by_module = {}
    order = []
    for row in rows:
        r = dict(row)
        mod = r.get('module_name')
        if not mod:
            continue
        uid = str(r.get('user_id') or '').strip()
        is_owner_admin = uid in admin_uids
        if mod not in chosen_by_module:
            order.append(mod)
            chosen_by_module[mod] = (r, is_owner_admin)
        else:
            _, prev_is_admin = chosen_by_module[mod]
            if is_owner_admin and not prev_is_admin:
                chosen_by_module[mod] = (r, True)

    results = []
    for mod in order:
        r, _ = chosen_by_module[mod]
        if isinstance(r.get('field_mappings'), str):
            r['field_mappings'] = json.loads(r['field_mappings'])
        results.append(r)
    return results


def get_shared_configs():
    conn = get_db_connection()
    try:
        configs = exec_query(conn, 'SELECT * FROM module_config WHERE is_shared = 1', fetchall=True)
        return _dedupe_shared_config_rows(configs, conn)
    finally:
        conn.close()


def get_effective_configs(user_id, is_admin=False):
    conn = get_db_connection()
    try:
        if not is_admin:
            # Standard users ONLY get configurations set and shared by admins.
            # Flushes any old private configs they might have to enforce the admin shared defaults.
            try:
                exec_query(conn, 'DELETE FROM module_config WHERE user_id = ? AND is_shared = 0', (str(user_id),))
                if not IS_POSTGRES:
                    conn.commit()
            except Exception:
                if not IS_POSTGRES:
                    conn.rollback()

            shared = exec_query(conn, 'SELECT * FROM module_config WHERE is_shared = 1', fetchall=True)
            return _dedupe_shared_config_rows(shared, conn)
        else:
            # Admin gets their own configs, plus deduplicated shared configs for modules they don't own
            own = exec_query(conn, 'SELECT * FROM module_config WHERE user_id = ?', (str(user_id),), fetchall=True)
            own_modules = set()
            results = []
            for row in (own or []):
                r = dict(row)
                mod = r.get('module_name')
                if not mod or mod in own_modules:
                    continue
                own_modules.add(mod)
                if isinstance(r.get('field_mappings'), str):
                    r['field_mappings'] = json.loads(r['field_mappings'])
                results.append(r)

            shared = exec_query(conn, 'SELECT * FROM module_config WHERE is_shared = 1 AND user_id != ?', (str(user_id),), fetchall=True)
            for r in _dedupe_shared_config_rows(shared, conn):
                if r.get('module_name') not in own_modules:
                    results.append(r)
            return results
    finally:
        conn.close()

def delete_module_config(user_id, module_name):
    conn = get_db_connection()
    exec_query(conn, 'DELETE FROM module_config WHERE user_id = ? AND module_name = ?', (str(user_id), module_name))
    conn.commit()
    conn.close()

def get_cached_geocode(address, conn=None):
    should_close = False
    if conn is None:
        conn = get_db_connection()
        should_close = True
    row = exec_query(conn, 'SELECT lat, lng FROM geocode_cache WHERE address = ?', (address,), fetchone=True)
    if should_close:
        conn.close()
    if row:
        return {'lat': row['lat'], 'lng': row['lng']}
    return None

def set_cached_geocode(address, lat, lng, conn=None):
    should_close = False
    if conn is None:
        conn = get_db_connection()
        should_close = True
    exec_query(conn, '''
        INSERT OR REPLACE INTO geocode_cache (address, lat, lng)
        VALUES (?, ?, ?)
    ''', (address, lat, lng))
    if not IS_POSTGRES:
        conn.commit()
    if should_close:
        conn.close()

def save_module_record(user_id, id, module_name, name, lat, lng, color, record_data):
    save_module_records_batch(user_id, [(id, module_name, name, lat, lng, color, record_data)])

def save_module_records_batch(user_id, records):
    conn = get_db_connection()
    try:
        exec_query(conn, 'BEGIN TRANSACTION')
        for rec in records:
            franchise_id = None
            if len(rec) == 8:
                id, module_name, name, lat, lng, color, record_data, franchise_id = rec
            else:
                id, module_name, name, lat, lng, color, record_data = rec
            exec_query(conn, '''
                INSERT INTO module_records (user_id, id, module_name, name, lat, lng, color, record_data, franchise_id)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id, module_name, user_id) DO UPDATE SET
                    name=EXCLUDED.name,
                    lat=EXCLUDED.lat,
                    lng=EXCLUDED.lng,
                    color=EXCLUDED.color,
                    record_data=EXCLUDED.record_data,
                    franchise_id=EXCLUDED.franchise_id
            ''', (str(user_id), str(id), module_name, name, lat, lng, color, json.dumps(record_data), franchise_id))
        conn.commit()
    except Exception as e:
        conn.rollback()
        raise e
    finally:
        conn.close()

def get_records_in_bounds(user_id, min_lat, max_lat, min_lng, max_lng):
    conn = get_db_connection()
    if min_lng > max_lng:
        query = '''
            SELECT * FROM module_records
            WHERE user_id = ? AND lat >= ? AND lat <= ?
            AND (lng >= ? OR lng <= ?)
            LIMIT 5000
        '''
        rows = exec_query(conn, query, (str(user_id), min_lat, max_lat, min_lng, max_lng), fetchall=True)
    else:
        query = '''
            SELECT * FROM module_records
            WHERE user_id = ? AND lat >= ? AND lat <= ?
            AND lng >= ? AND lng <= ?
            LIMIT 5000
        '''
        rows = exec_query(conn, query, (str(user_id), min_lat, max_lat, min_lng, max_lng), fetchall=True)
    conn.close()

    results = []
    for row in rows:
        r = dict(row)
        r['record_data'] = json.loads(r['record_data'])
        results.append(r)
    return results

def clear_module_records(user_id, module_name):
    conn = get_db_connection()
    exec_query(conn, 'DELETE FROM module_records WHERE user_id = ? AND module_name = ?', (str(user_id), module_name))
    conn.commit()
    conn.close()


def purge_user_cached_records(user_identifiers):
    """Purge cached coordinate rows from module_records for specific non-global user IDs/emails.

    Preserves hidden-record tombstones (lat IS NULL OR lng IS NULL) and never touches
    the shared global cache ('__global__' / 'global').
    """
    cleaned = []
    seen = set()
    for raw_uid in (user_identifiers or []):
        uid = str(raw_uid or '').strip()
        if not uid or uid.lower() in ('__global__', 'global'):
            continue
        candidates = [uid]
        if '@' in uid and uid.lower() != uid:
            candidates.append(uid.lower())
        for cand in candidates:
            if cand.lower() in ('__global__', 'global'):
                continue
            if cand not in seen:
                seen.add(cand)
                cleaned.append(cand)
    if not cleaned:
        return 0

    conn = get_db_connection()
    try:
        placeholders = ', '.join(['?' for _ in cleaned])
        cur = exec_query(
            conn,
            f"""DELETE FROM module_records
                WHERE user_id IN ({placeholders})
                  AND user_id NOT IN ('__global__', 'global')
                  AND lat IS NOT NULL AND lng IS NOT NULL""",
            tuple(cleaned)
        )
        if not IS_POSTGRES:
            conn.commit()
        return getattr(cur, 'rowcount', 0) or 0
    finally:
        conn.close()


def get_franchise_records_bounds(franchise_ids):
    """Return outlier-resistant {'min_lat', 'max_lat', 'min_lng', 'max_lng'} for franchise_ids.

    Uses per-franchise median + core-cluster (within +/-0.85 deg of median, P5..P95)
    so mis-geocoded international/out-of-state outliers never stretch auto-center bounds
    across the globe when no KML boundary polygon exists.
    """
    cleaned = []
    seen = set()
    for raw_fid in (franchise_ids or []):
        fid = str(raw_fid or '').strip()
        if not fid or fid.startswith('territory_'):
            continue
        if fid not in seen:
            seen.add(fid)
            cleaned.append(fid)
    if not cleaned:
        return None

    def _percentile(sorted_vals, pct):
        if not sorted_vals:
            return None
        idx = int(round((len(sorted_vals) - 1) * pct))
        idx = max(0, min(len(sorted_vals) - 1, idx))
        return sorted_vals[idx]

    conn = get_db_connection()
    try:
        placeholders = ', '.join(['?' for _ in cleaned])
        rows = exec_query(
            conn,
            f"""SELECT franchise_id, lat, lng
                FROM module_records
                WHERE user_id IN ('__global__', 'global')
                  AND franchise_id IN ({placeholders})
                  AND lat IS NOT NULL AND lng IS NOT NULL""",
            tuple(cleaned),
            fetchall=True
        )
        pts_by_fid = {}
        for row in (rows or []):
            fid = str(row['franchise_id'] or '').strip()
            try:
                lat = float(row['lat'])
                lng = float(row['lng'])
            except (ValueError, TypeError):
                continue
            if -90.0 <= lat <= 90.0 and -180.0 <= lng <= 180.0:
                pts_by_fid.setdefault(fid, []).append((lat, lng))

        if not pts_by_fid:
            return None

        union_min_lat = None
        union_max_lat = None
        union_min_lng = None
        union_max_lng = None
        primary_center_lat = None
        primary_center_lng = None
        primary_core_count = -1

        for pts in pts_by_fid.values():
            all_lats = sorted(p[0] for p in pts)
            all_lngs = sorted(p[1] for p in pts)
            med_lat = _percentile(all_lats, 0.5)
            med_lng = _percentile(all_lngs, 0.5)

            core = [
                p for p in pts
                if abs(p[0] - med_lat) <= 0.85 and abs(p[1] - med_lng) <= 0.85
            ]
            if len(core) >= 3:
                core_lats = sorted(p[0] for p in core)
                core_lngs = sorted(p[1] for p in core)
                f_min_lat = _percentile(core_lats, 0.05)
                f_max_lat = _percentile(core_lats, 0.95)
                f_min_lng = _percentile(core_lngs, 0.05)
                f_max_lng = _percentile(core_lngs, 0.95)
                c_lat = _percentile(core_lats, 0.5)
                c_lng = _percentile(core_lngs, 0.5)
            else:
                f_min_lat, f_max_lat = med_lat - 0.12, med_lat + 0.12
                f_min_lng, f_max_lng = med_lng - 0.15, med_lng + 0.15
                c_lat = med_lat
                c_lng = med_lng

            if (f_max_lat - f_min_lat) < 0.05:
                mid_lat = (f_min_lat + f_max_lat) / 2.0
                f_min_lat, f_max_lat = mid_lat - 0.05, mid_lat + 0.05
            if (f_max_lng - f_min_lng) < 0.05:
                mid_lng = (f_min_lng + f_max_lng) / 2.0
                f_min_lng, f_max_lng = mid_lng - 0.05, mid_lng + 0.05

            if len(core) > primary_core_count:
                primary_core_count = len(core)
                primary_center_lat = c_lat
                primary_center_lng = c_lng

            union_min_lat = f_min_lat if union_min_lat is None else min(union_min_lat, f_min_lat)
            union_max_lat = f_max_lat if union_max_lat is None else max(union_max_lat, f_max_lat)
            union_min_lng = f_min_lng if union_min_lng is None else min(union_min_lng, f_min_lng)
            union_max_lng = f_max_lng if union_max_lng is None else max(union_max_lng, f_max_lng)

        if union_min_lat is None:
            return None

        return {
            'min_lat': float(union_min_lat),
            'max_lat': float(union_max_lat),
            'min_lng': float(union_min_lng),
            'max_lng': float(union_max_lng),
            'center_lat': float(primary_center_lat),
            'center_lng': float(primary_center_lng),
        }
    finally:
        conn.close()

# ── Global Nightly Cache (user_id = '__global__') ─────────────────────────────

GLOBAL_USER = '__global__'

def clear_global_module_records(module_name):
    """Wipe the nightly-synced global cache for a single module."""
    conn = get_db_connection()
    exec_query(conn, 'DELETE FROM module_records WHERE user_id = ? AND module_name = ?',
               (GLOBAL_USER, module_name))
    conn.commit()
    conn.close()

def delete_stale_global_records(module_name, active_ids):
    """Delete all global cache records for a module that are NOT in the active_ids list.
    Returns the number of stale IDs deleted."""
    conn = get_db_connection()
    active_ids_set = {str(aid) for aid in active_ids}
    deleted_count = 0
    try:
        if not active_ids_set:
            exec_query(conn, "DELETE FROM module_records WHERE user_id = ? AND module_name = ?", (GLOBAL_USER, module_name))
        else:
            # Select current database record IDs for this module to find candidates for deletion
            rows = exec_query(conn, "SELECT id FROM module_records WHERE user_id = ? AND module_name = ?", (GLOBAL_USER, module_name), fetchall=True)
            db_ids = {str(row['id']) for row in rows}
            stale_ids = db_ids - active_ids_set

            if stale_ids:
                stale_ids_list = list(stale_ids)
                deleted_count = len(stale_ids_list)
                chunk_size = 500
                if not IS_POSTGRES:
                    exec_query(conn, 'BEGIN TRANSACTION')
                for i in range(0, len(stale_ids_list), chunk_size):
                    chunk = stale_ids_list[i:i+chunk_size]
                    placeholders = ', '.join(['?' for _ in chunk])
                    exec_query(
                        conn,
                        f"DELETE FROM module_records WHERE module_name = ? AND id IN ({placeholders}) AND (user_id = ? OR (lat IS NOT NULL AND lng IS NOT NULL))",
                        (module_name,) + tuple(chunk) + (GLOBAL_USER,)
                    )
                if not IS_POSTGRES:
                    conn.commit()
        return deleted_count
    except Exception as e:
        if not IS_POSTGRES:
            try:
                conn.rollback()
            except Exception:
                pass
        raise e
    finally:
        conn.close()


def delete_records_by_ids(module_name, record_ids):
    """Delete specific CRM record IDs across global and per-user caches for a module.
    Returns the number of unique IDs processed."""
    unique_ids = list({str(rid) for rid in (record_ids or []) if rid})
    if not unique_ids:
        return 0
    conn = get_db_connection()
    try:
        chunk_size = 500
        if not IS_POSTGRES:
            exec_query(conn, 'BEGIN TRANSACTION')
        for i in range(0, len(unique_ids), chunk_size):
            chunk = unique_ids[i:i+chunk_size]
            placeholders = ', '.join(['?' for _ in chunk])
            exec_query(
                conn,
                f"DELETE FROM module_records WHERE module_name = ? AND id IN ({placeholders})",
                (module_name,) + tuple(chunk)
            )
        if not IS_POSTGRES:
            conn.commit()
        return len(unique_ids)
    except Exception as e:
        if not IS_POSTGRES:
            try:
                conn.rollback()
            except Exception:
                pass
        raise e
    finally:
        conn.close()

def get_global_records_by_module(module_name):
    """Retrieve all global cache records for a specific module."""
    conn = get_db_connection()
    rows = exec_query(conn, "SELECT id, lat, lng, color, record_data, franchise_id, name FROM module_records WHERE user_id = ? AND module_name = ?", (GLOBAL_USER, module_name), fetchall=True)
    conn.close()
    
    results = []
    for row in rows:
        r = dict(row)
        r['record_data'] = json.loads(r['record_data'])
        results.append(r)
    return results

def get_global_records_sync_meta(module_name):
    """Lightweight metadata lookup for nightly sync: returns {str(id): modified_time_str}
    for global records that already have valid coordinates, avoiding loading full JSON blobs into RAM."""
    conn = get_db_connection()
    try:
        if IS_POSTGRES:
            query = """
                SELECT id, COALESCE((record_data::jsonb)->>'_modified_time', (record_data::jsonb)->>'Modified_Time') AS mod_time
                FROM module_records
                WHERE user_id = ? AND module_name = ? AND lat IS NOT NULL AND lng IS NOT NULL
            """
        else:
            query = """
                SELECT id, COALESCE(json_extract(record_data, '$._modified_time'), json_extract(record_data, '$.Modified_Time')) AS mod_time
                FROM module_records
                WHERE user_id = ? AND module_name = ? AND lat IS NOT NULL AND lng IS NOT NULL
            """
        rows = exec_query(conn, query, (GLOBAL_USER, module_name), fetchall=True)
        return {str(row['id']): row['mod_time'] for row in (rows or [])}
    finally:
        conn.close()

def update_global_module_color(module_name, color):
    """Ensure all cached global records for a module reflect the current configured marker color."""
    if not color:
        return
    conn = get_db_connection()
    try:
        exec_query(conn, "UPDATE module_records SET color = ? WHERE user_id = ? AND module_name = ? AND color != ?", (color, GLOBAL_USER, module_name, color))
        if not IS_POSTGRES:
            conn.commit()
    finally:
        conn.close()

def try_acquire_sync_lock(lock_id=897316137):
    """Acquire a PostgreSQL session-level advisory lock so only 1 server runs nightly sync.
    Returns (acquired_bool, lock_conn)."""
    if not IS_POSTGRES:
        return True, None
    conn = get_db_connection()
    try:
        row = exec_query(conn, "SELECT pg_try_advisory_lock(?) AS locked", (lock_id,), fetchone=True)
        if row and row.get('locked'):
            return True, conn
        conn.close()
        return False, None
    except Exception:
        try:
            conn.close()
        except Exception:
            pass
        return True, None

def release_sync_lock(lock_conn, lock_id=897316137):
    """Release the PostgreSQL session advisory lock and close the dedicated connection."""
    if not lock_conn:
        return
    try:
        exec_query(lock_conn, "SELECT pg_advisory_unlock(?)", (lock_id,))
    except Exception:
        pass
    try:
        lock_conn.close()
    except Exception:
        pass

def save_global_records_batch(records):
    """Batch-save records into the global cache (user_id='__global__').
    Each record is a tuple: (id, module_name, name, lat, lng, color, record_data_dict, franchise_id)
    """
    if not records:
        return
    # Deduplicate by (id, module_name) keeping the last entry so multi-row ON CONFLICT never sees duplicate keys
    deduped = {}
    for rec in records:
        rid, module_name, name, lat, lng, color, record_data, franchise_id = rec
        deduped[(str(rid), module_name)] = (GLOBAL_USER, str(rid), module_name, name, lat, lng, color, json.dumps(record_data), franchise_id)
    rows_to_save = list(deduped.values())

    conn = get_db_connection()
    try:
        if IS_POSTGRES:
            placeholders = ", ".join(["(?, ?, ?, ?, ?, ?, ?, ?, ?)"] * len(rows_to_save))
            flat_params = [val for row in rows_to_save for val in row]
            exec_query(conn, f"""
                INSERT INTO module_records
                    (user_id, id, module_name, name, lat, lng, color, record_data, franchise_id)
                VALUES {placeholders}
                ON CONFLICT(id, module_name, user_id) DO UPDATE SET
                    name=EXCLUDED.name,
                    lat=EXCLUDED.lat,
                    lng=EXCLUDED.lng,
                    color=EXCLUDED.color,
                    record_data=EXCLUDED.record_data,
                    franchise_id=EXCLUDED.franchise_id
            """, tuple(flat_params))
        else:
            exec_query(conn, 'BEGIN TRANSACTION')
            for row in rows_to_save:
                exec_query(conn, '''
                    INSERT INTO module_records
                        (user_id, id, module_name, name, lat, lng, color, record_data, franchise_id)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(id, module_name, user_id) DO UPDATE SET
                        name=EXCLUDED.name,
                        lat=EXCLUDED.lat,
                        lng=EXCLUDED.lng,
                        color=EXCLUDED.color,
                        record_data=EXCLUDED.record_data,
                        franchise_id=EXCLUDED.franchise_id
                ''', row)
            conn.commit()
    except Exception as e:
        if not IS_POSTGRES:
            conn.rollback()
        raise e
    finally:
        conn.close()

def get_records_in_bounds_global(franchise_ids, min_lat, max_lat, min_lng, max_lng, is_admin=False):
    """Query the global cache. Admins see all; non-admins filtered by their franchise IDs.
    Returns [] if global cache is empty (caller should fall back to per-user records).
    """
    if not is_admin and (franchise_ids is None or len(franchise_ids) == 0):
        return []  # User has no franchises or list is unknown → no records (secure by default)

    conn = get_db_connection()

    # Build franchise IN clause
    if is_admin or franchise_ids is None:
        franchise_filter = ""
        franchise_params = ()
    else:
        placeholders = ', '.join(['?' for _ in franchise_ids])
        franchise_filter = f"AND franchise_id IN ({placeholders})"
        franchise_params = tuple(franchise_ids)

    if min_lng > max_lng:
        query = f'''
            SELECT * FROM module_records
            WHERE user_id IN ('__global__', 'global') AND lat >= ? AND lat <= ?
            AND (lng >= ? OR lng <= ?)
            {franchise_filter}
            LIMIT 15000
        '''
        params = (min_lat, max_lat, min_lng, max_lng) + franchise_params
    else:
        query = f'''
            SELECT * FROM module_records
            WHERE user_id IN ('__global__', 'global') AND lat >= ? AND lat <= ?
            AND lng >= ? AND lng <= ?
            {franchise_filter}
            LIMIT 15000
        '''
        params = (min_lat, max_lat, min_lng, max_lng) + franchise_params

    rows = exec_query(conn, query, params, fetchall=True)
    conn.close()

    results = []
    for row in rows:
        r = dict(row)
        r['record_data'] = json.loads(r['record_data'])
        results.append(r)
    return results

def get_global_record_counts():
    """Return {module_name: count} for the global nightly cache."""
    conn = get_db_connection()
    rows = exec_query(conn,
        "SELECT module_name, COUNT(*) as cnt FROM module_records WHERE user_id = ? GROUP BY module_name",
        (GLOBAL_USER,), fetchall=True)
    conn.close()
    return {row['module_name']: row['cnt'] for row in rows}

# ── Shared helpers ────────────────────────────────────────────────────────────

def get_all_global_settings():
    """Return all rows from global_settings as a list of dicts."""
    conn = get_db_connection()
    rows = exec_query(conn, 'SELECT key, value FROM global_settings', fetchall=True)
    conn.close()
    return [dict(r) for r in rows]

def get_all_module_configs_all_users():
    """Return every module_config row (all users) as a list of dicts with field_mappings parsed."""
    conn = get_db_connection()
    rows = exec_query(conn, 'SELECT * FROM module_config', fetchall=True)
    conn.close()
    results = []
    for row in rows:
        r = dict(row)
        r['field_mappings'] = json.loads(r['field_mappings'])
        results.append(r)
    return results

def get_hidden_records(user_id):
    """Query and return a set of (id, module_name) tuples representing records that the user has marked as hidden (NULL lat/lng)."""
    conn = get_db_connection()
    rows = exec_query(conn, 'SELECT id, module_name FROM module_records WHERE user_id = ? AND (lat IS NULL OR lng IS NULL)', (str(user_id),), fetchall=True)
    conn.close()
    return {(r['id'], r['module_name']) for r in rows}


def get_distinct_field_values(module_name, field_api_name):
    """Return a list of unique values present in record_data for a given module and field."""
    conn = get_db_connection()
    try:
        rows = exec_query(conn, '''
            SELECT record_data FROM module_records
            WHERE LOWER(module_name) = LOWER(?) AND record_data IS NOT NULL
            LIMIT 5000
        ''', (module_name,), fetchall=True)
        
        values = set()
        for r in rows or []:
            try:
                raw = r['record_data']
                data = json.loads(raw) if isinstance(raw, str) else raw
                if isinstance(data, dict):
                    val = data.get(field_api_name)
                    if val is None:
                        for k, v in data.items():
                            if k.lower() == field_api_name.lower():
                                val = v
                                break
                    if val is not None:
                        if isinstance(val, dict):
                            val = val.get('name') or val.get('display_value') or str(val)
                        elif isinstance(val, list):
                            for item_v in val:
                                if isinstance(item_v, dict):
                                    item_v = item_v.get('name') or item_v.get('display_value') or str(item_v)
                                item_str = str(item_v).strip()
                                if item_str:
                                    values.add(item_str)
                            continue
                        val_str = str(val).strip()
                        if val_str:
                            values.add(val_str)
            except Exception:
                pass
        return sorted(list(values))
    finally:
        conn.close()



def log_performance_metric(endpoint, response_time_ms, record_count=0, user_id=None, status_code=200):
    """Log performance metrics for monitoring (safe, non-blocking fallback)."""
    try:
        import time
        conn = get_db_connection()
        exec_query(conn, '''
            INSERT INTO performance_logs (timestamp, endpoint, response_time_ms, record_count, user_id, status_code)
            VALUES (?, ?, ?, ?, ?, ?)
        ''', (time.time(), str(endpoint), float(response_time_ms), int(record_count or 0), str(user_id or ''), int(status_code or 200)))
        conn.commit()
        conn.close()
    except Exception as e:
        print(f"Failed to log perf metric: {e}")


def get_performance_stats(range_hours=24):
    """Aggregate performance statistics for the last 24h or 7d (168h)."""
    import time
    import datetime
    now = time.time()
    since = now - (float(range_hours) * 3600.0)

    conn = get_db_connection()
    try:
        # Overview summary
        row = exec_query(conn, '''
            SELECT COUNT(*) as total_requests,
                   AVG(response_time_ms) as avg_latency,
                   MAX(response_time_ms) as max_latency,
                   SUM(record_count) as total_records
            FROM performance_logs
            WHERE timestamp >= ?
        ''', (since,), fetchone=True)

        overview = {
            'total_requests': int(row['total_requests']) if row and row['total_requests'] else 0,
            'avg_latency_ms': round(float(row['avg_latency']), 2) if row and row['avg_latency'] else 0.0,
            'max_latency_ms': round(float(row['max_latency']), 2) if row and row['max_latency'] else 0.0,
            'total_records': int(row['total_records']) if row and row['total_records'] else 0
        }

        # Breakdown by endpoint
        ep_rows = exec_query(conn, '''
            SELECT endpoint,
                   COUNT(*) as calls,
                   AVG(response_time_ms) as avg_ms,
                   MAX(response_time_ms) as max_ms
            FROM performance_logs
            WHERE timestamp >= ?
            GROUP BY endpoint
            ORDER BY calls DESC
            LIMIT 15
        ''', (since,), fetchall=True)

        endpoints = []
        for r in ep_rows or []:
            endpoints.append({
                'endpoint': r['endpoint'],
                'calls': int(r['calls']),
                'avg_ms': round(float(r['avg_ms']), 2),
                'max_ms': round(float(r['max_ms']), 2)
            })

        # Time series interval buckets (12 buckets)
        num_buckets = 12
        bucket_size = (now - since) / num_buckets
        time_series = []
        for i in range(num_buckets):
            b_start = since + (i * bucket_size)
            b_end = b_start + bucket_size
            b_row = exec_query(conn, '''
                SELECT COUNT(*) as cnt, AVG(response_time_ms) as avg_ms
                FROM performance_logs
                WHERE timestamp >= ? AND timestamp < ?
            ''', (b_start, b_end), fetchone=True)

            dt = datetime.datetime.fromtimestamp(b_start)
            label = dt.strftime('%H:%M') if range_hours <= 24 else dt.strftime('%m/%d %H:%M')
            time_series.append({
                'label': label,
                'requests': int(b_row['cnt']) if b_row and b_row['cnt'] else 0,
                'avg_ms': round(float(b_row['avg_ms']), 2) if b_row and b_row['avg_ms'] else 0.0
            })

        # Total cached records summary by module
        mod_counts = exec_query(conn, '''
            SELECT module_name, COUNT(*) as record_count
            FROM module_records
            GROUP BY module_name
        ''', fetchall=True)
        cached_modules = [{'module': r['module_name'], 'count': r['record_count']} for r in mod_counts or []]

        return {
            'range_hours': range_hours,
            'overview': overview,
            'endpoints': endpoints,
            'time_series': time_series,
            'cached_modules': cached_modules
        }
    finally:
        conn.close()


def record_app_user(user_id, email, name=None, role=None, profile=None):
    """Record or update a user who has logged in or accessed ZohoMap."""
    if not user_id and not email:
        return
    conn = get_db_connection()
    try:
        u_id = str(user_id or email).strip()
        u_email = str(email or '').strip().lower()
        u_name = str(name or u_email or u_id).strip()
        u_role = str(role or 'Standard').strip()
        u_profile = str(profile or 'Standard').strip()

        if IS_POSTGRES:
            exec_query(conn, """
                INSERT INTO app_users (id, email, name, role, profile, last_login)
                VALUES (?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(id) DO UPDATE SET
                    email = COALESCE(NULLIF(EXCLUDED.email, ''), app_users.email),
                    name = COALESCE(NULLIF(EXCLUDED.name, ''), app_users.name),
                    role = COALESCE(NULLIF(EXCLUDED.role, ''), app_users.role),
                    profile = COALESCE(NULLIF(EXCLUDED.profile, ''), app_users.profile),
                    last_login = CURRENT_TIMESTAMP
            """, (u_id, u_email, u_name, u_role, u_profile))
        else:
            exec_query(conn, """
                INSERT INTO app_users (id, email, name, role, profile, last_login)
                VALUES (?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(id) DO UPDATE SET
                    email = COALESCE(NULLIF(excluded.email, ''), app_users.email),
                    name = COALESCE(NULLIF(excluded.name, ''), app_users.name),
                    role = COALESCE(NULLIF(excluded.role, ''), app_users.role),
                    profile = COALESCE(NULLIF(excluded.profile, ''), app_users.profile),
                    last_login = CURRENT_TIMESTAMP
            """, (u_id, u_email, u_name, u_role, u_profile))
        if '@' not in u_id and u_email:
            try:
                exec_query(conn, "DELETE FROM app_users WHERE id = ? AND id != ?", (u_email, u_id))
            except Exception:
                pass
        conn.commit()
    except Exception as e:
        print(f"Error recording app_user: {e}")
    finally:
        conn.close()


def get_all_known_users_from_db():
    """Retrieve all legitimate users discovered from app_users with a valid email."""
    import re
    conn = get_db_connection()
    known_users = {}
    try:
        # Users from app_users (only real users with a valid email address)
        try:
            rows = exec_query(conn, "SELECT id, email, name, role, profile, last_login FROM app_users", fetchall=True)
            for r in (rows or []):
                uid = str(r['id'] or '').strip()
                email = str(r['email'] or '').strip().lower()
                name = str(r['name'] or '').strip()
                # Must have a valid email containing '@' and '.'
                if not email or '@' not in email or '.' not in email:
                    continue
                # Reject purely numeric phantom names
                if re.match(r'^\d+$', name):
                    name = email
                key = email
                if key:
                    known_users[key] = {
                        'id': uid,
                        'email': email,
                        'name': name or email,
                        'role': r['role'] or 'Standard',
                        'profile': r['profile'] or 'Standard',
                        'source': 'app_login'
                    }
        except Exception:
            pass
    finally:
        conn.close()
    return list(known_users.values())


