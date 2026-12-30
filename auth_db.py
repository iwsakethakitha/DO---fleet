"""SQLite Persistence for Passports, Wallets, Memory, Tasks & Commercial Licences."""
import argparse, base64, hashlib, hmac, json, os, sqlite3, time

FREE_TIER = {"tier":"FREE","max_robots":3,"customer":"-"}

def _secret():
    s=os.environ.get("DO_LICENSE_SECRET","")
    if len(s)<32: raise RuntimeError("Set DO_LICENSE_SECRET (32+ chars)")
    return s.encode()

def _sign(body):
    return hmac.new(_secret(), body.encode(), hashlib.sha256).hexdigest()

class DB:
    def __init__(self, path=None):
        self.c=sqlite3.connect(path or os.environ.get("DO_DB","do_os.db"),check_same_thread=False)
        self.c.executescript("""
            CREATE TABLE IF NOT EXISTS logs(ts REAL,message TEXT);
            CREATE TABLE IF NOT EXISTS deliveries(ts REAL,task TEXT,robot TEXT);
            CREATE TABLE IF NOT EXISTS api_keys(hash TEXT PRIMARY KEY,customer TEXT,
                tier TEXT,max_robots INT,expires REAL,active INT DEFAULT 1);
            CREATE TABLE IF NOT EXISTS open_tasks(
                task_id TEXT PRIMARY KEY,agent_id TEXT,framework TEXT,
                intent TEXT,task_name TEXT,pickup_zone TEXT,drop_zone TEXT,
                priority INT,status TEXT DEFAULT 'open',created REAL
            );
            CREATE TABLE IF NOT EXISTS providers(
                provider_id TEXT PRIMARY KEY,company_name TEXT,capability TEXT,
                location_xy TEXT,free_capacity INT,price_per_task REAL,
                trust_score REAL,lease_state TEXT,token TEXT,webhook_url TEXT
            );
        """)
    def write(self,sql,args):
        with self.c: self.c.execute(sql,args)
    def log(self,m): self.write("INSERT INTO logs VALUES(?,?)",(time.time(),m))
    def delivery(self,task,robot): self.write("INSERT INTO deliveries VALUES(?,?,?)",(time.time(),task,robot))
    def analytics(self):
        return dict(self.c.execute("SELECT robot,COUNT(*) FROM deliveries GROUP BY robot ORDER BY 2 DESC").fetchall())
    def generate_key(self,customer,max_robots,tier="ENTERPRISE",days=365):
        data={"customer":customer,"max_robots":max_robots,"tier":tier,"expires":time.time()+days*86400}
        body=base64.urlsafe_b64encode(json.dumps(data).encode()).decode()
        key=f"DO-ENT-{body}.{_sign(body)}"
        self.write("INSERT INTO api_keys VALUES(?,?,?,?,?,1)",
                   (hashlib.sha256(key.encode()).hexdigest(),customer,tier,max_robots,data["expires"]))
        return key
    def verify(self,key):
        if not key: return dict(FREE_TIER)
        body,_,sig=key.removeprefix("DO-ENT-").partition(".")
        if not key.startswith("DO-ENT-") or not hmac.compare_digest(sig.encode(),_sign(body).encode()):
            raise ValueError("invalid licence key")
        data=json.loads(base64.urlsafe_b64decode(body))
        if data["expires"]<time.time(): raise ValueError("licence expired")
        row=self.c.execute("SELECT active FROM api_keys WHERE hash=?",
                           (hashlib.sha256(key.encode()).hexdigest(),)).fetchone()
        if row and not row[0]: raise ValueError("licence revoked")
        return data
    def save_open_task(self, task_id, agent_id, framework, intent, task_name, pickup, drop, priority):
        self.write("INSERT OR REPLACE INTO open_tasks VALUES(?,?,?,?,?,?,?,?,?,?)",
                   (task_id,agent_id,framework,intent,task_name,pickup,drop,priority,"open",time.time()))
    def get_open_tasks(self):
        return self.c.execute("SELECT * FROM open_tasks WHERE status='open' ORDER BY priority ASC").fetchall()
    def save_provider(self, pid, company, cap, loc, fc, price, trust, lease_st, token, wh_url):
        self.write("INSERT OR REPLACE INTO providers VALUES(?,?,?,?,?,?,?,?,?,?)",
                   (pid,company,cap,json.dumps(loc),fc,price,trust,lease_st,token,wh_url))
    def load_providers(self):
        rows=self.c.execute("SELECT * FROM providers").fetchall()
        providers={}
        for r in rows:
            from adapters import Provider
            p=Provider(r[0],r[1],r[2],tuple(json.loads(r[3])),r[4],r[5],r[6],r[7],simulated=False,seen=time.time(),token=r[8],webhook_url=r[9])
            providers[p.provider_id]=p
        return providers

if __name__=="__main__":
    ap=argparse.ArgumentParser()
    ap.add_argument("--generate-key",nargs=2,metavar=("CUSTOMER","ROBOTS"),required=True)
    ap.add_argument("--tier",choices=["PRO","ENTERPRISE"],default="ENTERPRISE")
    ap.add_argument("--days",type=int,default=365)
    a=ap.parse_args()
    print(DB().generate_key(a.generate_key[0],int(a.generate_key[1]),a.tier,a.days))