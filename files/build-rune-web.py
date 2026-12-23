#!/usr/bin/env python3
"""Build OpenCode's Rune Web UI (wasm32) for embedding in the FreeBSD CLI binary.

Upstream replaces the former SolidJS/Vite web UI with OpenCode (Rune): a Rust
workspace in packages/desktop compiled to wasm32 for the browser.  Its build is
driven by packages/desktop/scripts/web.ps1, which needs PowerShell.  This script
runs the same release pipeline with the Rust toolchain and Bun/Node directly.

Usage:
  build-rune-web.py <work-dir> <opencode-version>

Environment:
  OPENCODE_WEB_FAST=1   skip Binaryen wasm-opt and Brotli precompression
                        (the release-wasm build still uses thin LTO; finalize
                        runs with RUNE_SPLIT_SKIP_BROTLI=1 like upstream)
  OPENCODE_WEB_NO_SPLIT=1  do not split the wasm into lazy chunks
  OPENCODE_WEB_RESUME=1    reuse an existing target/web.next after the wasm
                           split finished but asset staging failed

Note: the full-release extra passes (Binaryen wasm-opt -Oz --converge with
the feature-reduced flag set, and the final .br precompression) are not
implemented here; this helper always drives the upstream fast-release path.

Requirements (from upstream):
  - Rust 1.99.1 with wasm32-unknown-unknown (rustup: channel in
    packages/desktop/rust-toolchain.toml)
  - wasm-bindgen-cli 0.2.129 (matches packages/desktop/Cargo.lock)
  - Rust toolchain provides cargo/rustc; build.sh keeps CARGO_HOME under work/
  - Bun (or Node 18+) for the JS build helpers already in packages/desktop/scripts
"""
import glob
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

WORK = Path(sys.argv[1]).resolve()
VERSION = sys.argv[2] if len(sys.argv) > 2 else "2.6.7"

ROOT = WORK.parent
REAL_HOME = Path(os.environ.get("HOME", str(Path.home())))
DESKTOP = WORK / "opencode" / "packages" / "desktop"
TARGET = DESKTOP / "target"
OUT = TARGET / "web"

FAST = os.environ.get("OPENCODE_WEB_FAST", "1") not in ("0", "", "false", "no")
SPLIT = os.environ.get("OPENCODE_WEB_NO_SPLIT", "") in ("", "0", "false", "no")
RESUME = os.environ.get("OPENCODE_WEB_RESUME", "") in ("1", "true", "yes")


def log(msg: str) -> None:
    print(f"==> {msg}", flush=True)


def base_env() -> dict:
    env = os.environ.copy()
    env["HOME"] = str(WORK)
    env["RUSTUP_HOME"] = os.environ.get("RUSTUP_HOME", str(REAL_HOME / ".rustup"))
    cargo_bin = str(REAL_HOME / ".cargo" / "bin")
    env["PATH"] = cargo_bin + os.pathsep + env.get("PATH", "")
    for key in ("RUSTFLAGS", "CARGO_ENCODED_RUSTFLAGS", "CARGO_TARGET_WASM32_UNKNOWN_UNKNOWN_RUSTFLAGS"):
        env.pop(key, None)
    # Rune's terminal build script compiles Ghostty 1.4 for wasm32 and asks for
    # Zig 0.17.x (its pinned archive has no FreeBSD host entry); use the local
    # Zig 0.17.0 build when present.
    if not env.get("ZIG"):
        zig170 = REAL_HOME / ".local" / "apps" / "zig" / "0.17.0" / "zig"
        if zig170.is_file():
            env["ZIG"] = str(zig170)
    return env


ENV = base_env()


def run(args, env=None, cwd=None, capture=False):
    e = ENV.copy()
    if env:
        e.update(env)
    if capture:
        return subprocess.run(args, env=e, cwd=cwd, check=True, text=True, capture_output=True)
    return subprocess.run(args, env=e, cwd=cwd, check=True)


def node_tool() -> str:
    for name in ("bun", "node"):
        found = shutil.which(name, path=ENV.get("PATH", ""))
        if found:
            return found
    raise SystemExit("error: Rune Web build needs bun or node 18+")


JS = node_tool()


def run_js(args):
    log("run: " + " ".join(str(x) for x in args))
    run(args)


