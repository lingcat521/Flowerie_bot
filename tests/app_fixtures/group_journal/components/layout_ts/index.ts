// 花璃群刊 · 排版组件（TypeScript 实现，契约 flowerie.journal.layout@1 的 render 方法）
//
// 逐句对应 §6.1：
// - 「把选好的标题和条目交给 TypeScript 排版插件」——本组件作为 plugin.call 的被调方，
//   经 TypeScript SDK（sdk/typescript/flowerie_sdk.ts）完成 Plugin Protocol v1 握手并
//   暴露 render；引擎按应用清单把「layout」别名路由到本组件。
// - 「排版只返回文本行」——render 是纯函数式排版：输入 {title, items}，输出 {lines}，
//   不发起任何引擎 action、不读写群知识、不落盘（manifest 无任何平台权限）。
//
// 排版契约（与 components/layout_go 同接口；结构同形、文本可不同）：
//   lines[0]        标题居中行（文本必含 title）
//   lines[1]        分隔线（纯符号行）
//   lines[2 + i]    第 i 个条目的编号行（以 "{i + 1}." 开头）
//   len(lines) === 2 + len(items)
import { FloweriePlugin, PluginCommError } from "../../../sdk/typescript/flowerie_sdk.ts";

const plugin = new FloweriePlugin({ pluginId: "layout_ts" });

/** 标题居中宽度（本实现的排版风格；替换实现可以用不同宽度/符号） */
const TITLE_WIDTH = 24;
const SEPARATOR = "═";

function asText(value: unknown, limit = 200): string {
  if (typeof value === "string") return value.slice(0, limit);
  if (value === undefined || value === null) return "";
  return String(value).slice(0, limit);
}

/** 按码点居中（中文宽度按 1 计，与 Go 版各排各的、文本允许不同） */
function center(text: string, width: number): string {
  const pad = Math.max(0, width - Array.from(text).length);
  const left = " ".repeat(Math.floor(pad / 2));
  return left + text + " ".repeat(pad - left.length);
}

plugin.expose("render", (req) => {
  const params = (req.params ?? {}) as Record<string, unknown>;
  if (typeof params.title !== "string" || !Array.isArray(params.items)) {
    throw new PluginCommError(
      "INVALID_ARGUMENT",
      "render 需要 {title: string, items: array}",
      { got: Object.keys(params) },
    );
  }
  const lines: string[] = [];
  lines.push("《" + center(params.title, TITLE_WIDTH) + "》");
  lines.push(SEPARATOR.repeat(TITLE_WIDTH));
  params.items.forEach((item, i) => {
    const entry = (item ?? {}) as Record<string, unknown>;
    const term = asText(entry.term, 120);
    const meaning = asText(entry.meaning, 400);
    lines.push(`${i + 1}. ${term}：${meaning}`);
  });
  return { lines };
});

plugin.run().catch((err: unknown) => {
  console.error(String(err));
  process.exit(1);
});
