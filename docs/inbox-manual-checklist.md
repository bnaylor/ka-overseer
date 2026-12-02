# Inbox: manual browser checklist

Run on the VM after changes to the page or server. The automated tests drive the page through a fake
browser and the server over a Unix socket; only this checks a real browser over TCP.

Before you start:
- `overseer/config.json` must name your repo (`"repo": "owner/name"`), or step 9 can't fetch the PR.
  Config is read at server start.
- Copy long lines from this file (or a reply's code block with `/copy`), not from the terminal: copying
  soft-wrapped terminal text can add a space at the wrap point, which silently changes a JSON key.
- Use heredocs, not `echo`: zsh's `echo` turns the `\n` in a JSON string into a raw newline.

Setup, in a scratch dir. Set `PR` to a real open PR in your repo:
```
D=$(mktemp -d); PR=1234
python3 overseer/server.py --dir "$D" set-password
python3 overseer/ovsr.py --dir "$D" ask <<'EOF'
{"type": "decision", "summary": "Keep the feature switch?",
 "session": "worker-1", "pr": 12,
 "body": "## Background\nIt is on. <img src=x onerror=alert(1)>",
 "options": [{"label": "A", "text": "Keep it"},
             {"label": "B", "text": "Drop it"}],
 "recommended": "A", "recommended_why": "less churn"}
EOF
python3 overseer/ovsr.py --dir "$D" ask <<'EOF'
{"type": "veto", "summary": "Merging the relay change at 5pm",
 "session": "worker-2",
 "body": "## Background\nGoes ahead unless vetoed.",
 "expires": "2026-12-31T17:00:00Z"}
EOF
python3 overseer/ovsr.py --dir "$D" ask <<'EOF'
{"type": "command", "summary": "Say hello",
 "body": "## Background\nA test command.",
 "commands": [{"cmd": "echo hello", "expect": "hello",
               "why_human": "test"}]}
EOF
python3 overseer/ovsr.py --dir "$D" attention rm lgtm-wanted $PR "lgtm wanted"
python3 overseer/ovsr.py --dir "$D" inbox
python3 overseer/server.py --dir "$D" serve
```
The `ask`s print `I-1`, `I-2`, `I-3` (an `invalid JSON` line means that item wasn't created), and
`inbox` lists those three plus `A:rm:lgtm-wanted:<PR>  lgtm`. If the lgtm line says `notice`, the
`kind` was mistyped.

Open http://localhost:8787 through the tunnel (`gcloud compute ssh <vm> -- -L 8787:localhost:8787`), then check:

1. `/` redirects to the login page. A wrong password shows "Wrong password." The right one lands on the inbox.
2. Four items show in "Waiting on you" with red bands, newest first. The lgtm one is marked "auto". The status line shows the last tick (or "has not ticked yet") and "not woken by this server yet".
3. Expand two items at once. Both stay open.
4. Type in the decision's textarea, then from a terminal run `ovsr.py ask` for a fifth item. It appears with a yellow outline for about 10 s. The typed text and both expanded items are untouched.
5. The decision body shows `<img src=x onerror=alert(1)>` as literal text, with no alert.
6. Select option B. It shows as selected and nothing is sent. Click Send choice, with or without a note. The toast says sent, and the item mutes in place, then moves to Answered when collapsed. `python3 overseer/ovsr.py --dir "$D" replies` lists it under verified, with the text "Drop it".
7. Expand the command and click Run. "hello" streams into the output panel, the status shows "✓ exit 0, sent to the Overseer", and `ovsr.py replies` shows the run record (step, command, exit code, output tail). `replies` is the Overseer's mailbox: each record appears once, then is marked consumed, so a second call shows only newer replies. Afterwards, `ovsr.py --dir "$D" inbox I-3` still shows the run: step, command, result, and the last lines of output.
   In this scratch setup the server logs `wake: tmux failed: no tmux target` and the page shows the "not woken" banner: there is no `OVERSEER` file to inject into and no `inbox_tmux_target`. That is expected here.
8. Veto item: Ack and Veto each need two clicks, and the expiry counts down. Close an item with typed text (`ovsr.py close I-n done`): it stays, marked "closed by the Overseer", with the text intact and the buttons disabled; Dismiss removes it. Close one without text: it disappears.
9. lgtm item: the facts load, then the summary appears after a spinner. With warnings, Approve asks twice (only try this on a PR you really mean to approve). Refresh facts works.
10. Kill and restart the server with the page open. The page shows the logged-out banner, and typed text survives. After logging in again in a new tab, the first page recovers by itself within about 5 s.
11. Switch the OS between light and dark mode: both are readable, and the red band still reads as "waiting on you".
12. DevTools console: no CSP violations and no errors.
