"""Persistent client assignments, serialized across panel and health processes."""

from dataclasses import asdict
import json
from pathlib import Path
import sqlite3

from gateway.app.apply import ApplyResult, EgressApplier, SubprocessEgressRunner
from gateway.app.exit_store import ExitRepository, ExitStatus
from gateway.app.renderer import ClientRoute, ExitRoute, GatewayState


def assign_clients(clients, exits, previous, preferences=None):
    """Balance client counts while retaining as many assignments as possible."""
    available = {route.name for route in exits}
    counts = {route.name: 0 for route in exits}
    retained = {}
    fixed = set()
    for name, address in clients:
        preferred = (preferences or {}).get(name)
        if preferred in available:
            retained[name] = ClientRoute(name, address, preferred)
            counts[preferred] += 1
            fixed.add(name)
            continue
        old = previous.get(name)
        if old and old.address == address and old.exit_id in available:
            retained[name] = old
            counts[old.exit_id] += 1
    for name, address in clients:
        if name not in retained and counts:
            selected = min(counts, key=lambda exit_id: counts[exit_id])
            retained[name] = ClientRoute(name, address, selected)
            counts[selected] += 1

    # A recovered exit may have no clients while the survivor holds everyone.
    # Move only the excess clients, and leave an already balanced pool untouched.
    while counts:
        movable = {c.exit_id for c in retained.values() if c.name not in fixed}
        if not movable:
            break
        busiest = max((key for key in counts if key in movable), key=counts.get)
        least_used = min(counts, key=counts.get)
        if counts[busiest] - counts[least_used] <= 1:
            break
        client = next(
            client for client in reversed(tuple(retained.values()))
            if client.exit_id == busiest and client.name not in fixed
        )
        retained[client.name] = ClientRoute(client.name, client.address, least_used)
        counts[busiest] -= 1
        counts[least_used] += 1
    return tuple(retained[name] for name, _ in clients if name in retained)


class ClientRoutingController:
    def __init__(self, state_dir: Path, applier=None):
        self.state_dir = state_dir
        self.applier = applier or EgressApplier(SubprocessEgressRunner())
        state_dir.mkdir(parents=True, exist_ok=True)
        with self._connect() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("CREATE TABLE IF NOT EXISTS routing (id INTEGER PRIMARY KEY CHECK(id=1), state TEXT NOT NULL)")
            conn.execute("CREATE TABLE IF NOT EXISTS preferences (name TEXT PRIMARY KEY, peer TEXT NOT NULL, exit_id TEXT NOT NULL)")

    def _connect(self):
        return sqlite3.connect(self.state_dir / "routing.sqlite3", timeout=60)

    @staticmethod
    def _read_state(conn):
        row = conn.execute("SELECT state FROM routing WHERE id=1").fetchone()
        if not row:
            return GatewayState((), client_routing=True)
        value = json.loads(row[0])
        return GatewayState(
            tuple(ExitRoute(**item) for item in value["exits"]),
            tuple(ClientRoute(**item) for item in value["clients"]),
            True,
        )

    def active_state(self):
        with self._connect() as conn:
            return self._read_state(conn)

    def _healthy(self, desired):
        path = self.state_dir / "health.sqlite3"
        states = {}
        if path.exists():
            with sqlite3.connect(path, timeout=30) as conn:
                if conn.execute("SELECT 1 FROM sqlite_master WHERE name='exit_health'").fetchone():
                    states = dict(conn.execute("SELECT exit_id,status FROM exit_health"))
        return tuple(route for route in desired.exits if states.get(route.name) != "down")

    def _clients(self):
        path = self.state_dir / "clients.sqlite3"
        if not path.exists():
            return []
        with sqlite3.connect(path, timeout=30) as conn:
            return conn.execute("SELECT name,address,public_key FROM clients WHERE profile <> '' AND address IS NOT NULL AND address <> '' ORDER BY name").fetchall()

    def choices(self):
        with self._connect() as conn:
            conn.execute("BEGIN")
            active = self._read_state(conn)
            prefs = dict(conn.execute("SELECT name,exit_id FROM preferences"))
        online = {r.name for r in active.exits}
        nodes = ExitRepository(self.state_dir / "exits.sqlite3").list()
        labels = {n.id: f"{n.name} · {n.address}" for n in nodes}
        options = {n.id: labels[n.id] for n in nodes if n.status is ExitStatus.READY and n.id in online}
        current = {c.name: labels.get(c.exit_id) for c in active.clients}
        return options, current, {name: key for name, key in prefs.items() if key in labels}, labels

    def _sync_locked(self, conn, desired, force, change=None):
        previous = self._read_state(conn)
        exits = self._healthy(desired)
        rows = self._clients()
        peers = {name: peer or address for name, address, peer in rows}
        if change:
            name, key = change
            if name not in peers:
                raise ValueError("Клиент больше не доступен.")
            if key != "auto" and key not in {r.name for r in exits}:
                raise ValueError("VPS недоступен. Выберите другой сервер.")
            conn.execute("DELETE FROM preferences WHERE name=?", (name,))
            if key != "auto":
                conn.execute("INSERT INTO preferences VALUES (?,?,?)", (name, peers[name], key))
        preferences = {}
        for name, peer, key in conn.execute("SELECT * FROM preferences").fetchall():
            if peers.get(name) != peer:
                conn.execute("DELETE FROM preferences WHERE name=?", (name,))
            else:
                preferences[name] = key
        clients = assign_clients([(n, a) for n, a, _ in rows], exits,
                                 {c.name: c for c in previous.clients}, preferences)
        target = GatewayState(exits, clients, True)
        if target != previous or force:
            result = self.applier.apply(previous, target)
            if result.active != target:
                raise RuntimeError("Не удалось применить маршрутизацию клиентов")
            conn.execute("INSERT INTO routing VALUES (1, ?) ON CONFLICT(id) DO UPDATE SET state=excluded.state", (json.dumps(asdict(target)),))
        return target

    def sync(self, force=False, *, change=None):
        with self._connect() as conn:
            # SQLite provides one cross-process lock for both generated files,
            # route mutations and assignment commits, including client changes.
            conn.execute("BEGIN IMMEDIATE")
            nodes = ExitRepository(self.state_dir / "exits.sqlite3").list()
            known = {node.id for node in nodes}
            for (key,) in conn.execute("SELECT DISTINCT exit_id FROM preferences").fetchall():
                if key not in known:
                    conn.execute("DELETE FROM preferences WHERE exit_id=?", (key,))
            routes = tuple(
                ExitRoute(r.id, r.interface, r.address, r.route_table, r.mark)
                for r in nodes
                if r.status is ExitStatus.READY
            )
            return self._sync_locked(conn, GatewayState(routes), force, change)

    def apply(self, previous, desired):
        """Lifecycle adapter: report acceptance of desired nodes, even if unhealthy."""
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            self._sync_locked(conn, desired, True)
        return ApplyResult(active=desired)


def main():
    import os
    ClientRoutingController(Path(os.getenv("AWG_GATEWAY_STATE_DIR", "/var/lib/awg-gateway"))).sync(force=True)


if __name__ == "__main__":
    main()
