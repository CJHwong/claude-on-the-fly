# Recover a parked Slack request

Run these commands as the operator on the machine running the updated Slack daemon. Protect the state directory as you would the turn journal. Never delegate the command or its state directory to a chat, tool shim or job.

1. Run `cotf recover list`. The archive includes historical entries. The command shows routing metadata and turn IDs without prompt text.
2. Read the original thread and check downstream receipts for completed actions. Choose one unanswered request. Run `cotf recover preview TURN_ID`. The live daemon reads the thread and returns a fingerprint for an eligible request.
3. Run `cotf recover run TURN_ID --confirm FINGERPRINT`. The daemon checks the source again and reserves that Slack message once. The original session, route and historical source go through normal interrupted-turn recovery. A historical request cannot grant fresh approval.
4. Check the original thread for delivery. A queued result confirms only admission. If interrupted, reconcile the claim against the thread and any external actions before handling remaining work manually.

The preview and run commands require a running daemon. Only the local operator submits turn IDs through the private state directory. Requests expire after 30 seconds and do not survive restart. No Slack credentials or prompt text are passed through the mailbox.

Review later activity, edits, files, forwarded events, incomplete history, blocked senders and changed sessions manually. Long discussions and split notices may require manual review. A busy chat must finish before recovery. Earlier attempts remain claimed even if delivery cannot be confirmed. A second interruption parks the turn again without an automatic retry.

Silent senders and previously suppressed turns require manual review. A generic notice without a link to the exact source also requires review.
