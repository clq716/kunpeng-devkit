package main

import (
	"fmt"
	"slices"
	"strings"
	"unicode/utf8"

	"sourcedock.dev/petrbalvin/gasm-sdk/token"
)

// 宏来源索引只登记宏定义、调用实例和它们在预处理源中的位置，不复制宏展开。
// 普通宏由 SDK 在 parser.ParseWithOptions(Expand: true) 中展开，展开记号一律盖上调用点
// 名字记号的行列（vendor parser/preproc.go 的 restamp），内层调用的位置被外层覆盖。
// 语句首记号的位置等于某次调用的名字记号位置时，该语句必属于这次调用。
// 只有预处理器自己拆分的重复宏（A; B; 形式的对象宏）逐层可知，其余内层调用不追踪。

// maxMacroOriginRecords 限制一次提取登记的调用数，与 SDK 宏表的记号上限同一量级。
// 超出后不再登记，之后的指令没有 macro_id，所在函数标 macro_incomplete。
const maxMacroOriginRecords = 1 << 16

// 调用的归属方式。
const (
	macroDirect = "direct" // 展开不增减语句，每条指令对应模板的一条语句
	macroTraced = "traced" // 重复宏由预处理器拆分，下层每次调用另有记录
	macroOuter  = "outer"  // 内层还有改变语句结构的展开，指令只归属这次调用
)

// stamp 是预处理源中的行列，与 SDK 盖在展开记号上的位置同一坐标系。
type stamp struct{ line, column int }

type macroSite struct {
	def          *macroDefinition
	file         string
	line, column int
}

type macroDefinition struct {
	name    string
	file    string
	line    int
	column  int
	version int // 同名宏的第几次有效定义
	params  []string
	body    [][]token.Token
	kept    []token.Token // 删除注释后、拆分前的正文记号
	text    string
}

type macroArgument struct {
	Parameter string `json:"parameter"`
	Value     string `json:"value"`
}

type macroCall struct {
	def      *macroDefinition
	file     string
	line     int
	column   int
	instance int
	attrib   string
	args     []macroArgument
	inner    []*macroDefinition // 展开体内还会被 SDK 展开的宏定义
	parent   *macroCall
}

// macroClosure 是一份定义的正文里逐层引用到的宏，同一宏表版本内不变。
type macroClosure struct {
	table  int
	defs   []*macroDefinition
	simple bool // 引用到的都是只有一条语句的对象宏
}

type macroTemplate struct {
	ID         string     `json:"id"`
	Name       string     `json:"name"`
	File       string     `json:"file"`
	Line       int        `json:"line"`
	Column     int        `json:"column"`
	Version    int        `json:"version"`
	Parameters []string   `json:"parameters,omitempty"`
	Body       [][]string `json:"body"`
	Text       string     `json:"text"`
}

type macroCallInfo struct {
	ID          string          `json:"id"`
	Template    string          `json:"template"`
	File        string          `json:"file"`
	Line        int             `json:"line"`
	Column      int             `json:"column"`
	Instance    int             `json:"instance"`
	Arguments   []macroArgument `json:"arguments,omitempty"`
	Parent      string          `json:"parent,omitempty"`
	Origin      string          `json:"origin,omitempty"`
	Attribution string          `json:"attribution"`
	Inner       []string        `json:"inner,omitempty"`
	First       string          `json:"first"`
	Last        string          `json:"last"`
	Count       int             `json:"count"`
}

// macroIndex 零值可用，随预处理器的词法流登记定义与调用。
type macroIndex struct {
	defs      map[string]*macroDefinition // 与 SDK 宏表同步的当前有效定义
	versions  map[string]int
	instances map[macroSite]int
	stamps    map[stamp]*macroCall
	current   *macroCall // 重复宏展开栈的当前调用
	records   int
	suppress  int // 超出上限后，正在展开的子树不再登记
	dropLine  int // 开始不登记时的预处理源行号，0 表示未发生
	table     int // 宏表版本，每次定义或取消后加一
	closure   map[*macroDefinition]macroClosure
}

