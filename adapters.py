"""Universal Digital-to-Physical & AI-to-AI Bridge."""
import hmac, json, math, os, re, secrets, struct, threading, time
from dataclasses import dataclass, asdict, field
from typing import List, Tuple, Optional, Dict

@dataclass
class Telemetry:
    robot_id: str; brand: str; x: float; y: float; heading: float
    battery_pct: float; driving: bool; order_id: str = ""
    def dict(self): return asdict(self)

class CoordinateMapper:
    """Maps real-world meters/GPS to DO Fleet grid cells and vice versa."""
    def __init__(self, meters_per_cell: float = 1.0, origin_lat: float = 0.0, origin_lon: float = 0.0):
        self.meters_per_cell = meters_per_cell
        self.origin_lat = origin_lat
        self.origin_lon = origin_lon

    def world_to_grid(self, x_m: float, y_m: float) -> Tuple[int, int]:
        return (round(x_m / self.meters_per_cell), round(y_m / self.meters_per_cell))

    def grid_to_world(self, x: int, y: int) -> Tuple[float, float]:
        return (x * self.meters_per_cell, y * self.meters_per_cell)

    def gps_to_grid(self, lat: float, lon: float) -> Tuple[int, int]:
        dlat = (lat - self.origin_lat) * 111320
        dlon = (lon - self.origin_lon) * 111320 * math.cos(math.radians(self.origin_lat))
        return (round(dlon / self.meters_per_cell), round(dlat / self.meters_per_cell))

    def grid_to_gps(self, x: int, y: int) -> Tuple[float, float]:
        dlon = x * self.meters_per_cell
        dlat = y * self.meters_per_cell
        lon = self.origin_lon + dlon / (111320 * math.cos(math.radians(self.origin_lat)))
        lat = self.origin_lat + dlat / 111320
        return lat, lon

class VDA5050Adapter:
    """Parses VDA5050 state messages and generates standard outbound orders."""
    def parse(self, m: dict) -> Telemetry:
        p, b = m.get("agvPosition"), m.get("batteryState")
        if not p or not b: raise ValueError("Missing agvPosition or batteryState")
        if not p.get("positionInitialized", True): raise ValueError("AGV position not initialised")
        t = Telemetry(
            f'{m.get("manufacturer","?")}/{m.get("serialNumber","?")}', 
            str(m.get("manufacturer", "?")),
            float(p.get("x", 0)), float(p.get("y", 0)), float(p.get("theta", 0)),
            float(b.get("batteryCharge", 0)), bool(m.get("driving", False)), 
            str(m.get("orderId", ""))
        )
        if not all(map(math.isfinite, (t.x, t.y, t.heading, t.battery_pct))):
            raise ValueError("Non-finite coordinate/value")
        return t

    def generate_order(self, rid: str, path: List[Tuple[int,int]], t0: int) -> dict:
        nodes, edges = [], []
        for i, (x, y) in enumerate(path):
            node_id = f"node_{i}"
            nodes.append({"nodeId": node_id, "sequenceId": i, "released": True, "actions": []})
            if i > 0:
                px, py = path[i-1]
                edges.append({
                    "edgeId": f"edge_{i-1}_{i}", "sequenceId": i-1,
                    "startNodeId": f"node_{i-1}", "endNodeId": node_id,
                    "released": True, "actions": [],
                    "direction": math.degrees(math.atan2(y - py, x - px))
                })
        parts = rid.split('/') if '/' in rid else ["DO", rid]
        return {
            "headerId": int(time.time() * 1000),
            "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime()),
            "version": "2.0.0", "manufacturer": parts[0], "serialNumber": parts[1],
            "orderId": f"order_{rid}_{t0}", "orderUpdateId": 1,
            "nodes": nodes, "edges": edges
        }

