This is a Blood package (`package.blood` + `.blood` files).
Run `blood guide` for syntax/laws, `blood guide std` for typed stdlib signatures, and `blood guide list` for all topics.
Run `blood check` and `blood test` after edits (both auto-sync disk).

For each release, match `deploy/kooler/Chart.yaml` version and appVersion,
`package.blood` version, and the CLI version. Run `make chart-test` and
package the chart. Push an annotated `v<chart version>` tag to GitHub on the
tested release commit and verify it resolves to that commit on `origin`.
The tag publishes `ghcr.io/kool-dev/kooler:<chart version>` through GitHub
Actions. Verify anonymous image pulls and `helm pull kooler/kooler --version <chart version>`
using the public repository at `https://kool-dev.github.io/kooler/`.
Never move a published tag; bump the version for subsequent releases.
