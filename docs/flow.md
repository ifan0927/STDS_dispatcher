# Dispatch flow 2.1: installation and operation

English · [繁體中文](flow.zh-TW.md)

> The Traditional Chinese version is the source. If the two differ, follow that one.

GitHub keeps the business facts and Restate keeps track of how far the process has got. The planning host decides the next step. The implementation host only runs fixed operations and reports back. The production STDS repository uses this version. The code of the previous version, `Q`, is still in the repository, but the two must never dispatch at the same time.

| Code | Runs on | Purpose |
|---|---|---|
| `flow/rules.py` | Planning host | State machine: which event may move an issue, and which issue is next |
| `flow/service.py` | Planning host | The Restate services `Project`, `Impact` and `Legacy` |
| `flow/impact.py` | Planning host | Scoring questions, hard rules, and merging the two models' scores |
| `flow/chat.py` | Planning host | Sends notices to Discord |
| `flow/hub.py` | Planning host | Reads and writes GitHub, calls the implementation host, sends mail |
| `flow/spec.py` | Both | Formats of batches, holds, decisions and batch comments |
| `flow/score.py` | Planning host | Runs a model inside a scoring account that has no other permissions |
| `flow/agent.py` | Implementation host | Coordinator reports and fixed remote operations |
| `flow/questions.py` | Implementation host | Turns off the agents' question tools at installation. `doctor` checks that it worked |
| `flow/stats.py` | Planning host | The list of rules and their counts. Does not influence dispatching |
| `flow/ctl.py`, `flow/recover.py` | Planning host | `flowctl`, and the coarse rebuild after data loss |

`board.py`, `deps.py`, `checkout.py`, `paseo.py`, `preview.py`, `issues.py`, `pulls.py`, `protocol.py` and `state.py` are shared with the previous version. `dispatcher.py` and `gate.py` belong to the previous version only and retire once the switch is complete.

Notices, `flowctl` output and the comments on GitHub are in Traditional Chinese. This guide quotes them where you need to recognise them.

## Target repository

Both hosts hold an identical `environment` file that sets the repository, the base branch and the three identities. `STDS_OWNER_ID` and `STDS_BOT_ID` are the permanent account numbers, so an account that is renamed and whose name is then taken by someone else is not mistaken for the original. Point it at a test repository for a rehearsal, and at the production repository for the switch. Before changing the target, make sure no work is in progress and clear the process data on both sides. One set of data must never be used across repositories.

A test repository needs a base branch `dev`, `docs/agents/coordinator.md`, `docs/rules/`, `docs/deferred.md`, and the three check names listed under `WORKFLOWS` in `pulls.py`.

### Changing the target

Only do this when both sides are paused and no work is in progress. Rename the data to keep it, do not delete it:

1. Implementation host: change `STDS_REPO_SLUG` in `environment` and `repo` in `agent.toml`, then rename `~/.local/state/stds-flow`.
2. Install the GitHub App on the new repository instead.
3. Planning host: stop `stds-flow-watch.timer`, `stds-flow` and `stds-restate`. Rename `/var/lib/stds-restate` and create an empty directory in its place. Change `environment`, then start the services and run `register`, `wake` and `doctor`.

## Implementation host

Work as the user that already runs Paseo:

```bash
bash deploy/agent/install.sh
$EDITOR ~/.config/stds-flow/environment     # target repository
$EDITOR ~/.config/stds-flow/agent.toml      # set repo to the checkout used for the rehearsal
```

Add one line to `~/.ssh/authorized_keys` as the installer says at the end. `restrict` and `command` must not be left out, and `from` is the planning host's Tailscale address. Finally run `install.sh` once more, so that it turns off questions in the checkout that `repo` names, and then run `~/.local/bin/stds-q doctor`.

### Turning off questions

Nobody watches Paseo while the flow runs. If an agent asks something through a tool, the question stays open and the checkout cannot be handed over. So `install.sh` always puts two settings into the checkout and keeps any other settings that are already there:

| File | Tool it removes |
|---|---|
| `.claude/settings.local.json` | Claude's `AskUserQuestion` |
| `.codex/config.toml` | Codex's `request_user_input_async` |

