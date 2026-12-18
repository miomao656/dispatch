---
name: deploy
description: Install or update dispatch on a worker host using the role bootstrap.
---
One command per role from a checkout:

```sh
./bootstrap.sh client    # workstation: CLI + MCP + skill
./bootstrap.sh hub       # control plane (needs DISPATCH_TOKEN)
./bootstrap.sh worker    # build host (needs DISPATCH_HOST_TOKEN)
./bootstrap.sh status
```

After deploying, verify: `/healthz` is `{"ok": true}`, `dispatch hosts` lists the workers as `ready`, and one real
job (`dispatch run --repo … --image … -- 'true'`) returns exit 0. Record the change in the operations runbook.
