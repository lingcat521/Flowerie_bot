#!/bin/sh
# Rust 示例插件入口（runtime=exec：入口文件即进程）。
# 用 rustc 直接编译（不需要 cargo / crates.io）：把 SDK 两个文件拷进构建树再编译。
#
# 编译产物缓存：rustc -O 单次约 13-17s，测试里每个 rust 用例都会启动一次这个脚本。
# 构建目录默认落在 TMPDIR 下的固定路径（不能放仓库：/storage/emulated 是 noexec 挂载，
# 产物无法 exec）。比对三个源文件 mtime，都没有产物新就直接 exec，省掉重复编译；
# 改源码后 mtime 更新会自动重编。并发编译用 临时名 + mv 原子替换，避免半成品被别的进程捡走。
set -e
EX_DIR="$(cd "$(dirname "$0")" && pwd)"
BUILD_DIR="${FLOWERIE_RUST_BUILD_DIR:-${TMPDIR:-/tmp}/flowerie-rust-build}"
BIN="$BUILD_DIR/plugin"
LIB="$EX_DIR/../../sdk/rust/src/lib.rs"
JSON="$EX_DIR/../../sdk/rust/src/json.rs"
MAIN="$EX_DIR/src/main.rs"

# 缓存命中：产物存在且比三个源码都新 -> 直接运行
if [ -f "$BIN" ] && [ "$BIN" -nt "$LIB" ] && [ "$BIN" -nt "$JSON" ] && [ "$BIN" -nt "$MAIN" ]; then
    exec "$BIN"
fi

mkdir -p "$BUILD_DIR"
WORK="$(mktemp -d "$BUILD_DIR/compile.XXXXXXXX")"
cleanup() {
    rm -f "$WORK/flowerie/mod.rs" "$WORK/flowerie/json.rs" "$WORK/main.rs" "$WORK/plugin"
    rmdir "$WORK/flowerie" "$WORK" 2>/dev/null || true
}
trap cleanup EXIT
mkdir "$WORK/flowerie"
cp "$LIB" "$WORK/flowerie/mod.rs"
cp "$JSON" "$WORK/flowerie/json.rs"
cp "$MAIN" "$WORK/main.rs"
TMPBIN="$WORK/plugin"
rustc --edition 2021 -O -o "$TMPBIN" "$WORK/main.rs"
chmod +x "$TMPBIN" 2>/dev/null || true
mv -f "$TMPBIN" "$BIN"
cleanup
trap - EXIT
exec "$BIN"
