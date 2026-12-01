#!/bin/sh
# Java 示例插件入口（runtime=exec：入口文件即进程）。
# 用 javac 直接编译（不需要 Maven/Gradle）：把 SDK 两个源文件与示例一起编到构建树。
#
# 编译产物缓存：javac 单次约 2-4s，测试里每个 java 用例都会启动一次这个脚本。
# 构建目录默认落在 TMPDIR 下的固定路径（/storage/emulated 是 noexec，且不该污染仓库），
# 比对三个源文件 mtime，都比产物旧就直接 java，省掉重复编译。
set -e
EX_DIR="$(cd "$(dirname "$0")" && pwd)"
BUILD_DIR="${FLOWERIE_JAVA_BUILD_DIR:-${TMPDIR:-/tmp}/flowerie-java-build}"
CLASSES="$BUILD_DIR/classes"
STAMP="$CLASSES/.build-stamp"
JSON_SRC="$EX_DIR/../../sdk/java/src/main/java/dev/flowerie/sdk/Json.java"
SDK_SRC="$EX_DIR/../../sdk/java/src/main/java/dev/flowerie/sdk/FloweriePlugin.java"
PLUGIN_SRC="$EX_DIR/src/Plugin.java"

# 缓存命中：标记文件存在且比三个源码都新 -> 直接运行
if [ -f "$STAMP" ] && [ -f "$CLASSES/Plugin.class" ] \
   && [ "$STAMP" -nt "$JSON_SRC" ] && [ "$STAMP" -nt "$SDK_SRC" ] && [ "$STAMP" -nt "$PLUGIN_SRC" ]; then
    exec java -cp "$CLASSES" Plugin
fi

mkdir -p "$CLASSES"
javac -encoding UTF-8 -d "$CLASSES" "$JSON_SRC" "$SDK_SRC" "$PLUGIN_SRC"
touch "$STAMP"
exec java -cp "$CLASSES" Plugin
