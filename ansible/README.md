# Reproduce on your machines with Ansible

These playbooks build our cluster on machines you have (VMs, Raspberry Pis, Jetsons, any Linux
with systemd), deploy Kaptain on it, and run campaigns, as `vagrant up` does in VMs. The layout is
ours: the K3s server in a Docker container on the master, its API also at `10.50.0.1`, a K3s agent
on each worker. The repository's scripts and workflows run on it with their defaults.

## What you need

- On your machine: Ansible (`pip install ansible-core`; tested with 2.22), and SSH access to every node.
- On every node: Linux with systemd, Python 3, and `sudo` without a password for the SSH user.
- On the master: Debian or Ubuntu (tested on Ubuntu 24.04), and Internet. A VPS or a VM, 2 vCPU
  and 4 GB at least.
- On the workers: Internet, or set `offline: true` and they get everything through the master.

## Quick start

```bash
cd ansible
cp inventory.example.yml inventory.yml   # then describe your machines
ansible-playbook site.yml                # the cluster and Kaptain: 15 to 30 minutes the first time
ansible-playbook campaign.yml            # a smoke test, then a campaign in the background
ansible-playbook results.yml             # once it ends: its results into ../results/
```

`site.yml` can be run again at any time: what is in place is left as it is. To see what it would
change first: `ansible-playbook site.yml --check --diff` (on a cluster already built).

| Playbook | What it does |
|---|---|
| `site.yml` | Checks every node, turns swap off on the experiment nodes, installs Docker and the K3s server on the master, a K3s agent on each worker, labels the experiment nodes, then builds Kaptain's scheduler and decider on the master and deploys them |
| `campaign.yml` | Deploys `least-allocated`, runs the two smoke tests, then starts `workloads/campaign.sh` on the master as the unit `kaptain-campaign` |
| `results.yml` | Copies the master's results (`/var/lib/kaptain/results`) into `results/` |
| `reset.yml` | Removes K3s from the nodes in the run, to start again or to take a worker out |

## The inventory

`inventory.yml` lists the master (exactly one) and the workers, with how to reach them
(`ansible_host`, `ansible_user`) and the options below. Set an option next to a node, or under
`vars:` for a whole group.

### Per node

| Option | Default | |
|---|---|---|
| `experiment` | `false` | Experiment pods run on it. `inventory.example.yml` sets it for all the workers |
| `offline` | `false` | No Internet: its K3s comes through the master, its clock from the master, its images through two caches on the master |
| `k3s_enabled_at_boot` | `true` | The agent starts with the machine. `false` for a node shared with something else |
| `before_agent` | none | A command, run as root, before the agent starts when it is not running: to stop a service sharing the node |
| `node_name` | its hostname, lowercased | Its name in the cluster: unique, lowercase letters, digits, `-` and `.` |
| `node_ip` | the address of its default route | The address the cluster uses, for a node with several networks |

### Settings

Under `all: vars:`, or with `-e` on the command line.

| Setting | Default | |
|---|---|---|
| `kaptain_version` | `mainline` | The commit, branch or tag deployed. Pin a commit to keep a study reproducible |
| `kaptain_repo` | this repository on GitHub | A fork, for instance |
| `k3s_server_args` | `[]` | More flags for the K3s server, e.g. `[--disable=traefik]`. A master on an HDD needs some: see Troubleshooting |

The rest is fixed for this repository in `vars/kaptain.yml`: K3s `v1.31.0+k3s1`, the version
the plugin is compiled against, and every download, pinned by version and checked by hash.

## Add a device

1. Give it a hostname of its own (two Raspberry Pis are both `raspberrypi` by default), a user
   with `sudo` without a password, and your SSH key.
2. Add it under `workers` in `inventory.yml`.
3. Run `site.yml` on the master and the new node only:

   ```bash
   ansible-playbook site.yml --limit master,jetson
   ```

   The master's name is the one in your inventory. The other nodes are left as they are.

Before a long campaign, check how the device's speed holds: a campaign compares policies on the
same nodes, so a node that slows down halfway changes the results.

| Device | What to know |
|---|---|
| Jetson (JetPack 6) | Its `nvzramconfig` swap is turned off like any other. Fix its power mode first, the same for every run: `sudo nvpmodel -m 0`. Docker, already on it, is not used by K3s |
| Raspberry Pi (Raspberry Pi OS) | K3s needs the memory cgroup: if `site.yml` says it is missing, add `cgroup_memory=1 cgroup_enable=memory` to `/boot/firmware/cmdline.txt` and reboot. Its zram swap is turned off |
| VM | `stress-ng` needs AVX: give the VM the host's CPU type (Proxmox: `host`) |
| A node without Internet | `offline: true`. The master then runs chrony for its clock and two caches, of Docker Hub and ghcr.io, the registries of every image the cluster pulls. K3s still needs a default route on it, even one going nowhere: `ip route add blackhole default` |
| A node shared with another Kubernetes agent (KubeEdge...) | `k3s_enabled_at_boot: false` and a `before_agent` that stops the other agent: never both at once. `reset.yml` would delete their common folders |

## Run a campaign

```bash
ansible-playbook campaign.yml -e experiments=even-5s -e "strategies='earliest-finish least-allocated'"
```

