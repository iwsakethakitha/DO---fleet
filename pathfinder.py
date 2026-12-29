"""Token-passing traffic control over a space-time reservation table.
Unified planning for both real & simulated robots."""
import heapq, json, math, random
from collections import deque
from pathlib import Path
import numpy as np
from adapters import SimVendorAdapter, CoordinateMapper

def default_map(w=40, h=26):
    rows = []
    for y in range(h):
        row = ""
        for x in range(w):
            edge_x, edge_y = x in (0, w - 1), y in (0, h - 1)
            if edge_x and edge_y: row += "#"
            elif edge_y: row += ("L" if y == 0 else "D") if x % 3 else "P"
            elif edge_x: row += "C" if y % 2 else "P"
            elif 3 <= x < w - 3 and 3 <= y < h - 3 and x % 4 in (0, 1) and y % 6 != 1: row += "#"
            else: row += "."
        rows.append(row)
    return rows

class Grid:
    def __init__(self, path="warehouse_map.json"):
        p = Path(path)
        self.rows = json.loads(p.read_text())["rows"] if p.exists() else default_map()
        self.cells = np.array([list(r) for r in self.rows])
        self.h, self.w = self.cells.shape
        self.ends = {(x, y): str(c) for (y, x), c in np.ndenumerate(self.cells) if c in "LDCP"}
        self._dist = {}
    def neighbours(self, c):
        for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1)):
            x, y = c[0] + dx, c[1] + dy
            if 0 <= x < self.w and 0 <= y < self.h and self.cells[y, x] != "#":
                yield x, y
    def dist(self, goal):
        if goal not in self._dist:
            d, q = {goal: 0}, deque([goal])
            while q:
                c = q.popleft()
                for n in self.neighbours(c):
                    if n not in d:
                        d[n] = d[c] + 1
                        if n not in self.ends: q.append(n)
            self._dist[goal] = d
        return self._dist[goal]

class SpaceTimeAStar:
    def __init__(self, grid):
        self.g, self.v, self.e, self.park, self.owned = grid, {}, {}, {}, {}
    def reserve(self, rid, path, t0):
        keys = []
        for i, c in enumerate(path):
            self.v[c, t0 + i] = rid; keys.append((self.v, (c, t0 + i)))
            if i + 1 < len(path):
                k = (c, path[i + 1], t0 + i)
                self.e[k] = rid; keys.append((self.e, k))
        self.park[path[-1]] = (rid, t0 + len(path) - 1); keys.append((self.park, path[-1]))
        self.owned[rid] = (keys, path[:], t0)
    def release(self, rid):
        for table, key in self.owned.pop(rid, ([],))[0]:
            table.pop(key, None)
    def plan(self, rid, start, goal, t0, blocked=frozenset()):
        if self.park.get(goal, (rid,))[0] != rid: return None
        old = self.owned.get(rid); self.release(rid)
        path = self._search(start, goal, t0, blocked)
        if path: self.reserve(rid, path, t0)
        elif old: self.reserve(rid, old[1], old[2])
        return path
    def _search(self, start, goal, t0, blocked):
        d = self.g.dist(goal)
        if start not in d: return None
        busy = max((t for c, t in self.v if c == goal), default=-1)
        heap, seen, came = [(d[start], t0, start)], {(start, t0)}, {}
        while heap and len(seen) < 20000:
            _, t, c = heapq.heappop(heap)
            if c == goal and t > busy:
                path = [c]
                while (c, t) != (start, t0):
                    c, t = came[c, t], t - 1; path.append(c)
                return path[::-1]
            for n in (*self.g.neighbours(c), c):
                s = (n, t + 1)
                p = self.park.get(n)
                if (s in seen or n not in d or n in blocked or s in self.v
                        or (p and t + 1 >= p[1]) or (n, c, t) in self.e
                        or (n in self.g.ends and n not in (goal, start))):
                    continue
                seen.add(s); came[s] = c
                heapq.heappush(heap, (t + 1 - t0 + d[n], t + 1, n))
        return None

class Robot:
    def __init__(self, rid, brand, pos, battery, is_external=False):
        self.id, self.brand, self.pos, self.battery = rid, brand, pos, battery
        self.path, self.goal, self.task, self.phase = [pos], None, "", "idle"
        self.partner, self.state, self.heading = None, "IDLE", 0.0
        self.is_external = is_external
        self.last_command = None

