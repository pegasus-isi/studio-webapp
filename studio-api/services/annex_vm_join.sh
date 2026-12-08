#!/bin/bash
# Join this VM to your PegasusAI Studio annex (#704).
#
#   tar xf annex-<you>-vm.tar
#   sudo ./annex-<you>/vm-join.sh
#
# Studio adds this script to the setup file `htcondor annex create` makes
# (services/annex.py, vm_bundle). That file is written for a Slurm job, but
# hpc.slurm runs the node directly when there is no Slurm, so a VM can run
# it as is, apart from the things fixed below. The node connects out
# to the access point on port 9618; the VM needs no inbound ports.
#
# The files are installed into /var/lib/studio-annex and run as a systemd
# service (studio-annex) by an unprivileged studio-annex user. The node
# rejoins after a crash or a reboot, and leaves when the VM is deleted,
# `systemctl stop studio-annex` is run, or Studio's "Release my nodes" is
# pressed. Safe to run again. The directory holds a token that lets nodes
# join as you: keep it private.
set -euo pipefail
[ "$(id -u)" = 0 ] || { echo "Run it with sudo: sudo $0" >&2; exit 1; }

SRC=$(cd "$(dirname "$0")" && pwd)
# Not NAME: /etc/os-release defines NAME, and sourcing it ("Rocky Linux")
# once replaced this directory's name.
ANNEX_DIR=$(basename "$SRC")
D=/var/lib/studio-annex
for f in annex.record annex.token annex-setup.sh; do
  [ -f "$SRC/$f" ] || { echo "$f is missing next to $0; unpack the whole setup file." >&2; exit 1; }
done
command -v systemctl >/dev/null || { echo "This script needs systemd." >&2; exit 1; }

# Root never reads, writes or unpacks anything under $D that studio-annex
# could have changed: anything that user runs (every workflow step does) can
# leave a symlink or a doctored file there for the next run of this script.
# Steps that touch $D run as studio-annex; root keeps its own copies.
systemctl stop studio-annex.service 2>/dev/null || true
id studio-annex >/dev/null 2>&1 || useradd --system --home-dir "$D" --shell /bin/bash studio-annex
pkill -KILL -u studio-annex 2>/dev/null || true
mkdir -p "$D"
chown studio-annex: "$D"
chmod 700 "$D"
as_annex() { su studio-annex -s /bin/bash -c "$1"; }
rm -rf "${D:?}/$ANNEX_DIR"
tar cf - -C "$(dirname "$SRC")" --exclude "$ANNEX_DIR/vm-join.sh" "$ANNEX_DIR" | as_annex "tar xf - -C '$D'"

# 1. The setup file's node exits after 300 s with nothing to run. On Slurm
# that gives the allocation back; on a VM HTCondor exits and the VM keeps
# billing, no longer joined. 0 turns the check off. annex-job-setup.sh copies
# this file last into the node's configuration, so it wins.
as_annex "mkdir -p ~/.condor && rm -f ~/.condor/annex_pilot_config && echo 'STARTD_NOCLAIM_SHUTDOWN = 0' > ~/.condor/annex_pilot_config"

# Apptainer needs unprivileged user namespaces; Ubuntu 24.04 restricts them
# through AppArmor. Unknown keys are ignored on other systems.
mkdir -p /etc/sysctl.d
cat > /etc/sysctl.d/90-studio-annex.conf <<'CFG'
kernel.apparmor_restrict_unprivileged_userns = 0
kernel.unprivileged_userns_clone = 1
CFG
sysctl --system >/dev/null 2>&1 || true
# annex-node.sh looks for a system apptainer with `which`, which minimal EL
# images leave out.
if ! command -v which >/dev/null; then
  (dnf -y -q install which || yum -y -q install which) >/dev/null 2>&1 || true
fi
command -v curl >/dev/null || { echo "curl is needed to download HTCondor; install it and run this again." >&2; exit 1; }

