<!--
  Project:   dfe-engine
  File:      docs/data-plane/windows-hosts.md
  Purpose:   The ingest credential that signs Windows hosts in, and the listeners it needs
  License:   BUSL-1.1
  Copyright: (c) 2026 HYPERI PTY LIMITED
-->

# Windows hosts

dfe-receiver can take Windows Event Forwarding, and a Windows host presents no token. An ingest credential with a `wec` block is a row of the hosts it signs in, by Kerberos or by a certificate from one of the site's CAs. It binds the org that owns it alone, as that org's first tenant id, and has no `listeners` and nothing to rotate.

```json
{
  "wec": {
    "kerberos": {
      "realm": "CORP.ACME.EXAMPLE",
      "account": "svc-dfe-wec",
      "passwords_secret": "vault:secret/wec:passwords"
    },
    "names": ["*.corp.acme.example"]
  }
}
```

- `passwords_secret` is a reference the receiver resolves. A literal password is rejected, and the answer does not repeat it.
- With certificates, `ca_files` takes the place of `kerberos`: paths of PEM files in the receiver's container. A file in dfe-receiver's `wec` file set is `/etc/dfe-receiver-wec/<name>`, on Compose too, where the engine writes the path it renders the file at into the config.
- `names` lists the hosts it takes and `denied` the ones it rejects all the same. A row whose hosts the receiver could not tell from another's is rejected with 409 `wec_hosts_taken`, which names the other and its org.

## The listeners

`wec.enabled` is on while such a credential exists and a server certificate is named. Each sign-in method in use has a listener of its own: Kerberos on `DFE_ENGINE_INGEST_WEC_KERBEROS_PORT` (5986) and certificates on `DFE_ENGINE_INGEST_WEC_CERTIFICATE_PORT` (5987). Both present the server certificate at `DFE_ENGINE_INGEST_WEC_CERT_FILE` and `DFE_ENGINE_INGEST_WEC_KEY_FILE`, paths in the receiver's container. Until both are set, a write answers 409 `wec_certificate_unset`. The engine knows they are named, never that the files are there or valid.

Both listeners allow TLS 1.2 for Windows 10 and Server 2019 and older, written out as the `older-windows` exception in the compiled config. The certificate listener adds `signatures: public_pki`.

## Who may write one

Every write of a credential with `wec` takes `org:ingest_credentials:write` at system scope, because it names files, a secret and a realm or CA that no org admin controls. An org's admin reads its own. Deleting the last one of a method closes its port. A write takes effect once dfe-receiver has restarted, which it does on its own on Kubernetes. The answer's `restart_required` names the setting that moved.

Disabling an org leaves its row in the receiver's config with no binding, so its hosts get a 403 and keep their events.

## Each host's place in its logs

On a bus the engine creates `dfe_receiver_wec_bookmarks`, the compacted topic that holds each host's place in its logs, before it stores a credential and again at startup. Nothing deletes it. Where `DFE_ENGINE_KAFKA_ENSURE_TOPICS` is false, create it by hand with `cleanup.policy=compact`.

The engine writes `wec.bookmarks.store`: `kafka` on a bus, else `file`, or what `DFE_ENGINE_INGEST_WEC_STORE` names. It fills `wec.bookmarks.deployment` in from its Kubernetes namespace, which keeps two deployments on one cluster apart. A chart's `configOverrides` wins over both, as over every key the engine writes.
