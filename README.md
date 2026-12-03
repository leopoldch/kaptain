# Kaptain

Kaptain places Kubernetes pods on a cluster whose machines differ: fast VMs, small VMs, a
Raspberry Pi, a Jetson. For each kind of task and each node, it learns how long the task takes
there. A rule or a reinforcement-learning policy (PPO) then picks the node. For a node it has
never measured, an LLM reads the node's data sheet and says how long each task should take.

Research project for IFT-7026, Université Laval, by Léopold Chappuis and Alexandre Eberhardt.
Every number below was measured on a real K3s cluster, not in a simulator.

## Results

- **Knowing how long a task takes on each node gives most of the gain.** Two simple rules that
  use these runtime estimates cut the mean delay of a pod by 33 to 45% against least-allocated
  when a pod arrives every 5 or 3 s, with about a third less CPU per pod. Kubernetes' default scheduler
  does no better than least-allocated.
- **The learned policy matches the best rule at every load, with one set of weights.** No rule
  wins everywhere: earliest-finish is best at 5 s, shortest-estimate at 2 s. Kaptain is level
  with the best one at 5 s and 3 s and ahead at 2 s, but that lead is not established (Figure 1).
- **On identical nodes, placement does not matter.** On three identical workers, Kaptain, the
  rules, Kubernetes and random placement all give the same delay. The gain comes from the
  differences between the nodes.
- **A node never seen costs both the rules and Kaptain.** The rules try it first and pay for it
  when it is slow. Kaptain avoids it and loses when it is useful.
- **An LLM's guess about that node removes most of this cost for the rule.** With runtimes an
  LLM reads off the node's data sheet, earliest-finish gains 36 to 47 s of mean delay, and 9 to
  21 s against the same LLM without the data sheets (Figure 2).
- **The learned policy uses that guess less well than the rule.** Even trained to meet unknown
  nodes, Kaptain stays 15 to 19 s behind earliest-finish when both get the LLM's prior.

### Every node known

![Mean delay per policy at three loads, on the edge cluster](figures/load.png)