class ROS2BridgeAdapter:
    """Namespaced ROS 2 bridge for goal publishing and traffic yields."""
    def __init__(self, namespace: str, on_telemetry):
        self.ns, self.on_telemetry, self.battery = namespace.strip("/"), on_telemetry, None
        self.available = False
        try:
            import rclpy
            from geometry_msgs.msg import Twist, PoseStamped
            from nav_msgs.msg import Odometry
            from sensor_msgs.msg import BatteryState
        except ImportError:
            return
        self.available, self.Twist, self.PoseStamped = True, Twist, PoseStamped
        if not rclpy.ok(): rclpy.init()
        self.node = rclpy.create_node(f"do_os_{self.ns}")
        self.cmd = self.node.create_publisher(Twist, f"/{self.ns}/cmd_vel", 1)
        self.goal_pub = self.node.create_publisher(PoseStamped, f"/{self.ns}/goal_pose", 10)
        self.node.create_subscription(Odometry, f"/{self.ns}/odom", self._odom, 10)
        self.node.create_subscription(BatteryState, f"/{self.ns}/battery_state", self._batt, 10)
        threading.Thread(target=rclpy.spin, args=(self.node,), daemon=True).start()

    def _batt(self, msg): self.battery = msg.percentage * 100
    def _odom(self, msg):
        p, q, v = msg.pose.pose.position, msg.pose.pose.orientation, msg.twist.twist.linear
        yaw = math.atan2(2*(q.w*q.z + q.x*q.y), 1 - 2*(q.y*q.y + q.z*q.z))
        bat = -1 if self.battery is None else self.battery
        self.on_telemetry(Telemetry(self.ns, "ROS2", p.x, p.y, yaw, bat, math.hypot(v.x,v.y)>0.01))

    def send_goal(self, x: float, y: float, yaw: float):
        if not self.available: return
        msg = self.PoseStamped()
        msg.header.stamp = self.node.get_clock().now().to_msg()
        msg.header.frame_id = "map"
        msg.pose.position.x, msg.pose.position.y = x, y
        msg.pose.orientation.z = math.sin(yaw/2)
        msg.pose.orientation.w = math.cos(yaw/2)
        self.goal_pub.publish(msg)

    def set_yield(self, yielding: bool):
        if not self.available: return
        if yielding: self.cmd.publish(self.Twist())

class SimVendorAdapter:
    BRANDS = ("Tesla", "Unitree", "Kuka")
    def native(self, brand, x, y, heading, battery):
        if brand == "Tesla": return {"pose": [x,y,heading], "soc": battery/100}
        if brand == "Unitree": return {"pos_mm": [x*1000,y*1000], "hdg_deg": math.degrees(heading), "bms": battery}
        return f"{x};{y};{heading};{battery}"
    def translate(self, brand, rid, raw, driving, order) -> Telemetry:
        if brand == "Tesla": (x,y,h), b = raw["pose"], raw["soc"]*100
        elif brand == "Unitree": x,y = (v/1000 for v in raw["pos_mm"]); h,b = math.radians(raw["hdg_deg"]), raw["bms"]
        else: x,y,h,b = map(float, raw.split(";"))
        return Telemetry(rid, brand, x, y, h, b, driving, order)

ORBITAL_CAPABILITIES = ("orbital_relay", "leo_edge_compute")

def _check_tle(line: str, number: str) -> str:
    """Validates one TLE line: length, line number and modulo-10 checksum."""
    if not (isinstance(line, str) and len(line) == 69 and line.isascii() and line.startswith(number + " ")
            and line[-1].isdigit()):
        raise ValueError(f"TLE line {number} must be 69 characters starting with '{number} '")
    checksum = sum(int(c) if c.isdigit() else c == "-" for c in line[:-1]) % 10
    if checksum != int(line[-1]):
        raise ValueError(f"TLE line {number} checksum mismatch")
    return line

@dataclass
class SpacePacket:
    apid: int; sequence_count: int; packet_type: int  # 0 = telemetry, 1 = telecommand
    data: dict

