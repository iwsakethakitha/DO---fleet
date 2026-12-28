"""SQLite persistence and HMAC licence keys. The secret stays on YOUR servers:
anyone holding DO_LICENSE_SECRET can mint keys."""
import argparse, base64, hashlib, hmac, json, os, sqlite3, time

FREE = {"tier": "FREE", "max_robots": 3, "customer": "-"}

def _secret():
    s = os.environ.get("DO_LICENSE_SECRET", "")
    if len(s) < 32: raise RuntimeError("Set DO_LICENSE_SECRET (32+ characters)")
    return s.encode()

def _sign(body):
    return hmac.new(_secret(), body.encode(), hashlib.sha256).hexdigest()

class DB:
    def __init__(self, path=None):
        self.c = sqlite3.connect(path or os.environ.get("DO_DB", "do_fleet.db"),
                                 check_same_thread=False)
        self.c.executescript("""
          CREATE TABLE IF NOT EXISTS logs(ts REAL, message TEXT);
          CREATE TABLE IF NOT EXISTS deliveries(ts REAL, task TEXT, robot TEXT);
          CREATE TABLE IF NOT EXISTS api_keys(hash TEXT PRIMARY KEY, customer TEXT,
            tier TEXT, max_robots INT, expires REAL, active INT DEFAULT 1);""")

    def write(self, sql, args):
        with self.c: self.c.execute(sql, args)

    def log(self, m): self.write("INSERT INTO logs VALUES(?,?)", (time.time(), m))
    def delivery(self, task, robot):
        self.write("INSERT INTO deliveries VALUES(?,?,?)", (time.time(), task, robot))

    def analytics(self):
        q = "SELECT robot, COUNT(*) FROM deliveries GROUP BY robot ORDER BY 2 DESC"
        return dict(self.c.execute(q).fetchall())

    def generate_key(self, customer, max_robots, tier="ENTERPRISE", days=365):
        data = {"customer": customer, "max_robots": max_robots, "tier": tier,
                "expires": time.time() + days * 86400}
        body = base64.urlsafe_b64encode(json.dumps(data).encode()).decode()
        key = f"DO-ENT-{body}.{_sign(body)}"
        self.write("INSERT INTO api_keys VALUES(?,?,?,?,?,1)",
                   (hashlib.sha256(key.encode()).hexdigest(), customer, tier,
                    max_robots, data["expires"]))
        return key

    def verify(self, key):
        """Return the licence for a key; no key means FREE; a bad key raises."""
        if not key: return dict(FREE)
        body, _, sig = key.removeprefix("DO-ENT-").partition(".")
        if not key.startswith("DO-ENT-") or not hmac.compare_digest(sig.encode(), _sign(body).encode()):
            raise ValueError("invalid licence key")
        data = json.loads(base64.urlsafe_b64decode(body))
        if data["expires"] < time.time(): raise ValueError("licence expired")
        row = self.c.execute("SELECT active FROM api_keys WHERE hash=?",
                             (hashlib.sha256(key.encode()).hexdigest(),)).fetchone()
        if row and not row[0]: raise ValueError("licence revoked")
        return data

if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--generate-key", nargs=2, metavar=("CUSTOMER", "ROBOTS"), required=True)
    ap.add_argument("--tier", choices=["PRO", "ENTERPRISE"], default="ENTERPRISE")
    ap.add_argument("--days", type=int, default=365)
    a = ap.parse_args()
    print(DB().generate_key(a.generate_key[0], int(a.generate_key[1]), a.tier, a.days))
