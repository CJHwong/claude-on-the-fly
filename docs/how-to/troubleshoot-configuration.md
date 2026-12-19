# Troubleshoot configuration

## An edit has no effect

Check the setting lifecycle in the [settings reference](../reference/settings.md).
Restart the affected daemon for startup settings. Worker edits require restarting the
jobs daemon; a chat restart alone is insufficient.

Legacy environment variables win over YAML. Search the daemon environment and startup
log for a warning naming the old variable.

## A key is ignored

Run doctor. Under `security.strict_config: enforce` (the default), an unknown
top-level section or an unknown nested key inside a security section refuses
to load at startup, with the key named — it is not silently ignored. Unknown
nested keys in non-security sections are only logged. Compare the spelling
with the [`config.yaml` reference](../reference/config-yaml.md).

## Sandbox mode breaks model access

Confirm the backend uses an authentication method the credential broker supports and
that the keychain item exists. `env` and `jail` remove token-like environment variables;
without a broker endpoint there is no replacement credential path.

## A brokered command is missing

The executable must be on the daemon's PATH at startup, and the tool must be under
`commands.tools`. An edit applies from the next turn. If it does not, the daemon
log says why the fresh broker set could not be built.

## Approval prompts do not arrive

Claude pty needs tmux. Confirm `permissions.mode: ask`; the next turn reads it, with no
restart. Under a `*` sender allowlist, `slack.approvers` must name who may answer. Then
check that the spawned session receives an approval endpoint.

## The live view shows a transcript instead of the live terminal

The dashboard mirrors the agent's own terminal when the run is hosted in a tmux pane, and
falls back to tailing the session transcript when it is not. Install tmux if it is
missing. Native `claude -p` is never hosted, so it always shows the tail. A run whose
`COTF_DATA_DIR` is very deep is not hosted either: the daemon log names the socket length
it would have needed.

## A malformed section changed behavior

That depends on the section. A malformed *security* section (or field, or the
whole file) refuses to load under `security.strict_config: enforce`, the
default: the daemon stops and names the problem rather than running weaker.
Only non-security sections — or anything under `security.strict_config: warn`,
the migration opt-out — log an error and fall back to packaged or code
defaults for that section. Fix the first configuration error in the log;
later symptoms may only reflect the fallback. Do not leave `warn` in place
after the migration: it is the posture that let a typo switch approvals off.