def encoded_flags(*flags) -> str:
    return "\x1f".join(flags)


def wasm_env(flags, extra=None):
    e = dict(extra or {})
    e["CARGO_ENCODED_RUSTFLAGS"] = flags
    return e


def cargo_target_env():
    # The build scripts of the Rune crates read the release profile from Cargo.
    return {}


def metadata():
    log("resolving desktop workspace metadata (fetches the pinned Rune checkout if needed)")
    res = run(
        [
            "cargo", "metadata", "--locked", "--format-version", "1",
            "--filter-platform", "wasm32-unknown-unknown",
            "--manifest-path", str(DESKTOP / "Cargo.toml"),
        ],
        capture=True,
    )
    return json.loads(res.stdout)


def package_dir(meta, name: str) -> Path:
    for pkg in meta["packages"]:
        if pkg["name"] == name:
            return Path(pkg["manifest_path"]).parent
    raise SystemExit(f"error: package {name} not found in cargo metadata")


def build_guest(name: str, manifest: Path, target_name: str, target_dir: Path, flags: str, out_file: Path, cwd: Path):
    log(f"building {name} wasm32 release")
    target_dir.mkdir(parents=True, exist_ok=True)
    run(
        [
            "cargo", "build", "--locked", "--release",
            "--target", "wasm32-unknown-unknown",
            "--manifest-path", str(manifest),
            "--target-dir", str(target_dir),
        ],
        env=wasm_env(flags), cwd=str(cwd),
    )
    built = target_dir / "wasm32-unknown-unknown" / "release" / target_name
    if not built.is_file():
        raise SystemExit(f"error: {name} did not produce {built}")
    out_file.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(built, out_file)


def strip_wasm_sections(files):
    script = r"""
const fs = require('node:fs');
const readU32 = (buf, at) => {
  let v = 0, shift = 0, p = at;
  for (;;) {
    if (p >= buf.length) throw new Error('truncated uleb128');
    const b = buf[p++];
    if (shift > 28 || (shift === 28 && (b & 0xf0) !== 0)) throw new Error('uleb128 overflow');
    v |= (b & 0x7f) << shift;
    if ((b & 0x80) === 0) return [v >>> 0, p];
    shift += 7;
  }
};
for (const file of process.argv.slice(1)) {
  const buf = fs.readFileSync(file);
  if (buf.length < 8 || buf[0] !== 0 || buf[1] !== 0x61 || buf[2] !== 0x73 || buf[3] !== 0x6d) {
    throw new Error('not a wasm module: ' + file);
  }
  const kept = [buf.subarray(0, 8)];
  let p = 8, stripped = false;
  while (p < buf.length) {
    const head = p;
    const id = buf[p++];
    const [size, bodyStart] = readU32(buf, p);
    const end = bodyStart + size;
    if (end > buf.length) throw new Error('truncated wasm section in ' + file);
    let drop = false;
    if (id === 0) {
      const [nlen, nstart] = readU32(buf, bodyStart);
      if (nstart + nlen > end) throw new Error('truncated custom section name in ' + file);
      const name = buf.subarray(nstart, nstart + nlen).toString('utf8');
      if (name === 'name' || name === 'producers') drop = true;
    }
    if (drop) stripped = true;
    else kept.push(buf.subarray(head, end));
    p = end;
  }
  if (stripped) fs.writeFileSync(file, Buffer.concat(kept));
}
"""
    run_js([JS, "-e", script, *[str(f) for f in files]])


def chunk_name_res():
    # Mirrors web.ps1's $splitMainRe / $splitChunkRe safety checks.
    return (
        re.compile(r"^[a-z0-9][a-z0-9_-]*\.wasm$"),
        re.compile(r"^[a-z0-9][a-z0-9_-]*(?:\.[a-z0-9][a-z0-9_-]*)?\.[0-9a-f]{12}\.wasm$"),
    )


