# Tool approval model

`permissions.mode: ask` attaches a per-session approval service. Grants live in memory,
are isolated by chat session, expire, and disappear on restart or `/new`.

## Why backends ask differently

| Backend | Mechanism | Who decides a prompt is needed? |
|---|---|---|
| Claude native | Permission-prompt MCP tool | Claude |
| Claude pty | Terminal dialog relayed through a notification hook | Claude |
| Codex | Blocking `PreToolUse` hook | cotf classifier |

Under `codex exec`, the later event carrying Codex's own permission wording cannot be
answered by a human. Cotf must block earlier, before Codex has classified the call.
Consequently prompt volume across backends is not directly comparable.

## Classification is convenience, not confinement

Cotf keeps common inspection calls quiet and asks about higher-impact calls. Shell
control syntax receives exact-command scope rather than being guessed as one program.
This reduces prompt fatigue; it does not replace the sandbox, egress policy, or scoped
credentials.

## Grant scope

Grants bind the **exact call**: the subject is a digest of the complete tool
input (tool name plus every argument, content included), with a human-readable
prefix — bash, write path, fetch host, tool name — for the card and the log.
Approving one call therefore approves no other: not the same program with
different arguments, not the same path with different content, not a compound
command that differs only in whitespace or line breaks. The card shows the
digest prefix when its text is truncated, so what was approved can be matched
against the grant log. Grants are per-session, expire after `ttl_seconds`, and
die on restart or `/new`. Claude pty keys the exact rendered dialog (body,
options and answer keys, full digest) because the transcript does not contain
the pending tool call while the dialog is open; an identical prompt is the
only thing a pty grant reuses.

Two rate limits bound the asking itself: a per-session limit on distinct
subjects, and a global approval budget across sessions, so one noisy
conversation cannot spend the operator's attention for all of them. Past
either limit, requests deny without asking.

Under `sandbox.mode: jail`, claude pty degrades: the shared tmux socket is not
granted into the jail (it is a command channel to every hosted turn), so
claude-pty falls back to its script backend, unmirrored, and its dialog cannot
be read or answered. Use the native backend for approvals under jail. Codex
pty is unaffected in shape: the daemon creates the pane and the jail wraps the
argv inside it.

Operator-facing detail is flattened and bounded so tool-controlled input cannot draw a
fake verdict or hide the unshown half of a request.

## Failure behavior

Missing endpoints, malformed responses, timeouts, frontend errors, and unreadable pty
dialogs deny. A turn that used tools without reaching the attached gate is logged as an
unsupervised-turn error. Background jobs are the deliberate exception to the
whole mechanism: no approval service is attached, their turns run
`bypassPermissions`, and their egress/command/credential asks are refused
without asking rather than queued for a human.

`claude_mode: auto` delegates the decision to a model. It reduces human prompts but is
not an operator approval mechanism.
