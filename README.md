# STDS Dispatcher

A small, deterministic scheduler that hands approved GitHub issues to AI coding agents, one at a time, and keeps the final say with a human.

It polls GitHub once a minute, picks the next eligible issue, creates a branch, starts a coordinator agent through [Paseo](https://paseo.sh), and tracks the work until the owner merges the pull request. The scheduler itself never calls an LLM: agents write and review code, and plain Python decides what runs next.

Built for [ifan0927/STDS](https://github.com/ifan0927/STDS). The CI job names are constants in the code, and `target.py` sets the repository and accounts, so treat this as a reference implementation rather than a drop-in tool.

> **In use: the 2.1 flow.** STDS now runs on `flow/`, a [Restate](https://restate.dev) state machine on a planning host that decides what runs next, while the implementation host only executes fixed operations. See [Install and operate](docs/flow.zh-TW.md) (Traditional Chinese).
>
> The sections from here to Commands describe the previous dispatcher, `Q`. It is kept for reference. Never let both dispatch at the same time.

## How it works

```mermaid
flowchart LR
    A[Owner adds ready] --> B{Dependencies met?}
    B -- yes --> C[Create branch, start agent]
    C -- question --> D[Post on the issue, wait for a decision]
    D --> C
    C -- tests or prototype --> E[Owner reviews the draft PR]
    E --> C
    C -- done --> F{CI passes?}
    F -- no --> C
    F -- yes --> G[Mark PR ready]
    G --> H[Owner approves and merges]
    H --> A
```

- **GitHub is the shared record.** Labels show status, issue comments carry questions and decisions, and PR reviews carry approvals. Local state holds only execution details.
- **Dependencies live in the issue body**, for example `Depends-on: #97 prototype-ok` or `Resume-after: #99 merged`. Cycles are detected per stage, so a frontend prototype can unblock the backend that it later waits for.
- **The owner is assigned when it is their turn.** Label changes notify nobody, so the issue is assigned for a prototype, a review or a failure, and unassigned afterwards.
- **One checkout, one writer.** Waiting work gives up the checkout, so other issues can proceed.

## Safety

- Only the owner's account can approve an issue, pass a checkpoint or merge. Actor, commit SHA and edit history are checked on GitHub, not taken from an agent's word.
- The checkout changes hands only when every agent has stopped, the tree is clean and the remote branch matches the local HEAD. Uncommitted work is never stashed, reset or deleted.
- Intent is saved before each launch or message. If delivery is uncertain, the run stops for a human instead of retrying.
- A draft PR becomes ready only after all required CI jobs pass on that exact commit.

These checks prevent workflow mistakes. They are not a sandbox: agents and the dispatcher share one OS user, so branch protection and human review remain the real boundary.

## Requirements

Linux with systemd user services, Python 3.12+, Git, GitHub CLI, Paseo 0.21.6, and a dedicated machine account signed in to `gh`. The previous dispatcher uses no third-party Python packages.

## Install

```bash
git clone https://github.com/ifan0927/STDS_dispatcher.git
cd STDS_dispatcher
STDS_REPO="$HOME/STDS" bash install.sh   # path to the working checkout
export PATH="$HOME/.local/bin:$PATH"

Q doctor        # read-only environment check
Q probe 103     # explain whether an issue can run, without starting it
```

A new installation starts paused, with its timer off. Settings are in `~/.config/stds-dispatcher/config.toml`; use `allowlist` to limit a trial to a few issues. To start dispatching:

```bash
Q unpause
systemctl --user enable --now stds-dispatcher.timer
```

## Commands

| Command | Purpose |
| --- | --- |
| `Q status` | Show the queue, the current run and failures |
| `Q pause` / `Q unpause` | Stop or resume dispatching |
| `Q preview <run>` / `Q preview stop` | Serve a prototype branch for the owner to review |
| `Q adopt <run>` | Accept a PR whose commit changed outside the dispatcher |
| `Q drop <run>` | Give up a run, keeping its branch and PR |
| `Q ask`, `Q checkpoint`, `Q pr`, `Q fail` | Reports sent by the coordinator agent |

## Tests

```bash
python3 -B -m unittest -q
```

Install `requirements-flow.txt` first. The scenarios in `test_flow_restate.py` need `restate-server` 1.8.2 (`RESTATE_SERVER`) and are skipped without it. The suite runs offline. Git tests use real temporary repositories; GitHub, Paseo and systemd are replaced with test doubles.

## More

- [Install and operate the 2.1 flow](docs/flow.zh-TW.md) (Traditional Chinese)
- [Operations guide for the previous dispatcher](docs/operations.zh-TW.md) (Traditional Chinese)
- [Verification notes and known limits](VERIFICATION.md) (Traditional Chinese)
- [Coordinator rules](https://github.com/ifan0927/STDS/blob/dev/docs/agents/coordinator.md)
