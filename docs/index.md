# Documentation

Choose the kind of help you need.

## Learn by doing

[Build a safe Slack installation](tutorials/first-safe-deployment.md) starts from an
empty configuration and ends with a sandboxed agent whose tool calls require approval.

## Complete a task

- Set up [Slack](how-to/slack.md), [Telegram](how-to/telegram.md), or
  [scheduled work](how-to/cron.md), with [cron recipes](how-to/cron-recipes.md).
- [Enable sandboxing](how-to/enable-sandboxing.md).
- [Preview, verify and pause a sandbox rollout](how-to/sandbox-rollout.md).
- [Check what a jail would break](how-to/audit-before-jailing.md).
- [Enable tool approvals](how-to/enable-tool-approvals.md).
- [Allow network access](how-to/manage-egress.md).
- [Broker a credentialed CLI](how-to/broker-a-command.md).
- Operate [policy, taint and claims](explanation/security-model.md#operating-policy-taint-and-claims) (`cotf-taint`, `cotf-claims`).
- [Configure background workers](how-to/configure-workers.md).
- [Select accounts by channel or user](how-to/select-accounts.md).
- [Upgrade safely](how-to/upgrade-safely.md).
- [Migrate old thread directories](how-to/migrate-workspaces.md).
- [Review skill proposals from past sessions](how-to/reflect-on-skills.md).
- [Recover a wedged daemon](how-to/recover-a-wedged-daemon.md).
- [Recover a parked Slack request](how-to/recover-slack.md).
- [Troubleshoot configuration](how-to/troubleshoot-configuration.md).

## Look something up

- [Configuration files and reload behavior](reference/settings.md)
- [`config.yaml` schema](reference/config-yaml.md)
- [Environment variables and credentials](reference/environment.md)
- [`cron.yaml` schema](reference/cron-yaml.md)
- [Persona](reference/persona.md) and [response footer](reference/footer.md)

## Understand the design

- [Configuration model](explanation/configuration.md)
- [Security model](explanation/security-model.md)
- [Tool approval model](explanation/tool-approvals.md)
- [Background work](explanation/background-work.md)

Implementation notes for contributors remain under [`docs/agent/`](agent/).
