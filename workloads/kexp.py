#!/usr/bin/env python3
import argparse
import bisect
import copy
import csv
import hashlib
import json
import os
import random
import re
import shlex
import signal
import statistics
import subprocess
import sys
import threading
import time
import tomllib
import traceback
import uuid
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
KUBECTL = os.environ.get("KEXP_KUBECTL", "docker exec -i kaptain-k3s kubectl --server=https://10.50.0.1:6443")
ARRIVAL = "kaptain.io/arrival-s"
TASK_ID = "kaptain.io/task-id"
PHASE = "kaptain.io/phase"
PRIORS = ("copy", "llm", "llm-placebo", "placebo")  # as bridge/strategies/kaptain.py
EXPERIMENT_LABEL = "kaptain.io/experiment"
OWNER_LABEL = "kaptain.io/run-owner"  # random per process: a run deletes only the namespace it created
HEARTBEAT = "kaptain.io/heartbeat"  # unix time, renewed while the run lives
HEARTBEAT_EVERY_S = 60
STALE_AFTER_S = 300  # silent this long: the run was killed, `kexp.py cleanup` may delete its namespace
EXPERIMENT_NODE = "kaptain.io/experiment-node"  # =true on the nodes experiments run on, master included
WATCH_PROBE = "kexp-watch-probe"  # a pod no scheduler takes, streamed once the watch is open
WATCH_ENDED = "ENDED"  # watch.csv: the stream stopped before the run did
SAMPLE_EVERY_S = 5
SAMPLE_TIMEOUT_S = 30  # a busy kubelet answers late, not never: the master's took over 5 s in bursts
IMBALANCE_STEP_S = 5
WORKLOAD = "kaptain.io/workload"
# KEXP_SCHEDULER=default-scheduler: Kubernetes places the pods, not Kaptain's plugin. KEXP_PIN=<node>:
# the default scheduler on that node only, to measure each task on each node. KEXP_NODES="<node> ...":
# the experiment nodes, named for a campaign instead of labelled, to run on another set of machines.
DEFAULT_SCHEDULER = "default-scheduler"
# stress-ng --metrics-brief: "stressor bogo-ops real-time usr-time sys-time ..." for the stressor run.
STRESSOR_LINE = re.compile(r"\]\s+(?:cpu|vm|hdd)\s+\d+\s+[\d.]+\s+([\d.]+)\s+([\d.]+)")
LOG_PREFIX = re.compile(r"\[pod/([^/\]]+)/[^\]]*\] (.*)")


# Arrival processes: the arrival time, in seconds, of every pod.

def fixed(a, count, rng):
    return [i * a["interval_s"] for i in range(count)]


def from_gaps(gaps):
    # sum(), not a running total: since Python 3.12 it compensates rounding, and any other
    # summation shifts seeded arrival times by a few ulps.
    return [sum(gaps[:i]) for i in range(len(gaps) + 1)]


def normal(a, count, rng):
    return from_gaps([max(0, rng.gauss(a["mean_s"], a["stddev_s"])) for _ in range(count - 1)])


def poisson(a, count, rng):
    return from_gaps([rng.expovariate(1 / a["mean_s"]) for _ in range(count - 1)])


def bursts(a, count, rng):
    steady = [i * a["steady_interval_s"] for i in range(a["steady_count"])]
    burst_times = [steady[-1] + b * a["burst_gap_s"] for b in range(1, a["bursts"] + 1)]
    return steady + [t for t in burst_times for _ in range(a["burst_size"])]


ARRIVALS = {"fixed": fixed, "normal": normal, "poisson": poisson, "bursts": bursts}


# Experiment -> pods.

def kubectl(*args, stdin=None, timeout_s=60):
    # Bounded twice: kubectl gives up on the API server, and we give up on docker exec.
    command = shlex.split(KUBECTL) + list(args) + [f"--request-timeout={timeout_s}s"]
    try:
        result = subprocess.run(command, input=stdin, capture_output=True, text=True, timeout=timeout_s + 10)
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"kubectl {' '.join(args[:3])}: no answer after {timeout_s + 10} s") from None
    if result.returncode != 0:
        raise RuntimeError(f"kubectl {' '.join(args[:3])}: {result.stderr.strip()}")
    return result.stdout


def load(name):
    return tomllib.loads((HERE / "experiments" / f"{name}.toml").read_text())


def arrival_times(experiment, rng):
    arrival = experiment["arrival"]
    return ARRIVALS[arrival["process"]](arrival, experiment.get("count"), rng)


def read_manifest(kind):
    # kubectl parses the YAML, so no YAML library is needed.
    yaml = (HERE / "pods" / f"{kind}.yaml").read_text()
    return json.loads(kubectl("create", "--dry-run=client", "-o", "json", "-f", "-", stdin=yaml))


def manifests(name, namespace="default"):
    experiment = load(name)
    experiment["seed"] = int(os.environ.get("KEXP_SEED") or experiment["seed"])  # a campaign repeats with other seeds
    rng = random.Random(experiment["seed"])
    times = arrival_times(experiment, rng)

    pattern = [kind for kind, weight in experiment["mix"].items() for _ in range(weight)]
    kinds = (pattern * len(times))[:len(times)]
    rng.shuffle(kinds)

    templates = {kind: read_manifest(kind) for kind in experiment["mix"]}
    cpu = experiment["resources"]["cpu_millis"]
    memory = experiment["resources"].get("memory_mib")
    pin = os.environ.get("KEXP_PIN")
    scheduler = DEFAULT_SCHEDULER if pin else os.environ.get("KEXP_SCHEDULER")
    listed = listed_nodes()

    pods = []
    for index, (arrival, kind) in enumerate(zip(times, kinds)):
        pod = copy.deepcopy(templates[kind])
        pod["metadata"]["name"] = f"{kind}-{index:03d}"
        pod["metadata"]["namespace"] = namespace
        if scheduler:
            pod["spec"]["schedulerName"] = scheduler
        if listed:  # the named nodes instead of the labelled ones
            del pod["spec"]["nodeSelector"][EXPERIMENT_NODE]
            pod["spec"]["affinity"] = {"nodeAffinity": {"requiredDuringSchedulingIgnoredDuringExecution": {
                "nodeSelectorTerms": [{"matchExpressions": [
                    {"key": "kubernetes.io/hostname", "operator": "In", "values": listed}]}]}}}
        if pin:  # on top of the experiment-node selector or the named nodes, which stay
            pod["spec"]["nodeSelector"]["kubernetes.io/hostname"] = pin
        # train, valid, eval or cold: Kaptain is frozen in all but train (bridge/strategies/kaptain.py)
        if os.environ.get("KEXP_PHASE"):
            pod["metadata"]["labels"][PHASE] = os.environ["KEXP_PHASE"]
        pod["metadata"]["annotations"] = {
            ARRIVAL: f"{arrival:.3f}",
            # Seeded policies key on this; without it they use namespace/name, which changes every run.
            TASK_ID: f"{name}/{kind}-{index:03d}",
        }

        size = {"cpu": f"{rng.randint(*cpu)}m"}
        if memory:
            size["memory"] = f"{rng.randint(*memory)}Mi"
        for limit in pod["spec"]["containers"][0]["resources"].values():
            limit.update(size)  # requests = limits, as in DRS

        pods.append(pod)
    return experiment, pods


