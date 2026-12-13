#!/bin/sh
# 最小 TypeScript 插件的构建（任务书《插件测试》§十三）：支持直接执行 TS 的 Node 直接跑 TS，否则用 tsc 编译。
set -e
EX_DIR="$(cd "$(dirname "$0")" && pwd)"
SDK_DIR="$EX_DIR/../../../sdk/typescript"
BUILD="$EX_DIR/.build"
rm -rf "$BUILD"
mkdir -p "$BUILD"
cp "$SDK_DIR/flowerie_sdk.ts" "$BUILD/flowerie_sdk.ts"
sed 's#\.\./\.\./\.\./sdk/typescript/flowerie_sdk\.ts#./flowerie_sdk.ts#' \
  "$EX_DIR/src/index.ts" > "$BUILD/index.ts"

NODE_MAJOR="$(node -e 'process.stdout.write(String(process.versions.node.split(".")[0]))' 2>/dev/null || echo 0)"
if [ "${FLOWERIE_FORCE_TSC:-0}" != "1" ] && node -e 'process.exit(process.features.typescript ? 0 : 1)'; then
  echo "build ok: $BUILD/index.ts（node $NODE_MAJOR 直接执行 TS）"
  exit 0
fi
command -v tsc >/dev/null 2>&1 || { echo "需要支持直接执行 TS 的 Node 或 tsc" >&2; exit 1; }
sed 's/\.ts"/"/g' "$BUILD/index.ts" > "$BUILD/index_cjs.ts"
set -- "$BUILD/index_cjs.ts" "$BUILD/flowerie_sdk.ts"
# NODE_PATH 中的 @types/node 不一定对临时目录里的 tsc 可见。只加载 SDK 自带的声明。
mkdir -p "$BUILD/type-roots"
cp "$SDK_DIR/shims/node.d.ts" "$BUILD/node.d.ts"
set -- "$@" "$BUILD/node.d.ts" --typeRoots "$BUILD/type-roots"
if ! tsc "$@" --target es2022 --module node16 --moduleResolution node16 --outDir "$BUILD/js" >&2; then
  tsc "$@" --target es2022 --module commonjs --outDir "$BUILD/js" >&2
fi
echo "build ok: $BUILD/js/index_cjs.js"

