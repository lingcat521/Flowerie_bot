#!/bin/sh
# layout_ts 的构建（参照 examples/multilang-sdk/typescript/build.sh）：
#   - 把仓库 SDK（sdk/typescript/flowerie_sdk.ts）物化进组件目录的 .build/，
#     让组件被整体拷到仓库外（安装/测试）时仍可构建，不在运行期回读仓库；
#   - 支持直接执行 TS 的 Node 直接执行 .ts（类型擦除）；旧 Node 用 tsc 编译到 .build/js/。
#   - 任何一步失败都非零退出（缺工具链不是构建成功）。
set -eu

PLUGIN_DIR="$(cd "$(dirname "$0")" && pwd)"
BUILD="$PLUGIN_DIR/.build"
SDK_FILE="flowerie_sdk.ts"

# ---------- 1. 定位 TypeScript SDK 源码 ----------
SDK_DIR=""
if [ -n "${FLOWERIE_SDK_TS:-}" ] && [ -f "${FLOWERIE_SDK_TS}/${SDK_FILE}" ]; then
  SDK_DIR="$FLOWERIE_SDK_TS"
fi
if [ -z "$SDK_DIR" ] && [ -n "${FLOWERIE_REPO_ROOT:-}" ] \
   && [ -f "${FLOWERIE_REPO_ROOT}/sdk/typescript/${SDK_FILE}" ]; then
  SDK_DIR="$FLOWERIE_REPO_ROOT/sdk/typescript"
fi
if [ -z "$SDK_DIR" ]; then
  PROBE="$PLUGIN_DIR"
  LEVEL=0
  while [ "$LEVEL" -lt 8 ]; do
    if [ -f "$PROBE/sdk/typescript/${SDK_FILE}" ]; then
      SDK_DIR="$PROBE/sdk/typescript"
      break
    fi
    PROBE="$(dirname "$PROBE")"
    LEVEL=$((LEVEL + 1))
  done
fi
if [ -z "$SDK_DIR" ] && [ -n "${GITHUB_WORKSPACE:-}" ] \
   && [ -f "${GITHUB_WORKSPACE}/sdk/typescript/${SDK_FILE}" ]; then
  SDK_DIR="$GITHUB_WORKSPACE/sdk/typescript"
fi
if [ -z "$SDK_DIR" ]; then
  echo "[layout_ts] 找不到 TypeScript SDK：sdk/typescript/${SDK_FILE}。" >&2
  echo "             插件目录被拷到仓库外时请显式指定 FLOWERIE_SDK_TS=/path/to/sdk/typescript" >&2
  exit 1
fi
SDK_DIR="$(cd "$SDK_DIR" && pwd)"

# ---------- 2. 物化 SDK + 改写 import 为组件内相对路径 ----------
rm -rf "$BUILD"
mkdir -p "$BUILD"
cp "$SDK_DIR/${SDK_FILE}" "$BUILD/${SDK_FILE}"
sed 's#"[^"]*sdk/typescript/flowerie_sdk\.ts"#"./flowerie_sdk.ts"#' \
  "$PLUGIN_DIR/index.ts" > "$BUILD/index.ts"

# ---------- 3. 直接执行 or tsc 编译 ----------
if [ "${FLOWERIE_FORCE_TSC:-0}" != "1" ] && command -v node >/dev/null 2>&1; then
  NODE_MAJOR="$(node -e 'process.stdout.write(String(process.versions.node.split(".")[0]))' 2>/dev/null || echo 0)"
  if node -e 'process.exit(process.features.typescript ? 0 : 1)'; then
    echo "build ok: $BUILD/index.ts（node $NODE_MAJOR 直接执行 TS）"
    exit 0
  fi
fi
command -v tsc >/dev/null 2>&1 || { echo "[layout_ts] 需要支持直接执行 TS 的 Node 或 tsc" >&2; exit 1; }
# tsc 不带 .ts 后缀的模块说明符
sed 's/\.ts"/"/g' "$BUILD/index.ts" > "$BUILD/index_cjs.ts"
set -- "$BUILD/index_cjs.ts" "$BUILD/flowerie_sdk.ts"
# NODE_PATH 中的 @types/node 不一定对临时目录里的 tsc 可见。只加载 SDK 自带的声明。
mkdir -p "$BUILD/type-roots"
cp "$SDK_DIR/shims/node.d.ts" "$BUILD/node.d.ts"
set -- "$@" "$BUILD/node.d.ts" --typeRoots "$BUILD/type-roots"
tsc "$@" --target es2022 --module commonjs --outDir "$BUILD/js" >&2
echo "build ok: $BUILD/js/index_cjs.js"