# Run.

def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


SUFFIXES = {"": 1, "n": 1e-9, "u": 1e-6, "m": 1e-3, "k": 1e3, "M": 1e6, "G": 1e9, "T": 1e12, "P": 1e15, "E": 1e18,
            "Ki": 2**10, "Mi": 2**20, "Gi": 2**30, "Ti": 2**40, "Pi": 2**50, "Ei": 2**60}
# An exponent before the suffixes: "1E3" is a thousand, "1E" an exa.
QUANTITY = re.compile(r"([+-]?(?:\d+\.?\d*|\.\d+))([eE][+-]?\d+|[KMGTPE]i|[numkMGTPE]|)")


def quantity(text):
    """A Kubernetes quantity as a number: 500m, 4, 3884104Ki, 4e9."""
    match = QUANTITY.fullmatch(text)
    if not match:
        raise ValueError(f"not a Kubernetes quantity: {text!r}")
    number, suffix = match.groups()
    if suffix not in SUFFIXES:  # an exponent
        return float(number) * 10 ** int(suffix[1:])
    return float(number) * SUFFIXES[suffix]


def listed_nodes():
    return os.environ.get("KEXP_NODES", "").split()


def worker_nodes():
    """The nodes experiments run on and measure, with what they can allocate: those KEXP_NODES
    names, or else those labelled, which the pods select too."""
    listed = listed_nodes()
    if listed:
        nodes = [n for n in json.loads(kubectl("get", "nodes", "-o", "json"))["items"]
                 if n["metadata"]["name"] in listed]
        missing = sorted(set(listed) - {n["metadata"]["name"] for n in nodes})
        if missing:
            raise RuntimeError(f"KEXP_NODES: no node {', '.join(missing)}")
    else:
        nodes = json.loads(kubectl("get", "nodes", "-l", f"{EXPERIMENT_NODE}=true", "-o", "json"))["items"]
        if not nodes:
            raise RuntimeError(f"no node labelled {EXPERIMENT_NODE}=true")
    return {n["metadata"]["name"]: n["status"]["allocatable"] for n in nodes}


def sample_node(node):
    """One telemetry row, and one network row per interface, from a single kubelet answer.

    Each part is kept on its own: the CPU missing leaves the row out, memory missing leaves its
    cells empty, and the network counters are written either way."""
    try:
        raw = kubectl("get", "--raw", f"/api/v1/nodes/{node}/proxy/stats/summary", timeout_s=SAMPLE_TIMEOUT_S)
        stats = json.loads(raw)["node"]
    except (RuntimeError, ValueError, KeyError, TypeError) as error:
        print(f"sample of {node} missed: {type(error).__name__}: {error}", file=sys.stderr)
        return None, []

    # The kubelet refreshes every 10-15 s: its timestamps tell how old each value is.
    at = now()
    # Every interface, cumulative bytes: which one carries the traffic differs between nodes.
    network = stats.get("network") or {}
    interfaces = [[at, node, i.get("name", ""), i.get("rxBytes", ""), i.get("txBytes", ""), network.get("time", "")]
                  for i in network.get("interfaces") or []]

    try:
        cpu = stats["cpu"]
        usage, kubelet_time = cpu["usageNanoCores"], cpu["time"]
        # Null until the kubelet has two readings to compute a rate from.
        if isinstance(usage, bool) or not isinstance(usage, (int, float)):
            raise ValueError(f"usageNanoCores is {usage!r}")
    except (ValueError, KeyError, TypeError) as error:
        # Left out, never written as zero; the report counts the samples per node.
        print(f"CPU sample of {node} missed: {type(error).__name__}: {error}", file=sys.stderr)
        return None, interfaces

    memory = stats.get("memory") or {}
    row = [at, node, usage / 1e9, kubelet_time, memory.get("workingSetBytes", ""), memory.get("time", "")]
    return row, interfaces


def sample_until(stop, node, telemetry, network, lock):
    # One thread per node: a slow kubelet delays neither a pod's arrival nor the other nodes'
    # samples. It is waited for, not skipped, since it is slow when its node is busiest.
    while not stop.wait(SAMPLE_EVERY_S):
        row, interfaces = sample_node(node)
        with lock:
            if row:
                telemetry.writerow(row)
            network.writerows(interfaces)


def all_finished(namespace, expected):
    phases = kubectl("-n", namespace, "get", "pods", "-o", "jsonpath={.items[*].status.phase}").split()
    return phases.count("Succeeded") + phases.count("Failed") == expected


def submit(pods):
    arrival = lambda pod: float(pod["metadata"]["annotations"][ARRIVAL])
    waiting = sorted(pods, key=arrival)
    start = time.monotonic()

    while waiting:
        elapsed = time.monotonic() - start
        due = [pod for pod in waiting if arrival(pod) <= elapsed]
        if due:
            # Pods due together go in one request, so a burst stays a burst.
            kubectl("create", "-f", "-", stdin=json.dumps({"apiVersion": "v1", "kind": "List", "items": due}))
            waiting = waiting[len(due):]
        time.sleep(0.1)


def wait(namespace, expected, deadline):
    # Checked at least once, so a submission that overran the deadline still sees finished pods.
    while not all_finished(namespace, expected):
        if time.monotonic() >= deadline:
            return False
        time.sleep(SAMPLE_EVERY_S)
    return True