func (m *macroIndex) ensure() {
	if m.stamps == nil {
		m.defs = map[string]*macroDefinition{}
		m.versions = map[string]int{}
		m.instances = map[macroSite]int{}
		m.stamps = map[stamp]*macroCall{}
		m.closure = map[*macroDefinition]macroClosure{}
	}
}

// lookup 与 SDK 的 macroFor 相同：整名匹配，或选择符前缀命中的对象宏。
func (m *macroIndex) lookup(text string) (*macroDefinition, string) {
	if def := m.defs[text]; def != nil {
		return def, ""
	}
	if j := strings.IndexByte(text, '.'); j > 0 {
		if def := m.defs[text[:j]]; def != nil && def.params == nil {
			return def, text[j:]
		}
	}
	return nil, ""
}

// predefine 登记命令行 -D 的等价定义，位于入口文件第 1 行。
func (m *macroIndex) predefine(name, file string) {
	m.ensure()
	m.table++
	m.versions[name]++
	one := []token.Token{{Kind: token.Number, Text: "1"}}
	m.defs[name] = &macroDefinition{name: name, file: file, line: 1, column: 9, version: m.versions[name],
		body: [][]token.Token{one}, kept: one, text: "1"}
}

// directive 处理一条生效的 #define 或 #undef。raw 是该行含注释的原始记号。
// 预处理器只对以 '#' 开头的行保留 raw，其余写法会让 SDK 在该行报错，不发布函数。
func (m *macroIndex) directive(define bool, name, file string, nameTok token.Token, raw []token.Token, src string) {
	if !define {
		m.ensure()
		// SDK 对未定义的宏报错但不改表，这里同样不改。
		delete(m.defs, name)
		m.table++
		return
	}
	if raw == nil {
		return
	}
	m.define(name, file, nameTok, raw, src)
}

// define 按 SDK 的 define 规则登记一次有效定义：名字后紧邻左括号才是参数宏，
// 形参表不合格时 SDK 拒绝定义并保留原状态；正文删除块注释、在行注释处截断。
func (m *macroIndex) define(name, file string, nameTok token.Token, raw []token.Token, src string) {
	m.ensure()
	body := raw
	if i := slices.IndexFunc(raw, func(t token.Token) bool { return t.Pos == nameTok.Pos }); i >= 0 {
		body = raw[i+1:]
	}
	var params []string
	if len(body) > 0 && body[0].Kind == token.LParen && nameTok.End != nameTok.Pos &&
		body[0].Pos.Column == nameTok.Pos.Column+utf8.RuneCountInString(nameTok.Text) {
		formals, rest, ok := formalParameters(body)
		if !ok {
			return
		}
		params, body = formals, rest
	}
	statements, text, kept := macroStatements(body, src)
	m.table++
	m.versions[name]++
	m.defs[name] = &macroDefinition{name: name, file: file, line: nameTok.Pos.Line, column: nameTok.Pos.Column,
		version: m.versions[name], params: params, body: statements, kept: kept, text: text}
}

// formalParameters 读取参数宏的形参表，与 SDK 的 formalList 相同：标识符以单个逗号分隔，
// 空参数、尾逗号、变长写法和未闭合的列表都不合格。
func formalParameters(body []token.Token) (args []string, rest []token.Token, ok bool) {
	expectName := true
	for i := 1; ; i++ {
		if i >= len(body) {
			return nil, nil, false
		}
		switch body[i].Kind {
		case token.RParen:
			if expectName && len(args) > 0 {
				return nil, nil, false
			}
			if args == nil {
				args = []string{}
			}
			return args, body[i+1:], true
		case token.Ident:
			if !expectName || strings.ContainsRune(body[i].Text, '.') {
				return nil, nil, false
			}
			args = append(args, body[i].Text)
			expectName = false
		case token.Comma:
			if expectName {
				return nil, nil, false
			}
			expectName = true
		default:
			return nil, nil, false
		}
	}
}

