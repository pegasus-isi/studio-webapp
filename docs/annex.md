# Bring Your Own Compute: Nodes from Your Own Cluster or Allocation

> **Status: shipped, hosted deployment only.** This page is the long form of
> **Resources → Bring Your Own Compute** (`studio-web/components/resources/annex-panel.tsx`,
> backed by `studio-api/services/annex.py`) and of the **Bring Your Own
> Compute** choice under **Choose where to run the workflow** in a workflow's Run panel
> (`studio-web/components/workflows/run-flow-panel.tsx`,
> `studio-api/services/run_placement.py`). Keep the three in step.
> First drafted by Mats Rynge on 2026-10-15 for the command-line flow; rewritten
> 2026-11-02 for the page as it now stands (#532, #534, #544, #558, #566,
> #570, #576, #578, #582, #584, #612, #627), and extended for VMs on
> 2026-12-07 (#704, `vm-join-panel.tsx`). Under Open OnDemand there is no
> annex: the cluster is the install, and the same Resources section is
> called "Where workflows run".

If your workflows need more compute than Pegasus AI Studio provides, or
hardware it does not have (GPUs, for example), you can bring nodes from any
Slurm cluster you have an account on: a campus cluster or an ACCESS
allocation. The nodes join Studio's HTCondor access point and run only your
work. HTCondor calls a set of nodes leased this way an *annex*, which is the
word you will still see in its commands.

For the HTCondor side in full, see HTCondor's
[Bringing Your Own Resources](https://htcondor.readthedocs.io/en/latest/users-manual/bringing-your-own-resources.html)
guide. ACCESS keeps its own
[HTCondor Annex guide](https://access-ci.atlassian.net/wiki/spaces/ACCESSdocumentation/pages/564887666/HTCondor+Annex)
covering SSH keys and each cluster's OnDemand portal.

## How a run chooses your nodes

Each workflow's Run panel asks **Choose where to run the workflow**, with two choices:

- **Studio's Compute Resources** (the default for every workflow): Studio's
  shared pool, plus the OSPool for steps that carry a project name. A run
  left here never uses your nodes.
- **Bring Your Own Compute**: only the nodes you connect. Steps wait until
  your nodes join, so start the run first, then the nodes.

The choice is per workflow and is saved in the workflow's own
`pegasus.properties` as a site requirements profile, so the Run button, a
`pegasus-plan` typed in a terminal, and one run by the assistant all plan the
same thing:

```
pegasus.catalog.site.sites.<site>.profiles.condor.requirements = TARGET.AnnexName =?= MY.Owner
```

The line holds no username, so it works for anyone who clones the workflow.
The default needs no line: Studio keeps
`TARGET.AnnexName =?= undefined` for the hosted sites (`compute`,
`condorpool`) in `~/.pegasusrc`, and a project's `pegasus.properties`
outranks it. A requirements line Studio did not write is left alone and
shown as set by the workflow. Studio re-applies its line after Generate.

Older versions kept a standing "only my annex" setting in `~/.pegasusrc`
for every run. If one is still there, both the Run panel and the Resources
page offer to remove it.

### GPUs

A step gets a GPU only if the workflow asks for one, per job or per
transformation, with a Pegasus `gpus` or HTCondor `request_gpus` profile.
The Run panel reads the generated workflow for such steps
(`studio-api/services/workflow_gpus.py`) and says when no connected machine
has a GPU to give them. Studio does not add GPUs to a run on its own.

## The key rule: the annex is named after you

The access point names every job's annex after its owner (a job transform in
`docker/htcondor/90-studio.conf` sets `TargetAnnexName` to the submitting
user), so your annex must be named with your Studio username. The page
fills the name in everywhere for you. If you work from a terminal instead,
always use `htcondor annex create $USER`; any other name is never matched.

## Connecting your nodes (Resources → Bring Your Own Compute)

The section shows your nodes' status (processors, GPUs, memory and disk in
use out of the total, and your steps running and queued; requests waiting,
up and done appear only while one is waiting, held or closed), then one line
per node: its name, whether it is idle or running steps, its size, and how
long it has been up. Expanding a node shows its size,
notes on why it may take no steps (under 5 GB of disk, no Apptainer, a closed
setup file) and its exact host name and address; a node with a warning says
so while collapsed (#713, #717). Below that is a
five-step checklist that ticks itself off as Studio sees each step happen.

1. **Run a workflow** set to **Bring Your Own Compute**. HTCondor brings your
   nodes in only while some of your steps are queued, and `htcondor annex
   create` refuses to run with nothing queued, so the next button stays
   disabled (and says why) until a run is going. A node with nothing to run
   leaves after 5 minutes.

2. **Create and download your setup file.** The button runs
   `htcondor annex create <you>` and keeps the tarball under `~/.studio/annex`;
   the page then offers it as a download. It holds a token that lets nodes
   join as you for 90 days, so keep it to yourself. If the request that file
   belongs to has since been closed, the page says so and asks you to make a
   new one.

3. **Copy it to your home directory on the cluster**, with whatever you
   normally use: the cluster's web portal, `scp` from your laptop, or Globus.
   Studio never copies it for you (no SSH from the pod, and most clusters
   require MFA).

4. **Log in to the cluster and paste one command.** Fill in the Slurm
   options form and copy the generated command. It:
   - writes your `#SBATCH` options to `~/.condor/annex_slurm_args` (and, if
     you gave a container module, `~/.condor/annex_config`) on the cluster,
     so every later setup reads them and you never edit `hpc.slurm`;
   - unpacks the setup file, runs `./annex-setup.sh` and submits
     `hpc.slurm` with `sbatch`. It is safe to paste again in the same folder.

   The form remembers your values in this browser only.

   - **Cluster**: presets for Expanse (SDSC), Anvil (Purdue), Delta (NCSA)
     and Bridges-2 (PSC), or **Other** to fill everything in yourself. Each
     preset has a **CPU only** and a **With GPUs** node type and picks the
     cluster's partial-node queue, so a first test does not spend a whole
     node. The page says which presets were tested end to end with Studio
     (Expanse, CPU) and which come from HTCondor's annex settings and the
     cluster's documentation. Perlmutter is not offered: it selects by QOS
     and constraint rather than partition. Presets live in
     `studio-web/lib/annex-presets.ts`.
   - **Account / allocation** (required): the Slurm account on the cluster,
     which may differ from your ACCESS allocation id (`TG-ABC123456` can be
     `abc123` there). The **?** next to it gives the command that lists your
     accounts on the chosen cluster and any login notes from ACCESS's guide
     (for example, Expanse needs MFA; Bridges-2 needs your password or SSH
     key registered with PSC first).
   - **Walltime** (defaults to one hour), **Partition**, **Nodes**,
     **CPUs per node**, **GPUs per node** (a count or a typed request such
     as `v100-32:1`), **Memory per node**, **Container module** (only for
     workflows that run in containers: jobs on your nodes do not see the
     cluster's modules), and **Other sbatch options**. The page warns about
     a missing account or partition and an MM:SS walltime, and leaves out
     any value with spaces or punctuation.

5. **Wait for the nodes to join.** The page refreshes on its own. Once the
   cluster's scheduler starts the job, the nodes appear in the status above
   and your waiting steps start on them.

## Joining a VM (Resources → Bring Your Own Compute → Cloud & testbeds)

A VM you created yourself on Jetstream2, Chameleon, FABRIC or a commercial
cloud can join the same annex (#704). It is not a second mechanism: the setup
file `htcondor annex create` makes is written for a Slurm job, but its
`hpc.slurm` starts the node directly when there is no Slurm, so a VM can run
it. The node connects out to the access point on port 9618 (through its
connection broker), so the VM needs outbound internet access and no open
ports. Studio does not create the VM; that is a later step.

The tab is a three-step checklist:

1. **Create a VM** with systemd. Give it room: workflow steps ask for 5 GB
   of disk each and often 2 to 4 GB of memory, and an annex node takes a
   step straight from the access point only if the step fits, so a step that
   does not fit waits with no message. Jetstream2's featured Ubuntu image
   leaves under 5 GB free on a 20 GB root disk; choose a bigger root disk or
   flavor. On FABRIC, use a site with IPv4 or add FABNetv4Ext: the access
   point has no IPv6 address.
2. **Download the VM setup file**, `annex-<you>-vm.tar`: the current setup
   file (`GET /api/provisioning/annex/vm-bundle`, built on each download by
   `services/annex.py` `vm_bundle()`) with `vm-join.sh`
   (`studio-api/services/annex_vm_join.sh`) added. Creating a setup file
   still needs a run in the queue.
3. **Copy it to the VM and run one command**:
   `tar xf annex-<you>-vm.tar && sudo ./annex-<you>/vm-join.sh`.

`vm-join.sh` installs the files under `/var/lib/studio-annex`, downloads
HTCondor, and runs the node as the `studio-annex` systemd service under an
unprivileged `studio-annex` user. It also fixes three things a VM needs that
a batch job does not, each found on a real Jetstream2 or FABRIC VM:

- **Idle exit.** The setup file's node leaves after 5 idle minutes. On Slurm
  that gives the allocation back; on a VM HTCondor exits and the VM keeps
  billing, no longer joined. `vm-join.sh` sets `STARTD_NOCLAIM_SHUTDOWN = 0`
  in `~/.condor/annex_pilot_config`, which the node reads last. The service
  restarts after a crash (`Restart=on-failure`) but not after a clean exit.
- **HTCondor's Ubuntu and Debian builds.** In the 25.15 tarballs the helper
  daemons in `usr/libexec/condor/` look for libraries in `usr/libexec/lib`,
  which does not exist, so `condor_shared_port` exits with status 127 and the
  node never joins. `vm-join.sh` adds a `usr/libexec/lib -> ../lib` link
  inside the downloaded tarball. The EL builds (Rocky, AlmaLinux) do not
  need it.
- **Apptainer for container steps.** Pegasus starts a step's container
  itself, finding `apptainer` with `which` (with `PATH=/usr/bin:/bin` when
  the job has none). The node's own Apptainer comes inside HTCondor's
  tarball, where only HTCondor looks, so the slot advertised
  `HasSingularity` while every container step failed with "Unable to find
  apptainer or singularity executable" (#707; the quickstart has no
  container, which is why the first test passed). When the VM has no
  Apptainer of its own, `vm-join.sh` unpacks that copy into
  `/opt/studio-annex/apptainer`, owned by root (`studio-annex` owns
  everything under `/var/lib/studio-annex`, and an administrator may run
  `apptainer` as root), links it to `/usr/bin/apptainer`, and
  checks that the `studio-annex` user can run a container with it. Root
  takes that copy from its own download of the HTCondor tarball (the node
  is handed the same file, so it is downloaded once), never from the
  node's cached tarball: every workflow step runs as `studio-annex` and
  could replace that before a rerun. For the same reason the script does
  everything else under `/var/lib/studio-annex` as `studio-annex`. Nothing
  is installed from a package repository: the only download is HTCondor's
  tarball, as for a cluster.
- **Disk and memory.** It warns when the VM has under 5 GB free (no step
  fits) or under 4 GB of memory, and notes when under 10 GB means one step
  at a time. A node measures its disk when it starts, so after freeing
  space run `sudo systemctl restart studio-annex`.

It also lets Apptainer use unprivileged user namespaces (Ubuntu 24.04
restricts them) and installs `which` on minimal EL images. Running it again
reinstalls cleanly.

Tested: Ubuntu 24.04 on Jetstream2 (the quickstart ran with its steps on the
VM), AlmaLinux 9 on FABRIC, and the Apptainer link on AlmaLinux 9 and
Ubuntu 24.04 containers. The VM's node shows on the same status
card as cluster nodes. To finish, delete or shelve the VM, which also stops
it using your allocation, or run `sudo systemctl disable --now studio-annex`
on it.

## When you are done

Press **Release my nodes** (and confirm). Studio runs
`htcondor annex shutdown <you>` on the access point; the nodes leave within a
minute or so and the Slurm job ends with them. Idle nodes also leave on
their own after 5 minutes, and every annex ends when its Slurm walltime
expires. Leftover requests that no node is left to end (retired or held) can
be removed with **Close old requests**.

From a terminal, `htcondor annex status $USER` reports the same thing the
page shows. It counts only nodes that authenticate as
`<you>@$(ANNEX_TOKEN_DOMAIN)`, so the image sets that to the access
point's trust domain, `studio.pegasus-ai.org` (#711); without it the
command said "not established" while nodes were connected.