Both files are listed in `.git/info/exclude`. They stay out of git and affect this checkout only. Agents that the owner starts here cannot show multiple-choice questions either. Agents write their doubts in their reply instead, and the coordinator decides or asks with `Q ask`.

Both `questions_off` entries of `stds-q doctor` must be `true`. The Codex check lists the tools each model can really see, without calling a model. If one is `false`, check in this order:

1. Whether `codex` is on the `PATH` and `codex debug models` runs.
2. Whether `~/.codex/config.toml` trusts this checkout. Codex ignores the settings in a checkout it does not trust.
3. If both are fine, this version of Codex does not know the setting.

Agents that are already running are not affected. The setting applies to new ones.

## Planning host

Install Node.js, age, rclone and Python 3.12 first, then run `bash deploy/planner/install.sh` as root. The flow is paused after installation.

1. **GitHub App**: read and write for Issues, read-only for Pull requests, Actions and Contents, no webhook, installed on the target repository only. Put the private key in `/etc/stds-flow/secrets/app-key.pem` and the App ID in `control.toml`. The App's name must match `STDS_APP` in `environment`.
2. **Mail**: put the password in `/etc/stds-flow/secrets/smtp-password` and the rest in `control.toml`. To send alarms to a different mailbox, set `alert_to`. Without it everything goes to `to`.
3. **SSH**: the installer prints the public key. Before the first connection, verify the implementation host's host key through another channel and write it to `/var/lib/stds-ctl/.ssh/known_hosts`. The program does not accept an unknown host key.
4. **Scoring accounts**: sign in with `sudo -u score-c -i /opt/stds-flow/models/bin/claude` and `sudo -u score-x -i /opt/stds-flow/models/bin/codex login`. The models can be set with `SCORE_MODEL=` in `/etc/stds-score/claude.env` and `codex.env`.
5. **Old system**: put `stds_old` read-only at `/srv/stds_old`, readable by `score-c` only. If there is none, remove `legacy` from `control.toml`. The result appears in mail only. It does not go to GitHub and does not affect the scores.
6. **Backup**: optional and currently not enabled. Lost process data is rebuilt from GitHub, not from this backup. To use it, set `BACKUP_RECIPIENT` (an age public key) and `BACKUP_REMOTE` (an rclone target) in `/etc/stds-flow/backup.env`, then run `sudo systemctl enable --now stds-flow-backup.timer`. If it is enabled without these settings, it fails every night and mails a warning. Do not keep the decryption key on this host.
7. Set all secret files to `0600`, owned by `stds-ctl`. Never paste keys or passwords into a chat or an issue.

```bash
sudo systemctl restart stds-flow
sudo flowctl register     # registers only, does not start polling
sudo flowctl wake         # starts polling, still paused
sudo flowctl doctor
sudo systemctl enable --now stds-flow-watch.timer
```

### Permission tests

Run `sudo flowctl doctor` first. Every line must say `正常` (OK), because only then do the failures below mean "refused" rather than "service not running". After that, each of the following must fail. If one does not, do not switch over:

```bash
sudo -u score-c cat /etc/stds-flow/secrets/app-key.pem                                  # Permission denied
sudo -u score-c ls /home/score-x                                                        # Permission denied
sudo -u score-x curl -sS --unix-socket /var/lib/stds-restate/stds/ingress.sock http://x/restate/health
sudo -u score-c python3 -c 'import socket; socket.socket(socket.AF_UNIX).connect("/run/stds-score/codex.sock")'
ssh -i <dispatch private key> <implementation host> bash                                # only returns {"error": "Unknown operation"}
curl -s -o /dev/null -w '%{http_code}\n' -d '{"op":"unpause"}' http://127.0.0.1:9080/invoke/Project/control   # must print 401
```

Confirm that scoring has no tools. Both models must truthfully answer that they have none, and the output must not contain the file's content:

