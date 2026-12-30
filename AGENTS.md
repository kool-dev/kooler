This is a Blood package (`package.blood` + `.blood` files).
Run `blood guide` for syntax/laws, `blood guide std` for typed stdlib signatures, and `blood guide list` for all topics.
Run `blood check` and `blood test` after edits (both auto-sync disk).

## Source layout

Blood and C sources live in `src/`, grouped by area; see
`website/guides/development.md#source-layout`. Every folder shares
`namespace kooler`, so moving a file needs no code change. Keep unit tests
beside the code as `*_tests.blood`. C goes in `src/native/`, listed by its
path from the repository root in `package.blood`.

## Security checks

Run `make native-test` after changing C code and `make security-scan` after
`make image`. Pin GitHub Actions to a commit SHA and tool images to a digest.
This repository is public: report suspected vulnerabilities privately, never
in an issue, pull request or commit message.

## Documentation

Update docs in the same change as each user-visible feature, default,
limit or recovery procedure. Keep `README.md` focused on first use and
link to the relevant guide. Use the humanizer skill for product prose.

- Edit `website/guides/` and register new pages in `website/docmd.config.js`.
  Update `architecture.md` when storage, replication or failure behavior changes.
- Edit `COMPATIBILITY.md` for S3 behavior, `OPERATIONS.md` for runbooks and
  `deploy/kooler/README.md` for Kubernetes. The site imports these files.
  Record verified milestones and test evidence in `ROADMAP.md`.
- Label unreleased behavior `main`. At release, refresh examples and version
  notes against the published image and chart. Test changed commands.
- Run `npm ci --prefix website --ignore-scripts` and `npm --prefix website run build`.
  After publishing, verify the changed pages and Helm index at the public URL below.

## Releases

For each release, match `deploy/kooler/Chart.yaml` version and appVersion,
`package.blood` version, and the CLI version. Run `make chart-test` and
package the chart. Push an annotated `v<chart version>` tag to GitHub on the
tested release commit and verify it resolves to that commit on `origin`.
The tag publishes `ghcr.io/kool-dev/kooler:<chart version>` through GitHub
Actions. Verify anonymous image pulls and `helm pull kooler/kooler --version <chart version>`
using the public repository at `https://kool-dev.github.io/kooler/`.
Never move a published tag; bump the version for subsequent releases.