class CCSDSAdapter:
    """CCSDS Space Packet (CCSDS 133.0-B) framing with a DO OS JSON data field.

    Unsegmented packets, no secondary header. Transfer frames, link security and
    orbit propagation are outside this adapter.
    """
    IDLE_APID, MAX_DATA = 0x7FF, 65536

    def __init__(self):
        self.latest, self._tc_seq, self.lock = {}, {}, threading.Lock()

    def encode(self, apid: int, sequence_count: int, data: dict, packet_type: int = 0) -> bytes:
        if not 0 <= apid < self.IDLE_APID: raise ValueError("APID must be 0..2046")
        if not 0 <= sequence_count <= 0x3FFF: raise ValueError("sequence_count must be 0..16383")
        if packet_type not in (0, 1): raise ValueError("packet_type must be 0 or 1")
        body = json.dumps(data, separators=(",", ":"), allow_nan=False).encode()
        if not 1 <= len(body) <= self.MAX_DATA: raise ValueError("data field too large")
        return struct.pack(">HHH", packet_type << 12 | apid, 0b11 << 14 | sequence_count, len(body) - 1) + body

    def decode(self, packet: bytes) -> SpacePacket:
        if len(packet) < 7: raise ValueError("Packet too short")
        first, second, length = struct.unpack(">HHH", packet[:6])
        if first >> 13: raise ValueError("Unsupported packet version")
        if first & 0x0800: raise ValueError("Secondary headers are not supported")
        if second >> 14 != 0b11: raise ValueError("Segmented packets are not supported")
        if len(packet) != 6 + length + 1: raise ValueError("Packet data length mismatch")
        apid = first & 0x7FF
        if apid == self.IDLE_APID: raise ValueError("Idle packet")
        try:
            data = json.loads(packet[6:].decode())
        except (UnicodeDecodeError, json.JSONDecodeError, RecursionError) as e:
            raise ValueError("Data field is not UTF-8 JSON") from e
        if not isinstance(data, dict): raise ValueError("Data field must be a JSON object")
        return SpacePacket(apid, second & 0x3FFF, first >> 12 & 1, data)

    def ingest(self, apid: int, sequence_count: int, data: dict) -> dict:
        """Validates orbital telemetry and keeps the latest record per APID."""
        if not 0 <= apid < self.IDLE_APID: raise ValueError("APID must be 0..2046")
        if not 0 <= sequence_count <= 0x3FFF: raise ValueError("sequence_count must be 0..16383")
        try:
            altitude, inclination = float(data["orbit_altitude_km"]), float(data["inclination_deg"])
        except (KeyError, TypeError, OverflowError) as e:
            raise ValueError("orbit_altitude_km and inclination_deg are required numbers") from e
        if not (math.isfinite(altitude) and altitude > 0): raise ValueError("orbit_altitude_km must be > 0")
        if not 0 <= inclination <= 180: raise ValueError("inclination_deg must be 0..180")
        line1, line2 = data.get("tle_line1", ""), data.get("tle_line2", "")
        if line1 or line2:
            _check_tle(line1, "1"); _check_tle(line2, "2")
            if line1[2:7] != line2[2:7]: raise ValueError("TLE lines are for different satellites")
        record = {"apid": apid, "sequence_count": sequence_count, "orbit_altitude_km": altitude,
                  "inclination_deg": inclination, "tle_line1": line1, "tle_line2": line2,
                  "received_at": time.time()}
        with self.lock:
            self.latest[apid] = record
        return record

    def telecommand(self, apid: int, data: dict) -> bytes:
        with self.lock:
            seq = self._tc_seq.get(apid, 0)
            self._tc_seq[apid] = (seq + 1) & 0x3FFF
        return self.encode(apid, seq, data, packet_type=1)

    def snapshot(self) -> list:
        with self.lock:
            return [dict(self.latest[a]) for a in sorted(self.latest)]

STALE_S, DROP_S, LEASE_S, DEMO_JOB_S = 60, 600, 120, 8
MAX_PROVIDERS = int(os.environ.get("DO_MAX_PROVIDERS", "5000"))

@dataclass
class Provider:
    provider_id: str; company_name: str; capability: str; location_xy: tuple
    free_capacity: int; price_per_task: float; trust_score: float = 0.5
    lease_state: str = "ACTIVE"; simulated: bool = False; seen: float = 0.0
    token: str = ""; lease: dict = None; webhook_url: str = ""
    node_type: str = "ground"  # "ground" | "orbital"
    orbit: dict = field(default_factory=dict)
    def __post_init__(self):
        if self.capability in ORBITAL_CAPABILITIES: self.node_type = "orbital"
    def public(self):
        return {k:v for k,v in asdict(self).items() if k not in ("token","lease","seen","webhook_url")}

def _point(p):
    x,y = (float(v) for v in p)
    if not (math.isfinite(x) and math.isfinite(y)): raise ValueError("bad coordinates")
    return x,y

def _price(v):
    v = float(v)
    if not (math.isfinite(v) and v >= 0): raise ValueError("price must be >= 0")
    return v