class TaskBroker:
    """Assigns deliveries and hands cargo from a low robot to another brand."""
    def __init__(self, fleet):
        self.f, self.n, self.queue = fleet, 0, []
    def step(self, r):
        f = self.f
        arrived = r.goal == r.pos
        if r.phase.startswith("handoff"):
            other = r.partner
            if r.phase == "handoff_give" and arrived and other.goal == other.pos:
                other.task, r.task = r.task, ""
                other.phase, r.phase, other.partner, r.partner = "deliver", "charge", None, None
                other.goal, r.goal = f.free("D", other), f.free("C", r)
                f.log(f"[BROKER] {r.id} -> {other.id}: {other.task} transferred")
        elif r.phase == "deliver" and r.battery < 20:
            self.handoff(r)
        elif arrived and r.phase in ("pickup", "deliver") \
                and f.grid.ends[r.pos] != ("L" if r.phase == "pickup" else "D"):
            r.goal = f.free("L" if r.phase == "pickup" else "D", r)
        elif arrived and r.phase == "pickup":
            r.phase, r.goal = "deliver", f.free("D", r)
        elif arrived and r.phase == "deliver":
            f.deliveries += 1; f.on_delivery(r.task, r.id)
            f.log(f"[DONE] {r.task} delivered by {r.id}")
            r.task, r.phase, r.goal = "", "idle", None
        elif r.phase == "charge":
            if arrived and f.grid.ends[r.pos] == "C":
                r.battery = min(90, r.battery + 4)
                if r.battery >= 90: r.phase, r.goal = "idle", None
            elif arrived: r.goal = f.free("C", r)
        elif r.phase == "idle":
            if r.battery < 35:
                r.phase, r.goal = "charge", f.free("C", r)
            else:
                if not self.queue:
                    self.n += 1; self.queue.append(f"DEL-{self.n:04d}")
                r.task, r.phase, r.goal = self.queue.pop(0), "pickup", f.free("L", r)
    def handoff(self, giver):
        f = self.f
        takers = [r for r in f.robots if r.brand != giver.brand and r.battery > 50
                  and r.phase in ("idle", "pickup")]
        if not takers: return
        taker = min(takers, key=lambda r: math.dist(r.pos, giver.pos))
        taken = f.claimed(giver, taker)
        pairs = [(a, b) for a in f.grid.ends if a not in taken
                 for b in ((a[0] + 1, a[1]), (a[0], a[1] + 1)) if b in f.grid.ends and b not in taken]
        if not pairs: return
        a, b = min(pairs, key=lambda p: math.dist(p[0], giver.pos))
        if taker.task: self.queue.append(taker.task); taker.task = ""
        giver.goal, taker.goal = a, b
        giver.phase, taker.phase = "handoff_give", "handoff_take"
        giver.partner, taker.partner = taker, giver
        f.log(f"[TRANSLATOR] {giver.brand} -> {taker.brand}: LOW_BATTERY "
              f"({int(giver.battery)}%) -> HANDOFF_REQUEST")

class Fleet:
    def __init__(self, count, grid=None, log=print, on_delivery=lambda *a: None, seed=1, mapper=None):
        self.grid, self.log, self.on_delivery = grid or Grid(), log, on_delivery
        self.planner, self.broker = SpaceTimeAStar(self.grid), TaskBroker(self)
        self.sim, self.t, self.deliveries, self.blocked = SimVendorAdapter(), 0, 0, frozenset()
        self.mapper = mapper or CoordinateMapper()
        rng = random.Random(seed)
        count = max(0, min(count, len(self.grid.ends) - 16))
        self.robots = []
        for i, pos in enumerate(rng.sample(sorted(self.grid.ends), count)):
            brand = self.sim.BRANDS[i % 3]
            r = Robot(f"{brand}-{i + 1:02d}", brand, pos, rng.uniform(25, 95))
            self.robots.append(r); self.planner.reserve(r.id, [pos], 0)
    def register_external(self, rid, brand, pos, battery):
        """Register a real VDA5050 or ROS2 robot into the fleet planner."""
        r = Robot(rid, brand, pos, battery, is_external=True)
        self.robots.append(r)
        self.planner.reserve(r.id, [pos], self.t)
        return r
    def update_external(self, rid, pos, battery):
        for r in self.robots:
            if r.id == rid:
                r.pos, r.battery = pos, battery
                return r
        return None
    def claimed(self, *me):
        return {c for r in self.robots if r not in me for c in (r.path[-1], r.goal) if c}
    def free(self, kind, r):
        taken = self.claimed(r)
        options = [c for c, k in self.grid.ends.items() if k == kind and c not in taken] \
            or [c for c in self.grid.ends if c not in taken and c != r.pos] or [r.pos]
        return min(options, key=lambda c: math.dist(c, r.pos))
    def step(self):
        self.t += 1
        for r in self.robots:
            if len(r.path) > 1 and not r.is_external:
                old = r.path.pop(0)
                r.pos = r.path[0]
                if r.pos != old:
                    r.heading = math.atan2(r.pos[1] - old[1], r.pos[0] - old[0])
                    r.battery = max(0, r.battery - (0.5 if r.brand == "Unitree" else 0.25))
        for r in self.robots:
            self.broker.step(r)
        for r in self.robots:
            if r.goal and r.path[-1] != r.goal:
                path = self.planner.plan(r.id, r.pos, r.goal, self.t, self.blocked)
                if path: r.path = path[:]
            waiting = r.goal and r.goal != r.pos and (len(r.path) < 2 or r.path[1] == r.pos)
            r.state = ("YIELDING" if waiting else "HANDOFF" if r.partner else
                       "CHARGING" if r.phase == "charge" and r.goal == r.pos else
                       "IDLE" if r.goal in (None, r.pos) else "MOVING")
            # Generate command for external robots
            if r.is_external:
                if r.state == "YIELDING":
                    r.last_command = {"action": "HOLD", "reason": "traffic_yield"}
                elif r.path and len(r.path) > 1:
                    next_pos = r.path[1]
                    world_x, world_y = self.mapper.grid_to_world(*next_pos)
                    r.last_command = {"action": "MOVE", "waypoint": {"x": world_x, "y": world_y}, "heading": r.heading}
                else:
                    r.last_command = {"action": "HOLD", "reason": "goal_reached"}
    def telemetry(self):
        return [{**self.sim.translate(r.brand, r.id, self.sim.native(
            r.brand, *r.pos, r.heading, r.battery), r.state == "MOVING", r.task).dict(),
            "state": r.state, "is_external": r.is_external} for r in self.robots]