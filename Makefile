# Build / package recipes for the macOS menu-bar app, "discogs alert".
#
# The Python project itself uses uv (see pyproject.toml, uv.lock). This Makefile
# is for the Mac-specific build pipeline that turns the Python package
# into a draggable .dmg.
#
# Quick start:
#     make sparkle  # one-time: download Sparkle.framework
#     make keys     # one-time: generate EdDSA keypair for update signing
#     make app      # build "dist/discogs alert.app"
#     make dmg      # build dist/discogs_alert-X.Y.Z.dmg (the user-facing artifact)
#     make sign     # sign $(DMG) with the private EdDSA key
#     make appcast  # append a release entry to docs/appcast.xml
#     make icons    # render the app icon and the menu-bar icon from macos/*.svg
#     make clean    # nuke build/ and dist/
#
# See docs/release.md for the end-to-end release recipe.

PYTHON ?= python3
# Read the version directly from pyproject.toml so we don't have to import
# the package (which would fail before `pip install -e .`).
VERSION := $(shell grep '^version' pyproject.toml | head -1 | sed -E 's/.*"([^"]+)".*/\1/')
# The bundle name holds a space, so every recipe quotes $(APP).
APP := dist/discogs alert.app
DMG := dist/discogs_alert-$(VERSION).dmg

# Use a clean throwaway venv for the app build so py2app's module-graph
# doesn't pick up unrelated junk from the outer environment (e.g. data-
# science packages with Linux .so files that crash macholib). This venv
# lives in `.build-venv/` and only ever holds the build deps.
BUILD_VENV := .build-venv
BUILD_PY := $(BUILD_VENV)/bin/python

# Sparkle.framework download. Pinned to a release and its SHA-256; change both to
# upgrade. GitHub lists the hash on the release page as the asset's digest.
SPARKLE_VERSION := 2.10.1
SPARKLE_SHA256 := 1a856d2a9edb8e628de88121d7be04cf0e2167f8641650b78fca00b14244cf27
SPARKLE_TARBALL_URL := https://github.com/sparkle-project/Sparkle/releases/download/$(SPARKLE_VERSION)/Sparkle-$(SPARKLE_VERSION).tar.xz
VENDOR := vendor
SPARKLE_FRAMEWORK := $(VENDOR)/Sparkle.framework

# Sparkle 2 keys live in the macOS Keychain; we use a per-project account
# name so they don't collide with any existing keys.
SPARKLE_ACCOUNT := discogs_alert

# The public key file is what the build reads via DA_SPARKLE_PUBLIC_KEY
# into Info.plist. The private key stays in the macOS Keychain; nothing
# here writes it to disk except `make secrets`, which exports it to a
# temporary directory for `gh secret set` and deletes it afterwards.
RELEASE_DIR := $(HOME)/.discogs_alert_release
PUB_KEY := $(RELEASE_DIR)/eddsa_pub.key

.PHONY: all app dmg icons sparkle keys export-key sign appcast secrets clean clean-build clean-venv clean-vendor

all: dmg

$(BUILD_VENV):
	uv venv --python-preference only-system --python $(PYTHON) $(BUILD_VENV)
	UV_PROJECT_ENVIRONMENT=$(BUILD_VENV) uv sync --locked --no-dev --extra menubar --group app

# Build the standalone .app bundle. Full build (not alias) so the
# resulting bundle is portable to any Mac without a Python install.
# Bundles `vendor/Sparkle.framework` if present (auto-update enabled).
app: $(BUILD_VENV) clean-build
	@if [ -f $(PUB_KEY) ]; then \
		export DA_SPARKLE_PUBLIC_KEY="$$(cat $(PUB_KEY))"; \
	fi; \
	$(BUILD_PY) setup_app.py py2app
	@echo
	@echo '✅ Built "$(APP)"'
	@if [ -d $(SPARKLE_FRAMEWORK) ]; then \
		echo "   Sparkle.framework bundled — auto-update enabled."; \
	else \
		echo "   ⚠️  Sparkle.framework NOT bundled. Run 'make sparkle' if you want auto-update."; \
	fi
	@echo '   Test by opening directly: open "$(APP)"'

