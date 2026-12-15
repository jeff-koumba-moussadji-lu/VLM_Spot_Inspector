# Installer tests on a stand-in Core I/O (4-5 Dec 2026, build 1.6.0)

`run_install_tests.sh <kit> <base> <base with the image split>` runs the Linux installers against a stand-in Core I/O
on one Linux machine (as root): user `spot` with a password and password-protected `sudo`, `sshd` on `10.0.0.3:20022`
(the Core I/O address through Spot's rear ethernet port, added to `lo`), `/data` as a folder, `docker_stub.sh` as
`/usr/local/bin/docker`, and the link limited to about 30 MB/s (`tc`), close to NUC <-> Core I/O.
It is not a robot: the program install stops at the bundled ARM64 libraries (step 4), as expected on x86.

Tested on 4 Dec (logs not kept in the repository): fresh robot, second run, copy killed mid-file, whole run stopped and run again,
image in parts with the models already on the robot, damaged part refused, damaged file on the Core I/O removed and
copied again, robot with the web-portal extension refused, wrong password, unreachable Wi-Fi address, step-by-step
scripts. The Windows scripts were not run (no PowerShell in that session).
