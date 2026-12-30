"""Universal AI Passport, Micro-Wallet & Persistent State Memory."""
import hmac, json, math, secrets, sqlite3, time
from dataclasses import dataclass, asdict, field
from typing import Optional, Dict, Any

@dataclass
class MicroWallet:
    balance: float = 0.0
    spend_cap: float = 100.0
    currency: str = "USD"
    def debit(self, amount: float) -> bool:
        if self.balance >= amount and (self.spend_cap == -1 or self.balance + amount <= self.spend_cap):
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

    def dict(self):
        d = asdict(self)
        d["wallet"] = asdict(self.wallet)
        return d

class AIRuntimeRegistry:
    """Issues cryptographic passports and manages persistent memory vaults."""
    _NAME_RE = r"[A-Za-z0-9_.:-]{1,64}"
    
    def __init__(self, db_conn: sqlite3.Connection):
        self.db = db_conn
        self._ensure_schema()
        
    def _ensure_schema(self):
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS ai_passports(
                passport_id TEXT PRIMARY KEY,
                entity_type TEXT NOT NULL,
                name TEXT NOT NULL,
                created_at REAL NOT NULL,
                balance REAL DEFAULT 0.0,
                spend_cap REAL DEFAULT 100.0,
                status TEXT DEFAULT 'active'
            );
            CREATE TABLE IF NOT EXISTS ai_memory(
                passport_id TEXT NOT NULL,
                key TEXT NOT NULL,
                value TEXT NOT NULL,
                updated_at REAL NOT NULL,
                PRIMARY KEY(passport_id, key),
                FOREIGN KEY(passport_id) REFERENCES ai_passports(passport_id)
            );
            CREATE TABLE IF NOT EXISTS execution_receipts(
                receipt_id TEXT PRIMARY KEY,
                lease_id TEXT NOT NULL,
                payer_id TEXT NOT NULL,
                payee_id TEXT NOT NULL,
                amount REAL NOT NULL,
                timestamp REAL NOT NULL,
                sha256_hash TEXT NOT NULL
            );
        """)
        
    def register(self, entity_type: str, name: str, initial_balance: float = 0.0, spend_cap: float = 100.0) -> AIPassport:
        pid = f"do-{entity_type[:3]}-{secrets.token_hex(8)}"
        now = time.time()
        self.db.execute(
            "INSERT INTO ai_passports VALUES(?,?,?,?,?,?,?)",
            (pid, entity_type, name, now, initial_balance, spend_cap, "active")
        )
        self.db.commit()
        return AIPassport(pid, entity_type, name, now, MicroWallet(initial_balance, spend_cap))
        
    def get_passport(self, passport_id: str) -> Optional[AIPassport]:
        row = self.db.execute("SELECT * FROM ai_passports WHERE passport_id=?", (passport_id,)).fetchone()
        if not row: return None
        p = AIPassport(row[0], row[1], row[2], row[3])
        p.wallet = MicroWallet(row[4], row[5])
        p.status = row[6]
        return p
        
    def set_memory(self, passport_id: str, key: str, value: Any):
        self.db.execute(
            "INSERT OR REPLACE INTO ai_memory VALUES(?,?,?,?)",
            (passport_id, key, json.dumps(value), time.time())
        )
        self.db.commit()
        
    def get_memory(self, passport_id: str, key: Optional[str] = None) -> Dict[str, Any]:
        if key:
            row = self.db.execute("SELECT value FROM ai_memory WHERE passport_id=? AND key=?", (passport_id, key)).fetchone()
            return {key: json.loads(row[0])} if row else {}
        rows = self.db.execute("SELECT key, value FROM ai_memory WHERE passport_id=?", (passport_id,)).fetchall()
        return {k: json.loads(v) for k, v in rows}
        
    def settle_payment(self, payer_id: str, payee_id: str, amount: float, lease_id: str) -> Optional[str]:
        payer = self.get_passport(payer_id)
        if not payer or not payer.wallet.debit(amount):
            return None
        payee = self.get_passport(payee_id)
        if not payee: 
            payer.wallet.credit(amount) # Rollback
            self.db.execute("UPDATE ai_passports SET balance=? WHERE passport_id=?", (payer.wallet.balance, payer_id))
            self.db.commit()
            return None
            
        payee.wallet.credit(amount)
        self.db.execute("UPDATE ai_passports SET balance=? WHERE passport_id=?", (payer.wallet.balance, payer_id))
        self.db.execute("UPDATE ai_passports SET balance=? WHERE passport_id=?", (payee.wallet.balance, payee_id))
        
        receipt_data = f"{lease_id}:{payer_id}:{payee_id}:{amount}:{time.time()}"
        receipt_hash = hmac.new(secrets.token_bytes(32), receipt_data.encode(), 'sha256').hexdigest()
        rid = f"rcpt-{secrets.token_hex(6)}"
        
        self.db.execute(
            "INSERT INTO execution_receipts VALUES(?,?,?,?,?,?,?)",
            (rid, lease_id, payer_id, payee_id, amount, time.time(), receipt_hash)
        )
        self.db.commit()
        return rid