# Download HTCondor as root, into a directory only root can write, by the
# same name and URL annex-setup.sh uses. Root unpacks Apptainer from this
# copy (step 3), and the node is handed a copy of it so that it does not
# download again.
version=$(sed -n 's/^VERSION *= *//p' "$SRC/annex.record" | head -1)
arch=$(uname -m)
distro=$(. /etc/os-release
  case "$ID" in
    (rhel | centos | almalinux | rocky) echo "AlmaLinux${VERSION_ID%%.*}" ;;
    (ubuntu) echo "Ubuntu${VERSION_ID%%.*}" ;;
    (debian) echo "Debian${VERSION_ID%%.*}" ;;
  esac)
R=$(mktemp -d)
chmod 755 "$R"
trap 'rm -rf "$R"' EXIT
tarball=""
if [[ "$version" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] && [ -n "$distro" ]; then
  IFS=. read -r vmaj vmin _ <<<"$version"
  series="$vmaj.$vmin"
  [ "$vmin" = 0 ] || series="$vmaj.x"
  file="condor-$version-${arch}_$distro-stripped.tar.gz"
  echo "Downloading HTCondor $version..."
  for kind in release beta; do
    if curl -fsSL -o "$R/$file" "https://htcss-downloads.chtc.wisc.edu/tarball/$series/$version/$kind/$file"; then
      tarball="$R/$file"
      chmod 644 "$tarball"
      as_annex "mkdir -p ~/.hpc-annex/binaries && cp '$tarball' ~/.hpc-annex/binaries/"
      break
    fi
  done
fi
# annex-setup.sh finds the copy above, or downloads one itself.
as_annex "cd '$D/$ANNEX_DIR' && ./annex-setup.sh annex.record" >/dev/null

# 2. HTCondor's Ubuntu and Debian tarballs (25.15) put helper daemons in
# usr/libexec/condor/ with RPATH $ORIGIN/../lib, that is usr/libexec/lib,
# which does not exist: condor_shared_port exits 127 and the node never
# joins. The EL tarballs are laid out so that it resolves. The node unpacks
# its cached tarball every time it starts, so that tarball is fixed, by
# studio-annex, since it is that user's file.
as_annex 'for f in ~/.hpc-annex/binaries/condor-*.tar.gz; do
  [ -f "$f" ] || continue
  t=$(mktemp -d); tar xzf "$f" -C "$t"; top=$(ls "$t")
  if [ -d "$t/$top/usr/libexec/condor" ] && [ ! -e "$t/$top/usr/libexec/lib" ]; then
    ln -s ../lib "$t/$top/usr/libexec/lib"
    tar czf "$f.new" -C "$t" "$top" && mv "$f.new" "$f"
    echo "Fixed the library path in $(basename "$f")."
  fi
  rm -rf "$t"
done'

# 3. Pegasus starts a step's container itself, with `which apptainer`
# (falling back to PATH=/usr/bin:/bin), and fails with "Unable to find
# apptainer or singularity executable" when there is none. The node's own
# Apptainer comes inside HTCondor's tarball, where only HTCondor looks, so
# the slot says HasSingularity while every container step fails. Unpack that
# copy, from root's own download, into $A and link it into /usr/bin; nothing
# is installed from a package repository. A VM's own Apptainer is left alone.
# $A is outside $D and owned by root: administrators run /usr/bin/apptainer
# as root, so studio-annex must not be able to change what it runs.
A=/opt/studio-annex/apptainer
has_apptainer() {
  PATH=/usr/bin:/bin:/usr/local/bin command -v apptainer >/dev/null ||
    PATH=/usr/bin:/bin:/usr/local/bin command -v singularity >/dev/null
}
# Our own link from an earlier run would dangle once its target is removed
# ($D/apptainer was an earlier, user-writable location: drop it).
case "$(readlink /usr/bin/apptainer 2>/dev/null)" in
  "$A/usr/libexec/apptainer" | "$D/apptainer/usr/libexec/apptainer") rm -f /usr/bin/apptainer ;;