def watch_pods(process, path, stop, opened):
    """Time, on the runner's clock, every change the API server streams for our pods."""
    with path.open("w", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(["time", "event", "pod", "node"])
        for line in process.stdout:
            try:
                event = json.loads(line)
            except ValueError:
                break  # a line cut when the stream closes
            if event["type"] == "ERROR":
                # A Status, not a Pod, after which the server closes the watch.
                print(f"pod watch: {event['object'].get('message', '')}", file=sys.stderr)
                break
            pod = event["object"]
            if pod["metadata"]["name"] == WATCH_PROBE:
                opened.set()
                continue
            writer.writerow([time.time(), event["type"], pod["metadata"]["name"], pod["spec"].get("nodeName", "")])
        if not stop.is_set():
            # Not resumed: events replayed after a gap would carry the time they arrive, not when they happened.
            writer.writerow([time.time(), WATCH_ENDED, "", ""])


def confirm_watch(namespace, template, opened):
    """Wait until the watch streams a probe pod: from then on, every pod of ours is seen as it happens.

    Before that, a pod could reach the watch only in its initial list, already bound."""
    probe = copy.deepcopy(template)
    probe["metadata"] = {"name": WATCH_PROBE, "namespace": namespace}
    probe["spec"]["schedulerName"] = "kexp-none"  # no such scheduler: Pending, never run, deleted at once
    kubectl("create", "-f", "-", stdin=json.dumps(probe))
    try:
        if not opened.wait(30):
            raise RuntimeError("the pod watch streamed nothing within 30 s")
    finally:
        kubectl("-n", namespace, "delete", "pod", WATCH_PROBE, "--wait=false")


def run_pods(out, namespace, pods, nodes, timeout_s):
    deadline = time.monotonic() + timeout_s
    stop = threading.Event()
    opened = threading.Event()

    # Terminating docker exec leaves kubectl running in the K3s container: it lasts until the server
    # ends the watch, timeoutSeconds after it opened. Harmless, its namespace is gone and streams nothing.
    watch_url = f"/api/v1/namespaces/{namespace}/pods?watch=true&timeoutSeconds={timeout_s}"
    watch = subprocess.Popen(shlex.split(KUBECTL) + ["get", "--raw", watch_url],
                             stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, text=True)
    watcher = threading.Thread(target=watch_pods, args=(watch, out / "watch.csv", stop, opened))
    watcher.start()

    with (out / "telemetry.csv").open("w", newline="") as handle, (out / "network.csv").open("w", newline="") as net:
        telemetry = csv.writer(handle)
        telemetry.writerow(["time", "node", "cpu_cores", "kubelet_time", "memory_bytes", "memory_time"])
        network = csv.writer(net)
        network.writerow(["time", "node", "interface", "rx_bytes", "tx_bytes", "network_time"])
        lock = threading.Lock()
        samplers = [threading.Thread(target=sample_until, args=(stop, node, telemetry, network, lock))
                    for node in nodes]
        for sampler in samplers:
            sampler.start()
        try:
            confirm_watch(namespace, pods[0], opened)
            submit(pods)
            return wait(namespace, len(pods), deadline)
        finally:
            stop.set()
            for sampler in samplers:
                sampler.join()  # before the file closes
            watch.terminate()
            watcher.join()


def scheduler_env():
    deployment = json.loads(kubectl("-n", "kube-system", "get", "deploy", "kaptain-scheduler", "-o", "json"))
    container = deployment["spec"]["template"]["spec"]["containers"][0]
    return {e["name"]: e.get("value", "") for e in container["env"]}


def running_images():
    """The images actually running, by digest: the deployment spec alone can be stale."""
    apps = ("kaptain-scheduler", "kaptain-decider")
    selector = f"app in ({','.join(apps)})"
    pods = json.loads(kubectl("-n", "kube-system", "get", "pods", "-l", selector, "-o", "json"))["items"]
    versions = {app: set() for app in apps}
    for pod in pods:
        # A pod of the previous rollout can still be terminating, and a new one not started yet.
        statuses = pod["status"].get("containerStatuses") or [{}]
        if pod["metadata"].get("deletionTimestamp") or not statuses[0].get("ready"):
            continue
        versions[pod["metadata"]["labels"]["app"]].add((statuses[0]["image"], statuses[0]["imageID"]))

    images = {}
    for app, found in versions.items():
        if len(found) != 1:
            # None: nothing to measure. Several: a rollout in progress, the run would mix policies.
            raise RuntimeError(f"{app}: {len(found)} versions ready, expected exactly one")
        image, digest = found.pop()
        images[app] = {"image": image, "digest": digest}
    return images


def create_namespace(namespace, owner):
    namespace_object = {"apiVersion": "v1", "kind": "Namespace",
                        "metadata": {"name": namespace, "labels": {EXPERIMENT_LABEL: "true", OWNER_LABEL: owner},
                                     "annotations": {HEARTBEAT: str(int(time.time()))}}}
    # Workloads need no network: deny everything. Not every node enforces it (see README).
    deny_all = {"apiVersion": "networking.k8s.io/v1", "kind": "NetworkPolicy",
                "metadata": {"name": "deny-all", "namespace": namespace},
                "spec": {"podSelector": {}, "policyTypes": ["Ingress", "Egress"]}}
    kubectl("create", "-f", "-", stdin=json.dumps({"apiVersion": "v1", "kind": "List",
                                                    "items": [namespace_object, deny_all]}))


def heartbeat_until(stop, owner):
    """Show `kexp.py cleanup` that the run is alive. A missed beat is harmless, only a long silence counts."""
    while not stop.wait(HEARTBEAT_EVERY_S):
        try:
            kubectl("annotate", "namespace", "-l", f"{OWNER_LABEL}={owner}",
                    f"{HEARTBEAT}={int(time.time())}", "--overwrite")
        except RuntimeError:
            pass  # the API did not answer this time (before the namespace exists, nothing matches: no error)


def delete_own_namespace(owner):
    # By the owner label, not by name: a run that reused the run id must not lose its namespace to us.
    # Matches nothing if this run was refused before creating one. Waits, so that no pod still
    # terminates when the next run starts.
    kubectl("delete", "namespace", "-l", f"{OWNER_LABEL}={owner}", "--wait=true", "--timeout=300s", timeout_s=330)


def delete_stale_namespaces():
    """Delete the namespaces of killed runs. A live run's is kept: the next run will refuse to start.

    One already being deleted is waited for, whatever its heartbeat: its run is over, and was cut
    while waiting for the deletion (a cancelled job)."""
    stale = []
    for namespace in json.loads(kubectl("get", "namespaces", "-l", EXPERIMENT_LABEL, "-o", "json"))["items"]:
        name = namespace["metadata"]["name"]
        beat = namespace["metadata"].get("annotations", {}).get(HEARTBEAT, "0")
        silent_s = time.time() - float(beat)
        if silent_s > STALE_AFTER_S or namespace["metadata"].get("deletionTimestamp"):
            stale.append(name)
        else:
            print(f"{name} kept: its run is alive (last heartbeat {silent_s:.0f} s ago)", file=sys.stderr)
    if stale:
        print(f"deleting {' '.join(stale)}: dead runs' leftovers", file=sys.stderr)
        kubectl("delete", "namespace", *stale, "--ignore-not-found", "--wait=true", "--timeout=300s", timeout_s=330)


# What a node says of its own hardware, to any container: the kernel hides the board's name
# (/sys/firmware) from them, the CPU and the disks it does not.
SHEET_SCRIPT = r"""
one() { cat "$1" 2>/dev/null | head -n 1; }
echo "cpu model: $(grep -m1 -i '^model name' /proc/cpuinfo | cut -d: -f2-)"
echo "arm cpu ids (implementer, part): $(grep -i -E '^CPU (implementer|part)' /proc/cpuinfo | sort -u | cut -d: -f2- | tr '\n' ' ')"
echo "board: $(grep -m1 -E '^(Model|Hardware)' /proc/cpuinfo | cut -d: -f2-) $(one /sys/class/dmi/id/sys_vendor) $(one /sys/class/dmi/id/product_name)"
echo "virtual machine: $(grep -q -m1 hypervisor /proc/cpuinfo && echo yes || echo no)"
echo "cores online: $(one /sys/devices/system/cpu/online) of $(grep -c '^processor' /proc/cpuinfo)"
echo "cpu frequency kHz (hardware max, allowed max): $(one /sys/devices/system/cpu/cpu0/cpufreq/cpuinfo_max_freq) $(one /sys/devices/system/cpu/cpu0/cpufreq/scaling_max_freq)"
echo "cpu governor: $(one /sys/devices/system/cpu/cpu0/cpufreq/scaling_governor)"
echo "memory: $(grep -m1 MemTotal /proc/meminfo | cut -d: -f2-)"
for d in /sys/block/*; do
  n=${d##*/}
  case $n in loop*|ram*|zram*|dm-*|sr*) continue;; esac
  echo "disk $n: $(( $(one $d/size) / 2097152 )) GiB, rotational $(one $d/queue/rotational), $(one $d/device/model) $(one $d/device/type) $(one $d/device/name)"
done
"""


def node_sheets():
    """Each experiment node's data sheet, a text no one writes: what Kubernetes knows of the node,
    then what a busybox pod reads there in /proc and /sys (SHEET_SCRIPT). The LLM prior reads
    them (bridge/strategies/kaptain.py). A node whose pod did not finish in 3 min raises."""
    workers = worker_nodes()
    nodes = {n["metadata"]["name"]: n for n in json.loads(kubectl("get", "nodes", "-o", "json"))["items"]
             if n["metadata"]["name"] in workers}
    check_no_other_run()
    owner, namespace = uuid.uuid4().hex, f"kexp-sheets-{int(time.time())}"
    template = read_manifest("noop")
    pods = []
    for i, node in enumerate(sorted(nodes)):
        pod = copy.deepcopy(template)
        pod["metadata"] = {"name": f"sheet-{i}", "namespace": namespace, "annotations": {"kaptain.io/node": node}}
        pod["spec"]["schedulerName"] = DEFAULT_SCHEDULER
        pod["spec"]["nodeSelector"] = {"kubernetes.io/hostname": node}
        pod["spec"]["activeDeadlineSeconds"] = 120
        pod["spec"]["containers"][0]["command"] = ["sh", "-c", SHEET_SCRIPT]
        pods.append(pod)
    try:
        create_namespace(namespace, owner)
        kubectl("create", "-f", "-", stdin=json.dumps({"apiVersion": "v1", "kind": "List", "items": pods}))
        if not wait(namespace, len(pods), time.monotonic() + 180):
            raise RuntimeError("sheets: a node's pod did not finish in 3 min")
        sheets = {}
        for pod in pods:
            node = pod["metadata"]["annotations"]["kaptain.io/node"]
            info, capacity = nodes[node]["status"]["nodeInfo"], nodes[node]["status"]["capacity"]
            read = kubectl("-n", namespace, "logs", pod["metadata"]["name"]).strip()
            if "cores online" not in read:
                raise RuntimeError(f"sheets: nothing read on {node}: {read[:200]!r}")
            lines = [f"architecture: {info['architecture']}", f"operating system: {info['osImage']}, kernel {info['kernelVersion']}",
                     f"Kubernetes capacity: {capacity['cpu']} CPU, {capacity['memory']} memory"]
            # No empty answers: a line whose file the node does not have says nothing to the reader.
            lines += [" ".join(line.split()) for line in read.splitlines() if line.split(":", 1)[-1].strip(" ,")]
            sheets[node] = "; ".join(lines)
        return sheets
    finally:
        delete_own_namespace(owner)


BENCH_IMAGE = "alpine@sha256:bc21487101ae47172509130ee1092cc273a831968d64b617776d1f69c81e42ab"  # 3.21, every architecture
# Tarema's micro-benchmarks (Bader et al. 2021): sysbench CPU (primes, one thread, 10 s) and
# memory (1 MiB blocks, one thread), then fio sequential and random write and read, direct I/O,
# on the node's own disk (an emptyDir). A 256 MiB file, not their 4 GB: the Pi and the Jetson.
# One line: cpu events/s, memory MiB/s, sequential KiB/s, random IOPS, and how long it took.
BENCH_SCRIPT = r"""
set -e
# An index that did not download leaves the tools without their libraries: tried again, then
# from a second mirror.
for base in https://dl-cdn.alpinelinux.org/alpine https://dl-cdn.alpinelinux.org/alpine https://dl-cdn.alpinelinux.org/alpine https://mirrors.edge.kernel.org/alpine; do
  printf '%s/v3.21/main\n%s/v3.21/community\n' "$base" "$base" > /etc/apk/repositories
  apk add --no-cache -q sysbench fio jq >/dev/null 2>/tmp/apk.log && break
  sleep 10
done
command -v sysbench >/dev/null && command -v fio >/dev/null && command -v jq >/dev/null || { echo "apk failed:"; cat /tmp/apk.log; exit 1; }
start=$(date +%s)  # the measure itself, not the install: a node would have the tools
cpu=$(sysbench cpu --cpu-max-prime=20000 --threads=1 --time=10 run | awk '/events per second/ {print $4}')
memory=$(sysbench memory --memory-block-size=1M --memory-total-size=100G --threads=1 --time=10 run | grep -o '[0-9.]* MiB/sec' | cut -d' ' -f1)
engine=libaio
fio --enghelp=libaio >/dev/null 2>&1 || engine=psync
direct=1
fio --name=probe --directory=/bench --size=4M --rw=write --direct=1 --ioengine=$engine >/dev/null 2>&1 || direct=0
rm -f /bench/probe*
f() { fio --name=t --directory=/bench --filename=bench --size=256M --runtime=15 --direct=$direct --ioengine=$engine --iodepth=64 --output-format=json "$@"; }
seq_write=$(f --rw=write --bs=1M --end_fsync=1 | jq '.jobs[0].write.bw')
seq_read=$(f --rw=read --bs=1M | jq '.jobs[0].read.bw')
rand_read=$(f --rw=randread --bs=4k | jq '.jobs[0].read.iops')
rand_write=$(f --rw=randwrite --bs=4k --end_fsync=1 | jq '.jobs[0].write.iops')
echo "bench cpu=$cpu memory=$memory seq_read=$seq_read seq_write=$seq_write rand_read=$rand_read rand_write=$rand_write seconds=$(( $(date +%s) - start )) engine=$engine direct=$direct"
"""
BENCH_FEATURES = ("cpu", "memory", "seq_read", "seq_write", "rand_read", "rand_write")  # as bridge/strategies/tarema.py


def node_bench():
    """Each experiment node measured as Tarema measures it (BENCH_SCRIPT), one node at a time,
    the cluster idle: the VMs share a host and its disk. A node whose pod did not finish in
    6 min, or gave no number, raises."""
    workers = worker_nodes()
    check_no_other_run()
    check_idle(workers)
    owner, namespace = uuid.uuid4().hex, f"kexp-bench-{int(time.time())}"
    template = read_manifest("noop")
    measures = {}
    try:
        create_namespace(namespace, owner)
        kubectl("-n", namespace, "delete", "networkpolicy", "deny-all")  # apk downloads the tools
        for i, node in enumerate(sorted(workers)):
            pod = copy.deepcopy(template)
            pod["metadata"] = {"name": f"bench-{i}", "namespace": namespace, "annotations": {"kaptain.io/node": node}}
            pod["spec"]["schedulerName"] = DEFAULT_SCHEDULER
            pod["spec"]["nodeSelector"] = {"kubernetes.io/hostname": node}
            pod["spec"]["activeDeadlineSeconds"] = 360
            pod["spec"]["securityContext"] = {"seccompProfile": {"type": "RuntimeDefault"}}  # root: apk installs the tools
            pod["spec"]["volumes"] = [{"name": "bench", "emptyDir": {}}]
            container = pod["spec"]["containers"][0]
            container.update(image=BENCH_IMAGE, command=["sh", "-c", BENCH_SCRIPT],
                             # A small request, or a 1-vCPU node, with less than 1000m allocatable, never takes it.
                             resources={"requests": {"cpu": "100m", "memory": "128Mi"}, "limits": {"cpu": "1", "memory": "512Mi"}},
                             securityContext={"allowPrivilegeEscalation": False},
                             volumeMounts=[{"name": "bench", "mountPath": "/bench"}])
            kubectl("create", "-f", "-", stdin=json.dumps(pod))
            if not wait(namespace, i + 1, time.monotonic() + 380):
                raise RuntimeError(f"bench: the pod on {node} did not finish in 6 min")
            read = kubectl("-n", namespace, "logs", pod["metadata"]["name"]).strip().splitlines()
            line = next((l for l in read if l.startswith("bench ")), "")
            fields = dict(item.split("=", 1) for item in line.split()[1:])
            try:
                measures[node] = {f: float(fields[f]) for f in BENCH_FEATURES} | {
                    "seconds": int(fields["seconds"]), "engine": fields["engine"], "direct": fields["direct"] == "1"}
            except (KeyError, ValueError):
                raise RuntimeError(f"bench: nothing measured on {node}: {' | '.join(read)[:1200]!r}") from None
            print(f"bench {node}: {measures[node]}", file=sys.stderr)
        return measures
    finally:
        delete_own_namespace(owner)


def check_no_other_run():
    """Another run's namespace, or a killed run's: deleting either is for `kexp.py cleanup`, not for a run."""
    namespaces = kubectl("get", "namespaces", "-l", EXPERIMENT_LABEL, "-o", "name").split()
    if namespaces:
        raise RuntimeError(f"another run in progress, or a killed run's leftovers, which `kexp.py cleanup` "
                           f"deletes {STALE_AFTER_S} s after its last heartbeat: {' '.join(namespaces)}")


def check_idle(workers):
    """Refuse to measure on top of other work: it would load the nodes and sway resource-aware policies."""
    busy = []
    for pod in json.loads(kubectl("get", "pods", "--all-namespaces", "-o", "json"))["items"]:
        if pod["metadata"]["namespace"] == "kube-system" or pod["status"]["phase"] in ("Succeeded", "Failed"):
            continue
        if pod["spec"].get("nodeName") in workers or pod["spec"].get("schedulerName") == "kaptain-scheduler":
            busy.append(f"{pod['metadata']['namespace']}/{pod['metadata']['name']}")
    if busy:
        raise RuntimeError(f"cluster not idle, stop these first: {' '.join(busy)}")


def settle(phase, prior="", sheets=None, bench=None):
    """Has the decider's policy finish learning from the run that ended and get ready for the
    next one (bridge/strategies/kaptain.py): between runs, off the decision path. prior: what the
    next run gives the task and node pairs never run (KEXP_PRIOR), on the nodes of sheets, each
    with its data sheet (node_sheets). Raises when it did not: a
    failed update, a prior the policy cannot take or the LLM did not give, or no answer."""
    path = f"/api/v1/namespaces/kube-system/services/kaptain-decider:8888/proxy/settle?phase={phase}&prior={prior}"
    body = {"sheets": sheets or {}} | ({"bench": bench} if bench else {})  # bench: tarema's node measures
    return json.loads(kubectl("create", "--raw", path, "-f", "-", stdin=json.dumps(body), timeout_s=600))


def check_learned(phase, before, after):
    """A training run is one more update of a policy that learns; any other run, none."""
    if not (before.get("settled") and after.get("settled")):
        return  # a policy that does not learn
    expected = before["episodes"] + (1 if phase == "train" else 0)
    if after["episodes"] != expected:
        raise RuntimeError(f"{phase} run: the policy learned {after['episodes'] - before['episodes']} "
                           f"updates, expected {expected - before['episodes']}")


def collect(out, namespace, started_at):
    """Never raises: a file that could not be collected is absent, and the report says missing."""
    try:
        (out / "pods.json").write_text(kubectl("-n", namespace, "get", "pods", "-o", "json"))
    except RuntimeError as error:
        print(f"pods not collected: {error}", file=sys.stderr)

    try:
        # Every container's whole log (with a selector, kubectl keeps the last 10 lines by default).
        logs = kubectl("-n", namespace, "logs", "-l", WORKLOAD, "--prefix", "--tail=-1", timeout_s=180)
        (out / "pod-logs.txt").write_text(logs)
    except RuntimeError as error:
        print(f"pod logs not collected: {error}", file=sys.stderr)

    try:
        # Everything the decider said since the run started, the run being alone on the cluster:
        # its policy's probabilities, rewards and LLM scores. Its last update comes with the next
        # run, a kaptain_step line naming this namespace.
        logs = kubectl("-n", "kube-system", "logs", "deploy/kaptain-decider", f"--since-time={started_at}")
        (out / "decider.jsonl").write_text("".join(line + "\n" for line in logs.splitlines() if line.startswith("{")))
    except RuntimeError as error:
        print(f"decider log not collected: {error}", file=sys.stderr)

    try:
        logs = kubectl("-n", "kube-system", "logs", "deploy/kaptain-scheduler", f"--since-time={started_at}")
    except RuntimeError as error:
        print(f"decisions not collected: {error}", file=sys.stderr)
        return
    ours = [line + "\n" for line in logs.splitlines() if f'"namespace":"{namespace}"' in line]
    (out / "decisions.jsonl").write_text("".join(ours))


def run(name, run_id, namespace, owner, out_root):
    experiment, pods = manifests(name, namespace)
    nodes = worker_nodes()
    pin = os.environ.get("KEXP_PIN")
    if pin and pin not in nodes:
        raise RuntimeError(f"KEXP_PIN={pin}: not an experiment node ({', '.join(sorted(nodes))})")
    env = scheduler_env()
    # Kaptain's plugin names the policy; without it, what placed the pods.
    strategy = f"pin-{pin}" if pin else os.environ.get("KEXP_SCHEDULER") or env["KAPTAIN_STRATEGY"]
    prior = os.environ.get("KEXP_PRIOR") or None
    if prior and prior not in PRIORS:
        raise RuntimeError(f"KEXP_PRIOR={prior}: not one of {', '.join(PRIORS)}")
    if prior and (pin or os.environ.get("KEXP_SCHEDULER")):
        raise RuntimeError("KEXP_PRIOR: only when Kaptain's plugin places the pods")
    # A prior is given on this run's nodes; the llm one reads their data sheets (kexp.py sheets).
    known_sheets = json.loads(Path(os.environ["KEXP_SHEETS"]).read_text()) if os.environ.get("KEXP_SHEETS") else {}
    # Without a prior, the nodes alone: a -hide policy hides one of them at a training run.
    sheets = {node: known_sheets.get(node, "") for node in nodes}
    if prior == "llm" and not all(sheets.values()):
        raise RuntimeError("KEXP_PRIOR=llm: KEXP_SHEETS must give a data sheet for every node of the run")
    # Tarema groups the run's nodes from their measures (kexp.py bench), read once per campaign.
    bench = None
    if strategy in ("tarema", "tarema-wait"):
        known_bench = json.loads(Path(os.environ["KEXP_BENCH"]).read_text()) if os.environ.get("KEXP_BENCH") else {}
        if not all(node in known_bench for node in nodes):
            raise RuntimeError("tarema: KEXP_BENCH must give the measures of every node of the run (kexp.py bench)")
        # New: not a node of the campaign's training (KEXP_KNOWN_NODES), so measured as it joins.
        known = set(os.environ.get("KEXP_KNOWN_NODES", "").split())
        bench = {node: known_bench[node] | {"new": bool(known) and node not in known} for node in nodes}
    images = running_images()  # before any output: a run without clear provenance is not started
    check_no_other_run()
    check_idle(nodes)
    # Before any output too: a quantity that does not parse must not leave an empty run folder.
    node_cores = {node: quantity(allocatable["cpu"]) for node, allocatable in nodes.items()}
    node_memory = {node: int(quantity(allocatable["memory"])) for node, allocatable in nodes.items()}

    out = out_root / f"{name}-{run_id}"
    out.mkdir(parents=True)
    meta = {
        "experiment": name,
        "run_id": run_id,
        "source": experiment["source"],
        "seed": experiment["seed"],
        "phase": os.environ.get("KEXP_PHASE") or "online",
        # Which independent training of the policy (its KAPTAIN_SEED); None for one that does not learn.
        "replicate": int(os.environ["KEXP_REPLICATE"]) if os.environ.get("KEXP_REPLICATE") else None,
        # A valid run: how many training runs the frozen policy had learned from.
        "checkpoint": int(os.environ["KEXP_CHECKPOINT"]) if os.environ.get("KEXP_CHECKPOINT") else None,
        # What the task and node pairs never run started from; None: the policy's own handling.
        "prior": prior,
        "pods": len(pods),
        "strategy": strategy,
        "policy_version": env["POLICY_VERSION"],
        "images": images,
        "node_cores": node_cores,
        "nodes_named": bool(listed_nodes()),  # by KEXP_NODES, not by their label
        "node_memory_bytes": node_memory,
        "started_at": now(),
        "status": "aborted",
    }

    # Only when Kaptain's plugin places the pods: otherwise the decider is not this run's policy.
    plugin = not pin and not os.environ.get("KEXP_SCHEDULER")
    created = False
    try:
        if plugin:  # raises before any pod: the run does not start
            meta["settled"] = settle(meta["phase"], prior or "", sheets, bench)
        create_namespace(namespace, owner)
        created = True
        complete = run_pods(out, namespace, pods, nodes, experiment["timeout_s"])
        meta["status"] = "complete" if complete else "timeout"
    except Exception as error:
        # The run stays aborted, but what it measured is still collected and reported.
        traceback.print_exc()
        meta["error"] = f"{type(error).__name__}: {error}"
    except (KeyboardInterrupt, SystemExit):
        meta["error"] = "cancelled"  # SIGINT or SIGTERM: collected, not reported
        raise
    finally:
        # Learned from now, so that its update is in this run's decider log; not when cancelled.
        # A run whose update failed, or did not happen, is no result and no checkpoint.
        if created and plugin and meta.get("error") != "cancelled":
            try:
                meta["settled_after"] = settle("")
                check_learned(meta["phase"], meta["settled"], meta["settled_after"])
            except Exception as error:
                meta["status"] = "unsettled"
                meta["error"] = f"{type(error).__name__}: {error}"
        (out / "meta.json").write_text(json.dumps(meta, indent=2))
        if created:  # otherwise a namespace of that name, if any, is another run's
            collect(out, namespace, meta["started_at"])
    return out, meta


# Report.

def seconds(stamp):
    return datetime.fromisoformat(stamp).timestamp()


def p95(values):
    return sorted(values)[round(0.95 * (len(values) - 1))]


def read_decisions(out):
    """The plugin's decision lines for the run; None when they were not collected."""
    path = out / "decisions.jsonl"
    if not path.exists():
        return None
    lines = [json.loads(line) for line in path.read_text().splitlines()]
    return [line for line in lines if line["event"] == "decision"]


def kaptain_decisions(out):
    """Kaptain's decisions in the run, and how many it made with near-equal probabilities; None without any."""
    path = out / "decider.jsonl"
    if not path.exists():
        return None
    lines = [json.loads(line) for line in path.read_text().splitlines()]
    decisions = [line for line in lines if line.get("event") == "kaptain_decision"]
    return (len(decisions), sum(1 for d in decisions if d.get("flat"))) if decisions else None


def makespan(succeeded, expected):
    """First pod created -> last pod finished, in s; None unless every expected pod succeeded."""
    if not succeeded or len(succeeded) != expected:
        return None
    return max(row["finished"] for row in succeeded) - min(row["created"] for row in succeeded)


def pod_times(pod):
    created = seconds(pod["metadata"]["creationTimestamp"])
    finished = seconds(pod["status"]["containerStatuses"][0]["state"]["terminated"]["finishedAt"])
    return {
        "workload": pod["metadata"]["labels"]["kaptain.io/workload"],
        "node": pod["spec"]["nodeName"],
        "created": created,
        "finished": finished,
        "completion": finished - created,
    }


def short(digest):
    return digest.split(":")[-1][:12]


def built_from_commit(image):
    """Deployed images are tagged <commit>-...; anything else cannot be traced back to the code."""
    return re.match(r"[0-9a-f]{40}", image.rsplit(":", 1)[-1]) is not None


def placement_waits(out):
    """Pod first seen by the watch -> first seen with a node, in ms, both on the runner's clock.

    Also tells whether the watch stopped before the run did."""
    created, bound = {}, {}
    ended = False
    path = out / "watch.csv"
    if not path.exists():
        return [], ended
    with path.open() as handle:
        for row in csv.DictReader(handle):
            ended = ended or row["event"] == WATCH_ENDED
            if row["event"] == "ADDED" and not row["node"]:
                created.setdefault(row["pod"], float(row["time"]))
            if row["node"] and row["pod"] in created:
                bound.setdefault(row["pod"], float(row["time"]))
    return [1000 * (bound[pod] - created[pod]) for pod in bound], ended


def table(title, rows, key):
    lines = [f"| {title} | pods | mean (s) | p95 (s) | max (s) |", "|---|---:|---:|---:|---:|"]
    for value in sorted({row[key] for row in rows}):
        times = [row["completion"] for row in rows if row[key] == value]
        lines.append(f"| {value} | {len(times)} | {statistics.fmean(times):.1f} | {p95(times):.0f} | {max(times):.0f} |")
    return lines


def utilization(out, node_cores, node_memory):
    samples = []
    path = out / "telemetry.csv"
    if path.exists():
        with path.open() as handle:
            samples = list(csv.DictReader(handle))

    lines, means = [], []
    for node, total in sorted(node_cores.items()):
        percent = [100 * float(s["cpu_cores"]) / total for s in samples if s["node"] == node]
        if not percent:
            lines.append(f"| {node} | 0 | missing | missing | missing | missing |")
            continue
        means.append(statistics.fmean(percent))
        # Memory: a sample whose memory cell is empty still counts for the CPU.
        memory = [100 * int(s["memory_bytes"]) / node_memory[node]
                  for s in samples if s["node"] == node and s.get("memory_bytes") and node in node_memory]
        memory_cells = f"{statistics.fmean(memory):.1f} | {max(memory):.1f}" if memory else "missing | missing"
        lines.append(f"| {node} | {len(percent)} | {means[-1]:.1f} | {max(percent):.1f} | {memory_cells} |")

    header = ["| Node | samples | mean CPU % | peak CPU % | mean memory % | peak memory % |",
              "|---|---:|---:|---:|---:|---:|"]
    imbalance = statistics.pstdev(means) if len(means) > 1 else None
    return header + lines, imbalance


def task_cpu(out):
    """CPU-seconds of each pod's stressor, usr + sys, as stress-ng reports it: {pod: seconds}.

    The pod's own work, whatever else the node runs. None when the logs were not collected."""
    path = out / "pod-logs.txt"
    if not path.exists():
        return None
    found = {}
    for line in path.read_text().splitlines():
        prefixed = LOG_PREFIX.match(line)
        stressor = prefixed and STRESSOR_LINE.search(prefixed[2])
        if stressor:
            found[prefixed[1]] = float(stressor[1]) + float(stressor[2])
    return found


def mean_imbalance(out, node_cores):
    """DRS's Imbalance_t (CPU only) averaged over the run; None without two sampled nodes."""
    path = out / "telemetry.csv"
    if not path.exists():
        return None
    with path.open() as handle:
        telemetry = list(csv.DictReader(handle))
    series = imbalance_series(usage_series(telemetry, node_cores, 0, "cpu_cores", "kubelet_time"), ())
    return statistics.fmean(value for _, value in series) if series else None


def usage_series(telemetry, allocatable, start, column, time_column):
    """% of allocatable per node, at the kubelet's own time, each reading once.

    The sampler asks every 5 s but the kubelet refreshes every 10-15 s: between two
    refreshes it returns the same reading, which would draw as a flat step."""
    series = {node: {} for node in allocatable}
    for row in telemetry:
        if row["node"] in series and row.get(column):
            at = seconds(row[time_column]) - start
            series[row["node"]][at] = 100 * float(row[column]) / allocatable[row["node"]]
    return {node: sorted(points.items()) for node, points in series.items()}


def imbalance_series(cpu, left_out):
    """Std. dev. of CPU % across nodes at each instant, as DRS's Imbalance_t but CPU only.

    Each node holds its last reading until the next. Only where every node has one: from
    the latest first reading to the earliest last one."""
    series = {node: points for node, points in cpu.items() if points and node not in left_out}
    if len(series) < 2:
        return []
    times = {node: [t for t, _ in points] for node, points in series.items()}
    first = max(t[0] for t in times.values())
    last = min(t[-1] for t in times.values())
    imbalance = []
    t = first
    while t <= last:
        values = [series[node][bisect.bisect_right(times[node], t) - 1][1] for node in series]
        imbalance.append((t, statistics.pstdev(values)))
        t += IMBALANCE_STEP_S
    return imbalance


def report(out, meta):
    pods_path = out / "pods.json"
    pods = json.loads(pods_path.read_text())["items"] if pods_path.exists() else []
    succeeded = [pod_times(pod) for pod in pods if pod["status"]["phase"] == "Succeeded"]
    failed = sum(1 for pod in pods if pod["status"]["phase"] == "Failed")
    unfinished = meta["pods"] - len(succeeded) - failed
    pod_counts = f"{len(succeeded)} succeeded, {failed} failed, {unfinished} unfinished"
    if not pods_path.exists():
        pod_counts = "missing"

    decisions = read_decisions(out)
    durations = [d["durations_ms"]["total"] for d in decisions or []]
    plugin_time = "missing"
    if durations:
        plugin_time = f"median {statistics.median(durations):.2f} ms, p95 {p95(durations):.2f} ms"
    fallbacks = sum(1 for d in decisions or [] if d["fallback"])
    decision_counts = "missing" if decisions is None else f"{len(decisions)}, fallbacks: {fallbacks}"
    kaptain = kaptain_decisions(out)
    if kaptain:  # a frozen policy that cannot tell the nodes apart chooses by noise
        decision_counts += f", Kaptain's: {kaptain[0]}, flat (probabilities within 0.05): {kaptain[1]}"

    span = makespan(succeeded, meta["pods"])
    makespan_text = "missing" if not pods_path.exists() else "incomplete"
    if span is not None:
        makespan_text = f"{span:.0f} s"
    waits, watch_ended = placement_waits(out)
    coverage = f"{len(waits)}/{meta['pods']} pods"
    if watch_ended:
        coverage += ", the watch ended early"
    placement = f"incomplete ({coverage})" if waits else f"missing ({coverage})"
    if waits and len(waits) == meta["pods"]:
        placement = (f"median {statistics.median(waits):.0f} ms, p95 {p95(waits):.0f} ms, "
                     f"max {max(waits):.0f} ms ({coverage})")
    scheduler = meta["images"]["kaptain-scheduler"]
    decider = meta["images"]["kaptain-decider"]
    warning = "" if built_from_commit(scheduler["image"]) else " — ⚠ not built from a recorded commit"
    usage, imbalance = utilization(out, meta["node_cores"], meta.get("node_memory_bytes", {}))
    over_time = mean_imbalance(out, meta["node_cores"])
    cpu = task_cpu(out)
    task_cpu_text = "missing" if cpu is None else f"none of {len(succeeded)} pods reported it"
    if cpu:
        task_cpu_text = (f"mean {statistics.fmean(cpu.values()):.1f} s per pod, "
                         f"total {sum(cpu.values()):.0f} s ({len(cpu)}/{len(succeeded)} succeeded pods)")
    error = f" Error: `{meta['error']}`." if "error" in meta else ""

    return "\n".join([
        f"# `{meta['experiment']}` — run `{meta['run_id']}`",
        "",
        f"Status **{meta['status']}**, policy `{meta['strategy']}` (`{meta['policy_version'][:12]}`). "
        f"Source: {meta['source']}.{error}",
        "",
        f"- Scheduler `{scheduler['image']}` (digest `{short(scheduler['digest'])}`){warning}; "
        f"decider `{decider['image']}` (digest `{short(decider['digest'])}`).",
        f"- Pods: {pod_counts}, of {meta['pods']}.",
        f"- Makespan, first pod created → last pod finished: **{makespan_text}**.",
        f"- Placement wait, pod created → bound (API watch): {placement}.",
        f"- Decisions: {decision_counts}, plugin time {plugin_time}.",
        f"- Task CPU, stress-ng usr + sys: {task_cpu_text}.",
        "",
        "Completion time: pod created (API server) → container finished (kubelet), 1 s resolution.",
        "",
        *table("Workload", succeeded, "workload"),
        "",
        *table("Node", succeeded, "node"),
        "",
        "Utilization: kubelet CPU usage and memory working set / allocatable, sampled every few seconds.",
        "",
        *usage,
        "",
        f"Load imbalance (std. dev. of node mean CPU %): "
        f"**{'missing' if imbalance is None else f'{imbalance:.1f} points'}**; "
        f"over time (DRS's Imbalance_t, CPU, averaged): "
        f"**{'missing' if over_time is None else f'{over_time:.1f} points'}**.",
        "",
    ])


# Command line.

def list_experiments():
    for path in sorted((HERE / "experiments").glob("*.toml")):
        experiment = load(path.stem)
        count = len(arrival_times(experiment, random.Random(experiment["seed"])))
        print(f"{path.stem:<16} {count:>3} pods  {experiment['description']}")


def print_manifests(name):
    _, pods = manifests(name)
    print(json.dumps({"apiVersion": "v1", "kind": "List", "items": pods}, indent=1))


def run_and_report(name, out_root):
    run_id = os.environ.get("KEXP_RUN_ID") or datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    namespace = f"kexp-{run_id}"
    if len(namespace) > 63:  # Kubernetes' limit: the start kept, the end replaced by a hash of the whole
        namespace = f"{namespace[:54]}-{hashlib.sha256(run_id.encode()).hexdigest()[:8]}"
    owner = uuid.uuid4().hex
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))  # a cancelled job still cleans up
    stop = threading.Event()
    heart = threading.Thread(target=heartbeat_until, args=(stop, owner), daemon=True)
    heart.start()
    try:
        out, meta = run(name, run_id, namespace, owner, out_root)
        text = report(out, meta)
        (out / "report.md").write_text(text)
        print(text)

        if "GITHUB_STEP_SUMMARY" in os.environ:
            with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as summary:  # a campaign adds one report per run
                summary.write(text + "\n")
    finally:
        stop.set()  # not joined: a beat in flight must not delay the deletion of a cancelled job
        # Last, after the report and whatever failed before: a leftover namespace would load the next run.
        delete_own_namespace(owner)
    return meta["status"] == "complete"


def main():
    parser = argparse.ArgumentParser(prog="kexp")
    parser.add_argument("command", choices=["list", "manifests", "run", "cleanup", "sheets", "bench"])
    parser.add_argument("experiment", nargs="?")
    parser.add_argument("--out", type=Path, default=Path("results"))
    args = parser.parse_args()

    if args.command == "list":
        return list_experiments()
    if args.command == "manifests":
        return print_manifests(args.experiment)
    if args.command == "cleanup":
        return delete_stale_namespaces()
    if args.command == "sheets":
        return print(json.dumps(node_sheets(), indent=2))
    if args.command == "bench":
        return print(json.dumps(node_bench(), indent=2))
    if not run_and_report(args.experiment, args.out):
        sys.exit(1)


if __name__ == "__main__":
    main()
