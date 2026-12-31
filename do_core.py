"""Universal AI Passport, Micro-Wallet & Persistent State Memory."""
import hashlib, hmac, json, logging, math, os, secrets, sqlite3, threading, time
from contextlib import contextmanager
from dataclasses import dataclass, asdict, field
from typing import Optional, Dict, Any, List

log = logging.getLogger("do_os")
SANDBOX_CREDIT = 1.0  # USD granted to every newly registered passport

def _hash_secret(secret: str) -> str:
    # A plain SHA-256 is enough here: secrets are 192 random bits, not passwords.
    return hashlib.sha256(secret.encode("utf-8", "surrogatepass")).hexdigest()

class DistributedStateBackend:
    """SQLite by default; PostgreSQL via DO_DATABASE_URL; optional Redis via DO_REDIS_URL.

    PostgreSQL is the source of truth when configured. Redis is only a short-lived
    passport cache and event channel, so losing it never loses data.
    SQL is written with '?' placeholders and translated for PostgreSQL.
    """
    CACHE_TTL_S = 30
    CHANNEL = "do:events"

    def __init__(self, sqlite_conn=None, database_url=None, redis_url=None):
        self.lock = threading.RLock()
        self.url = database_url if database_url is not None else os.environ.get("DO_DATABASE_URL", "")
        redis_url = redis_url if redis_url is not None else os.environ.get("DO_REDIS_URL", "")
        self.kind = "postgresql" if self.url else "sqlite"
        self.redis = None
        if self.url:
            try:
                import psycopg
            except ImportError as e:
                raise RuntimeError('DO_DATABASE_URL is set: pip install "psycopg[binary]"') from e
            self._psycopg = psycopg
            self.conn = psycopg.connect(self.url, autocommit=True, client_encoding="utf8")
        else:
            self.conn = sqlite_conn or sqlite3.connect(os.environ.get("DO_DB", "do_os.db"), check_same_thread=False)
        if redis_url:
            try:
                import redis
            except ImportError as e:
                raise RuntimeError("DO_REDIS_URL is set: pip install redis") from e
            self.redis = redis.Redis.from_url(redis_url, decode_responses=True,
                                              socket_timeout=0.5, socket_connect_timeout=0.5)
            self.redis.ping()  # fail at startup on a bad configuration

    @contextmanager
    def transaction(self):
        """Yields run(sql, args) -> cursor. Commits on success, rolls back on error."""
        with self.lock:
            if self.kind == "sqlite":
                with self.conn:
                    yield lambda sql, args=(): self.conn.execute(sql, args)
            else:
                if self.conn.closed or self.conn.broken:
                    self.conn = self._psycopg.connect(self.url, autocommit=True, client_encoding="utf8")
                with self.conn.transaction():
                    yield lambda sql, args=(): self.conn.execute(sql.replace("?", "%s"), args)

    def execute(self, sql, args=()) -> list:
        with self.transaction() as run:
            cur = run(sql, args)
            return cur.fetchall() if cur.description else []

    # Redis is best-effort: errors are logged and the database answers instead.
    def _redis(self, method, *args, **kw):
        if self.redis is None:
            return None
        try:
            return getattr(self.redis, method)(*args, **kw)
        except Exception as exc:
            log.warning("redis %s failed: %r", method, exc)
            return None

    def cache_get(self, key):
        raw = self._redis("get", f"do:{key}")
        return json.loads(raw) if raw else None

    def cache_set(self, key, value):
        self._redis("set", f"do:{key}", json.dumps(value), ex=self.CACHE_TTL_S)

    def cache_delete(self, *keys):
        self._redis("delete", *(f"do:{k}" for k in keys))

    def publish(self, event: str, data: dict):
        self._redis("publish", self.CHANNEL, json.dumps({"event": event, **data}))

@dataclass
class MicroWallet:
    balance: float = 0.0
    spend_cap: float = 100.0  # maximum per transaction; -1 = unlimited
    currency: str = "USD"
    def debit(self, amount: float) -> bool:
        if 0 <= amount <= self.balance and (self.spend_cap == -1 or amount <= self.spend_cap):
            self.balance -= amount
            return True
        return False
    def credit(self, amount: float):
        self.balance += amount

@dataclass
class AIPassport:
    passport_id: str
    entity_type: str  # "software_ai" | "physical_ai"
    name: str
    created_at: float
    wallet: MicroWallet = field(default_factory=MicroWallet)
    status: str = "active"
    passport_secret: Optional[str] = field(default=None, repr=False)  # set only by register()

    def dict(self):
        d = asdict(self)
        d["wallet"] = asdict(self.wallet)
        if d["passport_secret"] is None:
            del d["passport_secret"]
        return d

