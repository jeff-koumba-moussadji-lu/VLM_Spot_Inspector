#!/usr/bin/env bash
# Tests of the technician kit (SSH install) on the stand-in Core I/O. Writes one log per test into ./logs.
# The stand-in is this x86 Linux sandbox, NOT a robot:
#   - user spot with a password; sudo for spot REQUIRES that password (as on a real Core I/O)
#   - sshd on port 20022 at 10.0.0.3 (the address and port of the Core I/O through Spot's rear ethernet port)
#   - /data is a folder; Docker is a stub (/usr/local/bin/docker) that records calls and fakes load/inspect/run
#   - the base is a stand-in: same file names, a 600 MB gzip "image", four 40 MB "model" files
# Expected limit: the program install stops at step 4 (the bundled ARM64 libraries do not install on x86).
#   run_install_tests.sh <kit folder> <stand-in base> <stand-in base with the image split>
#   ONLY=H run_install_tests.sh ...   runs only the tests named
set -u
KITSRC=$(cd "$1" && pwd); BASE=$(cd "$2" && pwd); SPLIT=$(cd "$3" && pwd)
OUT="$(cd "$(dirname "$0")" && pwd)/logs"; mkdir -p "$OUT"
PW='standin-pw'                        # stand-in password only
UP=/data/home/spot/gauge-ai/base_upload
note() { echo; echo "######## $*"; }
want() { [ -z "${ONLY:-}" ] || [[ "$ONLY" == *"$1"* ]]; }   # ONLY=AH runs tests A and H only

robot_reset() {   # $1 = password | nopasswd (sudo)
  rm -rf /data/home/spot/gauge-ai /data/home/spot/vlm-trial /data/home/spot/autowalk-ai-data /data/.extensions /var/lib/fakedocker
  mkdir -p /data/home/spot/.ssh /var/lib/fakedocker
  : > /data/home/spot/.ssh/authorized_keys
  chown -R spot:spot /data/home/spot; chmod 700 /data/home/spot/.ssh; chmod 600 /data/home/spot/.ssh/authorized_keys
  echo "spot:$PW" | chpasswd
  if [ "$1" = nopasswd ]; then echo 'spot ALL=(ALL) NOPASSWD:ALL' > /etc/sudoers.d/spot; else echo 'spot ALL=(ALL) ALL' > /etc/sudoers.d/spot; fi
  mkdir -p /opt/payload_credentials; printf 'guid\nsecret\n' > /opt/payload_credentials/payload_guid_and_secret
  ip addr show lo | grep -q 10.0.0.3 || ip addr add 10.0.0.3/32 dev lo
  pgrep -x sshd >/dev/null || { mkdir -p /run/sshd; /usr/sbin/sshd -p 2222 -p 20022; }
}
new_computer() { rm -f /root/.ssh/spot_gauge_ai_ed25519 /root/.ssh/spot_gauge_ai_ed25519.pub /root/.ssh/sgai-*; }
new_kit() { rm -rf "/tmp/kits/$1"; mkdir -p /tmp/kits; cp -a "$KITSRC" "/tmp/kits/$1"; rm -f "/tmp/kits/$1/robot.conf" "/tmp/kits/$1/.known_hosts"
  [ "${2:-}" = keep-default ] || rm -f "/tmp/kits/$1/sites/DEFAULT"; }   # tests A-H answer the table question
slow_link() { tc qdisc del dev lo root 2>/dev/null; tc qdisc add dev lo root tbf rate 240mbit burst 1mb latency 1s; }   # about 30 MB/s, like NUC <-> Core I/O
fast_link() { tc qdisc del dev lo root 2>/dev/null || true; }
base_on_robot() {
  echo "image loaded: $([ -f /var/lib/fakedocker/image ] && echo yes || echo no)"
  ( cd "$BASE" && grep ' models/' SHA256SUMS | sed 's# models/# /data/home/spot/vlm-trial/models/#' | sha256sum -c ) 2>&1
  [ -d "$UP" ] && echo "base_upload still on the Core I/O: $(find "$UP" -type f | sed "s#$UP/##" | tr '\n' ' ')" || echo "base_upload removed"
}
pw_traces() { grep -rl "$PW" /data/home/spot /tmp/kits /root/.ssh 2>/dev/null || echo "none"; ls -a /data/home/spot | grep -c '^\.sgai' | sed 's#^#helper folders left on the Core I/O: #'; }
# answers for INSTALL_ALL on a new kit: connection 1 (rear port), robot name, site, base folder, table choice, password
answers_new() { printf '1\n%s\nOC-TEST\n%s\n%s\n%s\n' "$1" "$2" "$3" "$PW"; }

