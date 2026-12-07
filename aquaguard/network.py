"""Parse the L-TOWN EPANET model (INP) and split the network into hydraulic zones.

Zones are found by cutting every PRV and the pump: whatever stays connected
is one zone. This is computed from the published model, not typed by hand.
"""
from __future__ import annotations

from collections import defaultdict
from pathlib import Path


def _sections(path: Path) -> dict[str, list[list[str]]]:
    out: dict[str, list[list[str]]] = defaultdict(list)
    current = None
    for raw in path.read_text(encoding="utf-8", errors="ignore").splitlines():
        line = raw.split(";", 1)[0].strip()
        if not line:
            continue
        if line.startswith("["):
            current = line.strip("[]").upper()
            continue
        if current:
            out[current].append(line.split())
    return out


def parse_inp(path: Path) -> dict:
    s = _sections(path)
    pipes = {r[0]: {"n1": r[1], "n2": r[2], "length_m": float(r[3]), "diameter_mm": float(r[4])}
             for r in s["PIPES"]}
    pumps = {r[0]: {"n1": r[1], "n2": r[2], "curve": r[4] if len(r) > 4 else None} for r in s["PUMPS"]}
    valves = {r[0]: {"n1": r[1], "n2": r[2], "type": r[4], "setting": float(r[5])} for r in s["VALVES"]}
    junctions = {r[0]: float(r[1]) for r in s["JUNCTIONS"]}
    reservoirs = {r[0]: float(r[1]) for r in s["RESERVOIRS"]}
    tanks = {r[0]: {"elevation": float(r[1]), "diameter_m": float(r[5]), "min": float(r[3]), "max": float(r[4])}
             for r in s["TANKS"]}
    coords = {r[0]: (float(r[1]), float(r[2])) for r in s["COORDINATES"]}
    curves: dict[str, list[tuple[float, float]]] = defaultdict(list)
    for r in s["CURVES"]:
        curves[r[0]].append((float(r[1]), float(r[2])))
    efficiency = None
    for r in s["ENERGY"]:
        if r[0].lower() == "global" and r[1].lower() == "efficiency":
            efficiency = float(r[2]) / 100.0
    return dict(pipes=pipes, pumps=pumps, valves=valves, junctions=junctions, reservoirs=reservoirs,
                tanks=tanks, coords=coords, curves=dict(curves), global_efficiency=efficiency)


def find_zones(net: dict) -> dict[str, str]:
    """Return node -> zone label. Cuts PRVs and pumps, then labels components."""
    parent: dict[str, str] = {}

    def find(x: str) -> str:
        parent.setdefault(x, x)
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a: str, b: str) -> None:
        parent[find(a)] = find(b)

    nodes = set(net["junctions"]) | set(net["reservoirs"]) | set(net["tanks"])
    for n in nodes:
        find(n)
    for p in net["pipes"].values():
        union(p["n1"], p["n2"])

    groups: dict[str, set[str]] = defaultdict(set)
    for n in nodes:
        groups[find(n)].add(n)

    # Naming follows the BattLeDIM paper:
    #   SRC = reservoir inlet pipes, A = area fed from the sources through PRVs,
    #   B = area fed from A through a PRV, C = area fed by the pump via tank T1.
    named: dict[str, str] = {}
    for root, members in groups.items():
        if any(r in members for r in net["reservoirs"]):
            named[root] = "SRC"
        elif any(t in members for t in net["tanks"]):
            named[root] = "C"
    changed = True
    while changed:
        changed = False
        for v in net["valves"].values():
            up, down = find(v["n1"]), find(v["n2"])
            if up in named and down not in named:
                named[down] = "A" if named[up] == "SRC" else "B"
                changed = True
    label: dict[str, str] = {}
    for root, members in groups.items():
        name = named.get(root, "UNASSIGNED")
        for n in members:
            label[n] = name
    return label


def pipe_zone(net: dict, node_zone: dict[str, str], pipe_id: str) -> str | None:
    p = net["pipes"].get(pipe_id)
    if not p:
        return None
    return node_zone.get(p["n1"]) or node_zone.get(p["n2"])