# ---- Sparkle auto-update ---------------------------------------------------
#
# These targets are only needed when building a release. End users never
# run `make sparkle` / `make keys` / `make sign` etc.; that's the maintainer's
# job. See docs/release.md.

# Download Sparkle.framework into vendor/. Run once; the framework is
# gitignored.
sparkle: $(SPARKLE_FRAMEWORK)

$(SPARKLE_FRAMEWORK):
	@mkdir -p $(VENDOR)
	@echo "Downloading Sparkle $(SPARKLE_VERSION)…"
	@curl -fsSL $(SPARKLE_TARBALL_URL) -o $(VENDOR)/sparkle.tar.xz
	@echo "$(SPARKLE_SHA256)  $(VENDOR)/sparkle.tar.xz" | shasum -a 256 -c -
	@tar -xJf $(VENDOR)/sparkle.tar.xz -C $(VENDOR)
	@rm $(VENDOR)/sparkle.tar.xz
	@# The tarball drops Sparkle.framework + bin/ into vendor/ alongside
	@# whatever was already there.
	@if [ ! -d $(SPARKLE_FRAMEWORK) ]; then \
		echo "❌ Sparkle.framework not where we expected after extract"; \
		exit 1; \
	fi
	@echo "✅ $(SPARKLE_FRAMEWORK) ready"
	@echo "   Sparkle binaries (generate_keys, sign_update) at $(VENDOR)/bin/"

# Generate the EdDSA keypair used to sign updates.
#
# Sparkle 2's `generate_keys` stores the *private* key in the macOS
# Keychain under an account name (we use `discogs_alert`). What we add:
# parse the public key out of the tool's stdout and save it to a file
# the build can read.
#
# Idempotent: re-running just re-extracts the public key from the
# existing keychain entry.
keys: $(SPARKLE_FRAMEWORK)
	@mkdir -p $(RELEASE_DIR)
	@chmod 700 $(RELEASE_DIR)
	@# Run generate_keys; if a key for our account doesn't exist this
	@# creates one, otherwise it re-prints the existing public key.
	@$(VENDOR)/bin/generate_keys --account $(SPARKLE_ACCOUNT) 2>&1 \
		| awk '/<string>/{ gsub(/^[[:space:]]*<string>|<\/string>.*$$/, ""); print; exit }' \
		> $(PUB_KEY)
	@chmod 600 $(PUB_KEY)
	@echo
	@echo "✅ EdDSA keypair ready (Sparkle account '$(SPARKLE_ACCOUNT)')."
	@echo "   Public key  → $(PUB_KEY)  (baked into the next 'make app')"
	@echo "   Private key → macOS Keychain (account=$(SPARKLE_ACCOUNT))"
	@echo "   Keep one copy outside this Mac: 'make export-key' puts it on the clipboard for your password manager."

# Copy the private key to the clipboard so it can be pasted into a password
# manager. The clipboard is cleared again after 60 seconds.
export-key: $(SPARKLE_FRAMEWORK)
	@tmp="$$(mktemp)"; \
	$(VENDOR)/bin/generate_keys --account $(SPARKLE_ACCOUNT) -x "$$tmp" >/dev/null; \
	pbcopy < "$$tmp"; rm -P "$$tmp"
	@echo "Private key copied to the clipboard. Paste it into your password manager now; the clipboard clears in 60s."
	@(sleep 60; pbcopy </dev/null) &

# Sign the most recently built DMG with the keychain-stored private key.
# Prints the `sparkle:edSignature="…" length="…"` line you paste into
# appcast.xml.
sign: $(DMG) $(PUB_KEY)
	@echo "Signing $(DMG)…"
	@$(VENDOR)/bin/sign_update --account $(SPARKLE_ACCOUNT) $(DMG)