# ---- A. fresh robot, new computer, rear port: the whole install; then a second run
want A && { robot_reset password; new_computer; new_kit A; cd /tmp/kits/A
  note "A1. INSTALL_ALL (Linux), fresh robot, new computer, rear port 10.0.0.3:20022, sudo needs the password, link about 30 MB/s"
  slow_link; s=$(date +%s)
  answers_new spot-A "$BASE" 1 | timeout 1200 bash linux/INSTALL_ALL.sh; echo "exit=$?  ($(( $(date +%s) - s )) s)"
  fast_link
  note "A1 result on the Core I/O"; base_on_robot; cat /data/home/spot/gauge-ai/base_status.txt
  note "password traces (expect none and 0)"; pw_traces
  note "A2. second run: saved robot, key in place, base in place"
  printf 'y\n%s\n0\n%s\n' "$BASE" "$PW" | timeout 600 bash linux/INSTALL_ALL.sh 2>&1 | sed -n '/==== 1\/6/,/==== 4\/6/p'; echo "exit=${PIPESTATUS[1]}"
} > "$OUT/A_fresh_robot.log" 2>&1

# ---- B. copy interrupted twice: once inside the run (link drop), once by stopping the whole run
want B && { robot_reset password; new_computer; new_kit B; cd /tmp/kits/B
  note "B1. INSTALL_ALL; the sftp copy of the image is killed once mid-file (as when the cable or Wi-Fi drops)"
  slow_link
  ( answers_new spot-B "$BASE" 0 | timeout 1200 bash linux/INSTALL_ALL.sh > /tmp/B1.out 2>&1; echo "exit=$?" >> /tmp/B1.out ) &
  run=$!
  for i in $(seq 1 600); do s=$(stat -c %s "$UP/image/inspection-qwen_xavier-r35.4.1-coreio2.tar.gz" 2>/dev/null || echo 0); [ "$s" -gt 150000000 ] && break; sleep 0.2; done
  echo "(test: image at $s bytes on the Core I/O: killing the copy)"; pkill -f 'sftp -q -b' ; wait $run
  cat /tmp/B1.out | sed -n '/==== 3\/6/,/==== 4\/6/p'; tail -1 /tmp/B1.out
  base_on_robot
  note "B2. fresh robot again; the whole INSTALL_ALL is stopped mid-image (window closed), then run again"
  robot_reset password; new_computer; rm -f robot.conf .known_hosts
  ( answers_new spot-B "$BASE" 0 | timeout 1200 bash linux/INSTALL_ALL.sh > /tmp/B2.out 2>&1 ) &
  run=$!
  for i in $(seq 1 600); do s=$(stat -c %s "$UP/image/inspection-qwen_xavier-r35.4.1-coreio2.tar.gz" 2>/dev/null || echo 0); [ "$s" -gt 250000000 ] && break; sleep 0.2; done
  echo "(test: image at $s bytes: stopping INSTALL_ALL and everything it started)"; pkill -f 'linux/INSTALL_ALL.sh'; pkill -f 'sftp -q -b'; wait $run 2>/dev/null
  echo "on the Core I/O after the stop: $(stat -c %s "$UP/image/inspection-qwen_xavier-r35.4.1-coreio2.tar.gz") bytes of $(stat -c %s "$BASE/image/inspection-qwen_xavier-r35.4.1-coreio2.tar.gz")"
  note "B2 run again (saved robot)"
  printf 'y\n%s\n0\n%s\n' "$BASE" "$PW" | timeout 1200 bash linux/INSTALL_ALL.sh 2>&1 | sed -n '/==== 3\/6/,/==== 4\/6/p'
  fast_link; base_on_robot
} > "$OUT/B_interrupted_copy.log" 2>&1

# ---- C. base folder with the image in parts (FAT32 USB drive), robot already has the model files
want C && { robot_reset password; new_computer; new_kit C; cd /tmp/kits/C
  mkdir -p /data/home/spot/vlm-trial/models; cp -a "$BASE/models/4b" "$BASE/models/2b" /data/home/spot/vlm-trial/models/
  ( cd /data/home/spot/vlm-trial/models/4b && sha256sum *.gguf > SHA256SUMS ); ( cd /data/home/spot/vlm-trial/models/2b && sha256sum *.gguf > SHA256SUMS ); chown -R spot:spot /data/home/spot/vlm-trial
  note "C. split base folder:"; ls -l "$SPLIT/image"
  answers_new spot-C "$SPLIT" 0 | timeout 1200 bash linux/INSTALL_ALL.sh 2>&1 | sed -n '/==== 3\/6/,/==== 4\/6/p'
  base_on_robot
  note "C2. a damaged part in the base folder is refused before anything is copied"
  robot_reset password; new_computer; rm -f robot.conf .known_hosts
  rm -rf /tmp/SPLIT_BAD; cp -a "$SPLIT" /tmp/SPLIT_BAD; printf 'XX' | dd of=/tmp/SPLIT_BAD/image/inspection-qwen_xavier-r35.4.1-coreio2.tar.gz.part01 bs=1 seek=999 conv=notrunc 2>/dev/null
  answers_new spot-C "/tmp/SPLIT_BAD" 0 | timeout 600 bash linux/INSTALL_ALL.sh 2>&1 | sed -n '/==== 3\/6/,$p'
} > "$OUT/C_split_and_partial_base.log" 2>&1

