# Kaptain

Kaptain is a Kubernetes scheduler plugin for clusters whose machines differ: fast VMs, small VMs,
a Raspberry Pi, a Jetson. It learns how long each kind of task takes on each node, then a simple
rule or a reinforcement-learning policy (PPO) picks the node. For a node it has never measured, an
LLM can estimate these times from the node's data sheet.

Research project for IFT-7026, Université Laval, by Léopold Chappuis, Alexandre Eberhardt and
Hamza Halladj.

## Results

![Mean delay per policy at three loads, on the edge cluster](figures/load.png)

Mean delay of a pod, from its creation to its end, on a real K3s cluster of 5 different nodes.
Lower is better; bars are 95% intervals.

- **Runtime estimates give most of the gain.** Two simple rules that use them cut the mean delay
  by 33 to 45% against least-allocated, at one pod every 5 or 3 s.
- **The learned policy is level with the best rule** at 5 and 3 s. It is ahead at 2 s, but that
  lead is not established.
- **On identical nodes, placement does not matter.** Every policy gives about the same delay.
- **An LLM helps with nodes never seen.** Its estimates save the earliest-finish rule 36 to 47 s
  of mean delay. The learned policy uses them less well.

[RESULTS.md](RESULTS.md) has the tables, the setup, the limits and the raw data.

## Try it

On your machine, with Docker, `kind`, `kubectl` and `uv`:

```bash
git clone https://github.com/leopoldch/kaptain.git
cd kaptain
make all-plugin      # a kind cluster, Kaptain, a demo pod
make verify-plugin   # where the pod landed
make down
```

`kind` is enough to see it work, not to measure placement. To run the experiments:

- **In VMs:** `vagrant up` builds a cluster and runs a campaign ([vagrant/README.md](vagrant/README.md)).
- **On your own machines:** Ansible does the same on VMs, Raspberry Pis or Jetsons
  ([ansible/README.md](ansible/README.md)).

## Documentation

- [DESIGN.md](DESIGN.md): how the plugin and the decider work, and every policy.
- [workloads/README.md](workloads/README.md): the experiments and the tools that run them.

## License

[Apache License 2.0](LICENSE)
