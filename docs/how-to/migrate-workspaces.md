# Migrate old thread directories

Since this release a workspace is one directory per conversation: a Slack DM, group DM or channel, or a Telegram chat. Every thread or `/new` session in it runs there. Earlier releases gave each thread its own directory. Those directories still hold the thread's session files, and the daemon folds each one into its conversation's directory the first time that thread gets a message.

A thread that never gets another message never migrates on its own. This command folds all of them at once.

## 1. Stop the daemon

The command moves session files a running turn could be writing.

## 2. Back up the stores you are about to move

The backup holds verbatim transcripts and workspace files, so create it
owner-only. Set `umask 077` **before** `mkdir`/`cp` in the same shell — a
plain `cp -R` under a typical `022` umask leaves the copy group/world-readable
even where the originals were not, and fixing modes afterwards leaves a
window where they were exposed:

```bash
umask 077
STAMP=$(date +%Y%m%d)
mkdir -p ~/cotf-backup-$STAMP
cp -R ~/.claude-on-the-fly/workspaces ~/cotf-backup-$STAMP/
cp -R ~/.claude-on-the-fly/codex-sessions ~/cotf-backup-$STAMP/
cp -R ~/.claude/projects ~/cotf-backup-$STAMP/
ls -ld ~/cotf-backup-$STAMP   # expect drwx------
```

The same applies to any backup of the data dir (`.env`, the job-queue signing
key, claim and taint state): `umask 077` first, or encrypt the archive, and
never copy it to a shared location as-is. Add
`~/.claude-on-the-fly/codex-homes` — `sandbox.scope_sessions` is on by
default, so per-workspace codex homes exist unless you explicitly opted out.
Nothing is deleted by the migration and nothing is overwritten, so the backup
only matters if you roll the release back afterwards. Delete it when you are
satisfied; it is a second copy of every conversation.

## 3. Run the dry run

```bash
claude-slack --migrate-workspaces
claude-telegram --migrate-workspaces
```

Slack reads `SLACK_TOKEN` from `.env` in the data directory, or from the shell, because the old names hold display names and the new names need Slack ids. One line prints per directory:

```
dm-hoss-1786342813-662689 -> slack/dm/U01ABCDEF  sessions=1
old-channel-1786342813  SKIP: conversation 'old-channel' not on Slack
smoke  SKIP: not a thread directory
141 directories to move (139 sessions), 2 skipped
```

A skipped directory is left exactly where it is. A handle or channel Slack no longer knows is not guessed; if the thread ever gets a message, the daemon folds it then.

## 4. Apply

```bash
claude-slack --migrate-workspaces --apply
claude-telegram --migrate-workspaces --apply
```

Each session's claude transcript moves under the new directory's hash, each codex mapping is rewritten for the new path, and the thread's files move flat into the new directory: a name it already holds gets the thread key as a suffix, and the old `outbox/.sent/` archives merge into the new directory's. A `.codex_sessions/` store from a build before `codex-sessions/` becomes mappings for the new directory, so those threads resume again. The old directory is removed once empty.

## 5. Start the daemon and check one thread

Post in one migrated thread. The reply should show it remembers the conversation. Delete the backup when you are satisfied — it holds verbatim transcripts, so do not leave it sitting in your home directory.