# ---- D. a file damaged on the Core I/O is found, removed and copied again on the next run
want D && { robot_reset password; new_computer; new_kit D; cd /tmp/kits/D
  mkdir -p "$UP/models/4b"; head -c 40000000 /dev/urandom > "$UP/models/4b/Qwen3VL-4B-Instruct-Q4_K_M.gguf"; chown -R spot:spot /data/home/spot/gauge-ai
  note "D1. base_upload already holds a full-size but wrong Qwen3VL-4B file (left by an earlier, broken copy)"
  answers_new spot-D "$BASE" 0 | timeout 1200 bash linux/INSTALL_ALL.sh 2>&1 | sed -n '/==== 3\/6/,$p'
  note "D2. run again"
  printf 'y\n%s\n0\n%s\n' "$BASE" "$PW" | timeout 1200 bash linux/INSTALL_ALL.sh 2>&1 | sed -n '/==== 3\/6/,/==== 4\/6/p'
  base_on_robot
} > "$OUT/D_damaged_on_coreio.log" 2>&1

# ---- E. a robot that still has the web-portal install (Spot Extension)
want E && { robot_reset password; new_computer; new_kit E; cd /tmp/kits/E
  mkdir -p /data/.extensions/VLM_Spot_Inspector /data/.extensions/VLM_Spot_Inspector_BASE
  touch /data/.extensions/VLM_Spot_Inspector/vlm_spot_inspector_start.sh /data/.extensions/VLM_Spot_Inspector_BASE/vlm_spot_inspector_base.sh
  touch /var/lib/fakedocker/container /var/lib/fakedocker/extension /var/lib/fakedocker/image
  note "E1. INSTALL_ALL must stop at step 2, before copying or changing anything"
  answers_new spot-E "$BASE" 0 | timeout 600 bash linux/INSTALL_ALL.sh 2>&1 | sed -n '/==== 2\/6/,$p'
  echo "container still there: $([ -f /var/lib/fakedocker/container ] && echo yes || echo no); docker rm calls: $(grep -c 'docker rm' /var/lib/fakedocker/log)"
  note "E2. same robot after the extensions are uninstalled in the portal (only the container label was left)"
  rm -rf /data/.extensions
  printf 'y\n%s\n0\n%s\n' "$BASE" "$PW" | timeout 600 bash linux/INSTALL_ALL.sh 2>&1 | sed -n '/==== 2\/6/,/==== 3\/6/p'
  note "E3. after the portal removed its container too"
  rm -f /var/lib/fakedocker/container /var/lib/fakedocker/extension
  printf 'y\n%s\n0\n%s\n' "$BASE" "$PW" | timeout 600 bash linux/INSTALL_ALL.sh 2>&1 | sed -n '/No VLM_Spot_Inspector Spot Extension/p; /==== 3\/6/,/==== 4\/6/p'
} > "$OUT/E_robot_with_extension.log" 2>&1

# ---- F. wrong password; Wi-Fi address not reachable
want F && { robot_reset password; new_computer; new_kit F; cd /tmp/kits/F
  note "F1. wrong password"
  printf '1\nspot-F\nOC-TEST\n%s\n0\nnot-the-password\n' "$BASE" | timeout 120 bash linux/INSTALL_ALL.sh 2>&1 | tail -4; echo "exit=${PIPESTATUS[1]}"
  note "F2. connection 2 (robot Wi-Fi 192.168.80.3) when this computer is not on that Wi-Fi"
  rm -f robot.conf
  printf '2\nspot-F\nOC-TEST\n%s\n0\n%s\n' "$BASE" "$PW" | timeout 120 bash linux/INSTALL_ALL.sh 2>&1 | tail -3
} > "$OUT/F_wrong_password_unreachable.log" 2>&1