// macroStatements 按 SDK 存储正文的规则拆出语句：块注释删除，行注释起截断，
// 续行和分号都是语句边界，空语句丢弃。另返回逐字原文和拆分前的记号。
func macroStatements(body []token.Token, src string) ([][]token.Token, string, []token.Token) {
	kept := make([]token.Token, 0, len(body))
	for _, t := range body {
		if t.Kind == token.Comment {
			if strings.HasPrefix(t.Text, "//") {
				break
			}
			continue
		}
		kept = append(kept, t)
	}
	var statements [][]token.Token
	var current []token.Token
	flush := func() {
		if len(current) > 0 {
			statements = append(statements, current)
			current = nil
		}
	}
	for i, t := range kept {
		if i > 0 && t.Pos.Line != kept[i-1].Pos.Line {
			flush()
		}
		if t.Kind == token.Semicolon {
			flush()
			continue
		}
		current = append(current, t)
	}
	flush()
	text := ""
	if len(kept) > 0 {
		text = src[kept[0].Pos.Offset:kept[len(kept)-1].End.Offset]
	}
	return statements, text, kept
}

// scan 登记一行源码里 SDK 会展开的调用。对象宏按整名或选择符前缀匹配；参数宏必须紧跟
// 左括号，实参读完后从右括号之后继续，实参内部不按顶层调用处理。first 是这一行在
// 预处理源中的首行号。
func (m *macroIndex) scan(file, src string, line []token.Token, at sourceLine, first int) {
	if len(m.defs) == 0 {
		return
	}
	for i := 0; i < len(line); {
		t := line[i]
		if t.Kind != token.Ident {
			i++
			continue
		}
		def, _ := m.lookup(t.Text)
		if def == nil {
			i++
			continue
		}
		site := stamp{first + t.Pos.Line - at.line, t.Pos.Column}
		if def.params == nil {
			m.record(def, t.Pos, file, site, nil, src, following(line, i+1))
			i++
			continue
		}
		// 没有紧跟括号的参数宏保持原样，是一条普通语句。
		if i+1 >= len(line) || line[i+1].Kind != token.LParen {
			i++
			continue
		}
		actuals, end, ok := actualArguments(line, i)
		if !ok {
			return
		}
		// 实参个数不符时 SDK 报错并跳过这次调用。
		if len(actuals) == len(def.params) {
			if len(def.params) == 0 && len(actuals) == 1 && len(actuals[0]) == 0 {
				actuals = nil
			}
			m.record(def, t.Pos, file, site, actuals, src, following(line, end))
		}
		i = end
	}
}

// following 返回记号流里 end 处的记号，越界时是零值，表示记号流到此结束。
func following(line []token.Token, end int) token.Token {
	if end < len(line) {
		return line[end]
	}
	return token.Token{}
}

// actualArguments 读取 name 处调用的实参，与 SDK 的 collectArgs 在同一行上的结果相同：
// 括号内的逗号不分隔实参，未闭合时返回 false。
func actualArguments(line []token.Token, name int) (args [][]token.Token, end int, ok bool) {
	var current []token.Token
	nesting, started := 0, false
	for k := name + 1; k < len(line); k++ {
		t := line[k]
		if !started {
			started = true
			continue
		}
		switch t.Kind {
		case token.LParen:
			nesting++
			current = append(current, t)
		case token.RParen:
			if nesting == 0 {
				return append(args, current), k + 1, true
			}
			nesting--
			current = append(current, t)
		case token.Comma:
			if nesting == 0 {
				args = append(args, current)
				current = nil
				continue
			}
			current = append(current, t)
		default:
			current = append(current, t)
		}
	}
	return nil, 0, false
}

// full 在登记数达到上限时记下起始行，之后不再登记。
func (m *macroIndex) full(line int) bool {
	if m.dropLine != 0 {
		return true
	}
	if m.records < maxMacroOriginRecords {
		return false
	}
	m.dropLine = line
	return true
}

