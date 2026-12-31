# Reproduce with Vagrant

Vagrant builds a cluster of VMs on your machine and runs a whole campaign by itself. You need
[VirtualBox](https://www.virtualbox.org/) 7.1+ and
[Vagrant](https://developer.hashicorp.com/vagrant/install) 2.4.9+, about 13 GB of free RAM,
25 GB of disk, and Internet.

```bash
git clone https://github.com/leopoldch/kaptain.git
cd kaptain
cp .env.example .env    # then put your OpenAI API key in it: OPENAI_API_KEY=sk-...
vagrant up
```

**The OpenAI API key** is needed for the LLM policies (the names ending in `-llm` or
`-llm-ef`): `vagrant up` checks it with OpenAI before starting, and stops if it is refused.
Without a `.env`, these policies are skipped and the summary says so; the other policies run as
usual. Each LLM policy makes about 1,800 calls per experiment, so use a dedicated key with
prepaid credits. The key is kept in a Kubernetes secret inside the VMs, not in `results/`.

`vagrant up` creates a master and four workers, installs K3s, builds and deploys Kaptain, checks
it with a short smoke test, then starts the campaign in the background. The results land in
`results/<date>/campaign/`: one folder per run, `summary.md` with the tables, and `plots/`.

**First try:** the default campaign takes about half a day. For a run of under an hour, set this
in `vagrant.yaml` before `vagrant up`:

```yaml
campaign:
  experiments: even-5s
  strategies: earliest-finish least-allocated
  seeds: 7
  train_runs: 2
  replicates: 1
  validate_every: 0
```

```bash
vagrant ssh master -c 'journalctl -fu kaptain-campaign'      # follow the campaign
vagrant provision master --provision-with experiments        # run it again
vagrant provision master --provision-with setup,experiments  # again, on a new commit
vagrant destroy -f                                           # delete everything
```

## What to expect

Vagrant reproduces the direction of our results, not our numbers: the VMs share one machine's
CPU and disk. The reference is our 4-worker cluster, not the edge cluster. `vagrant.yaml`
imitates it with a smaller fast node: 4 vCPUs, as many as the Pi, where ours has 8. So
least-allocated sends a larger share of the pods to the Pi, and the gap may be wider than ours.
Three steps, each one a `campaign` block in `vagrant.yaml`:

| Step | Runs | Expect |
|---|---|---|
| 1. Calibration: each task alone on each node | 4, about 4 h | `worker-pi` 6 to 9 times slower than `worker-fast` on the CPU task; if not, change its `cpu_cap` |
| 2. The rules alone (the default) | about 60, half a day | at one pod every 5 s, earliest-finish and shortest-estimate at least 20% below least-allocated; on our cluster, 28 to 29 s against 40 s |
| 3. Kaptain (commented out in `vagrant.yaml`) | about 130, a day | Kaptain level with the best rule |

The calibration:

```yaml
campaign:
  experiments: calibration
  strategies: pin-worker-fast pin-worker-pi pin-worker-slow-1 pin-worker-slow-2
  seeds: 7
  train_runs: 0
  replicates: 1
  validate_every: 0
```

Each run's `report.md` gives the completion time per task on its node.

- **Nodes:** their number, cores and speed are in `vagrant.yaml`. `cpu_cap` slows a node down;
  after changing it, `vagrant reload <node>`.
- **The Pi** is only imitated with a CPU cap: about as slow on the memory task as on the CPU
  task, and not slow on disk. The real one is 7 to 9 times slower on the CPU task, under 2 times
  on the memory task, and 61 to 114 times on disk.
- **The host:** the VMs ask for 12 vCPUs. With fewer cores, they slow each other down;
  `environment.txt` records what the host had.
- **Code:** the VMs run the last commit, not your uncommitted changes.
- **Tested on:** Linux amd64, macOS and Windows.
- **Windows:** disable Hyper-V (`bcdedit /set hypervisorlaunchtype off` as administrator, then
  restart). Under it, the VMs have no AVX, which `stress-ng` needs. Docker Desktop on WSL2 and
  WSL stop working until you set it back to `auto` and restart.
- **`<inaccessible>` error:** remove the stale VM with `VBoxManage unregistervm <uuid>`.
