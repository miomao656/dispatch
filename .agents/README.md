# `.agents/` — agent setup for this repo

Coding agents that read `AGENTS.md` automatically get the repo rules. This folder adds the machine-readable
pieces:

| Path | Meaning |
|---|---|
| `rules/` | always-on constraints (testing, security, compatibility, publishing) |
| `skills/` | task playbooks; `skills/build-validation` is also installed into `~/.dsh/skills/` by `bootstrap.sh client` |
| `commands/` | named, repeatable operations an agent can run (`test`, `deploy`, `add-host`, `release`) |

Discovery: `AGENTS.md` is read from the repo root; harnesses that support repo skills load `skills/*/SKILL.md`
and expose `commands/` as invocable prompts. Nothing here runs automatically — they are instructions plus
copy-paste commands.
