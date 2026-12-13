// 花璃群刊 · 排版组件（Go 实现的可替换排版器，契约 flowerie.journal.layout@1 render）
//
// 逐句对应 §6.1：
// - 「下一版想换成另一位作者写的 Go 排版器 …… 先用同一份草稿试排，再启用」——
//   本组件与 layout_ts 提供**同一份契约**的 render，由另一位作者仅凭 services.json
//   与 SDK 文档实现（main.go 只用 sdk/go/flowerie 的握手与 plugin.call 被调路径）。
// - 「排版只返回文本行」——render 是纯函数：输入 {title, items}，输出 {lines}，
//   不发起引擎 action、不读写群知识（manifest 无任何平台权限）。
//
// 排版契约（与 components/layout_ts 同接口；结构同形、文本可不同）：
//
//	lines[0]     标题居中行（文本必含 title）
//	lines[1]     分隔线（纯符号行）
//	lines[2+i]   第 i 个条目的编号行（以 "{i+1}." 开头）
//	len(lines) == 2 + len(items)
package main

import (
	"fmt"
	"strings"
	"unicode/utf8"

	"github.com/lingcat521/Flowerie_bot/sdk/go/flowerie"
)

// 本实现的排版风格（与 TS 版不同：居中宽度与分隔符都可以不同——「文本可不同」）
const (
	titleWidth = 20
	separator  = "─"
)

func asText(value any, limit int) string {
	switch v := value.(type) {
	case string:
		return trunc(v, limit)
	case nil:
		return ""
	default:
		return trunc(fmt.Sprint(v), limit)
	}
}

func trunc(s string, limit int) string {
	if utf8.RuneCountInString(s) <= limit {
		return s
	}
	runes := []rune(s)
	return string(runes[:limit])
}

// 按文字宽度居中（中文按 1 计，与 TS 版各排各的）
func center(text string, width int) string {
	pad := width - utf8.RuneCountInString(text)
	if pad <= 0 {
		return text
	}
	left := strings.Repeat(" ", pad/2)
	return left + text + strings.Repeat(" ", pad-pad/2)
}

func renderDraft(params map[string]any) ([]string, error) {
	title, titleOK := params["title"].(string)
	items, itemsOK := params["items"].([]any)
	if !titleOK || !itemsOK {
		return nil, fmt.Errorf("render 需要 {title: string, items: array}")
	}
	lines := []string{
		"《 " + center(title, titleWidth) + " 》",
		strings.Repeat(separator, titleWidth),
	}
	for i, item := range items {
		entry, _ := item.(map[string]any)
		lines = append(lines, fmt.Sprintf("%d. %s：%s", i+1,
			asText(entry["term"], 120), asText(entry["meaning"], 400)))
	}
	return lines, nil
}

func main() {
	plugin := flowerie.New()
	if err := plugin.Expose("render", func(request map[string]any) any {
		params, _ := request["params"].(map[string]any)
		if params == nil {
			params = map[string]any{}
		}
		lines, err := renderDraft(params)
		if err != nil {
			// handler 异常由 SDK 转成结构化 PLUGIN_ERROR（invokeHandler recover，不杀进程）
			panic(err.Error())
		}
		return map[string]any{"lines": lines}
	}); err != nil {
		panic(err)
	}
	if err := plugin.Run(); err != nil {
		panic(err)
	}
}
