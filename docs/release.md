# Cutting a macOS release (DMG + Sparkle auto-update)

End-to-end recipe for shipping a new version of the menu-bar `.app` so
existing installs upgrade themselves automatically.

## Prereqs (one-time setup)

1. **Download Sparkle**:
   ```bash
   make sparkle
   ```
   Drops `Sparkle.framework` and the signing tools into `vendor/`.

2. **Generate your EdDSA signing keypair**:
   ```bash
   make keys
   ```
   Sparkle 2 stores the private key in the macOS Keychain (account name
   `discogs_alert`); `make sign` and `make secrets` read it from there. The
   target writes only the **public key**, to
   `~/.discogs_alert_release/eddsa_pub.key`, which the build reads into the
   `.app`'s `Info.plist`. Nothing writes the private key to disk.

   Keep one copy of the private key outside this Mac: `make export-key`
   puts it on the clipboard for pasting into a password manager. Losing the
   Keychain entry, that copy and the GitHub secret means existing installs
   can never auto-update.

   `make keys` is idempotent: re-running it on a machine with an existing
   key for the `discogs_alert` account just re-extracts the public key.

3. **Set up GitHub Pages** for the appcast feed (one-time):
   - This repo already has Pages enabled on `main` / `docs/`. New
   forks need to do this once via GitHub settings (or
   `gh api repos/OWNER/REPO/pages -X POST --input -` with
   `{"source":{"branch":"main","path":"/docs"}}`).
   - The appcast at `docs/appcast.xml` ends up served at
     `https://<owner>.github.io/<repo>/appcast.xml`.
   - That URL is baked into the bundle's `Info.plist` as
     `SUFeedURL`. Override at build time with `DA_APPCAST_URL=…`.

4. **Create the `release` environment and push the signing keys** (one-time).
   The jobs that sign the DMG and push the Docker image run in a GitHub
   environment named `release`. Its secrets reach a job only when the run
   was started by a `v*` tag, so a workflow edited on a branch, or a manual
   run, cannot read them:
   ```bash
   echo '{"deployment_branch_policy":{"protected_branches":false,"custom_branch_policies":true}}' \
       | gh api -X PUT repos/OWNER/REPO/environments/release --input -
   gh api -X POST repos/OWNER/REPO/environments/release/deployment-branch-policies \
       -f name='v*' -f type=tag
   make secrets
   gh secret set DOCKERHUB_TOKEN --env release
   ```
   `make secrets` runs `gh secret set SPARKLE_PUBLIC_KEY` from the public-key
   file and `gh secret set SPARKLE_PRIVATE_KEY --env release` from a temporary
   export of the Keychain entry, which it deletes afterwards. The public key
   stays a repository secret, because the job that builds the app reads it.

   *Re-running `make secrets` overwrites the secrets in place, so you
   can do this again any time (e.g. after rotating keys).*

5. **Let the workflow open the appcast PR** (one-time). The last step of the
   macOS job opens a pull request with the repository's own Actions token,
   which GitHub only allows when the setting "Allow GitHub Actions to create
   and approve pull requests" is on (Settings → Actions → General → Workflow
   permissions), or:
   ```bash
   gh api -X PUT repos/OWNER/REPO/actions/permissions/workflow \
       -f default_workflow_permissions=read -F can_approve_pull_request_reviews=true
   ```

## Each release (automated)

The release workflow at `.github/workflows/release.yml` builds, signs,
publishes, and updates the appcast on every `vX.Y.Z` tag push. You only
need to bump the version, commit, tag, push:

```bash
# 1. Bump the version in pyproject.toml AND discogs_alert/__init__.py.
#    Both must match the tag, or the `release` workflow's sanity-check
#    fails fast.
uv version 0.1.1                   # bumps pyproject.toml and uv.lock
$EDITOR discogs_alert/__init__.py  # bump _FALLBACK_VERSION to match

# 2. Commit, tag, push.
git commit -am "Bump version to 0.1.1"
git tag v0.1.1
git push origin main --tags

# That's it. CI (on macos-latest) takes ~5min and:
#   - builds dist/discogs_alert-0.1.1.dmg
#   - signs it with the EdDSA key from secrets
#   - creates a GitHub Release v0.1.1, uploads the DMG
#   - publishes the wheel + sdist to PyPI (trusted publishing)
#   - pushes the Docker image to DockerHub (if `vars.DOCKERHUB_USERNAME` is set)
#   - opens a PR titled `Append vX.Y.Z to appcast` adding a new <item>
#     to docs/appcast.xml — branch protection blocks the bot from
#     pushing direct, so this is the only manual step: click Merge.
#
# You can watch progress with `gh run watch`.

# 3. (Optional) Verify the published artifacts:
gh release view v0.1.1                # confirm the DMG is attached
curl -fsSI "$(gh release view v0.1.1 --json assets --jq '.assets[0].url')"
```