// enter 进入一次重复宏的展开，返回之前的当前调用和是否已登记。
// 超出记录上限或定义缺失时整棵子树不再登记，避免把下层调用挂到更外层。
func (m *macroIndex) enter(name string, site token.Token, at sourceLine, line int) (*macroCall, bool) {
	previous := m.current
	m.ensure()
	if m.full(line) {
		m.suppress++
		return previous, false
	}
	def := m.defs[name]
	if def == nil {
		m.suppress++
		return previous, false
	}
	file := at.file
	if previous != nil {
		file = previous.def.file
	}
	call := m.newCall(def, site.Pos, file, nil, "", token.Token{})
	// 下层调用另有记录，不列未追踪的内层。
	call.attrib, call.inner, call.parent, m.current = macroTraced, nil, previous, call
	return previous, true
}

func (m *macroIndex) leave(previous *macroCall, pushed bool) {
	if !pushed {
		m.suppress--
	}
	m.current = previous
}

// leaf 登记预处理器拆出的一行 `name;`。name 是对象宏时它自己是一次调用，
// 否则这一行就是父宏正文的记号，归父调用。
func (m *macroIndex) leaf(name string, site token.Token, line int) {
	if m.suppress > 0 || m.current == nil || m.full(line) {
		return
	}
	at := stamp{line, 1}
	if def := m.defs[name]; def != nil && def.params == nil {
		// 拆出的一行是 `name;`，正文之后紧跟分号。
		call := m.newCall(def, site.Pos, m.current.def.file, nil, "", token.Token{Kind: token.Semicolon})
		call.parent = m.current
		m.stamps[at] = call
		return
	}
	m.stamps[at] = m.current
}

// record 登记预处理源 at 处的一次调用，trailing 是调用之后紧跟的记号。超出记录上限后不再登记。
func (m *macroIndex) record(def *macroDefinition, site token.Position, file string, at stamp, actuals [][]token.Token, src string, trailing token.Token) {
	if m.full(at.line) {
		return
	}
	m.stamps[at] = m.newCall(def, site, file, actuals, src, trailing)
}

// newCall 建立一条调用记录并计入同位置实例序号。
func (m *macroIndex) newCall(def *macroDefinition, site token.Position, file string, actuals [][]token.Token, src string, trailing token.Token) *macroCall {
	m.records++
	key := macroSite{def: def, file: file, line: site.Line, column: site.Column}
	m.instances[key]++
	inner, structural := m.innerOf(def, actuals, trailing)
	call := &macroCall{def: def, file: file, line: site.Line, column: site.Column, instance: m.instances[key],
		attrib: macroOuter, inner: inner, args: macroArguments(def.params, actuals, src)}
	if structural {
		call.attrib = macroDirect
	}
	return call
}

func macroArguments(params []string, actuals [][]token.Token, src string) []macroArgument {
	if len(params) == 0 || len(params) != len(actuals) {
		return nil
	}
	args := make([]macroArgument, len(params))
	for i, name := range params {
		value := ""
		if n := len(actuals[i]); n > 0 {
			value = src[actuals[i][0].Pos.Offset:actuals[i][n-1].End.Offset]
		}
		args[i] = macroArgument{Parameter: name, Value: value}
	}
	return args
}

// innerOf 返回这次展开体内还会被 SDK 展开的宏定义，以及展开是否保持语句结构。
// 保持的条件：引用到的都是只有一条语句的对象宏，每个实参非空且不含分号。
// 这时不增减语句，每条指令对应模板的一条语句；其余情况只保证外层实例。
// trailing 是调用之后紧跟的记号，零值表示记号流到此结束。
func (m *macroIndex) innerOf(def *macroDefinition, actuals [][]token.Token, trailing token.Token) ([]*macroDefinition, bool) {
	var inner []*macroDefinition
	seen := map[*macroDefinition]bool{def: true}
	structural := true
	add := func(target *macroDefinition) {
		c := m.closureOf(target)
		for _, d := range append([]*macroDefinition{target}, c.defs...) {
			if !seen[d] {
				seen[d] = true
				inner = append(inner, d)
			}
		}
		structural = structural && c.simple && target.params == nil && len(target.body) == 1
	}
	for _, target := range m.bodyReferences(def, trailing, true) {
		add(target)
	}
	for j, actual := range actuals {
		if j >= len(def.params) {
			break
		}
		if len(actual) == 0 {
			structural = false // 空实参可能让只含形参的语句消失
		}
		for q, tok := range actual {
			structural = structural && tok.Kind != token.Semicolon
			// 实参最后一个记号之后接什么取决于它在正文里的位置，按未知处理。
			m.addInvoked(tok, following(actual, q+1), q+1 < len(actual), def, add)
		}
	}
	// 形参嵌在选择符拼写里时，SDK 把替换值的首或尾记号与后缀拼成一个记号后再查宏。
	for _, tok := range def.kept {
		if tok.Kind != token.Ident || !strings.Contains(tok.Text, ".") || !compoundParameter(tok.Text, def.params) {
			continue
		}
		parts := strings.Split(tok.Text, ".")
		if j := slices.Index(def.params, parts[0]); j >= 0 && j < len(actuals) && len(actuals[j]) > 0 {
			m.addInvoked(actuals[j][len(actuals[j])-1], token.Token{}, false, def, add)
		} else if j < 0 {
			if target, _ := m.lookup(parts[0]); target != nil && target.params == nil {
				add(target)
			}
		}
	}
	return inner, structural
}