def manifest_chunk_rels(manifest_path: Path) -> tuple[str, list[str]]:
    """Read a split-manifest.json and return (main_rel, chunk_rels) with name checks."""
    main_re, chunk_re = chunk_name_res()
    manifest = json.loads(manifest_path.read_text())
    main_rel = str(manifest["main"]["file"])
    if not main_re.fullmatch(main_rel):
        raise SystemExit(f"error: unsafe main filename in {manifest_path}: {main_rel!r}")
    if not (manifest_path.parent / main_rel).is_file():
        raise SystemExit(f"error: split did not emit main wasm: {manifest_path.parent / main_rel}")
    rels = []
    shared = manifest.get("shared")
    if isinstance(shared, dict) and shared.get("file"):
        rels.append(str(shared["file"]))
    for ch in manifest.get("chunks") or []:
        if isinstance(ch, dict) and ch.get("file"):
            rels.append(str(ch["file"]))
    for rel in rels:
        if not chunk_re.fullmatch(rel):
            raise SystemExit(f"error: unsafe split chunk filename in {manifest_path}: {rel!r}")
        if not (manifest_path.parent / rel).is_file():
            raise SystemExit(f"error: missing split chunk emitted by rune split: {manifest_path.parent / rel}")
    return main_rel, rels


def publish_split_manifest(manifest_path: Path, next_dir: Path):
    script = r"""
const fs = require('node:fs'), path = require('node:path'), crypto = require('node:crypto');
const [srcManifest, nextDir] = process.argv.slice(1);
const manifest = JSON.parse(fs.readFileSync(srcManifest, 'utf8'));
const sha256 = (buf) => crypto.createHash('sha256').update(buf).digest('hex');
if (manifest.main && typeof manifest.main === 'object') {
  manifest.main.file = 'app_bg.wasm';
  const mainBytes = fs.readFileSync(path.join(nextDir, 'app_bg.wasm'));
  manifest.main.raw_bytes = mainBytes.length;
  manifest.main.sha256 = sha256(mainBytes);
}
const refresh = (entry) => {
  if (!entry || typeof entry !== 'object' || typeof entry.file !== 'string') return;
  const data = fs.readFileSync(path.join(nextDir, entry.file));
  entry.raw_bytes = data.length;
  entry.sha256 = sha256(data);
};
refresh(manifest.shared);
for (const chunk of manifest.chunks ?? []) refresh(chunk);
fs.writeFileSync(path.join(nextDir, 'split-manifest.json'), JSON.stringify(manifest, null, 2) + '\n', 'utf8');
"""
    run_js([JS, "-e", script, str(manifest_path), str(next_dir)])


def copy_split_outputs(manifest_path: Path, split_stage: Path, next_dir: Path, rune_root: Path):
    """Copy finalized split chunks + manifest + loader into next_dir."""
    manifest = json.loads(manifest_path.read_text())
    rels = []
    shared = manifest.get("shared")
    if isinstance(shared, dict) and shared.get("file"):
        rels.append(shared["file"])
    for ch in manifest.get("chunks") or []:
        if isinstance(ch, dict) and ch.get("file"):
            rels.append(ch["file"])
    for rel in rels:
        src = split_stage / rel
        if not src.is_file():
            raise SystemExit(f"error: missing finalized split chunk: {src}")
        shutil.copyfile(src, next_dir / rel)
    publish_split_manifest(manifest_path, next_dir)
    chunk_loader = rune_root / "scripts" / "web-chunk-loader.mjs"
    if not chunk_loader.is_file():
        raise SystemExit(f"error: {chunk_loader} is missing")
    shutil.copyfile(chunk_loader, next_dir / "chunk-loader.js")
    shutil.rmtree(split_stage)


