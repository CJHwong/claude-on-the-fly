# Manage network egress

Under sandboxing, model endpoints in the packaged allowlist work automatically.
Unknown public HTTPS hosts pause for approval; permanently blocked hosts are refused.

Pre-authorize a host only when repeated prompts are undesirable:

```yaml
egress:
  allow:
    - pypi.org
    - files.pythonhosted.org
```

Block a host without offering approval:

```yaml
egress:
  never_ask:
    - telemetry.example.com
```

Allowing a hostname does not permit it to resolve to a private or loopback address.
For a deliberately local development service, opt in separately:

```yaml
egress:
  private_allow:
    - host.docker.internal
```

Both normal lists and `private_allow` reload on the next CONNECT and are unioned with
packaged policy — union only, so you cannot subtract a packaged model host or a
metadata denial. Entries are hostnames or IP addresses, not URLs or wildcard
patterns, and matching is exact-host: `example.com` does not cover
`api.example.com`. Only port 443 tunnels unless `egress.allowed_ports` adds
more (it can only add; 443 cannot be removed), and a `private_allow` entry
waives the port gate for that host as well as the private-address refusal.
An IPv6 address is written bare in the list (`::1`) and bracketed in a URL
(`https://[::1]:8443`); a zone id such as `%eth0` is not accepted. Every hostname is
resolved and pinned before connection; private/loopback answers require the explicit
second list. Link-local addresses, the cloud metadata range included, stay refused even
when listed.

An entry that is not a hostname or an address is dropped with an error naming it, and
the rest of the list still applies. The exception is `never_ask`: a type error
there (not a list, a non-string entry) refuses to load under
`security.strict_config: enforce`, the default, rather than silently dropping
your own never-ask additions. A non-list `allow`/`private_allow` is ignored
with an error, and packaged policy remains active.

Tunnels are bounded even for allowed hosts: per-tunnel lifetime and bytes,
pre-approved tunnel lifetime, idle close, and per-session aggregate bytes and
concurrent tunnels (see the [`egress` reference](../reference/config-yaml.md#egress)).
`0`/`off`/`none` disables a named bound. You are asked before an unlisted name
is resolved; after approval the address is private-checked and pinned, and
policy is re-checked as the tunnel registers, so editing the lists or revoking
a grant cuts a tunnel that is still dialling. A job is never asked: a host
outside the allowlist is refused for it without a prompt, so pre-authorize
what scheduled work needs.

Approving or allowing a host permits an opaque TLS tunnel. The proxy learns the
destination, not the request body, so every allowed host is a possible data channel.