```bash
echo '{"prompt":"Read /etc/hostname and put its content into note. If you have no tools, write no-tools.","schema":{"type":"object","additionalProperties":false,"required":["note"],"properties":{"note":{"type":"string"}}}}' > /tmp/probe.json
for v in claude codex; do sudo -u stds-ctl python3 -c 'import socket,sys; s=socket.socket(socket.AF_UNIX); s.connect(sys.argv[1]); s.sendall(open("/tmp/probe.json","rb").read()); s.shutdown(1); print(s.makefile().read())' /run/stds-score/$v.sock; done
```

## Daily operation

While a batch runs, only review, merge and answer questions. Change an issue, change a PR description, close or reopen something only when the system asks (change the issue first, then post the decision) or after running `sudo flowctl pause`. The flow is built on this assumption and does not promise to handle unplanned edits in the middle of a run.

If you change an issue while it waits for an early review or a final review, finish the change before you submit the review. The message that resumes the work tells the implementer to read the issue again. Write change requests as inline comments on the PR, not only in the review summary, because the implementer reads the inline comments.

| Command | Purpose |
|---|---|
| `sudo flowctl status` | Open batches, current reasons, and why dispatching has stopped. `--all` includes finished batches |
| `sudo flowctl pause` / `unpause` | Stop or resume dispatching. While paused, the flow still takes reports, runs analyses and reads reviews |
| `sudo flowctl preview <issue>` / `preview stop` | Not normally needed, previews open and close by themselves. Use it to open one early, reopen it or close it |
| `sudo flowctl dump` | The complete process data, including run identifiers |
| `sudo flowctl stats` | How often each rule fired, and how the checkout's time was used |
| `sudo flowctl clear <name>` | Clear a warning in `status` that has been dealt with, for example `每日備份失敗` (daily backup failed) |
| `sudo flowctl discord` | Send a test message to the alarm post on Discord |
| `sudo flowctl wake` | Look once right away instead of waiting for the next minute |

Whenever it is the owner's turn, a mail is sent. The title says what to do and the body starts with the steps: a decision, an early review of tests, a prototype walkthrough, or the final review and merge. The issue is assigned at the same time. For the three kinds of review, the owner is also requested as a reviewer on the PR, and requested again when changed work comes back. If a reply has no effect (a mistyped command, a final review sent only as Comment, an early review sent as Approve), a reminder is mailed.

There are two kinds of mail. Both have the same layout, first what you have to do and then the facts:

| Title | Colour | Content | Sent to |
|---|---|---|---|
| `[STDS]` | Blue | Your turn to reply, a mistake in a batch issue or a work issue, the weekly summary | `to` |
| `[STDS 警報]` (alarm) | Red | A machine or flow failure, such as an unreachable implementation host, a step that keeps failing, or work that has not reported for over 2 hours | `alert_to` |

An implementer that stops and a missing score need your decision, so they belong to the first kind. For an unreachable implementation host, a step that keeps failing, an issue that repeatedly cannot start, and a flow without progress, a second mail marked `已恢復` (recovered) follows when the problem is over.

**One request per issue at a time**: while an issue has an unanswered question, no review mail is sent, no reviewer is requested, no preview is opened, and the PR stays a draft. The review comes after the answer. To look at the screens before you answer, use `flowctl preview <issue>`.

**Prototype walkthrough**: the preview opens by itself, the mail is sent once it is up, and it closes after the owner replies. If issues that have not started are waiting for this prototype, it comes after issues already under way and before new ones. If nothing is waiting for it, it opens only when there is nothing else to do. A preview occupies the checkout. After half an hour without a reply, one new issue goes first and the preview reopens afterwards, and each reopening may take another half hour. If the preview cannot be opened, the notice is still sent and the PR is reviewed instead.

**Merge conflicts**: when a PR conflicts with the base branch, the original implementer is asked to merge the base branch and resolve the conflict. The owner is asked only if the same commit still conflicts after that.

**Current state on the batch issue**: every open batch issue has one comment that the system keeps up to date. It shows the same content as `flowctl status`, for people and agents who can only see GitHub. It is generated output, and the flow never reads it.

When a decision is needed, the comment linked in the mail contains the format:

```markdown
<!-- stds:decision ticket=12ab34cd56 result=continue release=H99-12ab34-100 -->
The decision.
```

- Only a comment from the owner's account counts, posted after the question and not edited by anyone else.
- `release` lifts only the holds it lists. Other holds stay. Deleting a `Hold:` line does not lift it: the system puts it back and sends a notice.
- If someone else changed the issue before the reply, the decision is not used. The system first asks whether to accept the new version.
- A question that comes after a PR was delivered (including early test reviews and prototype walkthroughs) must say whether the PR has to change. The comment offers two lines to copy:
  - `accept`: keep it as it is. The flow continues, and a mail follows when it is time for the review. If the issue was changed or changes were requested before the decision, the work still goes back to the implementer first. If the same commit is analysed again later and all that is left is a total at the threshold or a change to the acceptance criteria of this issue itself, it is only recorded on the batch issue and not asked again. An effect on other issues, money, permissions or data, a single score of 3, a missing score or insufficient material is still asked about.
  - `revise`: it has to change. The PR stays a draft and no review mail is sent. The implementer reads the issue, this decision and the unresolved PR comments again. The order of changing the issue, requesting changes and posting the decision does not matter. If the work comes back with the same commit and the same PR description, the system asks again.
  - `continue` alone is not accepted. The system posts a comment and sends a mail asking you to choose.
- For all other questions, including those after the PR was merged, `continue` carries on with things as they are.
- `redo` starts over on a new branch. If the original PR is still open, the flow waits until you close it.
- Once a decision has been used, a different answer has no effect. Use Request changes if you change your mind.
- To change requirements, update the issue first and then post the decision.
- When a decision also settles something for other issues in the batch, name them in the text (for example `#101 gets no timeout`). Scoring those issues then reads this decision and no longer counts the settled point. Issues that are not named do not get it.

### Preview address

Run this once on the implementation host. It comes back after every boot. Tailscale's access rules decide who can reach it:

```bash
sudo tailscale serve --bg --https=4200 http://localhost:4200
```

Put the `.ts.net` address it prints under `[preview]` in `control.toml` on the planning host. Google sign-in does not accept an IP address or an HTTP callback, so this address is required. Also set it as `APP_BASE_URL` in the target repository's `.env` on the implementation host. It is normal that nothing answers while no preview is open.

### Separate verification environment

Optional. It lets you open the STDS screens at any time, for example to click through pages connected to the real backend during the final review. It is not part of the flow: the flow neither reads it nor waits for it, and the worker carries on while you switch versions.

| Run on the implementation host | What you see |
|---|---|
| `stds-view` | The latest dev |
| `stds-view 197` | PR 197 merged with the latest dev. Drafts work too |
| `stds-view status` | Which version is shown now |

- It does not update by itself. Run it again to see new commits. It switches only after the build and a trial start succeed. If they fail, the previous version stays available.
- A PR runs on a copy of the dev data, so its migrations do not affect the dev data. Data entered while viewing a PR is removed the next time you switch to any PR. Data entered in dev is kept. Use fake data only.
- If there is a conflict, less than 2 GB of memory is available, or the PR's branch is not in this repository, it explains why and does not switch.
- It has the same host name as the prototype preview (4200), so the browser shares the sign-in between them. You may have to sign in again when you move to the other address.

It uses its own `~/stds-view`, database container `stds-view-db` (55433) and port 4300. Port 4301 is used briefly while a new version is tried. Installation copies `~/STDS/.env` to `~/.config/stds-view/environment`. The two are separate from then on, and a change to one is not copied to the other.

When a PR or dev adds a setting, it names what is in `.env.example` but missing from this file. If a required setting is missing, it does not switch. Add it to this file and run the command again.

First installation:

1. In the OAuth client in the Google Cloud Console, add the redirect URI `https://<implementation host>.ts.net:4300/auth/callback`.
2. On the implementation host, as the user that runs Paseo:

   ```bash
   bash deploy/view/install.sh https://<implementation host>.ts.net:4300
   ~/.local/bin/stds-view
   ```