def verify_plugin_packs(plugins_out: Path, plugin_index: Path, js_builtins: Path):
    """Cross-check staged plugin packs (mirrors web.ps1's verifyPacksScript, minus the
    -SkipCargo sidecar mode we never use): index.json vs PSBC_PACKS in js_builtins.rs,
    pack structure (PSBP magic, version, module bounds) and FNV-1a hashes."""
    script = r"""
const fs = require('node:fs'), p = require('node:path');
const [stagedDir, indexPath, builtinsPath] = process.argv.slice(1);
const MAX_PACK_BYTES = 4 * 1024 * 1024;
const MAX_PACK_MODULES = 1024;
const FNV_OFFSET = 0xcbf29ce484222325n;
const FNV_PRIME = 0x0100000001b3n;
const MASK64 = 0xffffffffffffffffn;
const ID_RE = /^[a-z][a-z0-9-]{0,63}$/;
const fail = (msg) => { console.error('web plugin packs verify failed: ' + msg); process.exit(1); };
const fnv64 = (buf) => {
  let h = FNV_OFFSET;
  for (let i = 0; i < buf.length; i++) h = ((h ^ BigInt(buf[i])) * FNV_PRIME) & MASK64;
  return h.toString(16).padStart(16, '0');
};
const index = JSON.parse(fs.readFileSync(indexPath, 'utf8'));
if (!Array.isArray(index) || index.length === 0) fail('index.json must be a non-empty array');
const builtins = fs.readFileSync(builtinsPath, 'utf8');
const blockMatch = builtins.match(/pub static PSBC_PACKS:\s*&\[\(&str,\s*&str\)\]\s*=\s*&\[([\s\S]*?)\r?\n\];/);
if (!blockMatch) fail('PSBC_PACKS not found in ' + builtinsPath);
const embedded = new Map();
for (const m of blockMatch[1].matchAll(/\("([^"]+)",\s*"([0-9a-f]{16})"\)/g)) {
  if (embedded.has(m[1])) fail('duplicate PSBC_PACKS entry: ' + m[1]);
  embedded.set(m[1], m[2]);
}
const expectedFiles = new Set();
const seenIds = new Set();
const verified = new Map();
for (const entry of index) {
  if (!entry || typeof entry.id !== 'string' || typeof entry.file !== 'string' || typeof entry.hash !== 'string') {
    fail('malformed index.json entry');
  }
  if (!ID_RE.test(entry.id)) fail('invalid plugin id: ' + entry.id);
  if (!/^[0-9a-f]{16}$/.test(entry.hash)) fail('invalid hash for ' + entry.id + ': ' + entry.hash);
  if (entry.file !== `${entry.id}.psbcpack`) {
    fail('invalid file name for ' + entry.id + ': expected ' + entry.id + '.psbcpack, got ' + entry.file);
  }
  if (seenIds.has(entry.id)) fail('duplicate index.json id: ' + entry.id);
  seenIds.add(entry.id);
  if (expectedFiles.has(entry.file)) fail('duplicate index.json file: ' + entry.file);
  if (embedded.get(entry.id) !== entry.hash) {
    fail('index.json hash mismatch vs PSBC_PACKS for ' + entry.id + ' (index=' + entry.hash + ', psbc_packs=' + embedded.get(entry.id) + ')');
  }
  expectedFiles.add(entry.file);
  const full = p.join(stagedDir, entry.file);
  if (!fs.existsSync(full)) fail('missing staged pack: ' + entry.file);
  const buf = fs.readFileSync(full);
  if (buf.length < 12 || buf.length > MAX_PACK_BYTES) fail(entry.file + ' size out of bounds: ' + buf.length);
  if (buf.subarray(0, 4).toString('ascii') !== 'PSBP') fail(entry.file + ' bad magic');
  const version = buf.readUInt32LE(4);
  if (version !== 1) fail(entry.file + ' unsupported version ' + version);
  const count = buf.readUInt32LE(8);
  if (count > MAX_PACK_MODULES) fail(entry.file + ' module count exceeds ' + MAX_PACK_MODULES + ': ' + count);
  let pos = 12;
  for (let i = 0; i < count; i++) {
    if (pos + 4 > buf.length) fail(entry.file + ' truncated path_len');
    const plen = buf.readUInt32LE(pos); pos += 4;
    if (pos + plen > buf.length) fail(entry.file + ' truncated path');
    pos += plen;
    if (pos + 4 > buf.length) fail(entry.file + ' truncated psbc_len');
    const blen = buf.readUInt32LE(pos); pos += 4;
    if (pos + blen > buf.length) fail(entry.file + ' truncated psbc');
    pos += blen;
  }
  if (pos !== buf.length) fail(entry.file + ' has trailing bytes');
  const actual = fnv64(buf);
  if (actual !== entry.hash) fail(entry.file + ' FNV-1a mismatch (expected=' + entry.hash + ', actual=' + actual + ')');
  verified.set(entry.id, actual);
}
if (embedded.size !== seenIds.size) {
  fail('PSBC_PACKS count (' + embedded.size + ') != index.json count (' + seenIds.size + ')');
}
const actualFiles = fs.readdirSync(stagedDir).sort();
for (const f of actualFiles) {
  if (!expectedFiles.has(f)) fail('unexpected extra file in staged plugins/: ' + f);
}
if (actualFiles.length !== expectedFiles.size) fail('staged file count mismatch');
console.log('web plugin packs: verified ' + actualFiles.length + ' files against index.json and PSBC_PACKS');
"""
    run_js([JS, "-e", script, str(plugins_out), str(plugin_index), str(js_builtins)])