**Figure 1. Edge cluster, every node known.** Mean delay of a pod, from its creation to its
end, over 5 evaluation seeds. Kaptain is `kaptain-pod-alone`: trained from scratch on the 5 s
and 2 s loads in turn, then frozen. Bars are 95% intervals, over the seeds for the rules, over
3 independent trainings for Kaptain. Campaigns
[42871817322](https://github.com/leopoldch/kaptain/actions/runs/42871817322) (rules),
[42871901615](https://github.com/leopoldch/kaptain/actions/runs/42871901615) and
[43811272325](https://github.com/leopoldch/kaptain/actions/runs/43811272325) (Kaptain).

| One pod every | least-allocated | shortest-estimate | earliest-finish | Kaptain | Kaptain against the best rule |
|---|---:|---:|---:|---:|---:|
| 5 s | 76.0 | 44.5 | 41.0 | 43.2 | +0.9 s ± 1.7 |
| 3 s (never trained on) | 77.6 | 52.0 | 49.9 | 47.8 | −2.1 s ± 3.1 |
| 2 s | 79.9 | 64.8 | 81.4 | 54.5 | −6.7 s ± 7.9 |

The last column pairs the runs by seed and, at 5 s and 2 s, uses a second campaign of the
rules ([42679986192](https://github.com/leopoldch/kaptain/actions/runs/42679986192)) as well:
the same rule on the same seeds moves by 2 to 7 s between two campaigns, as much as Kaptain's
lead. Kaptain uses as much CPU per pod as the rules (13.2 CPU-s at 5 s, against 12.8 and 13.4).

- **Kubernetes' default scheduler:** 87.9, 101 and 92.1 s at the three loads, against 84.1,
  87.1 and 98.5 s for least-allocated in the same campaign
  ([44333912098](https://github.com/leopoldch/kaptain/actions/runs/44333912098)).
- **Lighter workloads, taken from DRS:** Kaptain and earliest-finish are level (17.6 and
  17.4 s, 25.6 and 26.3 s, 25.6 and 25.5 s on the three workloads), both about 80% under the
  default scheduler (102 to 109 s). Campaign
  [44600415306](https://github.com/leopoldch/kaptain/actions/runs/44600415306).
- **What the reward is:** each decision is rewarded for the delay of the pod it placed. An
  earlier reward, the waiting time of the whole cluster, trained 1 time in 4 from scratch; an
  LLM's bonus added to it did no better than a random bonus.

### Identical nodes

Three identical workers (2 vCPU, 2 GiB) in VMs on one machine, same workload, 3 seeds. Mean
delay of a pod in seconds:

| One pod every | least-allocated | Kaptain | earliest-finish | shortest-estimate | random |
|---|---:|---:|---:|---:|---:|
| 5 s | 40.2 | 38.9 | 40.5 | 39.0 | 40.2 |
| 3 s | 41.4 | 40.8 | 41.6 | 40.9 | 41.0 |
| 2 s | 46.2 | 47.0 | 46.9 | 47.1 | 47.0 |

Kaptain's gap with least-allocated is −3.1% ± 3.9, −1.5% ± 3.2 and +1.6% ± 11.8, against −40
to −49% on the edge cluster. One training of 40 runs. Raw runs and the full write-up (in
French) are in the release
[vagrant-homogeneous-2026-11-28](https://github.com/leopoldch/kaptain/releases/tag/vagrant-homogeneous-2026-11-28).

### Nodes never seen

The policies train on some nodes, then run on more. In these cold runs Kaptain is frozen, and
every run starts from the estimates the training left, so the new nodes are unknown each time.

**Without help.** Trained on the VPS, the Pi and one small VM; Kaptain is the mean of 2
trainings. Mean delay at 5 / 3 / 2 s:

| Node added | earliest-finish | Kaptain |
|---|---:|---:|
| the Jetson, slow | 84.2 / 92.2 / 93.1 | 49.3 / 63.1 / 93.2 |
| a second small VM, useful | 41.2 / 45.7 / 52.3 | 47.1 / 53.1 / 76.3 |

Earliest-finish places its first pods on an unknown node, and sends a third of them to the
Jetson. Kaptain gives the unknown small VM 3 to 8% of probability until a task has finished there.
Campaigns [43524301622](https://github.com/leopoldch/kaptain/actions/runs/43524301622) and
[43524545103](https://github.com/leopoldch/kaptain/actions/runs/43524545103).

**With a prior.** Before a cold run, each task gets a starting runtime on each node where it
never ran: a prior, as uncertain as the estimate it replaces. The LLM prior comes from the
node's data sheet (CPU model, cores, frequency, memory, disks, read from `/proc` and `/sys`) and
the runtimes measured on the other nodes. Its control is the same LLM and question without
the data sheets.

![Mean delay of earliest-finish by prior, with two nodes never seen](figures/prior.png)

**Figure 2. Earliest-finish meets two nodes it never measured.** Trained on the two small VMs
and the Pi; the 8-vCPU VM and the Jetson are added for the cold runs. 5 seeds, 95% intervals
over the seeds. Campaign
[45427468521](https://github.com/leopoldch/kaptain/actions/runs/45427468521).

Same campaign, mean delay at 5 / 3 / 2 s:

| Policy | No prior | Same LLM, no data sheets | LLM prior |
|---|---:|---:|---:|
| earliest-finish | 74.1 / 80.3 / 71.9 | 36.8 / 48.0 / 56.4 | 28.3 / 33.7 / 35.5 |
| Kaptain | 46.8 / 57.2 / 61.8 | 77.3 / 80.5 / 99.4 | 43.7 / 52.4 / 60.8 |
| Kaptain trained with a hidden node (`-hide`) | 51.6 / 60.5 / 71.5 | 52.3 / 61.3 / 72.2 | 43.7 / 51.2 / 54.7 |

- **The LLM is wrong on the numbers and still useful.** It said about 140 s for the memory task
  on the Jetson, which takes about 230 s. It ranked the nodes well enough: with its prior the rule sends
  0 to 1% of pods to the Jetson, against a third without.
- **Two LLMs, same result.** With the Jetson and a small VM as the new nodes, GPT's prior takes
  earliest-finish from 75.9 / 85.4 / 85.2 s to 41.8 / 53.4 / 59.1 s, and Claude's from
  77.7 / 89.7 / 89.7 s to 43.9 / 57.1 / 61.3 s. Copying the runtime of the node where the task
  ran most gives 64.5 / 73.0 / 85.4 s. Campaigns
  [44354247202](https://github.com/leopoldch/kaptain/actions/runs/44354247202) and
  [44756420931](https://github.com/leopoldch/kaptain/actions/runs/44756420931).
- **Kaptain ignores a prior it never trained with.** The plain policy gains 2 to 5 s from the
  LLM's prior, and sends 1 to 9% of its memory pods to the 8-vCPU VM, where the rule sends 65
  to 79%.
- **Training with a hidden node teaches it to read the prior, not to match the rule.** With
  `-hide`, one node is hidden at each training run and met with a noisy prior. This policy
  gains 8 to 17 s from the LLM's prior and is not misled by the control, but sends only 31 to
  40% of its memory pods to the 8-vCPU VM.

### Limits

- **Few seeds and trainings.** 5 evaluation seeds, 1 to 3 trainings per policy; the cold runs
  with a prior have one training per policy.
- **Separate campaigns.** The rules and Kaptain of Figure 1 ran in different campaigns.
- **Small and synthetic.** 5 or 6 nodes, three `stress-ng` tasks, regular arrivals.
- **Incomplete runs.** 5 of the 315 runs of campaign 45427468521 aborted, all with an LLM
  prior, and are left out.

### Setup

| | Edge cluster | Cold runs with a prior | Identical nodes |
|---|---|---|---|
| Nodes | the 4-vCPU master (a VPS), Jetson Orin Nano, two 1-vCPU VMs, Raspberry Pi 5 | trained on the two 1-vCPU VMs and the Pi; an 8-vCPU VM and the Jetson added | three 2-vCPU VMs on one machine |
| Network | WireGuard VPN, K3s v1.31 | same | VirtualBox, K3s v1.31 |

- **Workload:** 60 `stress-ng` pods per run, one every 5, 3 or 2 s, a third each CPU, memory
  and disk tasks, each with a CPU limit between 200 and 500 millicores.
- **Seeds:** a seed fixes the pods and their arrival times. Every policy runs the same
  evaluation seeds. The policies that learn first train on other seeds, then run frozen.
- **The rules:**
  - least-allocated: picks the node with the most unrequested CPU and memory.
  - shortest-estimate: picks the node where the task's estimated runtime is shortest.
  - earliest-finish: adds to that estimate the work already running on the node, shared over
    its cores.
- **The LLMs:** `gpt-6.1-terra` for the priors, `claude-opus-5-5` in campaign 44756420931.

## Reproduce with Vagrant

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

### What to expect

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

### Our numbers, from our raw data

Every campaign on the real cluster keeps its raw runs and its log in a
[release](https://github.com/leopoldch/kaptain/releases), named `campaign-<run>-<attempt>`. To
get the tables above from them, with their intervals:

```bash
gh release download campaign-45427468521-1 -R leopoldch/kaptain
tar xzf campaign-45427468521-1.tar.gz
python3 workloads/ktable.py campaign-45427468521-1/results
```

On the real cluster, campaigns start from **Actions → Run campaign**, and archive themselves
in a release when they end.

## Reproduce on your machines

Ansible builds the same cluster on machines you have (VMs, Raspberry Pis, Jetsons) and runs
campaigns on it. Unlike Vagrant's imitation, a real Pi is slow on disk and memory too. You need
Ansible on your machine, and SSH and `sudo` without a password on the nodes.

```bash
cd ansible
cp inventory.example.yml inventory.yml   # then describe your machines
ansible-playbook site.yml                # the cluster and Kaptain
ansible-playbook campaign.yml            # a smoke test, then the campaign in the background
```

[ansible/README.md](ansible/README.md) explains the inventory, how to add a device or take one
out, and what each playbook does.

## More

- [DESIGN.md](DESIGN.md): how the scheduler plugin and the decider work, every policy, the
  logs, and how to run them on a local `kind` cluster.
- [workloads/README.md](workloads/README.md): the experiments and the tools that run them.