// addInvoked 在 tok 是会被展开的宏时调用 add。known 为真时 next 是 tok 之后的记号。
func (m *macroIndex) addInvoked(tok, next token.Token, known bool, def *macroDefinition, add func(*macroDefinition)) {
	if tok.Kind == token.Ident && m.mayInvoke(tok, next, known, def) {
		target, _ := m.lookup(tok.Text)
		add(target)
	}
}

// closureOf 返回 def 正文里逐层引用到的宏。同一宏表版本下每个定义只算一次。
// 内层定义的正文之后接什么未知，按会展开处理。
func (m *macroIndex) closureOf(def *macroDefinition) *macroClosure {
	if c, ok := m.closure[def]; ok && c.table == m.table {
		return &c
	}
	c := macroClosure{table: m.table, simple: true}
	seen := map[*macroDefinition]bool{def: true}
	pending := []*macroDefinition{def}
	for len(pending) > 0 {
		current := pending[0]
		pending = pending[1:]
		for _, target := range m.bodyReferences(current, token.Token{}, false) {
			if seen[target] {
				continue
			}
			seen[target] = true
			c.defs = append(c.defs, target)
			if target.params != nil || len(target.body) != 1 {
				c.simple = false
			}
			pending = append(pending, target)
		}
	}
	m.closure[def] = c
	return &c
}

// bodyReferences 返回 def 正文整记号里会被 SDK 展开的宏，按首次出现排序。
// 形参由实参替换，在 innerOf 里另算。
func (m *macroIndex) bodyReferences(def *macroDefinition, trailing token.Token, known bool) []*macroDefinition {
	var found []*macroDefinition
	seen := map[*macroDefinition]bool{}
	for k, tok := range def.kept {
		if tok.Kind != token.Ident || slices.Index(def.params, tok.Text) >= 0 {
			continue
		}
		var next token.Token
		if k+1 < len(def.kept) {
			next, known = def.kept[k+1], true
		} else {
			next = trailing
		}
		if m.mayInvoke(tok, next, known, def) {
			if target, _ := m.lookup(tok.Text); target != nil && !seen[target] {
				seen[target] = true
				found = append(found, target)
			}
		}
	}
	return found
}

// mayInvoke 判断记号 tok 是否会被 SDK 展开。对象宏总会展开。参数宏由记号流里紧跟的
// 记号决定：known 为真时 followed 是确定的下一个记号，零值表示记号流到此结束；
// 后继未知、是形参或另一个宏时，结果取决于替换，按会展开处理。
func (m *macroIndex) mayInvoke(tok, followed token.Token, known bool, def *macroDefinition) bool {
	target, _ := m.lookup(tok.Text)
	if target == nil {
		return false
	}
	if target.params == nil || followed.Kind == token.LParen {
		return true
	}
	if !known {
		return true
	}
	if followed.Kind == token.Ident {
		if next, _ := m.lookup(followed.Text); next != nil || slices.Index(def.params, followed.Text) >= 0 {
			return true
		}
	}
	return false
}