def main():
    if not DESKTOP.is_dir():
        raise SystemExit(f"error: missing {DESKTOP}")
    rustc = run(["rustc", "--version"], capture=True).stdout.strip()
    log(f"toolchain: {rustc}")
    if not rustc.startswith("rustc 1.99."):
        log("warning: packages/desktop/rust-toolchain.toml pins Rust 1.99.1")

    meta = metadata()
    rune_kit_dir = package_dir(meta, "rune-kit-core")
    rune_highlights_dir = package_dir(meta, "rune-highlights")
    rune_mermaid_dir = package_dir(meta, "rune-mermaid")
    rune_spell_dir = package_dir(meta, "rune-spell")
    rune_theme_dir = package_dir(meta, "rune-theme-opencode")
    rune_root = rune_kit_dir.parent.parent
    rune_rev = "3e3d6b3"
    if len(str(rune_root).split("checkouts")[-1].split(os.sep)) >= 3:
        rune_rev = rune_root.name
    log(f"Rune checkout: {rune_root}")

    rustc_sysroot = run(["rustc", "--print", "sysroot"], capture=True).stdout.strip()
    cargo_home = Path(ENV.get("CARGO_HOME", str(WORK / ".cargo")))

    # Flags for the wasm32 browser build (mirrors scripts/web.ps1 Invoke-WebCargo).
    common_flags = [
        "--cfg", 'getrandom_backend="wasm_js"',
        "-C", "target-feature=+simd128",
    ]
    if SPLIT:
        common_flags += [
            "--cfg", "rune_wasm_split",
            "-C", "link-arg=--emit-relocs",
            "-C", "link-arg=--no-merge-data-segments",
        ]
    common_flags += [
        "-C", "link-arg=-zstack-size=2097152",
        f"--remap-path-prefix={DESKTOP}=/app",
        f"--remap-path-prefix={cargo_home}/registry/src=/cargo/reg",
        f"--remap-path-prefix={cargo_home}/git/checkouts=/cargo/git",
        f"--remap-path-prefix={rustc_sysroot}=/rustc",
    ]
    web_flags = encoded_flags(*common_flags)

    # Build (or resume) the wasm bundle into next_dir.
    next_dir = TARGET / "web.next"
    mermaid_out = rune_mermaid_dir / "assets" / "mermaid.wasm"
    spell_out = rune_spell_dir / "assets" / "spell.wasm"
    terminal_out = DESKTOP / "tools" / "terminal-wasm" / "assets" / "terminal.wasm"

    if RESUME:
        if not (next_dir / "app.js").is_file() or not (next_dir / "app_bg.wasm").is_file():
            raise SystemExit(f"error: cannot resume, incomplete bundle at {next_dir}")
        desktop_out_dir = None
        for cand in sorted(
            TARGET.glob("wasm32-unknown-unknown/release/build/opencode-desktop-*/out"),
            key=lambda p: p.stat().st_mtime, reverse=True,
        ):
            if (cand / "web-plugins" / "index.json").is_file():
                desktop_out_dir = cand
                break
        if desktop_out_dir is None:
            raise SystemExit("error: no opencode-desktop build-script OUT_DIR with web-plugins found")
        split_stage = next_dir / ".split"
        final_manifest = split_stage / "split-manifest.json"
        if not final_manifest.is_file():
            raise SystemExit(f"error: cannot resume, missing {final_manifest}")
        log(f"resuming Rune Web bundle in {next_dir}")
        if SPLIT:
            copy_split_outputs(final_manifest, split_stage, next_dir, rune_root)
        log(f"desktop build OUT_DIR: {desktop_out_dir}")
    else:
        # Build the guest wasm modules first (fast; no effect on the main target dir).
        rune_guest_flags = lambda link_arg: encoded_flags(
            f"--remap-path-prefix={rune_root}=/rune", "-C", link_arg
        )

        # mermaid.wasm
        mermaid_out = rune_mermaid_dir / "assets" / "mermaid.wasm"
        if not mermaid_out.is_file():
            guest_target = TARGET / "mermaid-wasm" / rune_rev
            built = guest_target / "wasm32-unknown-unknown" / "release" / "mermaid_wasm.wasm"
            build_guest(
                "rune-mermaid",
                rune_root / "tools" / "mermaid-wasm" / "Cargo.toml",
                "mermaid_wasm.wasm", guest_target,
                rune_guest_flags("link-arg=--max-memory=67108864"),
                mermaid_out, rune_root,
            )

        # spell.wasm
        spell_out = rune_spell_dir / "assets" / "spell.wasm"
        if not spell_out.is_file():
            guest_target = TARGET / "spell-wasm" / rune_rev
            build_guest(
                "rune-spell",
                rune_root / "tools" / "spell-wasm" / "Cargo.toml",
                "spell_wasm.wasm", guest_target,
                rune_guest_flags("link-arg=--max-memory=268435456"),
                spell_out, rune_root,
            )

        # terminal.wasm (lives in opencode's desktop workspace)
        terminal_out = DESKTOP / "tools" / "terminal-wasm" / "assets" / "terminal.wasm"
        if not terminal_out.is_file():
            guest_target = TARGET / "terminal-wasm"
            build_guest(
                "terminal-wasm",
                DESKTOP / "tools" / "terminal-wasm" / "Cargo.toml",
                "terminal_wasm.wasm", guest_target,
                encoded_flags(f"--remap-path-prefix={DESKTOP}=/app", "-C", "link-arg=--max-memory=268435456"),
                terminal_out, DESKTOP,
            )

        # Build opencode-web for wasm32 and capture the desktop build-script OUT_DIR
        # (it contains the externalized plugin packs + js_builtins.rs).
        log("building opencode-web (wasm32 release, fast-release profile)")
        web_env = {
            "CARGO_ENCODED_RUSTFLAGS": web_flags,
            "OPENCODE_RUNE_VERSION": VERSION,
            "OPENCODE_RUNE_BUILD_CHANNEL": "stable",
        }
        cargo_args = [
            "cargo", "build", "-p", "opencode-web", "--lib",
            "--target", "wasm32-unknown-unknown", "--release",
        ]
        if FAST:
            cargo_args += [
                "--config", "profile.release.package.zeno.opt-level=3",
                "--config", "profile.release.package.rune-paint.opt-level=3",
                "--config", "profile.release.package.rune-cpu-boot.opt-level=3",
                "--config", 'profile.release.opt-level="z"',
                "--config", 'profile.release.lto="thin"',
                "--config", "profile.release.codegen-units=16",
                "--config", "profile.release.debug=0",
                "--config", 'profile.release.strip="debuginfo"',
                "--config", "profile.release.incremental=false",
            ]
        cargo_args += ["--message-format=json-render-diagnostics"]

        e = ENV.copy()
        e.update(web_env)
        desktop_out_dir = None
        proc = subprocess.Popen(
            cargo_args, cwd=str(DESKTOP), env=e,
            stdout=subprocess.PIPE, stderr=None, text=True,
        )
        assert proc.stdout is not None
        for line in proc.stdout:
            line = line.strip()
            if not line.startswith("{"):
                continue
            try:
                msg = json.loads(line)
            except Exception:
                continue
            if msg.get("reason") == "build-script-executed":
                out_dir = msg.get("out_dir") or ""
                pkg_id = msg.get("package_id") or ""
                if "opencode-desktop" in pkg_id and "wasm32-unknown-unknown" in out_dir:
                    desktop_out_dir = Path(out_dir)
        rc = proc.wait()
        if rc != 0:
            raise SystemExit(f"error: opencode-web cargo build failed ({rc})")
        if not desktop_out_dir or not desktop_out_dir.is_dir():
            raise SystemExit("error: cargo build did not emit opencode-desktop build-script OUT_DIR")
        log(f"desktop build OUT_DIR: {desktop_out_dir}")

        wasm = TARGET / "wasm32-unknown-unknown" / "release" / "opencode_web.wasm"
        if not wasm.is_file():
            raise SystemExit(f"error: missing {wasm}")

        next_dir = TARGET / "web.next"
        if next_dir.exists():
            shutil.rmtree(next_dir)
        next_dir.mkdir(parents=True)

        # Optional native rune-cli for the wasm split.
        rune_cli = None
        if SPLIT:
            log("building native rune-cli for wasm splitting")
            rune_cli_target = TARGET / "rune-cli" / rune_rev
            run(
                [
                    "cargo", "build", "--locked", "--release", "-p", "rune-cli",
                    "--target-dir", str(rune_cli_target),
                ],
                cwd=str(rune_root),
            )
            rune_cli = rune_cli_target / "release" / "rune"
            if not rune_cli.is_file():
                raise SystemExit(f"error: missing compiled rune-cli: {rune_cli}")

            split_stage = next_dir / ".split"
            split_stage.mkdir()
            log("splitting wasm into main module + lazy chunks")
            run([str(rune_cli), "split", str(wasm), "--out-dir", str(split_stage), "--pre-opt"])
            main_rel, chunk_rels = manifest_chunk_rels(split_stage / "split-manifest.json")
            main_stage = split_stage / main_rel

            log("wasm-bindgen main module")
            run([
                "wasm-bindgen", "--target", "web", "--keep-lld-exports", "--no-typescript",
                "--out-dir", str(next_dir), "--out-name", "app", str(main_stage),
            ])

            # fast-release skips wasm-opt, but still strip name/producers sections from chunks.
            if FAST and chunk_rels:
                strip_wasm_sections([split_stage / rel for rel in chunk_rels])

            log("appending warm-up table (web-warm.mjs)")
            run_js([JS, str(DESKTOP / "scripts" / "web-warm.mjs"),
                    str(next_dir / "app_bg.wasm"), str(DESKTOP / "apps" / "web" / "warm.txt")])

            shutil.copyfile(next_dir / "app_bg.wasm", main_stage)
            finalize_env = {}
            if FAST and "RUNE_SPLIT_SKIP_BROTLI" not in os.environ:
                # web.ps1 sets this for fast-release; the pinned Rune honors it and skips
                # its Brotli-11 chunk pass inside --finalize-manifest.
                finalize_env["RUNE_SPLIT_SKIP_BROTLI"] = "1"
            run([str(rune_cli), "split", "--finalize-manifest", str(split_stage)], env=finalize_env)
            shutil.copyfile(main_stage, next_dir / "app_bg.wasm")
            # finalize renames chunks (their hashes change); read the rewritten manifest.
            _, _ = manifest_chunk_rels(split_stage / "split-manifest.json")
            copy_split_outputs(split_stage / "split-manifest.json", split_stage, next_dir, rune_root)
        else:
            log("wasm-bindgen full module (no split)")
            run([
                "wasm-bindgen", "--target", "web", "--no-typescript",
                "--out-dir", str(next_dir), "--out-name", "app", str(wasm),
            ])
            log("appending warm-up table (web-warm.mjs)")
            run_js([JS, str(DESKTOP / "scripts" / "web-warm.mjs"),
                    str(next_dir / "app_bg.wasm"), str(DESKTOP / "apps" / "web" / "warm.txt")])


    # Static assets copied exactly as scripts/web.ps1 does.
    log("staging fonts, spell dictionaries and other static assets")
    (next_dir / "fonts").mkdir(parents=True, exist_ok=True)
    for f in glob.glob(str(DESKTOP / "apps" / "web" / "fonts" / "*.woff2")):
        shutil.copyfile(f, next_dir / "fonts" / os.path.basename(f))
    for pattern in ("*-LICENSE.txt", "OpenMono-OFL.txt"):
        for f in glob.glob(str(DESKTOP / "apps" / "desktop" / "assets" / "fonts" / pattern)):
            shutil.copyfile(f, next_dir / "fonts" / os.path.basename(f))

    (next_dir / "spell").mkdir(parents=True, exist_ok=True)
    for pattern in ("*.aff", "*.dic", "*.LICENSE.txt"):
        for f in glob.glob(str(DESKTOP / "apps" / "web" / "spell" / pattern)):
            shutil.copyfile(f, next_dir / "spell" / os.path.basename(f))

    for f in ("LICENSE", "THIRD_PARTY_NOTICES.md"):
        shutil.copyfile(DESKTOP / f, next_dir / f)
    shutil.copyfile(DESKTOP / "apps" / "desktop" / "assets" / "themes.json", next_dir / "themes.json")
    (next_dir / "assets").mkdir(exist_ok=True)
    shutil.copyfile(
        DESKTOP / "features" / "settings" / "assets" / "anomaly-brush.svg.body",
        next_dir / "assets" / "anomaly-brush.svg.body",
    )

    # Locales
    locales_out = next_dir / "i18n"
    run_js([JS, str(DESKTOP / "scripts" / "web-i18n.mjs"), str(locales_out)])

    # Lazy math assets
    math_out = next_dir / "math"
    math_out.mkdir(exist_ok=True)
    for name in ("ratex-math.wasm.deflate", "katex-fonts.pack.deflate"):
        src = rune_kit_dir / "assets" / "math" / name
        if not src.is_file():
            raise SystemExit(f"error: missing Rune math asset: {src}")
        shutil.copyfile(src, math_out / name)

    # Highlights wasm
    hl = rune_highlights_dir / "vendor" / "highlights.wasm"
    if not hl.is_file():
        raise SystemExit(f"error: missing rune-highlights asset: {hl}")
    shutil.copyfile(hl, next_dir / "highlights.wasm")

    # Mermaid / spell / terminal wasm
    shutil.copyfile(mermaid_out, next_dir / "mermaid.wasm")
    shutil.copyfile(spell_out, next_dir / "spell.wasm")
    shutil.copyfile(terminal_out, next_dir / "terminal.wasm")

    # Sounds, PWA files, icons
    shutil.copytree(DESKTOP / "apps" / "desktop" / "assets" / "sounds", next_dir / "sounds")
    for src in (DESKTOP / "apps" / "web" / "pwa").iterdir():
        dst = next_dir / src.name
        if src.is_dir():
            shutil.copytree(src, dst)
        else:
            shutil.copyfile(src, dst)
    run_js([JS, str(DESKTOP / "scripts" / "web-icons.mjs"),
            str(rune_theme_dir), str(next_dir / "icons")])

    # Externalized web plugin packs (from opencode-desktop build.rs OUT_DIR)
    plugin_index = desktop_out_dir / "web-plugins" / "index.json"
    js_builtins = desktop_out_dir / "js_builtins.rs"
    if not plugin_index.is_file() or not js_builtins.is_file():
        raise SystemExit(f"error: missing web plugin build outputs under {desktop_out_dir}")
    entries = json.loads(plugin_index.read_text())
    if not entries:
        raise SystemExit(f"error: empty web plugin index: {plugin_index}")
    plugins_out = next_dir / "plugins"
    plugins_out.mkdir()
    for entry in entries:
        pack_id = entry["id"]
        pack_file = entry["file"]
        if pack_file != f"{pack_id}.psbcpack":
            raise SystemExit(f"error: invalid plugin pack index entry: {entry!r}")
        src = desktop_out_dir / "web-plugins" / pack_file
        if not src.is_file():
            raise SystemExit(f"error: missing web plugin pack: {src}")
        shutil.copyfile(src, plugins_out / pack_file)
    log(f"staged {len(entries)} web plugin packs")
    verify_plugin_packs(plugins_out, plugin_index, js_builtins)

    # Generate index.html + boot.js/warm.js/sw.js page shell.
    log("generating page shell (web-page.mjs)")
    run_js([JS, str(DESKTOP / "scripts" / "web-page.mjs"), str(next_dir)])

    if OUT.exists():
        shutil.rmtree(OUT)
    next_dir.rename(OUT)
    wasm_bytes = (OUT / "app_bg.wasm").stat().st_size
    log(f"Rune Web bundle: {OUT} (app_bg.wasm {wasm_bytes:,} bytes, {len(list(OUT.rglob('*')))} entries)")
    if FAST:
        limit = 50 * 1024 * 1024
        if wasm_bytes > limit:
            raise SystemExit(
                f"error: app_bg.wasm {wasm_bytes} bytes exceeds fast-release 50 MiB raw budget"
            )


if __name__ == "__main__":
    main()
