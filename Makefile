# Builds the termdockd sidecar into bin/, where the plugin looks for it.
GO      ?= go
VERSION ?= 0.1.0-dev
LDFLAGS := -s -w -X main.version=$(VERSION)
TARGETS := linux-amd64 linux-arm64 darwin-amd64 darwin-arm64 windows-amd64 windows-arm64

.PHONY: build dist package test keymaps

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

test:
	cd sidecar && $(GO) vet ./... && $(GO) test -race ./...
	python3 -m unittest discover -s tests -v

keymaps:
	python3 tools/gen_keymaps.py