Existing `.app` installs poll the appcast on launch + once a day,
download the new DMG in the background, verify the EdDSA signature, and
install the update when the app quits; the next launch runs the new
version. An app that has not quit for a week offers the install in a
window. "Check for updates…" in the menu runs the same check on demand.
The appcast PR has to be merged first — until then the
new `<item>` isn't served from Pages, so existing installs won't see
the new version. GitHub starts no workflow for a pull request that a
workflow opened with its own token, so the required checks on the appcast
PR stay missing until you close and reopen it
(`gh pr close <N> && gh pr reopen <N>`), which starts them.

## Dry run (no publishing)

A manual run of the same workflow builds and checks everything and publishes
nothing: no PyPI upload, no GitHub Release, no Docker push, no appcast PR. The
signed DMG is attached to the run as an artifact. Use it after changing the
workflow, before pushing a tag:

```bash
gh workflow run release.yml --ref main
gh run watch "$(gh run list --workflow=release.yml --limit 1 --json databaseId --jq '.[0].databaseId')" --exit-status
```

## Each release (manual fallback)

If the workflow is broken or you want to ship a hotfix from your own
machine, the `make` targets cover the same steps. Note the appcast
commit goes via a branch + PR (direct push to `main` is blocked by
branch protection):

```bash
make app                                                    # → "dist/discogs alert.app"
make dmg                                                    # → dist/discogs_alert-X.Y.Z.dmg
make sign                                                   # prints sparkle:edSignature="…" length="…"
gh release create vX.Y.Z dist/discogs_alert-X.Y.Z.dmg --generate-notes

# Appcast update goes via a PR (branch protection blocks direct push to main).
git checkout -b release/vX.Y.Z-appcast
python scripts/append_to_appcast.py \
    --version X.Y.Z \
    --signature 'sparkle:edSignature="…" length="…"' \
    --download-url "https://github.com/<owner>/<repo>/releases/download/vX.Y.Z/discogs_alert-X.Y.Z.dmg"
git commit -am "Append vX.Y.Z to appcast"
git push -u origin release/vX.Y.Z-appcast
gh pr create --base main --title "Append vX.Y.Z to appcast" --fill
# …then `gh pr merge <N> --squash --delete-branch` once CI is green.
```

## Sanity-checks

After a release:

- `curl -fsSL https://<owner>.github.io/<repo>/appcast.xml` returns the
  updated XML (Pages can take a minute to refresh).
- `curl -fsSLI <release URL>` returns 200; `Content-Length` matches the
  `length=` you put in the appcast.
- An old `.app` still in `/Applications` opens, sees the new version,
  and offers to upgrade. The "Update available" dialog is Sparkle's
  built-in UI — no work on our side.

## Things that go wrong

- **`pull request create failed: GraphQL: GitHub Actions is not permitted to
  create or approve pull requests`** as the last step of the macOS job — the
  setting from prereq 5 is off. Everything else is published and the branch
  `release/vX.Y.Z-appcast` is already pushed, so open the PR by hand and merge
  it, then turn the setting on for the next release:
  ```bash
  gh pr create --base main --head release/vX.Y.Z-appcast --title "Append vX.Y.Z to appcast" --fill
  ```
- **"discogs alert can't be opened because Apple cannot check it for
  malicious software"** on first launch — Gatekeeper, because the app is
  ad-hoc signed and not notarized (the project has no Apple Developer
  Program membership). Right-click → Open, once per install.
- **Sparkle says "Update is improperly signed"** — your Info.plist has
  a different `SUPublicEDKey` than the private key that signed the
  release. Re-build the `.app` against the correct public key, or
  re-sign the DMG with the matching private key.
- **The appcast loads but Sparkle says "You're already up to date"** even
  though it shouldn't — the new release's `sparkle:version` isn't higher
  than what's installed. Check the `<sparkle:version>` value in the
  appcast item.
- **Sparkle fails silently with no UI** — check the bundle has Sparkle.framework
  inside `Contents/Frameworks/` (`make app` should report
  "Sparkle bundled"). If it doesn't, run `make sparkle` first.