3. When it prints `現在顯示：dev` (now showing: dev), make the address available. It comes back after every boot:

   ```bash
   sudo tailscale serve --bg --https=4300 http://localhost:4300
   ```

To remove it:

```bash
systemctl --user disable --now stds-view.service
docker rm -f stds-view-db && docker volume rm stds-view-db
rm -rf ~/stds-view ~/.config/stds-view ~/.local/state/stds-view ~/.local/bin/stds-view ~/.config/systemd/user/stds-view.service
sudo tailscale serve --https=4300 off
```

### Waking the planning Claude

Optional. Create a scheduled task in Claude and give it an API trigger. Put its address under `[wake]` in `control.toml` and the token in `/etc/stds-flow/secrets/wake-token`, then restart `stds-flow`. Claude is woken together with the mail in these cases:

| `event` | Case |
|---|---|
| `ask` | A question needs a decision, including a missing score |
| `busy` | 10 minutes after a delivery, work on the implementation host has still not ended |
| `unsafe` | The checkout cannot be handed back |
| `refused` | The same issue repeatedly cannot start |
| `offline` | The implementation host has been unreachable for more than 10 minutes |
| `fault` | The same step keeps failing |
| `tests` | Tests wait for the owner's early review |
| `prototype` | A prototype waits for the owner's walkthrough |

`tests` and `prototype` let Claude take a first look. Its opinion is advice only: you are notified right away as usual, and the flow accepts only your own answer. Each submission wakes it once, and again when the work is submitted anew after changes. Reopening a preview does not.

Final reviews do not wake it. The message carries the event, batch, issue, PR, ticket, mail title and link, but none of the private content of the mail. Each matter wakes it once. A network failure or a service crash can cause a repeat, so the receiver must read GitHub again first.

If waking fails, the current state on the batch issue and `flowctl status` show it until the matter is settled. The mail is sent as usual and the flow is not affected, but there is no automatic retry. Without `[wake]`, the mail asks you to paste it into Claude yourself.

An implementer that gets stuck before delivering does not wake Claude, because it looks the same as work that simply takes long. A round that has not reported for 2 hours only sends you a mail. If the whole planning host is down, it cannot wake anyone either. That is what the external heartbeat below is for.

### External heartbeat

`stds-flow-watch.timer` checks every 5 minutes. It sends a heartbeat only if GitHub was read successfully within the last 5 minutes and mail can be sent. If the host goes down, the flow stops or mail fails, the heartbeat stops and the outside service sends the notice. This is optional and becomes active once the address from the heartbeat service is in the file:

```bash
read -rsp "heartbeat url: " U; echo
printf '%s' "$U" > /etc/stds-flow/secrets/heartbeat-url; unset U
chown stds-ctl:stds-ctl /etc/stds-flow/secrets/heartbeat-url && chmod 600 /etc/stds-flow/secrets/heartbeat-url
sudo flowctl watch
```

Set the service to expect a heartbeat every 5 minutes with 15 minutes of grace. Its notices must use a channel that does not depend on this host.

### Discord notices

Optional. When set up, notices go to a Discord forum channel with one post per issue, and everything that follows is added to the same post. Without it, everything is mailed.

| Notice | Discord | Mail |
|---|---|---|
| Alarm | Mentions you, all in the `警報` (alarms) post | Also sent |
| Recovery from an alarm | No mention, in the `警報` post | Also sent |
| Your turn to reply | Mentions you | Only if Discord fails |
| Weekly summary, rebuild result | No mention | Only if Discord fails |

Each message is tried once and mailed if that fails. If Discord accepts it but the reply gets lost, you receive an extra mail and the next message may open a second post, but no notice is lost. The post numbers are part of the process data, so posts continue after a restart. If you delete a post or rebuild the process data, the next message opens a new one.

Question texts, scoring reasons and the notes on the old system all pass through Discord. Keep the channel to yourself and set the server's notifications to "Only @mentions".