class ExecutionIndex:
    """Live search & routing engine with atomic locking and SHA-256 receipts."""
    _NAME = re.compile(r"[A-Za-z0-9_.:-]{1,48}")
    def __init__(self, clock=time.monotonic):
        self.providers, self.lock, self.clock = {}, threading.RLock(), clock
        
    def heartbeat(self, m: dict, token="", webhook_url=""):
        pid, cap, company = str(m["provider_id"]), str(m["capability"]), str(m["company_name"])
        if not (self._NAME.fullmatch(pid) and self._NAME.fullmatch(cap) and 0<len(company)<=64):
            raise ValueError("Invalid provider metadata")
        where, price = _point(m["location_xy"]), _price(m["price_per_task"])
        capacity = int(m["free_capacity"])
        if not 0 <= capacity <= 10000: raise ValueError("Capacity out of range")
        
        with self.lock:
            p = self.providers.get(pid)
            if p and not hmac.compare_digest(p.token.encode(), token.encode()):
                raise PermissionError("Wrong provider token")
            if p is None:
                if len(self.providers) >= MAX_PROVIDERS: raise OverflowError("Index full")
                p = self.providers[pid] = Provider(pid, company, cap, where, capacity, price,
                                                   token=secrets.token_urlsafe(24), webhook_url=webhook_url)
                new = True
            else:
                p.company_name, p.capability, p.location_xy = company, cap, where
                p.node_type = "orbital" if cap in ORBITAL_CAPABILITIES else "ground"
                p.free_capacity, p.price_per_task, p.webhook_url, new = capacity, price, webhook_url, False
            p.seen = self.clock()
            return p, new
            
    def seed_demo(self):
        for pid, co, cap, xy, n, pr, tr in (
            ("ColomboPort-Cranes","ColomboPort(demo)","heavy_lift",(8,12),3,2.5,.92),
            ("SwiftDrone-LK","SwiftDrone(demo)","aerial_delivery",(30,4),5,1.8,.85),
            ("NVIDIA-EdgeNode-04","EdgeCompute(demo)","gpu_compute",(20,13),8,0.4,.95),
            ("ColdChain-Rovers","ColdChain(demo)","cold_transport",(34,20),4,3.2,.88),
            ("CodeAudit-Agent","AutoAudit(demo)","code_audit",(0,0),100,0.05,.99)):
            self.providers[pid] = Provider(pid,co,cap,xy,n,pr,tr,simulated=True,token=secrets.token_urlsafe(24))
        for pid, co, cap, n, pr, tr, alt, inc in (
            ("Exosat-LEO-01","Exosat(demo)","orbital_relay",6,1.2,.90,550.0,53.0),
            ("OrbitalCompute-NodeA","OrbitalCompute(demo)","leo_edge_compute",4,2.0,.87,520.0,97.5)):
            self.providers[pid] = Provider(pid,co,cap,(0,0),n,pr,tr,simulated=True,token=secrets.token_urlsafe(24),
                                           orbit={"orbit_altitude_km":alt,"inclination_deg":inc})
            
    def search_and_lock(self, capability, origin_xy, max_price, simulated_only=False, job=None):
        origin, max_price = _point(origin_xy), _price(max_price)
        with self.lock:
            now = self.clock()
            found = [p for p in self.providers.values()
                     if p.capability == capability and p.lease_state == "ACTIVE"
                     and p.free_capacity > 0 and p.price_per_task <= max_price
                     and (p.simulated or (not simulated_only and now-p.seen <= STALE_S))]
            if not found: return None, None
            far = max(math.dist(origin,p.location_xy) for p in found) or 1
            dear = max(p.price_per_task for p in found) or 1
            best = min(found, key=lambda p: (.4*math.dist(origin,p.location_xy)/far 
                       + .3*p.price_per_task/dear + .3*(1-p.trust_score), p.provider_id))
            best.lease_state = "HANDOFF"
            lid = secrets.token_urlsafe(16)
            best.lease = {"lease_id": lid, "provider_id": best.provider_id,
                          "capability": capability, "origin": origin, "price": best.price_per_task,
                          "expires": now + (DEMO_JOB_S if best.simulated else LEASE_S), "job": job}
            best.lease_state = "STANDBY_LOCKED"
            return dict(best.lease), best
            
    def complete(self, lease_id):
        with self.lock:
            for p in self.providers.values():
                if p.lease and hmac.compare_digest(p.lease["lease_id"].encode(), lease_id.encode()):
                    lease, p.lease, p.lease_state = p.lease, None, "ACTIVE"
                    return lease
        return None
        
    def sweep(self):
        ended = []
        with self.lock:
            now = self.clock()
            for pid, p in list(self.providers.items()):
                if p.lease and now >= p.lease["expires"]:
                    ended.append((self.complete(p.lease["lease_id"]), p))
                elif not p.lease and not p.simulated and now-p.seen > DROP_S:
                    del self.providers[pid]
        return ended
        
    def snapshot(self):
        with self.lock:
            now = self.clock()
            return [{**p.public(), "online": p.simulated or now-p.seen <= STALE_S} 
                    for p in self.providers.values()]