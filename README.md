# opencode on FreeBSD

Build scripts and patches to produce a **self-contained [opencode](https://github.com/anomalyco/opencode)
executable for FreeBSD**, built from the upstream sources of a given release.
The result is a single self-contained binary with the Rune Web UI (wasm32
archive), the OpenTUI terminal renderer, the fff fuzzy file finder and the PTY
daemon all embedded — the same artifact shape as the official Linux/macOS
builds.

The FreeBSD ports tree carries opencode (misc/opencode) but lags behind
upstream, and opencode itself publishes no FreeBSD binaries. This repo is the
gap filler: it builds any pinned release on a FreeBSD machine with the tools
listed below, and its `files/` are kept in FreeBSD port style so they can be
fed back into the port.

Current pins: **opencode v2.6.3**, OpenTUI 0.9.18, fff 0.10.5,
opencode-pty 0.6.1, Ghostty `ab0b9da9e88f`.

## Quick start

```sh
sh build.sh
./stage/opencode --version
```

Requirements:

| tool | version | notes |
|------|---------|-------|
| FreeBSD | 14+ | tested on 15.1-RELEASE amd64 |
| git | any | |
| bun | >= 1.4.4 | the official upstream binary works; `bun:ffi` is functional |
| zig | 0.16.0, 0.17.0, 0.17.1 | system 0.16 (`pkg install zig`) builds the Ghostty sources. OpenTUI 0.9.x asks for zig 0.17.1 in its `build.zig.zon`: build.sh uses `$ZIG17` if set, else `~/.local/apps/zig/0.17.1/zig`, else downloads the official FreeBSD build into `tools/`. Rune's terminal wasm build wants Zig 0.17.x; build-rune-web.py picks `~/.local/apps/zig/0.17.0/zig` when present, else set `$ZIG` to a 0.17.x build |
| rust + cargo | **1.99.1** (rustup) | upstream `packages/desktop/rust-toolchain.toml` pins 1.99.1 for the Rune Web workspace (Cargo 1.99 is required for workspace-member `default-features = false`); `packages/process-daemon/rust-toolchain.toml` pins 1.90.0 and rustup fetches it for opencode-pty. Install with `rustup toolchain install 1.99.1 --target wasm32-unknown-unknown --component rustfmt --component clippy` |
| wasm-bindgen-cli | 0.2.129 | must match `packages/desktop/Cargo.lock`; install with `cargo install wasm-bindgen-cli --version 0.2.129 --locked` (installs to `~/.cargo/bin`) |
| python3 | 3.x | for the setup scripts and `files/build-rune-web.py` |

Disk: ~10 GB free for `work/` and Rust/Zig/bun caches. First build takes a
while (Ghostty + Rust + Zig + Rune Web wasm32 release builds); subsequent steps
are stamped and skipped. Delete `work/` to force a rebuild.

Runtime: **install ripgrep** (`pkg install ripgrep`). opencode resolves its
ripgrep through a system `rg` first, then a bundled download — and the bundled
bootstrap has no FreeBSD entry, so a system `rg` is the only source. Without
it the `grep`/`glob` tools fail and file search outside VCS-tracked
directories falls back to ripgrep and errors (search inside git worktrees uses
the embedded fff and keeps working).

Install the binary wherever you like, e.g. `cp stage/opencode ~/.local/bin/`.

## What the build does

1. Shallow-clones the four pinned sources (opencode, opentui, fff, ghostty).
2. Applies the patches from `files/` (see below).
3. Builds `opencode-pty` with cargo against the Ghostty sources
   (`GHOSTTY_SOURCE_DIR`; the build script verifies the checkout revision).
4. Builds OpenTUI's `libopentui.so` with zig 0.17.1 (see the requirements
   table above; the system zig 0.16 is untouched and still builds Ghostty).
   OpenTUI 0.9 renders on the calling thread, so no renderer-thread guard is
   needed.
5. Builds fff's `libfff_c.so` with cargo.
6. `bun install` in the opencode tree, then:
   - unpacks `@ff-labs/fff-bun` from the npm tarball by hand (its npm
     metadata claims `os: ["!freebsd"]`, so bun skips it) and applies
     opencode's own ESM patch to it;
   - runs `setup-opentui-freebsd.py` / `setup-fff-freebsd.py`, which create
     the `@opentui/core-freebsd-x64` and `@ff-labs/fff-bin-freebsd-x64`
     platform packages around the built `.so` files and patch the bundled
     JS loaders to resolve them;
   - after this point `bun install` must never run again — it would prune
     the manual additions.
7. Builds the Rune Web UI (wasm32) with `files/build-rune-web.py`, which
   mirrors upstream's `packages/desktop/scripts/web.ps1` release pipeline:
   compiles `opencode-web` plus the mermaid/spell/terminal wasm guests and the
   native `rune-cli` wasm splitter, runs `wasm-bindgen`, the warm-up table and
   chunk splitting, stages fonts/locales/icons/plugin bytecode packs and
   generates the page shell into `packages/desktop/target/web`.
8. Compiles the CLI with `bun run script/build.ts --skip-install` into a
   single executable (`bun build --compile`) embedding the Rune Web archive
   and copies it to `stage/`.