// compoundParameter 报告选择符拼写里是否有形参。
func compoundParameter(text string, params []string) bool {
	for _, part := range strings.Split(text, ".") {
		if slices.Contains(params, part) {
			return true
		}
	}
	return false
}

func (d *macroDefinition) info(id string) macroTemplate {
	body := make([][]string, len(d.body))
	for i, statement := range d.body {
		texts := make([]string, len(statement))
		for j, t := range statement {
			texts[j] = t.Text
		}
		body[i] = texts
	}
	return macroTemplate{ID: id, Name: d.name, File: d.file, Line: d.line, Column: d.column, Version: d.version,
		Parameters: d.params, Body: body, Text: d.text}
}

type macroSpan struct {
	first, last     int
	firstID, lastID string
	count           int
}

// attach 在 restore 改写行号之前调用，此时指令的 line、column 还是预处理源中的位置。
// 每个函数只发布它的指令引用到的调用及其祖先，按指令顺序编号：父调用先于子调用。
func (m *macroIndex) attach(fn *function) {
	ids := map[*macroCall]string{}
	templates := map[*macroDefinition]string{}
	spans := map[*macroCall]*macroSpan{}
	var uses []*macroDefinition
	var calls []*macroCall
	publish := func(d *macroDefinition) {
		if templates[d] == "" {
			templates[d] = fmt.Sprintf("t%d", len(templates)+1)
			uses = append(uses, d)
		}
	}
	next := 0
	for bi := range fn.Blocks {
		for ii := range fn.Blocks[bi].Instructions {
			ins := &fn.Blocks[bi].Instructions[ii]
			ordinal, ident := next, ins.ID
			next++
			call, found := m.stamps[stamp{ins.Line, ins.Column}]
			if !found {
				// 上限所在行之后无法再区分宏展开与普通指令，只标明来源不完整。
				fn.MacroIncomplete = fn.MacroIncomplete || m.dropLine != 0 && ins.Line >= m.dropLine
				continue
			}
			// 自最外层到本次调用逐层发布，尚未发布的祖先先于本次调用。
			var chain []*macroCall
			for c := call; c != nil && ids[c] == ""; c = c.parent {
				chain = append(chain, c)
			}
			for i := len(chain) - 1; i >= 0; i-- {
				c := chain[i]
				ids[c] = fmt.Sprintf("m%d", len(ids)+1)
				publish(c.def)
				// 内层宏的定义随调用一起发布，缺失的层次可以回查。
				for _, d := range c.inner {
					publish(d)
				}
				calls = append(calls, c)
			}
			ins.MacroID = ids[call]
			for c := call; c != nil; c = c.parent {
				span := spans[c]
				if span == nil {
					span = &macroSpan{first: ordinal, firstID: ident}
					spans[c] = span
				}
				span.last, span.lastID, span.count = ordinal, ident, span.count+1
			}
		}
	}
	if len(calls) == 0 {
		return
	}
	fn.MacroTemplates = make([]macroTemplate, 0, len(uses))
	for _, def := range uses {
		fn.MacroTemplates = append(fn.MacroTemplates, def.info(templates[def]))
	}
	fn.MacroCalls = make([]macroCallInfo, 0, len(calls))
	for _, c := range calls {
		span := spans[c]
		info := macroCallInfo{ID: ids[c], Template: templates[c.def], File: c.file, Line: c.line, Column: c.column,
			Instance: c.instance, Arguments: c.args, Attribution: c.attrib,
			First: span.firstID, Last: span.lastID, Count: span.count}
		for _, d := range c.inner {
			info.Inner = append(info.Inner, templates[d])
		}
		if c.parent != nil {
			root := c.parent
			for root.parent != nil {
				root = root.parent
			}
			info.Parent, info.Origin = ids[c.parent], ids[root]
		}
		fn.MacroCalls = append(fn.MacroCalls, info)
	}
}

// childSite 返回重复宏正文中第 i 个子调用名字记号的位置。
func (p *preprocessor) childSite(name string, i int) token.Token {
	if body := p.bodies[name]; 2*i < len(body) {
		return body[2*i]
	}
	return token.Token{}
}
