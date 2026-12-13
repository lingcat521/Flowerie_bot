#!/bin/sh
# TypeScript 示例插件入口（runtime=exec：入口文件即进程）。
#
# 两种运行方式（自动选择）：
#   1. 支持直接执行 TS 的 Node：直接执行 .ts（类型擦除），零构建；
#   2. 未开启类型擦除的 Node（例如 CI 上的 v20）：用 tsc 编译成 JavaScript 再跑。
#      新老 tsc 的 module/moduleResolution 组合不同，先试新规范（node16），失败再退回 commonjs。
#      编译时统一使用 SDK 自带的最小宿主类型声明（shims/node.d.ts）——
#      SDK 零 npm 依赖，不该为了编译它而要求装 @types/node。
set -e
EX_DIR="$(cd "$(dirname "$0")" && pwd)"
SDK_DIR="$EX_DIR/../../sdk/typescript"
BUILD_DIR="${FLOWERIE_TS_BUILD_DIR:-$(mktemp -d)}"
mkdir -p "$BUILD_DIR"
cp "$SDK_DIR/flowerie_sdk.ts" "$BUILD_DIR/flowerie_sdk.ts"
# 拷到构建目录后把跨目录 import 改写成同目录（实测：GNU sed 下 [.] 字符类不匹配，必须用反斜杠转义）
sed 's#\.\./\.\./\.\./sdk/typescript/flowerie_sdk\.ts#./flowerie_sdk.ts#' "$EX_DIR/src/plugin.ts" > "$BUILD_DIR/plugin.ts"

NODE_MAJOR="$(node -e 'process.stdout.write(String(process.versions.node.split(".")[0]))' 2>/dev/null || echo 0)"

if [ "${FLOWERIE_FORCE_TSC:-0}" != "1" ] && node -e 'process.exit(process.features.typescript ? 0 : 1)'; then
  exec node "$BUILD_DIR/plugin.ts"
fi

if ! command -v tsc >/dev/null 2>&1; then
  echo "[flowerie] 需要支持直接执行 TS 的 Node 或 tsc（当前 node 主版本 $NODE_MAJOR）" >&2
  exit 1
fi
sed 's/\.ts"/"/g' "$BUILD_DIR/plugin.ts" > "$BUILD_DIR/plugin_cjs.ts"

set -- "$BUILD_DIR/plugin_cjs.ts" "$BUILD_DIR/flowerie_sdk.ts"
# NODE_PATH 中的 @types/node 不一定对临时目录里的 tsc 可见。只加载 SDK 自带的声明。
mkdir -p "$BUILD_DIR/type-roots"
cp "$SDK_DIR/shims/node.d.ts" "$BUILD_DIR/node.d.ts"
set -- "$@" "$BUILD_DIR/node.d.ts" --typeRoots "$BUILD_DIR/type-roots"

if ! tsc "$@" --target es2022 --module node16 --moduleResolution node16 --outDir "$BUILD_DIR/js" >&2; then
  tsc "$@" --target es2022 --module commonjs --outDir "$BUILD_DIR/js" >&2
fi
exec node "$BUILD_DIR/js/plugin_cjs.js"
