#!/bin/bash
# Test stub for docker on the stand-in Core I/O (not a robot). Records every call in /var/lib/fakedocker/log.
#   /var/lib/fakedocker/image      exists = the model image is loaded
#   /var/lib/fakedocker/container  exists = a container spot-gauge-ai exists
#   /var/lib/fakedocker/extension  exists = that container belongs to a Spot Extension (compose project label)
S=/var/lib/fakedocker; mkdir -p $S; echo "docker $*" >> $S/log
case "$1 $2" in
  "info --format") echo /data/docker_scratch;;
  "info "*|"info") echo " Runtimes: io.containerd.runc.v2 nvidia runc";;
  "image inspect") [ -f $S/image ] && { echo sha256:fakeimageid; exit 0; } || exit 1;;
  "load -i") gzip -t "$3" && touch $S/image && echo "Loaded image: inspection-qwen:xavier-r35.4.1-coreio2";;
  "save "*) head -c 3000000 /dev/urandom;;
  "inspect -f")
    [ -f $S/container ] || exit 1
    case "$3" in *Labels*) [ -f $S/extension ] && echo vlm_spot_inspector || echo "<no value>";; *) echo running;; esac;;
  "inspect spot-gauge-ai") [ -f $S/container ];;
  "rm -f") rm -f $S/container $S/extension;;
  "run -d") touch $S/container; echo fakecontainerid;;
  *) exit 0;;
esac