esac
rm -rf "${D:?}/apptainer" "${A:?}"
if ! has_apptainer && [ -n "$tarball" ]; then
  u=$(mktemp -d)
  tar xzf "$tarball" -C "$u" --no-same-owner --no-same-permissions --wildcards \
    '*/usr/libexec/apptainer' "*/usr/$arch" '*/usr/libexec/condor/exit_37.sif' 2>/dev/null || true
  top=$(ls "$u" | head -1)
  if [ -n "$top" ] && [ -x "$u/$top/usr/libexec/apptainer" ] && [ -d "$u/$top/usr/$arch" ]; then
    mkdir -p "$A/usr/libexec"
    cp -a "$u/$top/usr/libexec/apptainer" "$A/usr/libexec/"
    cp -a "$u/$top/usr/$arch" "$A/usr/"
    cp -a "$u/$top/usr/libexec/condor/exit_37.sif" "$A/" 2>/dev/null || true
    chown -R root:root /opt/studio-annex
    chmod -R go-w /opt/studio-annex
    ln -sfn "$A/usr/libexec/apptainer" /usr/bin/apptainer
    echo "Linked HTCondor's Apptainer to /usr/bin/apptainer."
  fi
  rm -rf "$u"
fi
# Check that a step could start a container, as the user steps run as.
if has_apptainer; then
  if [ -f "$A/exit_37.sif" ]; then
    rc=0
    as_annex "cd ~ && apptainer exec --contain --ipc --cleanenv '$A/exit_37.sif' /exit_37" >/dev/null 2>&1 || rc=$?
    if [ "$rc" != 37 ]; then
      echo "WARNING: Apptainer cannot run a container here (exit $rc), so container steps"
      echo "         will fail. Check: sudo -u studio-annex apptainer exec $A/exit_37.sif /exit_37"
    fi
  fi
else
  echo "WARNING: no Apptainer for workflow steps: steps that use a container will fail."
fi

# 4. A step never starts on a node that cannot hold what it asks for, and
# nothing says so: the node takes jobs straight from the access point, which
# only finds no match. Studio's workflow steps ask for 5 GB of disk each.
# The node measures its disk when it starts, so free space after this is
# seen only after `sudo systemctl restart studio-annex`.
free_kb=$(df -Pk "$D" | awk 'NR==2 {print $4}')
mem_kb=$(awk '/^MemTotal:/ {print $2}' /proc/meminfo)
if [ "${free_kb:-0}" -lt $((5 * 1024 * 1024)) ]; then
  echo "WARNING: only $((free_kb / 1024)) MB free under $D. Workflow steps ask for 5 GB of disk"
  echo "         each, so none will start here. Use a larger root disk or free space"
  echo "         (e.g. apt-get clean), then: sudo systemctl restart studio-annex"
elif [ "${free_kb:-0}" -lt $((10 * 1024 * 1024)) ]; then
  echo "NOTE: $((free_kb / 1024)) MB free under $D. Workflow steps ask for 5 GB of disk each,"
  echo "      so only one runs at a time here. A larger root disk runs more."
fi
if [ "${mem_kb:-0}" -lt $((4 * 1024 * 1024)) ]; then
  echo "WARNING: $((mem_kb / 1024)) MB of memory. Steps that ask for more than that will"
  echo "         wait; many workflows ask for 2 to 4 GB. A larger flavor avoids it."
fi

cat > /etc/systemd/system/studio-annex.service <<CFG
[Unit]
Description=PegasusAI Studio annex node (HTCondor)
Wants=network-online.target
After=network-online.target
[Service]
User=studio-annex
WorkingDirectory=$D/$ANNEX_DIR
ExecStartPre=/bin/bash -c 'test -f hpc.slurm || ./annex-setup.sh annex.record'
ExecStart=/bin/bash hpc.slurm
# Rejoin after a crash or a lost connection. A clean exit, which is what
# Studio's "Release my nodes" causes, stays down.
Restart=on-failure
RestartSec=120
[Install]
WantedBy=multi-user.target
CFG
systemctl daemon-reload
systemctl enable --now studio-annex.service
echo "Started. The node appears in Studio within a minute or two."
echo "Follow it with: sudo journalctl -u studio-annex -f"
