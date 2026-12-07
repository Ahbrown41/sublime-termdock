# Releasing

Users install TermDock through Package Control with the sidecar already
built: each GitHub release carries one package per platform, and Package
Control downloads the one for the user's OS and CPU.

## Cut a release

1. Bump `version` in `sidecar/main.go` if you want the dev default to move on
   (release builds stamp the tag's version in either way).
2. Tag and push:

   ```bash
   git tag v0.2.0 && git push origin v0.2.0
   ```

3. The `Release` workflow (`.github/workflows/release.yml`) runs the tests,
   cross-compiles the sidecar, and attaches six assets to a GitHub release:

   ```
   TermDock-osx-x64.sublime-package      TermDock-osx-arm64.sublime-package
   TermDock-linux-x64.sublime-package    TermDock-linux-arm64.sublime-package
   TermDock-windows-x64.sublime-package  TermDock-windows-arm64.sublime-package
   ```

   Package Control notices the new tag on its next crawl (usually within an
   hour or two) and updates installed copies.

To build the same packages locally: `make package VERSION=0.2.0` (output in
`dist/`).

## Release from your machine instead

```bash
make release VERSION=0.2.0
```

Needs the GitHub CLI, logged in (`gh auth login`). It checks that your tree is
clean, that the branch is pushed, and that the release doesn't already exist.
Then it runs the tests, builds the packages and creates `v0.2.0` on GitHub
with the packages attached (`gh release create` makes the tag too). The
Release workflow still starts for the new tag, but sees the release exists and
stops.

## What is in a package

`tools/package.py` zips everything git tracks except the Go sources, tests and
tooling, plus that platform's `bin/termdockd-<os>-<arch>` marked executable.
`.no-sublime-package` makes Package Control unpack it into `Packages/TermDock`
so the binary can run. The plugin also re-adds the exec bit if it was lost, and
if the package is ever left zipped it copies the binary to Sublime's cache
directory and runs it from there.

`.python-version` must stay in the package: it selects the Python 3.8 plugin
host.

## Installing before it is in the channel

`repository.json` in the repo root is a Package Control repository file with
the same release entry as below. Users add
`https://raw.githubusercontent.com/Ahbrown41/sublime-termdock/main/repository.json`
(**Package Control: Add Repository**). Adding the plain GitHub URL instead
installs the source archive of the tag, which has no sidecar.

## Registering with Package Control (once)

Open a pull request against
[`package_control_channel`](https://github.com/wbond/package_control_channel)
adding this entry to `repository/t.json` (keep the file sorted by name):

```json
{
	"name": "TermDock",
	"details": "https://github.com/Ahbrown41/sublime-termdock",
	"labels": ["terminal", "terminal emulator", "ai"],
	"releases": [
		{
			"sublime_text": ">=4107",
			"platforms": [
				"osx-x64", "osx-arm64",
				"linux-x64", "linux-arm64",
				"windows-x64", "windows-arm64"
			],
			"python_versions": ["3.8"],
			"asset": "TermDock-${platform}.sublime-package",
			"tags": true
		}
	]
}
```

There must be at least one tagged release with assets before the PR is
reviewed. The channel's CI checks the entry against the latest release.

## macOS and Windows warnings

The binaries are not code-signed. Package Control downloads them without the
quarantine flag, so macOS Gatekeeper does not block them, and Go already gives
Apple Silicon binaries the ad-hoc signature they need to run. Some Windows
antivirus tools are wary of unsigned executables. If users report that, look
into signing the Windows builds in the release workflow.