# ---- G. the step-by-step scripts (sudo asked per command; here without password, as on the earlier stand-in runs)
want G && { robot_reset nopasswd; new_computer; new_kit G; cd /tmp/kits/G
  ssh-keygen -q -t ed25519 -N "" -f /root/.ssh/spot_gauge_ai_ed25519 <<< y >/dev/null 2>&1; cat /root/.ssh/spot_gauge_ai_ed25519.pub >> /data/home/spot/.ssh/authorized_keys
  note "CONFIGURE (option 1, rear port)"; printf '1\nsteps-test\nOC-TEST\nY\n' | bash linux/CONFIGURE.sh; echo "exit=$?"; cat robot.conf
  note "CHECK"; bash linux/CHECK.sh </dev/null | tail -8; echo "exit=${PIPESTATUS[0]}"
  note "INSTALL_BASE with the split base"; bash linux/INSTALL_BASE.sh "$SPLIT" </dev/null; echo "exit=$?"
  base_on_robot
  note "INSTALL_BASE again (nothing to do)"; bash linux/INSTALL_BASE.sh "$SPLIT" </dev/null | tail -2
  note "INSTALL (stops at the ARM64 library step on x86)"; bash linux/INSTALL.sh </dev/null 2>&1 | tail -4
  note "ASSET_TABLE"; bash linux/ASSET_TABLE.sh sites/ALL_SITES/assets.csv </dev/null | tail -1
  note "STATUS"; bash linux/STATUS.sh </dev/null 2>&1 | tail -3
  note "EXPORT_BASE"; rm -rf /tmp/exp_g; bash linux/EXPORT_BASE.sh /tmp/exp_g </dev/null | tail -2
  note "SUPPORT"; bash linux/SUPPORT.sh </dev/null >/dev/null 2>&1; echo "exit=$?"; ls support_* 2>/dev/null
} > "$OUT/G_step_scripts.log" 2>&1

# ---- H. one package: the base is inside the kit folder (VLM_Spot_Inspector/VLM_Spot_Inspector_BASE)
want H && { robot_reset password; new_computer; new_kit H; cp -a "$BASE" /tmp/kits/H/VLM_Spot_Inspector_BASE; cd /tmp/kits/H
  note "H1. INSTALL_ALL, Enter at the base question: the base inside the package is used"
  answers_new spot-H "" 0 | timeout 1200 bash linux/INSTALL_ALL.sh 2>&1 | sed -n '/Base folder/p; /==== 3\/6/,/==== 4\/6/p'; echo "exit=${PIPESTATUS[1]}"
  base_on_robot
  note "H2. robot without base, INSTALL_BASE with no folder given: the base inside the package is used"
  echo 'spot ALL=(ALL) NOPASSWD:ALL' > /etc/sudoers.d/spot   # the step scripts ask sudo per command in a terminal; no terminal here
  rm -rf /data/home/spot/vlm-trial /var/lib/fakedocker/image
  bash linux/INSTALL_BASE.sh </dev/null 2>&1 | tail -6; echo "exit=${PIPESTATUS[0]}"
  base_on_robot
  note "H3. same with the base folder renamed away: INSTALL_BASE stops and says what to give"
  mv VLM_Spot_Inspector_BASE /tmp/kits/H_base_away; rm -rf /data/home/spot/vlm-trial /var/lib/fakedocker/image
  bash linux/INSTALL_BASE.sh </dev/null 2>&1 | tail -2; echo "exit=${PIPESTATUS[0]}"
  mv /tmp/kits/H_base_away VLM_Spot_Inspector_BASE
} > "$OUT/H_base_inside_package.log" 2>&1

# ---- I. the package's table (sites/DEFAULT) is used without asking
want I && { robot_reset password; new_computer; new_kit I keep-default; cd /tmp/kits/I
  note "I1. sites/DEFAULT present: no table question; answers are connection, names, base, password"
  printf '1\nspot-I\nOC-TEST\n%s\n%s\n' "$BASE" "$PW" | timeout 1200 bash linux/INSTALL_ALL.sh 2>&1 | sed -n '/Asset table/p; /Choice/p; /==== 1\/6/,/==== 2\/6/p'; echo "exit=${PIPESTATUS[1]}"
  note "I2. sites/DEFAULT naming a missing folder: stops before connecting"
  echo NO_SUCH_SITE > sites/DEFAULT
  printf 'y\n%s\n%s\n' "$BASE" "$PW" | timeout 120 bash linux/INSTALL_ALL.sh 2>&1 | tail -2; echo "exit=${PIPESTATUS[1]}"
  note "I3. CHECK_PACKAGE reports it"
  bash linux/CHECK_PACKAGE.sh 2>&1 | grep -E 'DEFAULT'
} > "$OUT/I_default_table.log" 2>&1

fast_link
echo "install tests finished $(date -u +%Y-%m-%dT%H:%M:%SZ)" | tee "$OUT/done"
