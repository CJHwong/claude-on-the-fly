# Recover a parked Slack request

Run these commands as the operator on the machine running the updated Slack daemon. Protect the state directory as you would the turn journal. Never delegate the command or its state directory to a chat, tool shim or job.

Warning: only the jail keeps the agent away from the state directory. If `sandbox.mode` is `off` or `env`, nothing enforces "operator only": an agent can write a request, read the fingerprint and run any eligible parked turn, from any chat. The fingerprint is a check against a changed thread, not a password.

1. Run `cotf recover list`. The archive includes historical entries. The command shows routing metadata and turn IDs without prompt text. `"claimed": true` marks an entry that a recovery already reserved.
2. Read the original thread and check downstream receipts for completed actions. Choose one unanswered request. Run `cotf recover preview TURN_ID`. The live daemon reads the thread and returns a fingerprint for an eligible request.
3. Run `cotf recover run TURN_ID --confirm FINGERPRINT`. The daemon checks the source again and reserves that Slack message once. The original session, route and historical source go through normal interrupted-turn recovery. The agent is told the request is historical; see the last paragraph.
4. Check the original thread for delivery. A queued result confirms only admission. If interrupted, reconcile the claim against the thread and any external actions before handling remaining work manually.

The preview and run commands require a running daemon. The private state directory is the only way to submit a turn ID; see the warning above. Requests expire after 30 seconds and do not survive restart. No Slack credentials or prompt text are passed through the mailbox.

Review later activity, edits, files, forwarded events, incomplete history, blocked senders and changed sessions manually. Long discussions and split notices may require manual review. A busy chat must finish before recovery. Earlier attempts remain claimed even if delivery cannot be confirmed. A second interruption parks the turn again without an automatic retry.

Silent senders and previously suppressed turns require manual review. A generic notice without a link to the exact source also requires review. Once the daemon posts the linked notice, that includes every older notice that quoted the request text: recovery cannot match that form, and the thread reports later activity.

The recovered turn carries a note that it is a historical request. That note is an instruction to the agent. It does not block or grant any approval.