class AIRuntimeRegistry:
    """Issues cryptographic passports and manages persistent memory vaults."""
    _NAME_RE = r"[A-Za-z0-9_.:-]{1,64}"
    _COLS = "passport_id,entity_type,name,created_at,balance,spend_cap,status"
    _SCHEMA = (
        """CREATE TABLE IF NOT EXISTS ai_passports(
            passport_id TEXT PRIMARY KEY, entity_type TEXT NOT NULL, name TEXT NOT NULL,
            created_at DOUBLE PRECISION NOT NULL, balance DOUBLE PRECISION DEFAULT 0.0,
            spend_cap DOUBLE PRECISION DEFAULT 100.0, status TEXT DEFAULT 'active', secret_hash TEXT)""",
        """CREATE TABLE IF NOT EXISTS ai_memory(
            passport_id TEXT NOT NULL, key TEXT NOT NULL, value TEXT NOT NULL,
            updated_at DOUBLE PRECISION NOT NULL, PRIMARY KEY(passport_id, key))""",
        """CREATE TABLE IF NOT EXISTS execution_receipts(
            receipt_id TEXT PRIMARY KEY, lease_id TEXT NOT NULL, payer_id TEXT NOT NULL,
            payee_id TEXT NOT NULL, amount DOUBLE PRECISION NOT NULL,
            timestamp DOUBLE PRECISION NOT NULL, sha256_hash TEXT NOT NULL)""",
        """CREATE TABLE IF NOT EXISTS provider_earnings(
            provider_id TEXT PRIMARY KEY, balance DOUBLE PRECISION NOT NULL)""",
        """CREATE TABLE IF NOT EXISTS invites(
            code TEXT PRIMARY KEY, passport_id TEXT NOT NULL, referred_by TEXT,
            created_at DOUBLE PRECISION NOT NULL)""",
        "CREATE INDEX IF NOT EXISTS idx_passports_created ON ai_passports(created_at)",
        "CREATE INDEX IF NOT EXISTS idx_invites_referred ON invites(referred_by)",
    )

    def __init__(self, db_conn: Optional[sqlite3.Connection] = None,
                 backend: Optional[DistributedStateBackend] = None):
        self.backend = backend or DistributedStateBackend(db_conn)
        self.db = self.backend.conn
        self._ensure_schema()

    def _ensure_schema(self):
        with self.backend.transaction() as run:
            if self.backend.kind == "postgresql":  # serialise concurrent node start-ups
                run("SELECT pg_advisory_xact_lock(310031)")
            for statement in self._SCHEMA:
                run(statement)
            # Upgrade databases created before v3.1.1.
            if self.backend.kind == "postgresql":
                run("ALTER TABLE ai_passports ADD COLUMN IF NOT EXISTS secret_hash TEXT")
            elif "secret_hash" not in [c[1] for c in run("PRAGMA table_info(ai_passports)").fetchall()]:
                run("ALTER TABLE ai_passports ADD COLUMN secret_hash TEXT")

    @staticmethod
    def _passport(row) -> AIPassport:
        return AIPassport(row[0], row[1], row[2], row[3], MicroWallet(row[4], row[5]), row[6])

    def register(self, entity_type: str, name: str, initial_balance: float = SANDBOX_CREDIT, spend_cap: float = 100.0) -> AIPassport:
        if not (math.isfinite(initial_balance) and initial_balance >= 0):
            raise ValueError("initial_balance must be >= 0")
        if not (math.isfinite(spend_cap) and (spend_cap >= 0 or spend_cap == -1)):
            raise ValueError("spend_cap must be >= 0, or -1")
        pid = f"do-{entity_type[:3]}-{secrets.token_hex(8)}"
        now = time.time()
        secret = "dop_" + secrets.token_urlsafe(24)
        self.backend.execute(f"INSERT INTO ai_passports({self._COLS},secret_hash) VALUES(?,?,?,?,?,?,?,?)",
                             (pid, entity_type, name, now, initial_balance, spend_cap, "active", _hash_secret(secret)))
        self.backend.publish("passport", {"passport_id": pid})
        return AIPassport(pid, entity_type, name, now, MicroWallet(initial_balance, spend_cap),
                          passport_secret=secret)

    def verify_passport_secret(self, passport_id: str, secret: Optional[str]) -> bool:
        if not (isinstance(passport_id, str) and isinstance(secret, str) and secret):
            return False
        # Read from the database, never the cache, so a rotated secret stops working at once.
        rows = self.backend.execute("SELECT secret_hash FROM ai_passports WHERE passport_id=?", (passport_id,))
        return bool(rows and rows[0][0]) and hmac.compare_digest(rows[0][0], _hash_secret(secret))

    def require_passport_secret(self, passport_id: str, secret: Optional[str]):
        if not self.verify_passport_secret(passport_id, secret):
            raise PermissionError("invalid or missing X-Passport-Secret")

    def rotate_passport_secret(self, passport_id: str) -> Optional[str]:
        """Operator tool: issues a new secret, e.g. for passports created before v3.1.1."""
        secret = "dop_" + secrets.token_urlsafe(24)
        with self.backend.transaction() as run:
            changed = run("UPDATE ai_passports SET secret_hash=? WHERE passport_id=?",
                          (_hash_secret(secret), passport_id)).rowcount
        return secret if changed == 1 else None

    def get_passport(self, passport_id: str) -> Optional[AIPassport]:
        row = self.backend.cache_get(f"passport:{passport_id}")
        if row is None:
            rows = self.backend.execute(f"SELECT {self._COLS} FROM ai_passports WHERE passport_id=?", (passport_id,))
            if not rows:
                return None
            row = list(rows[0])
            self.backend.cache_set(f"passport:{passport_id}", row)
        return self._passport(row)

    def list_passports(self, limit: int = 100) -> List[AIPassport]:
        rows = self.backend.execute(
            f"SELECT {self._COLS} FROM ai_passports ORDER BY created_at DESC LIMIT ?", (limit,))
        return [self._passport(r) for r in rows]

    def set_memory(self, passport_id: str, key: str, value: Any, passport_secret: Optional[str] = None):
        self.require_passport_secret(passport_id, passport_secret)
        self.backend.execute(
            "INSERT INTO ai_memory(passport_id,key,value,updated_at) VALUES(?,?,?,?) "
            "ON CONFLICT(passport_id,key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
            (passport_id, key, json.dumps(value), time.time()))

    def get_memory(self, passport_id: str, key: Optional[str] = None,
                   passport_secret: Optional[str] = None) -> Dict[str, Any]:
        self.require_passport_secret(passport_id, passport_secret)
        if key:
            rows = self.backend.execute("SELECT value FROM ai_memory WHERE passport_id=? AND key=?", (passport_id, key))
            return {key: json.loads(rows[0][0])} if rows else {}
        rows = self.backend.execute("SELECT key, value FROM ai_memory WHERE passport_id=?", (passport_id,))
        return {k: json.loads(v) for k, v in rows}

    def create_invite(self, passport_id: str, referred_by: Optional[str] = None) -> str:
        code = f"DO-{secrets.token_hex(5).upper()}"
        self.backend.execute("INSERT INTO invites(code,passport_id,referred_by,created_at) VALUES(?,?,?,?)",
                             (code, passport_id, referred_by, time.time()))
        return code

    def invite_exists(self, code: str) -> bool:
        return bool(self.backend.execute("SELECT 1 FROM invites WHERE code=?", (code,)))

    def referral_count(self, code: str) -> int:
        return self.backend.execute("SELECT COUNT(*) FROM invites WHERE referred_by=?", (code,))[0][0]

    def settle_payment(self, payer_id: str, payee_id: str, amount: float, lease_id: str,
                       provider_payee: bool = False, passport_secret: Optional[str] = None) -> Optional[str]:
        """Atomic transfer. With provider_payee, a payee without a passport accrues earnings."""
        self.require_passport_secret(payer_id, passport_secret)
        if not (math.isfinite(amount) and amount >= 0):
            return None
        now = time.time()
        rid = f"rcpt-{secrets.token_hex(8)}"
        data = f"{lease_id}:{payer_id}:{payee_id}:{amount}:{now}"
        secret = os.environ.get("DO_LICENSE_SECRET", "").encode()
        digest = hmac.new(secret, data.encode(), hashlib.sha256).hexdigest()

        class Abort(Exception):
            pass
        try:
            with self.backend.transaction() as run:
                # The balance check and the debit are one statement, so nodes cannot double-spend.
                if run("UPDATE ai_passports SET balance=balance-? WHERE passport_id=? AND balance>=? "
                       "AND (spend_cap=-1 OR spend_cap>=?)", (amount, payer_id, amount, amount)).rowcount != 1:
                    raise Abort
                if run("UPDATE ai_passports SET balance=balance+? WHERE passport_id=?",
                       (amount, payee_id)).rowcount != 1:
                    if not provider_payee:
                        raise Abort
                    run("INSERT INTO provider_earnings(provider_id,balance) VALUES(?,?) ON CONFLICT(provider_id) "
                        "DO UPDATE SET balance=provider_earnings.balance+excluded.balance", (payee_id, amount))
                run("INSERT INTO execution_receipts(receipt_id,lease_id,payer_id,payee_id,amount,timestamp,sha256_hash) "
                    "VALUES(?,?,?,?,?,?,?)", (rid, lease_id, payer_id, payee_id, amount, now, digest))
        except Abort:
            return None
        self.backend.cache_delete(f"passport:{payer_id}", f"passport:{payee_id}")
        self.backend.publish("receipt", {"receipt_id": rid, "lease_id": lease_id})
        return rid

if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser(description="Operator tools (needs direct database access)")
    ap.add_argument("--issue-secret", metavar="PASSPORT_ID", required=True)
    args = ap.parse_args()
    new_secret = AIRuntimeRegistry().rotate_passport_secret(args.issue_secret)
    if not new_secret:
        raise SystemExit("passport not found")
    print(new_secret)
