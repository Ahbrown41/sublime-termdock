# Builds the termdockd sidecar into bin/, where the plugin looks for it.
GO      ?= go
VERSION ?= 0.1.0-dev
LDFLAGS := -s -w -X main.version=$(VERSION)
TARGETS := linux-amd64 linux-arm64 darwin-amd64 darwin-arm64 windows-amd64 windows-arm64

.PHONY: build dist package release test keymaps agents

build:
	cd sidecar && $(GO) build -trimpath -ldflags "$(LDFLAGS)" -o ../bin/termdockd$(shell $(GO) env GOEXE) .

dist:
	@for t in $(TARGETS); do \
		os=$${t%-*}; arch=$${t#*-}; ext=; [ $$os = windows ] && ext=.exe; \
		echo "bin/termdockd-$$t$$ext"; \
		(cd sidecar && GOOS=$$os GOARCH=$$arch CGO_ENABLED=0 $(GO) build -trimpath -ldflags "$(LDFLAGS)" -o ../bin/termdockd-$$t$$ext .) || exit 1; \
	done

# One TermDock-<platform>.sublime-package per OS/arch in dist/, for releases.
package: dist
	python3 tools/package.py

# Publish a release from this machine (needs the GitHub CLI, logged in):
#   make release VERSION=0.2.0
# Tests, builds the packages, then creates tag v$(VERSION) on GitHub with the
# packages attached. Same result as pushing the tag and letting the Release
# workflow do it (that workflow skips releases that already exist).
release:
	@case "$(VERSION)" in *-dev|"") echo "usage: make release VERSION=x.y.z"; exit 1;; esac
	@command -v gh >/dev/null || { echo "release: the GitHub CLI (gh) is not installed"; exit 1; }
	@gh api user --silent >/dev/null 2>&1 || { echo "release: run 'gh auth login' first"; exit 1; }
	@test -z "$$(git status --porcelain)" || { echo "release: commit or stash your changes first"; exit 1; }
	@git fetch --quiet origin
	@test "$$(git rev-parse HEAD)" = "$$(git rev-parse @{u} 2>/dev/null)" || { echo "release: push this branch first (HEAD must match its upstream)"; exit 1; }
	@! gh release view "v$(VERSION)" >/dev/null 2>&1 || { echo "release: v$(VERSION) already exists"; exit 1; }
	rm -rf dist
	$(MAKE) build test
	$(MAKE) package VERSION=$(VERSION)
	gh release create "v$(VERSION)" dist/*.sublime-package --target "$$(git rev-parse HEAD)" --title "v$(VERSION)" --generate-notes
	git fetch --quiet --tags origin

test:
	cd sidecar && $(GO) vet ./... && $(GO) test -race ./...
	python3 -m unittest discover -s tests -v

keymaps:
	python3 tools/gen_keymaps.py

# Turn on the Copilot CLI settings (notifications, bell) that TermDock listens for.
agents:
	python3 tools/setup_agents.py
