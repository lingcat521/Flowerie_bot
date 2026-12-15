#!/bin/sh
# TypeScript 示例插件入口（runtime=exec：入口文件即进程）。
#
# 两种运行方式（自动选择）：
#   1. 支持直接执行 TS 的 Node：直接执行 .ts（类型擦除），零构建；
#   2. 未开启类型擦除的 Node（例如 CI 上的 v20）：用 tsc 编译成 JavaScript 再跑。
#      新老 tsc 的 module/moduleResolution 组合不同，先试新规范（node16），失败再退回 commonjs。
#      编译时统一使用 SDK 自带的最小宿主类型声明（shims/node.d.ts）——
#      SDK 零 npm 依赖，不该为了编译它而要求装 @types/node。
#
# SDK 定位顺序：
#   1. 环境变量 FLOWERIE_SDK_TS（指向 sdk/typescript 目录或其中的 flowerie_sdk.ts）；
#   2. 仓库布局 examples/typescript-plugin ../../sdk/typescript；
#   3. 插件目录内自带副本 <plugin>/sdk/typescript（按 README 复制时使用）。
set -e
EX_DIR="$(cd "$(dirname "$0")" && pwd)"
SDK_DIR="${FLOWERIE_SDK_TS:-}"
if [ -n "$SDK_DIR" ]; then
  if [ -d "$SDK_DIR" ]; then
    SDK_CAND="$SDK_DIR"
  else
    SDK_CAND="$(dirname "$SDK_DIR")"
  fi
  if [ ! -f "$SDK_CAND/flowerie_sdk.ts" ]; then
    echo "[flowerie] FLOWERIE_SDK_TS 无效：找不到 $SDK_CAND/flowerie_sdk.ts" >&2
    exit 1
  fi
  SDK_DIR="$SDK_CAND"
else
  SDK_DIR=""
  for cand in "$EX_DIR/../../sdk/typescript" "$EX_DIR/../sdk/typescript" "$EX_DIR/sdk/typescript"; do
    if [ -f "$cand/flowerie_sdk.ts" ]; then
      SDK_DIR="$cand"
      break
    fi
  done
  if [ -z "$SDK_DIR" ]; then
    echo "[flowerie] 找不到 TypeScript SDK（flowerie_sdk.ts）。请设置 FLOWERIE_SDK_TS=/path/to/sdk/typescript（或直接指向 flowerie_sdk.ts），或按 README 把 sdk/typescript 复制到插件目录的 sdk/typescript/ 下。" >&2
    exit 1
  fi
fi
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
