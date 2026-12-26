# Previous version, Q: installation and operation

English · [繁體中文](operations.zh-TW.md)

> This describes the previous version and is kept for reference only. The production STDS repository now uses flow 2.1, see [Dispatch flow 2.1](flow.md). The two versions must never dispatch at the same time, so do not use this guide to enable the old one.
>
> The Traditional Chinese version is the source. If the two differ, follow that one.

This package is installed on the host that runs the agents. It uses the Python 3.12 standard library, Git, GitHub CLI, Paseo and systemd. It reads GitHub once a minute, picks one of the approved issues, and starts or resumes a coordinator. All work shares one checkout.

The rules for the coordinator are in [STDS PR #121](https://github.com/ifan0927/STDS/pull/121). This package contains only the dispatcher for the implementation host, not the poller on the planning side.

## First installation

First make sure that no older dispatcher, manually started coordinator or other program is using the checkout. Work as the user that already runs Paseo. That user must be able to run services through the systemd user manager, and lingering must be enabled if they should keep running after logout. Previews need the existing STDS development environment and Docker.

Check that both GitHub CLI and Git are signed in as the machine account. The program verifies the gh account and the read and write addresses of origin. The host manages Git's credential helper, and the existing gh auth setup-git stays in use. Never copy a token into a settings file or onto a command line.

Unpack the package and run these commands in its directory:

```bash
bash install.sh
export PATH="$HOME/.local/bin:$PATH"
Q doctor
Q status
Q probe 97
loginctl show-user "$USER" -p Linger
```

The installer runs the offline tests, installs into the user's home directory and reloads the unit definitions. A first installation is paused and its timer is not started. Installing again keeps settings and state. doctor and probe only read: they create no branch, change no label and send no message. While dispatching is paused or the issue has no ready label, probe lists those reasons. probe does not promise that the issue is next, because everything is checked again when an issue is actually picked.

| File | Purpose |
|---|---|
| ~/.local/bin/Q | Entry point of the dispatcher. The opening message gives the coordinator its absolute path |
| ~/.local/share/stds-dispatcher/ | The program itself, kept outside STDS |
| ~/.config/stds-dispatcher/config.toml | Absolute paths of executables, model, mode, issue filter, timeouts |
| ~/.config/stds-dispatcher/environment | PATH at installation, for systemd and the preview's child processes |
| ~/.local/state/stds-dispatcher/state.json | State, saved SHAs, unanswered questions and pending operations. The directory is 0700, the file 0600 |
| ~/.config/systemd/user/stds-dispatcher.* | User service and timer that poll once a minute |

### Trying a single issue

In config.toml, change `allowlist = []` to, for example, `allowlist = [97]`. An empty list means no limit. It limits only which new issues are picked, and suspended runs still resume. It does not approve an issue: the owner, or the planning side using the owner's account, still has to add ready, and all dependencies must be met. To run #97 and #99 together, put both in the list and approve each of them.

Once the scope of the trial is settled, the following commands start real dispatching. From then on it may push work branches, change dispatch labels, post questions, start and resume agents, and mark eligible draft PRs ready for review.

```bash
Q unpause
systemctl --user enable --now stds-dispatcher.timer
systemctl --user list-timers stds-dispatcher.timer
journalctl --user -u stds-dispatcher.service -n 30 --no-pager
```

Use `Q tick` to run one round right away. Every run takes the same lock. A new branch starts from the fast-forwarded dev and is named `issue/<issue>-<first 8 characters of the run>`. The first push uses an empty lease that expects no such remote branch, so it is refused if the branch already exists and cannot overwrite it. A new coordinator starts only after the SHA has been verified.

### Notifying the owner

Label changes send no GitHub notification. When an issue enters needs-owner, in-review or failed, the program therefore assigns it to the owner, and removes the assignment when it leaves. Going from review to failed assigns it again, to notify once more. needs-planning is announced by the planning side and not assigned. A failed assignment does not affect dispatching and is retried in the next round.

The owner only needs to turn on push notifications for Assigned in the GitHub mobile app. The issues assigned to them are the to-do list.

### Pausing, maintenance and recovery

- `Q pause` stops picking new issues and resuming work. Current work continues, and polling still takes reports and updates CI, reviews, state and decisions. To stop polling altogether, use `systemctl --user disable --now stds-dispatcher.timer`, which does not end the current agent. Before an upgrade, stop the timer, wait for the round to finish and then run the installer again.
- `Q status` shows who holds the checkout, the ready list, open tickets, wait conditions, previews and the reasons for failed. The ready list shows labels only and does not filter out issues that do not qualify. halt means that dispatching stopped after an abnormal close or merge. orphaned means that there is a dispatch label but no local record: look at the state backup and the situation on the host first.
- `Q adopt <run>` is for a known PR whose SHA changed through Update branch. It verifies the PR, branch, session and checkout, and allows a fast-forward only. It then waits for CI or a new review of the draft, and does not approve anything on the owner's behalf.
- `Q drop <run>` lets the maintainer give up a run, keeping its branch and PR. It is refused while something is still writing, the directory is dirty or the holder has unsaved progress. Afterwards add ready again. Old events must not be reused. If the existing PR still links to the issue, the dispatcher does not start it again.
- `failed + blocking` means that a person must first check the situation and save the work properly. The program never cleans, stashes, restores or deletes by itself. Do not delete state.json to unlock it.
- If other people use the same OS user and machine account as the dispatcher, local commands cannot separate identities. Keep the existing branch protection and the rule that the owner merges.

## Walkthroughs, reviews and previews

Test-first reviews and prototype walkthroughs both use a GitHub review on the draft PR. Choose Comment and submit the plain text `/tests-ok` or `/prototype-ok`. An ordinary issue comment does not count. Request changes sends the work back. While a checkpoint is open, a normal review Comment with text also counts as sending it back, but Request changes with clear review threads is recommended. The first delivery stays a draft until the program has verified the three jobs, and then becomes ready for review. The owner still approves and merges into dev. The PR needs a working closing link, for example a separate line `Closes #97`.

- `Q preview <run>` previews only a prototype that waits for the owner's walkthrough. While another issue is in progress it queues, and it goes first when the checkout is free. When it can start right away, the command waits until port 4200 answers locally. When it was queued, check later with Q status whether preview.status is ready.
- `Q preview stop` cancels a queued preview or stops a running one. Submitting the matching review, or two hours of running, also stops it. systemd uses a separate process group, stops the frontend and backend first and then runs make dev-down. If it cannot confirm that they stopped, or the directory is dirty, everything is left as it is.
- On a computer that can reach the host over SSH, run `ssh -N -L 4200:localhost:4200 <host>` and open http://localhost:4200. No public port is needed. A preview runs that branch's Makefile and local migrations, so use a dedicated development environment only.

## Coordinator commands

Only the current holder of the checkout may report. Success means that the report was accepted. The coordinator must then end its turn, and the checkout is handed back in the next round, once everything that writes has stopped. Each run has exactly one coordinator. If its session is lost or not unique, it is not recreated automatically.

```bash
Q ask --file question.json
Q checkpoint "$RUN" tests "$PR"
Q checkpoint "$RUN" prototype "$PR"
Q pr "$RUN" "$PR"
Q fail "$RUN" --file reason.txt
```

ask and fail can also read from stdin. The JSON below shows the format. Replace the issue, run and SHA with the real values. Only questions without sensitive data may be posted publicly on GitHub. The tool catches some common credentials but cannot recognise all customer data.

```json
{
  "issue": 100,
  "run": "aa11bb22cc33dd44",
  "revision": "1234567890123456789012345678901234567890",
  "kind": "decision",
  "question": "How should input outside the range be handled?",
  "evidence": "The acceptance criteria do not cover this case.",
  "impact": "Affects input validation and tests.",
  "suggested": "Reject the input for now."
}
```

kind is decision, split or blocked. Each text field holds at most 1600 characters. Replies from the planning side follow section 7 of the design, and every question has its own ticket. Each issue has at most one unanswered question at a time. An invalid reply is explained once per comment ID. The planning side must make sure by itself that the owner has authorised a reply.

## Maintenance and tests

```bash
python3 -B -m unittest -q
python3 -B -m unittest -v test_git_flow test_dispatcher
```

The full suite needs Python 3.12, Git and a working local loopback, but no sign-in. The tests with real Git push only to bare repositories that they create in a temporary directory. The tests never run the project's code, start a real agent or call GitHub. See [Verification notes and limits](../VERIFICATION.md) (Traditional Chinese).