# Wrap the .app in a draggable DMG. Uses macOS-native hdiutil; no
# extra deps. The DMG ends up tagged with the package version so
# you can ship multiple side-by-side during testing.
dmg: app
	@rm -f $(DMG)
	@mkdir -p dist/dmg-staging
	@cp -R "$(APP)" dist/dmg-staging/
	@ln -sf /Applications dist/dmg-staging/Applications
	hdiutil create -volname "discogs alert" \
	    -srcfolder dist/dmg-staging \
	    -ov -format UDZO $(DMG)
	@rm -rf dist/dmg-staging
	@echo
	@echo "✅ Built $(DMG)"
	@echo "   Open with: open $(DMG)"
	@echo "   Or attach with: hdiutil attach $(DMG)"

# clean-build wipes only the build artefacts; users probably don't
# want `make clean` to nuke their local virtualenv etc.
clean-build:
	rm -rf build "$(APP)" dist/dmg-staging

clean: clean-build
	rm -f dist/*.dmg

clean-venv:
	rm -rf $(BUILD_VENV)

clean-vendor:
	rm -rf $(VENDOR)

# ---- Icons -----------------------------------------------------------------
#
# The app icon and the menu-bar icon are drawn in macos/AppIcon.svg and
# macos/MenuBarIcon.svg. This target renders the two files the app uses. Both are
# committed, so `make app` needs neither tool. Run it after editing an SVG. It needs
# `rsvg-convert` (`brew install librsvg`) and `iconutil`, which ships with macOS.
ICONSET := build/AppIcon.iconset

icons:
	@rm -rf $(ICONSET) && mkdir -p $(ICONSET)
	@for size in 16 32 128 256 512; do \
		rsvg-convert -w $$size -h $$size macos/AppIcon.svg -o $(ICONSET)/icon_$${size}x$${size}.png; \
		rsvg-convert -w $$((size * 2)) -h $$((size * 2)) macos/AppIcon.svg -o $(ICONSET)/icon_$${size}x$${size}@2x.png; \
	done
	iconutil -c icns $(ICONSET) -o macos/AppIcon.icns
	rsvg-convert -f pdf macos/MenuBarIcon.svg -o discogs_alert/resources/MenuBarIcon.pdf
	@rm -rf $(ICONSET)

# ---- CI release secrets ----------------------------------------------------
#
# Push the Sparkle EdDSA keys into GitHub Actions secrets so the
# tag-triggered release workflow can build + sign on a macOS runner.
# Only the maintainer ever runs this; it just calls `gh secret set` for
# each key. Idempotent — re-running overwrites the secret in place.
secrets: $(PUB_KEY) $(SPARKLE_FRAMEWORK)
	@echo "Pushing Sparkle keys to GitHub repo secrets…"
	@gh secret set SPARKLE_PUBLIC_KEY < $(PUB_KEY)
	@# `generate_keys -x` refuses to write to a file that exists, so export into a new
	@# private directory. Any failure stops before `gh secret set`; the export is always deleted.
	@dir="$$(mktemp -d)"; \
	$(VENDOR)/bin/generate_keys --account $(SPARKLE_ACCOUNT) -x "$$dir/key" >/dev/null \
	    && test -s "$$dir/key" \
	    && gh secret set SPARKLE_PRIVATE_KEY --env release < "$$dir/key"; \
	status=$$?; rm -Pf "$$dir/key"; rmdir "$$dir"; exit $$status
	@echo
	@echo "✅ Secrets installed:"
	@echo "   SPARKLE_PUBLIC_KEY"
	@echo "   SPARKLE_PRIVATE_KEY (environment: release)"
	@echo
	@echo "Next: 'git tag vX.Y.Z && git push --tags' to trigger an automated release."
