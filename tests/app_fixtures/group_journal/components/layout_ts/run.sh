#!/bin/sh
# layout_ts 的入口（manifest.runtime=exec：entry 文件即插件进程，由引擎直接 exec）。
#
# 只 exec build.sh 的产物；产物不存在就明确报错退出 ——
# 绝不静默成功（不在运行期隐式构建、不假装插件起来了）。
set -eu

PLUGIN_DIR="$(cd "$(dirname "$0")" && pwd)"

# 优先用 tsc 产物（旧 Node 环境）；其次 Node >= 22.6 直接执行 TS。
if [ -f "$PLUGIN_DIR/.build/js/index_cjs.js" ]; then
  exec node "$PLUGIN_DIR/.build/js/index_cjs.js"
fi
if [ -f "$PLUGIN_DIR/.build/index.ts" ]; then
  exec node "$PLUGIN_DIR/.build/index.ts"
fi
echo "[layout_ts] 构建产物不存在：$PLUGIN_DIR/.build/index.ts" >&2
echo "[layout_ts] 请先在组件目录运行 ./build.sh（需要 Node >= 22.6 或 tsc）" >&2
exit 3