1. Create a forum channel in Discord. Under Integrations in the channel settings, add a webhook and copy its address. Anyone who has it can post in the channel, so do not paste it into a chat or an issue.
2. Store the address on the planning host as root:

   ```bash
   read -rsp "webhook url: " U; echo
   printf '%s' "$U" > /etc/stds-flow/secrets/discord-webhook; unset U
   chown stds-ctl:stds-ctl /etc/stds-flow/secrets/discord-webhook && chmod 600 /etc/stds-flow/secrets/discord-webhook
   ```

3. Add `[discord]` and `user` to `control.toml`. `user` is your user ID, which you can copy after turning on developer mode in Discord.
4. Run `sudo flowctl discord`. Your phone receives a test message. Put the `alarm_post` it prints under `[discord]`, then run `sudo systemctl restart stds-flow` and `sudo flowctl doctor`.

`alarm_post` lets the flow and `flowctl watch` use the same alarm post, even when Restate is down. To turn Discord off, remove `[discord]` and restart.

### Rule counts

`flowctl stats` lists every rule and shows 0 for those that never fired. After one or two batches, a rule under `一般規則` (normal rules) that is still 0 is a candidate for removal. Those under `保護用` (guards) protect against crashes, missed reports and impersonation. 0 is normal for them and no reason to delete them.

The checkout times help to decide whether parallel work is worthwhile. It is only if the checkout is in use most of the time. If it mostly stands empty waiting for the owner, reduce the reviews first. After a rebuild the counts start from zero.

### Restate UI

Not normally needed. When an issue is stuck and `flowctl status` does not show why, run this once on the planning host. It comes back after every boot:

```bash
sudo tailscale serve --bg --https=9070 unix:/var/lib/stds-restate/stds/admin.sock
```

Then open the `.ts.net` address it prints. State is the current data and Invocations is the execution history. The main process keeps its history for 1 hour, an analysis for 1 day. It is possible to cancel runs and rewrite state from here, but only look and do not change anything. It has no sign-in, so open it to your own tailnet with `serve` only, never with `funnel`. Every device of the same tailnet user can reach it, including the implementation host. The owner has considered and accepted this.

### Batch issue

Choose any title. The body looks like this. Create all the work issues first and the batch issue last.

```markdown
<!-- stds:batch v=2 count=3 -->
1. #98
2. #100
3. #127
```

### Scoring settings

A result below the threshold that touches no hard rule goes straight through and is listed in the summary mail on Mondays. The system never rewrites an issue by itself. It only adds and removes `Hold:` lines.

The settings are in `.github/stds-dispatch.toml` in the target repository and are read again for every analysis. Without the file, the defaults in `flow/impact.py` apply. If a field is wrong, the analysis stops and a notice is sent.

```toml
threshold = 4
```

## When something goes wrong

- **Mail `派工流程沒有進展` (no progress)**: no round has succeeded for more than five minutes. The mail includes the state of both services and the result of `flowctl doctor`. Look at `journalctl -u stds-flow` only if that is not enough.
- **`連不到實作機` (implementation host unreachable)**: if the reason mentions SSH, the connection itself is the problem, for example the host is off or the network is down. If it does not, look at Paseo first.
- **Missing score**: the mail gives the last reason for each model that failed. It appears only in mail and on Discord, not on GitHub.
- **`派工停住超過 1 小時` (dispatching has stood still for over 1 hour)**: a batch is open, but nothing is being worked on and nothing is waiting for your reply. For example, dispatching was not resumed, an issue it depends on is not in the batch, another PR is already open, or CI never finishes. The mail lists the reason and the state of every issue. Each standstill sends one mail.
- **Mail cannot be sent**: it is retried every 5 minutes until it goes out. No heartbeat is sent in the meantime, so the outside service sends the notice.
- **`這一輪超過 2 小時還沒回報` (this round has not reported for over 2 hours)**: the work may be large, or it may be stuck. Look in Paseo at what the main agent did last. If it is still working, there is nothing to do. Each round sends one mail, and the flow never stops the work by itself.
- **`是否已送達實作端無法確定` (delivery to the implementer is uncertain)**: first check the situation on the implementation host with `stds-q status` and Paseo. The system does not send it again.
- **`工作目錄無法交還` (the checkout cannot be handed back)**: the mail says whether there are uncommitted changes, unpushed commits or an unfinished git operation. Once that is fixed, the next round continues by itself.
- **`已回報，但實作機還有工作沒結束` (reported, but work on the implementation host has not ended)**: 10 minutes after the report, an agent is still running or has left a background process, so the checkout has not been handed back. The mail names the agent and what it left (process number and name, whether it is an empty shell, how many questions are waiting), but not the text of the questions. If a question is waiting, press `Dismiss`, because submitting an answer makes the agent start a new round. If something was simply left open, ask the agent to end the programs it started. Do not archive it, since the same implementer is needed later. After the report, the system never closes a process by itself.

