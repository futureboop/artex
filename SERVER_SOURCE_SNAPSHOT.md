# Server source snapshot (2026-12-18)

The running ARTEX application binary reports Git revision
`0b0630af627d251b1294b646d4c3a7c0198d7092` with `vcs.modified=false`.
That revision is already included in this repository's `main` branch. The
application startup script and CVE intelligence MCP script in the image were
also verified against that revision; the MCP script differs only in line
endings.

This snapshot adds the source of the DNS bridge and the gateway code currently
installed on the server, along with its tests, build recipe, and dependency
manifest. It contains no server runtime configuration, credentials, task data,
task templates, database files, or generated binaries. The deployment-specific
Compose and resolver files are intentionally excluded.

This branch is a source backup. A deployment still needs its own private
configuration and an integration review of the deployment manifests.

For an x86-64 Linux gateway image, build the DNS binary with:

```sh
CGO_ENABLED=0 GOOS=linux GOARCH=amd64 go build -o egress/artex-dnsbridge-bin ./cmd/artex-dnsbridge
```
