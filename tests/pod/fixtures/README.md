# Frozen Pod installer test fixture

`install.sh` is an exact byte-for-byte copy from commit `27b88a53a33bd16c5dfcfee460bba7592db54d9e` of `https://github.com/j3w1/pod` (Pod 0.23.115).

It is a frozen test fixture used only inside isolated temporary sandboxes and clean-home hosted smoke checks to preserve installer coverage for the supported return path. Never run this fixture on a host.
