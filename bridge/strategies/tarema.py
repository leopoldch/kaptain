# Tarema (Bader et al., IEEE BigData 2021), as a policy of the decider, for comparison:
#    the nodes are measured once with micro-benchmarks (kexp.py bench: sysbench CPU and memory,
#    fio sequential and random read and write), grouped by k-means, the number of groups chosen by
#    the silhouette, and each group ranked from 1 to k on CPU, memory and I/O. A task has the same
#    three ranks; a pod goes to the group whose ranks are closest (sum of the gaps, a tie to the
#    stronger group), and there to the least loaded node; to the next group when no node is left.
#    Tarema ranks a task from its usage in past runs (Nextflow's traces). Here the rank is given:
#    each stress-ng task loads one resource and ranks k on it. Its other ranks are not known, so
#    only that one counts: given a rank of 1 on the others, a CPU task would go to the nodes weak
#    in memory and disk, a gap no measured usage stands for.
#    A task without ranks goes to the least loaded node, as Tarema does with a task never run.
#    Its code (github.com/CRC-FONDA) needs Nextflow; this is its method, not its code.
# tarema-wait pays for the measures: a node new to the campaign (not one of its training nodes)
#    takes no pod until as long as its measure took has passed since the run started, as when it
#    joins a cluster and is measured first. The load the measure puts on it is not counted.

import time

import numpy as np

from .base import SchedulingStrategy
from .least_allocated import LeastAllocated

WORKLOAD = "kaptain.io/workload"
FEATURES = ("cpu", "memory", "seq_read", "seq_write", "rand_read", "rand_write")  # as kexp.py bench gives them
IO = FEATURES[2:]
RESOURCES = ("cpu", "memory", "io")
LOADS = {"cpu": "cpu", "memory": "memory", "disk": "io"}  # the resource each task loads
INITS = 20  # k-means restarts, seeded: the same measures give the same groups


def kmeans(points, k, rng):
    """k-means++, the best of INITS restarts by inertia. Returns each point's group."""
    best, best_inertia = None, np.inf
    for _ in range(INITS):
        centers = [points[rng.integers(len(points))]]
        while len(centers) < k:
            d = np.min(((points[:, None] - np.array(centers)[None]) ** 2).sum(-1), axis=1)
            centers.append(points[rng.choice(len(points), p=d / d.sum())] if d.sum() > 0 else points[rng.integers(len(points))])
        centers = np.array(centers)
        for _ in range(100):
            groups = ((points[:, None] - centers[None]) ** 2).sum(-1).argmin(1)
            moved = np.array([points[groups == g].mean(0) if (groups == g).any() else centers[g] for g in range(k)])
            if np.allclose(moved, centers):
                break
            centers = moved
        inertia = ((points - centers[groups]) ** 2).sum()
        if len(set(groups)) == k and inertia < best_inertia:
            best, best_inertia = groups, inertia
    return best


def silhouette(points, groups):
    distances = np.sqrt(((points[:, None] - points[None]) ** 2).sum(-1))
    scores = []
    for i, g in enumerate(groups):
        same = groups == g
        if same.sum() == 1:
            scores.append(0.0)  # a point alone in its group, as scikit-learn counts it
            continue
        a = distances[i, same].sum() / (same.sum() - 1)
        b = min(distances[i, groups == h].mean() for h in set(groups) if h != g)
        scores.append((b - a) / max(a, b) if max(a, b) > 0 else 0.0)
    return float(np.mean(scores))


def node_groups(bench):
    """Each node's group and each group's ranks (1 the weakest, k the strongest) on RESOURCES."""
    names = sorted(bench)
    raw = np.array([[float(bench[n][f]) for f in FEATURES] for n in names])
    span = raw.max(0) - raw.min(0)
    points = (raw - raw.min(0)) / np.where(span > 0, span, 1.0)  # each feature from 0 to 1
    rng = np.random.default_rng(0)
    if len(names) <= 2:
        groups = np.arange(len(names))
    else:
        tried = {k: kmeans(points, k, rng) for k in range(2, len(names))}
        tried = {k: g for k, g in tried.items() if g is not None}
        groups = max(tried.values(), key=lambda g: silhouette(points, g))
    k = len(set(groups))
    centroid = {g: points[groups == g].mean(0) for g in range(k)}
    strength = {g: {"cpu": c[0], "memory": c[1], "io": c[2:].mean()} for g, c in centroid.items()}
    ranks = {g: {} for g in range(k)}
    for resource in RESOURCES:
        for rank, g in enumerate(sorted(range(k), key=lambda g: strength[g][resource]), start=1):
            ranks[g][resource] = rank
    return {n: int(g) for n, g in zip(names, groups)}, {int(g): r for g, r in ranks.items()}


class Tarema(SchedulingStrategy):
    """Tarema's allocation: the node group whose ranks match the task's, then the least loaded node."""

    name = "tarema"

    def __init__(self):
        self.group, self.ranks = {}, {}
        self.load = LeastAllocated()

    def settle(self, phase, prior="", sheets=None, bench=None):
        """Before a run, the measures of its nodes (kexp.py bench): the groups are made again from
        them. Nothing to learn after a run."""
        if prior:
            raise ValueError(f"{self.name} has no runtime estimates: no prior {prior!r}")
        if bench:
            self.group, self.ranks = node_groups(bench)
        elif phase and not self.group:
            raise ValueError("tarema: no node measures (kexp.py bench, KEXP_BENCH)")
        return {"settled": False, "groups": self.group, "ranks": {str(g): r for g, r in self.ranks.items()}}

    def scores(self, snapshot: dict) -> dict[str, float]:
        free = self.load.scores(snapshot)  # from 0 to 1, the most free CPU and memory highest
        task = LOADS.get((snapshot["pod"].get("labels") or {}).get(WORKLOAD))
        if task is None:
            return free
        unknown = sorted(n["name"] for n in snapshot["nodes"] if n["name"] not in self.group)
        if unknown:
            raise ValueError(f"tarema: no measures for {', '.join(unknown)}")
        k = len(self.ranks)
        gap = {g: abs(r[task] - k) for g, r in self.ranks.items()}  # the loaded resource only
        # The closest group first, a tie to the stronger one; the next groups only when it is full.
        order = sorted(self.ranks, key=lambda g: (gap[g], -sum(self.ranks[g].values())))
        place = {g: i for i, g in enumerate(order)}
        return {name: -2.0 * place[self.group[name]] + score for name, score in free.items()}


class TaremaWait(Tarema):
    """Tarema, each new node closed for as long as its measure took at the start of every run."""

    name = "tarema-wait"
    CLOSED = 100.0  # below any open node: a closed node takes a pod only when no open node fits

    def __init__(self):
        super().__init__()
        self.opens = {}

    def settle(self, phase, prior="", sheets=None, bench=None):
        result = super().settle(phase, prior, sheets, bench)
        if phase:  # before a run: its new nodes are measured from now
            if not bench or any("seconds" not in b for b in bench.values()):
                raise ValueError("tarema-wait: no measure durations (kexp.py bench)")
            started = time.time()
            self.opens = {n: started + b["seconds"] for n, b in bench.items() if b.get("new")}
            result["closed_s"] = {n: bench[n]["seconds"] for n in self.opens}
        return result

    def scores(self, snapshot: dict) -> dict[str, float]:
        now = time.time()
        return {name: score - (self.CLOSED if now < self.opens.get(name, 0.0) else 0.0)
                for name, score in super().scores(snapshot).items()}