## The patches in `files/`

| file | purpose |
|------|---------|
| `patch-packages_cli_script_build.ts` | teach the CLI build script the freebsd targets (no @parcel/watcher package exists, so the binding is a stub; Iroh has no FreeBSD package, so it is marked unavailable; bun emits no bytecode there) |
| `patch-packages_core_src_config_discovery.ts` | read the system config from `/usr/local/etc/opencode`, per hier(7) |
| `patch-packages_cli_script_opencode-pty.ts` | accept freebsd in the PTY-embed whitelist |
| `patch-packages_cli_src_heap.ts` | **bug fix:** skip the SIGUSR1 heap handler on FreeBSD (see below) |
| `patch-packages_cli_src_server-process.ts` | **bug fix:** normalize wildcard addresses in the service probe URL |
| `patch-packages_cli_src_services_service-registration.ts` | **bug fix:** advertise a connectable URL in `service.json` for wildcard binds |
| `opentui-freebsd-targets.patch` | freebsd targets in OpenTUI's `build.zig` + enable the Ghostty VT backend |
| `ghostty-zig-0.16-std.patch` | rename `trimRight/trimLeft` -> `trimEnd/trimStart` for Zig 0.16 |
| `setup-opentui-freebsd.py`, `setup-fff-freebsd.py` | create the platform packages and patch the bundled JS |
| `build-rune-web.py` | build the Rune Web wasm32 bundle without needing PowerShell (`web.ps1` equivalent) |

### The two runtime bugs

**SIGUSR1 deadlock (`heap.ts`).** opencode registers `process.on("SIGUSR1")`
to expose on-demand heap snapshots. On FreeBSD, Bun's JavaScriptCore uses
SIGUSR1 internally for stop-the-world GC thread suspension; taking the signal
over makes the next GC deadlock the whole process (ktrace shows it hanging
right after signaling itself, unresponsive even to SIGTERM). This is really a
Bun problem — the `lang/bun` port patches Bun itself for the same reason — but
skipping the handler in opencode is a cheap, defensive fix.

**Wildcard service URL (`service-registration.ts`, `server-process.ts`).** With
`hostname: "0.0.0.0"` configured, opencode wrote `http://0.0.0.0:<port>` into
`~/.local/state/opencode/service.json`. Linux connects to 0.0.0.0 as if it
were loopback (historical quirk), FreeBSD returns ENETUNREACH — so
`opencode service status` reported a running server as stopped and
`service start` timed out. The fixes normalize wildcard addresses to loopback
in the advertised/probed URLs only; the bind stays wildcard.

Both are worth reporting upstream (the second also affects macOS); patches are
in port format and can be attached as-is.

## Layout

```
build.sh       orchestration (clone -> patch -> build -> stage)
files/         patches and setup scripts, kept in FreeBSD port style
work/          source trees, caches and step stamps (gitignored)
distfiles/     bun install cache, shared across builds (gitignored)
stage/         output binary (gitignored)
```

Useful environment overrides for `build.sh`: `WORK=`, `STAGE=`, `CACHE=`
(defaults: `./work`, `./stage`, `./distfiles/bun-cache`). Steps are stamped in
`work/.stamps/`; delete a stamp (or the whole tree) to redo a step.

## Upgrading to a new opencode release

1. Bump `OPENCODE_TAG` in `build.sh` (and `OPENTUI_REV`/`FFF_VERSION`/
   `GHOSTTY_REV` if they moved). Since v2.3.0 opencode pins OpenTUI as a
   plain npm version in the root `package.json` catalog — resolve `v<version>`
   to a commit via the opentui repo's tags — and fff through its
   `patchedDependencies` patch filename (`patches/@ff-labs%2Ffff-bun@…`).
2. `rm -rf work` and re-run. Expect to regenerate patches that no longer
   apply: the setup scripts locate their patch points by anchors, which drift
   across releases; the `patch-*` files apply with `patch -p0 -d work/opencode`.
3. Regenerate drifted patches with
   `git -C work/opencode diff --no-prefix -- <path>` while the tree is patched.
4. v2.6.x is the OpenCode (Rune) rewrite: the old Solid/Vite `packages/app`
   web UI was removed (dropping the old `patch-packages_app_vite.js` workaround)
   and the browser client is now the Rust `packages/desktop` wasm32 workspace.
   Keep Rust 1.99.1 + wasm32 + wasm-bindgen-cli 0.2.129 in sync with
   `packages/desktop/rust-toolchain.toml` and `Cargo.lock` when bumping.

## arm64 notes (untested)

The native pipeline is arch-parametrised (OpenTUI, fff and opencode-pty build
for aarch64 the same way), while the Rune Web UI is compiled to wasm32 and is
arch-independent. The arm64 path has not been exercised on FreeBSD yet.

## Feeding the FreeBSD port

The `patch-*` files and setup scripts are deliberately in the style used by
`misc/opencode` (samm@ maintains it). When a new opencode lands here, the same
files can be dropped into the port with minimal changes — that is the intended
flow for keeping the port current.