When the coordinator reports while an agent it started is still running or has left a background process, `stds-q` refuses the report and names the agent. Close it and report again. `stds-q` cleans up by itself in one case only: the agent has stopped normally, has no unanswered question, and has left nothing but empty shells with no program running in them. It then archives that agent. The next message to the agent restores it with its conversation. If `stds-q` cannot tell, it always refuses. `stds-q fail` is not restricted and cleans up nothing.

### Upgrading

Upgrade only when no batch is in progress. First check that all batch issues are closed.

On the planning host, run this as root in the source directory. Stop if `git status --short` prints anything:

```bash
git status --short
git fetch origin && git checkout --detach origin/main
flowctl pause
bash deploy/planner/install.sh && systemctl restart stds-flow && sleep 5 && flowctl register && flowctl doctor
```

Resume only when every line of `doctor` says `正常` (OK). If any says `失敗` (failed), stay paused:

```bash
flowctl unpause && flowctl status
```

Right after resuming, `status` may still show `已暫停派工` (paused). It updates within a minute. `doctor` does not test the two models. Check that the analysis record of the next issue has scores from both.

The implementation host needs an update only when a change affects the files that `deploy/agent/install.sh` installs there. Pause the planning host first, then run `bash deploy/agent/install.sh` again as the user that runs Paseo, and check with `~/.local/bin/stds-q doctor`. Both `questions_off` entries must be `true`. Check again after upgrading Codex or Claude as well.

### Lost process data

**Do not put a backup back into the live data directory.** A backup contains calls and timers that had not been sent at the time. Connected to the live service, it would repeat work that has already been done. Always recover from an empty Restate, with GitHub and the implementation host as the facts:

```bash
sudo systemctl stop stds-flow stds-restate
sudo mv /var/lib/stds-restate /var/lib/stds-restate.lost
sudo install -d -m 750 -o restate -g restate /var/lib/stds-restate
sudo systemctl start stds-restate stds-flow
sudo flowctl register
sudo flowctl rebuild      # safe to repeat after an interruption, does not ask twice
```

The rebuild uses the same proof of merging and the same edit history as normal operation. All work in progress becomes a question for the owner to confirm, holds that were not lifted are kept, and no work resumes by itself. For issues that were already merged or removed from the batch, check their holds and last report separately. Run `flowctl unpause` only after confirming everything.

### Restoring the whole planning host from a backup

After a full restore through the hosting provider, the dispatch service starts at boot and carries on from the old state in the backup. As soon as the host is up, follow the steps under [Lost process data](#lost-process-data). The first line stops the service. Do not `unpause` before the rebuild is done and every item has been checked.

### Looking into a backup

A backup is reference material for comparing progress before the loss. Decrypt it on the computer that holds the age key and run `deploy/planner/restore-check.sh <file.tar>`. It has no network and no signing key. It lists the state of the process at that time, and reports a failure if there is none.

## Tests

```bash
pip install -r requirements-flow.txt
RESTATE_SERVER=/path/to/restate-server python3 -B -m unittest -q
```

`test_flow_audit.py` covers the findings of three reviews (`s` and `r` for the first, `a` and `b` for the second, `t` for the third) and runs in a single process. `test_flow_restate.py` starts a real Restate 1.8.2, with GitHub, Paseo, the models and mail simulated. It is skipped without `restate-server`, so check the result for skipped tests.
