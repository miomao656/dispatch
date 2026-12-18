---
name: add-host
description: Register a new worker host and start its agent.
---
1. `dispatch host-add <name> --slots <n> --labels linux --uid <container-uid>` (or the dashboard form) and keep
   the printed token: it is shown once.
2. On the host: `DISPATCH_HOST_TOKEN=<token> ./bootstrap.sh worker` (root → systemd unit; non-root + docker →
   restart-always container).
3. Verify with `dispatch hosts` (state `ready`, fresh heartbeat) and run a trivial job on that host.
4. To retire a host: `dispatch drain <name>`, wait for running jobs, then `dispatch host-remove <name>`.
