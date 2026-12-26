# STDS Dispatcher

A dispatcher that hands approved GitHub issues to AI coding agents, one at a time, and keeps every final decision with the repository owner.

The owner lists issues in a batch. The dispatcher starts an agent on the next eligible one, checks whether what the agent reports affects the rest of the batch, waits for CI, and asks the owner for a review. It moves on when the owner merges. Plain Python decides what runs next. Agents write and review code, and two models score the impact of each report, but no model picks the next step.

It was built for [STDS](https://github.com/ifan0927/STDS). The repository and accounts are settings, but the CI job names and some paths are written into the code, so treat it as a reference implementation rather than a drop-in tool. Notices and command output are in Traditional Chinese.

**Documentation:** [English](docs/flow.md) · [繁體中文](docs/flow.zh-TW.md)

## How it works

```mermaid
flowchart TD
    A[Owner opens a batch issue] --> B[Pick the next eligible issue]
    B --> C[Agent works on its own branch]
    C --> D[Agent reports a question, a checkpoint or a finished PR]
    D --> E{Two models score the impact}
    E -- low --> F[Continue]
    E -- high or unclear --> G[Hold affected issues, ask the owner]
    G -- decision --> F
    F -- question --> Q[Answer from the rules or the owner]
    Q --> C
    F -- checkpoint --> H[Owner reviews tests or a prototype]
    H --> C
    F -- finished PR --> I{CI passes?}
    I -- no --> C
    I -- yes --> J[Owner reviews]
    J -- changes requested --> C
    J -- merged --> B
```

- **GitHub is the record.** Issues hold the requirements, comments hold questions and decisions, and PR reviews hold approvals. [Restate](https://restate.dev) only keeps track of how far each issue has got. If that is lost, it can be roughly rebuilt from GitHub, and the owner confirms the rest.
- **Order comes from the issues.** A batch is an ordered list. Lines such as `Depends-on: #97 prototype-ok` or `Resume-after: #99 merged` in an issue body decide when work may start or continue.
- **One checkout, one writer.** Work that waits for a review or an answer gives up the checkout, so another issue can use it.
- **Impact is checked at every report.** Claude and Codex score it independently and the stricter score counts. Fixed rules, such as an effect on an issue already under way, always go to the owner.
- **The owner is told when it is their turn.** A notice arrives by email or Discord with the steps to take. Machine and flow failures are sent as separate alarms.

## Architecture

| Part | Runs on | Role |
| --- | --- | --- |
| Flow service (`flow/service.py`, `flow/rules.py`) | Planning host | Restate handlers and the state machine that decides the next step |
| Impact analysis (`flow/impact.py`, `flow/score.py`) | Planning host | Scores each report with two models, in separate accounts without tools |
| GitHub and notices (`flow/hub.py`, `flow/mail.py`, `flow/chat.py`) | Planning host | Reads and writes GitHub, sends email and Discord messages |
| `flowctl` | Planning host | Maintenance commands |
| Agent endpoint (`flow/agent.py`) | Implementation host | Runs fixed operations and takes the agents' reports |
| [Paseo](https://paseo.sh) | Implementation host | Runs the coding agents |
| `stds-view` (optional) | Implementation host | Shows the latest base branch or a PR in a separate environment |

The planning host reaches the implementation host over SSH with a key that can only run those fixed operations.

## Safety

- Only the owner's account can decide, pass a checkpoint or approve. Account, commit and edit history are checked on GitHub, not taken from an agent's word.
- The checkout changes hands only when every agent has stopped, the tree is clean and the branch is pushed. Uncommitted work is never stashed, reset or deleted.
- When it is unclear whether a message reached an agent, the flow asks the owner instead of sending it again.
- A draft PR becomes ready for review only after all required CI jobs pass on that exact commit.
- The planning host's GitHub App can write issues but not code.

These checks prevent workflow mistakes. They are not a sandbox: agents run with the full rights of their OS user, so branch protection and human review remain the real boundary.

## Requirements

- **Planning host:** Linux with systemd, root access, Python 3.12+, Node.js, OpenSSL, an SSH client, age and rclone. The installer adds Restate, Claude Code and Codex at fixed versions.
- **Implementation host:** Linux with systemd user services, Python 3.12+, Git, GitHub CLI, Make and Paseo 0.21.6. Previews also need whatever the target repository needs to run, for STDS that is Docker.
- **Accounts:** a GitHub App for the planning host, a separate machine account for the agents, Claude and Codex logins, and an SMTP mailbox.
- **Network:** a private network between the hosts. The guide uses Tailscale.

## Install

Clone this repository on both hosts and run the installer for each:

```bash
# Implementation host, as the user that runs Paseo
bash deploy/agent/install.sh

# Planning host, as root
bash deploy/planner/install.sh
```

A new installation is paused and points at a sandbox repository. Accounts, keys, notices and permission tests still have to be set up: follow the [installation and operating guide](docs/flow.md) before resuming dispatch.

## Usage

Create the work issues first, then open the batch issue that lists them:

```markdown
<!-- stds:batch v=2 count=3 -->
1. #98
2. #100
3. #127
```

While a batch runs, the owner only reviews, merges and answers questions on GitHub. Maintenance happens on the planning host:

| Command | Purpose |
| --- | --- |
| `sudo flowctl status` | Show the open batches and why anything is waiting |
| `sudo flowctl pause` / `unpause` | Stop or resume dispatching |
| `sudo flowctl preview <issue>` / `preview stop` | Open or close a prototype preview by hand |
| `sudo flowctl doctor` | Check every connection |
| `sudo flowctl stats` | Show how often each rule fired and how the checkout was used |
| `sudo flowctl rebuild` | Rebuild lost process data from GitHub |

The [guide](docs/flow.md#daily-operation) covers the rest, including decisions, upgrades and troubleshooting.

## Development

```bash
pip install -r requirements-flow.txt
RESTATE_SERVER=/path/to/restate-server python3 -B -m unittest -q
ruff check && ruff format --check
```

The suite never contacts GitHub, Paseo, the models or a mail server: they are replaced with test doubles, while Git runs on real temporary repositories. Scenarios that need `restate-server` 1.8.2 are skipped without it, so check the result for skipped tests.

## Documentation

| Document | English | 繁體中文 |
| --- | --- | --- |
| Installation and operation | [flow.md](docs/flow.md) | [flow.zh-TW.md](docs/flow.zh-TW.md) |
| Previous dispatcher, `Q` | [operations.md](docs/operations.md) | [operations.zh-TW.md](docs/operations.zh-TW.md) |
| Verification notes and known limits | – | [VERIFICATION.md](VERIFICATION.md) |

The Traditional Chinese guides are the source. A change to one of them updates its English version in the same pull request.

## Previous version

The first dispatcher (`dispatcher.py`, `gate.py`, `install.sh` and `systemd/`) ran on a single host with a one-minute timer. It has been replaced and is kept for reference only. Never let both versions dispatch at the same time.
