#!/usr/bin/env bash
# Step 1, once per robot: how this computer reaches the robot's Core I/O. Writes robot.conf in this folder.
# Use one copy of the whole VLM_Spot_Inspector folder per robot.
set -Eeuo pipefail
KIT=$(cd -- "$(dirname -- "$0")/.." && pwd)
echo "How is this computer connected to the robot?"
echo "  1) Cable in Spot's rear ethernet port (robot 10.0.0.3; this computer needs a 10.0.0.x address, see README)"
echo "  2) The robot's own Wi-Fi (robot 192.168.80.3)"
echo "  3) The robot is on the site network (you type its IP)"
echo "  4) The robot's payload network (Core I/O 192.168.50.5, like the NUC)"
read -r -p "Choice [1-4]: " choice
case "$choice" in
  1) HOST=10.0.0.3; PORT=20022;;
  2) HOST=192.168.80.3; PORT=20022;;
  3) read -r -p "Robot IP address on the site network: " HOST; PORT=20022;;
  4) HOST=192.168.50.5; PORT=22;;
  *) echo "STOPPED: answer 1, 2, 3 or 4"; exit 2;;
esac
read -r -p "Robot name (label for you, e.g. spot-siteA-01): " NAME
read -r -p "Site name (label, e.g. OC19): " SITE
cat > "$KIT/robot.conf" <<C
# written by CONFIGURE.sh $(date -u +%Y-%m-%dT%H:%M:%SZ); no passwords are stored
ROBOT_NAME='${NAME//\'/}'
SITE='${SITE//\'/}'
COREIO_USER=spot
COREIO_HOST='${HOST//\'/}'
COREIO_PORT=$PORT
C
rm -f "$KIT/.known_hosts"
echo "Saved $KIT/robot.conf"
source "$KIT/linux/_robot.sh"
echo "Testing the connection (the Core I/O password of user 'spot' may be asked) ..."
rssh "echo CONNECTED to \$(hostname)" || { echo "STOPPED: cannot reach $TARGET port $COREIO_PORT. Check the network, then run CONFIGURE.sh again."; exit 1; }
read -r -p "Set up a login key so the Core I/O password is asked less often? [Y/n] " yn || yn=n
if [[ ! "$yn" =~ ^[Nn] ]]; then
  [ -f "$KEY" ] || ssh-keygen -q -t ed25519 -N "" -C "spot-gauge-ai@$(hostname)" -f "$KEY"
  PUB=$(cat "$KEY.pub")
  rssh "umask 077; mkdir -p ~/.ssh; grep -qxF '$PUB' ~/.ssh/authorized_keys 2>/dev/null || echo '$PUB' >> ~/.ssh/authorized_keys" \
    && echo "Key installed for $TARGET (sudo will still ask the password once per install)."
fi
echo "Next:  bash linux/CHECK.sh"
