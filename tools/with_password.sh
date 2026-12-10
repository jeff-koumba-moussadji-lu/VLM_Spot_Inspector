#!/bin/bash
# Runs ON THE CORE I/O. Usage (stdin = the Core I/O password of the user spot, one line):
#     bash with_password.sh <command> [args...]
# Runs <command> so that every `sudo` inside it gets that password without asking, for this run only.
# The password stays in this process's memory (environment of this run only); it is never written to a file
# and never placed on a command line. The two helper files below contain no password and are deleted at the end.
IFS= read -r SGAI_PW || true
SGAI_PW=${SGAI_PW%$'\r'}          # Windows adds a carriage return
export SGAI_PW
SHIM=$(mktemp -d "${HOME:-/data/home/spot}/.sgai.XXXXXX" 2>/dev/null || mktemp -d) || { echo "STOPPED: cannot create a temporary folder"; exit 3; }
trap 'rm -rf "$SHIM"' EXIT
printf '#!/bin/sh\nprintf "%%s\\n" "$SGAI_PW"\n' > "$SHIM/askpass"
cat > "$SHIM/sudo" <<'EOF'
#!/bin/bash
# sudo replacement for this run: password from askpass; "-n" (never ask) is dropped because nobody is asked.
opts=()
while [ $# -gt 0 ] && [ "${1#-}" != "$1" ]; do
  [ "$1" = "-n" ] || opts+=("$1")
  shift
done
SUDO_ASKPASS="$(dirname "$0")/askpass" exec /usr/bin/sudo -A "${opts[@]}" "$@"
EOF
chmod 700 "$SHIM/askpass" "$SHIM/sudo"
/usr/bin/sudo -k 2>/dev/null || true
if ! SUDO_ASKPASS="$SHIM/askpass" /usr/bin/sudo -A -v 2>/dev/null; then
  echo "STOPPED: the Core I/O password was not accepted by sudo (user $(id -un))"
  exit 3
fi
export PATH="$SHIM:$PATH"
"$@" < /dev/null