| Variable | Default |
|---|---|
| `experiments` | `even-5s even-2s` |
| `train_on` | the same as `experiments`: one training over them in turn, as Vagrant's default campaign. `-e train_on=""` trains each experiment on itself, as the workflow's default |
| `strategies` | `earliest-finish shortest-estimate least-allocated default-scheduler` |
| `seeds` | `7 8 9 10 11` |
| `train_runs`, `replicates`, `validate_every` | `10`, `1`, `0` |
| `extra_env` | `{}`: more of `campaign.sh`'s variables, e.g. `-e '{"extra_env": {"PRIORS": "none llm"}}'` |

The policies ending in `-llm` or `-llm-ef` and the `llm` priors take their key from your
machine's environment: `OPENAI_API_KEY`, or `ANT_API_KEY` for a `claude-` prior model. It goes
into a file only root can read on the master, gone at its next reboot. The campaign runs on the
master on its own: follow it there with `journalctl -fu kaptain-campaign`. Each campaign keeps
`environment.txt` (the commit, the settings, the nodes) next to its runs.

## Take a worker out, or start again

```bash
ansible-playbook reset.yml -e confirm=yes --limit jetson   # one worker out of the cluster
ansible-playbook reset.yml -e confirm=yes                  # the whole cluster
```

On a worker, it deletes the node from the cluster and runs K3s's own `k3s-agent-uninstall.sh`,
which also deletes `/var/lib/kubelet` and `/var/lib/cni`. On the master, it removes the K3s
container and its data. It keeps the results, the code, Docker, the caches and chrony, and the
swap stays off. To take a worker out for good, also remove it from `inventory.yml`: the next
`site.yml` would bring it back. A worker kept out of a whole reset (`--limit 'all:!pi'`, for a
node shared with another agent) rejoins the new server at the next `site.yml`.

## How `site.yml` works

1. **Every node.** It checks each one (the inventory, a valid and unique name, an address on one
   of its interfaces, a default route, systemd, the memory cgroup, AVX on the x86 experiment
   nodes), and turns swap off on the experiment nodes, also after a reboot.
2. **Master.** Docker (an existing one is kept), the API alias as a systemd unit, and the K3s
   server in its container. The container is recreated, with its data, when its image or flags
   change. The workers join with an agent-only token: it cannot make a node a server, nor decrypt
   the cluster's secrets as the server's own token does.
3. **Workers.** It refuses a worker whose name the cluster already gives to another address. Then
   the K3s binary, checked against the release's checksums, and K3s's own install script, offline,
   which writes the agent's unit, `k3s-killall.sh` and `k3s-agent-uninstall.sh`. Flannel uses the
   interface that holds the node's address.
4. **Master again.** It waits for every node to be Ready and heard from (its lease renewed after
   this step started), labels the experiment nodes, then builds the scheduler and the decider from
   `kaptain_version`, tagged with its commit, and deploys them with the manifests' policy
   (`dummy-random`) and no API key; `campaign.yml` deploys `least-allocated` before its smoke
   test. A rerun on the same commit builds and restarts nothing, unless a campaign deployed
   another policy since: then it puts this baseline back.

## Troubleshooting

| Message | Fix |
|---|---|
| `has no memory cgroup` | See the Raspberry Pi row above |
| `Two nodes would have the same name`, `already has a node named` | Rename one (`hostnamectl set-hostname`), or set its `node_name`. If the other is gone, take it out: `reset.yml -e confirm=yes --limit <it>`, or on the master `docker exec kaptain-k3s kubectl delete node <name>` |
| `has no default route` | `ip route add blackhole default` (and the same in its network configuration, to keep it) |
| `is not an address of` | Set its `node_ip` to one of the addresses listed |
| `Not Ready, or not heard from in 5 minutes` | On that node: `journalctl -u k3s-agent -n 50`. `Node password rejected`: the name was used by a node since removed or reinstalled; on the master, `docker exec kaptain-k3s kubectl -n kube-system delete secret <node>.node-password.k3s`, then run `site.yml` again |
| Runs aborted with `database is locked`, or the K3s server restarting mid-run (`docker logs kaptain-k3s`: `slow fdatasync`, `leaderelection lost`) | The master's disk is too slow, an HDD: SQLite locks, and etcd waits for each write to reach the disk until K3s restarts. Best: put the master on an SSD. Otherwise `k3s_server_args: [--cluster-init, --etcd-arg=unsafe-no-fsync=true]`, then `site.yml` (it moves the data to etcd): etcd stops waiting for the disk. A power loss can then corrupt the cluster's state, not the results: `reset.yml` and `site.yml` rebuild it |
| `No campaign running on the master` | `systemctl stop kaptain-campaign` on the master, if you meant to stop it |
| A `--check` fails on a new cluster | A dry run needs the cluster: it cannot ask a server not yet started |

## Files

| File | |
|---|---|
| `site.yml`, `campaign.yml`, `results.yml`, `reset.yml` | The playbooks |
| `inventory.example.yml` | An inventory to copy: a master, two VMs, a Jetson and a Raspberry Pi |
| `vars/kaptain.yml` | What is fixed: versions, digests, checksums, paths |
| `tasks/k3s-files.yml` | The K3s binary and install script on a worker, through the master if it is offline |
| `tasks/container.yml` | A Docker container recreated when its image or flags change |
| `ansible.cfg` | `inventory.yml` by default, and pipelining for fewer SSH round trips |
