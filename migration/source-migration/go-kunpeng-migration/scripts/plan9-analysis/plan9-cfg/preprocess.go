package main

import (
	"crypto/sha256"
	"errors"
	"fmt"
	"io"
	"maps"
	"os"
	"path/filepath"
	"slices"
	"strconv"
	"strings"
	"syscall"

	"sourcedock.dev/petrbalvin/gasm-sdk/lexer"
	"sourcedock.dev/petrbalvin/gasm-sdk/token"
)

// prepare.py 在隔离构建目录中将 Go 工具链的内置头文件编入提取器。
var builtinHeaders = map[string]string{}

const (
	maxHeaderBytes  = 1 << 20
	maxHeaders      = 128
	maxIncludeDepth = 16
	maxRepeatSteps  = 8192
)

type sourceLine struct {
	file string
	line int
}

type missingOperand struct {
	line  int // 展开后的行，须在语法树中对应唯一一条指令。
	at    sourceLine
	issue string
}

type preprocessor struct {
	root, entry, arch           string
	header                      *generatedHeader
	bodies                      map[string][]token.Token
	parameterized               map[string]bool
	work, textWork              int
	out                         *result
	source                      strings.Builder
	lines                       []sourceLine
	stack                       []string
	defined                     map[string]bool
	repeated                    map[string][]string
	headerBytes, headers, steps int
	userMacros, includeError    bool
	externalSource              bool
	missing                     []missingOperand
	macro                       macroIndex // 宏定义与调用实例的来源索引
	line                        int
}

// 逐分量打开项目根下的相对路径，既不查进程工作目录也不跟随目录或文件符号链接。
func readHeader(root, rel string, remaining int) ([]byte, error) {
	fd, err := syscall.Open(root, syscall.O_RDONLY|syscall.O_DIRECTORY|syscall.O_CLOEXEC|syscall.O_NOFOLLOW, 0)
	if err != nil {
		return nil, err
	}
	parts := strings.Split(rel, string(filepath.Separator))
	for i, part := range parts {
		flags := syscall.O_RDONLY | syscall.O_CLOEXEC | syscall.O_NOFOLLOW | syscall.O_NONBLOCK
		if i+1 < len(parts) {
			flags |= syscall.O_DIRECTORY
		}
		next, err := syscall.Openat(fd, part, flags, 0)
		syscall.Close(fd)
		if err != nil {
			return nil, err
		}
		fd = next
	}
	f := os.NewFile(uintptr(fd), rel)
	defer f.Close()
	st, err := f.Stat()
	if err != nil {
		return nil, err
	}
	if !st.Mode().IsRegular() {
		return nil, fmt.Errorf("expected a regular header")
	}
	return io.ReadAll(io.LimitReader(f, int64(remaining)+1))
}

func (p *preprocessor) include(name string) error {
	p.headers++
	if p.headers > maxHeaders || len(p.stack) >= maxIncludeDepth {
		return fmt.Errorf("include count or depth budget exceeded")
	}
	if filepath.IsAbs(name) || (filepath.Ext(name) != ".h" && filepath.Ext(name) != ".s") || strings.ContainsAny(name, "\\\x00") {
		return fmt.Errorf("expected a relative .h or .s file")
	}
	// cmd/asm 的查找目录始终是入口文件目录，即使当前正在处理嵌套头。
	rel := filepath.Join(filepath.Dir(p.entry), name)
	var data []byte
	var err error = os.ErrNotExist
	local := p.root != "" && filepath.IsLocal(p.entry) && filepath.IsLocal(rel)
	if local {
		data, err = readHeader(p.root, rel, maxHeaderBytes-p.headerBytes)
	}
	digests := p.out.Includes
	builtin := err != nil
	if builtin {
		if !errors.Is(err, os.ErrNotExist) {
			return fmt.Errorf("cannot resolve project include %q: %w", name, err)
		}
		if local {
			p.out.Missing[rel] = true
		}
		if name == "go_asm.h" && local {
			h, err := p.asmHeader()
			if err != nil {
				return err
			}
			p.header = h
			data, rel, digests = []byte(h.text), p.arch+":"+rel, p.out.Derived
		} else {
			content, ok := builtinHeaders[name]
			if !ok {
				return fmt.Errorf("cannot resolve project include %q: %w", name, err)
			}
			data, rel, digests = []byte(content), name, p.out.Builtins
		}
	}
	p.headerBytes += len(data)
	if p.headerBytes > maxHeaderBytes {
		return fmt.Errorf("include byte budget exceeded")
	}
	if slices.Contains(p.stack, rel) {
		return fmt.Errorf("include cycle at %q", rel)
	}
	hash := fmt.Sprintf("%x", sha256.Sum256(data))
	if prev, ok := digests[rel]; ok && prev != hash {
		return fmt.Errorf("header %q changed during extraction", rel)
	}
	digests[rel] = hash
	p.externalSource = p.externalSource || !builtin
	if err := p.file(rel, string(data), builtin); err != nil {
		return err
	}
	// 在 go_asm.h 之前定义、之后展开的宏也必须检查，避免未解析名称被当成地址符号。
	if builtin && name == "go_asm.h" {
		for _, key := range slices.Sorted(maps.Keys(p.bodies)) {
			if err := p.checkGenerated(p.bodies[key]); err != nil {
				return err
			}
		}
	}
	return nil
}

func (p *preprocessor) checkGenerated(tokens []token.Token) error {
	for _, x := range tokens {
		if x.Kind == token.Ident && !p.defined[x.Text] && p.header.unresolved(x.Text) {
			return fmt.Errorf("unproven go_asm.h definition %q", x.Text)
		}
	}
	return nil
}

// 只有入口文件的一行直接指令可隔离。指令名、标签、指令分隔符、宏和声明
// 都可能改变 TEXT 划分。禁止把未证明的操作数当成地址或立即数。
func (p *preprocessor) isolateOperand(line []token.Token, raw string, at sourceLine, err error) bool {
	if at.file != p.entry || p.userMacros || p.externalSource || len(line) < 2 ||
		line[0].Kind != token.Ident || p.defined["NOP"] || strings.ContainsAny(raw, "\r\n\\") {
		return false
	}
	switch line[0].Text {
	case "TEXT", "DATA", "GLOBL":
		return false
	}
	for i, x := range line {
		if x.Kind == token.Colon || x.Kind == token.Semicolon ||
			x.Kind == token.Ident && (p.defined[x.Text] || i == 0 && p.header.unresolved(x.Text)) {
			return false
		}
	}
	p.missing = append(p.missing, missingOperand{len(p.lines) + 1, at, err.Error()})
	// 只用于确定所属 TEXT。发布 CFG 前必须剔除整段函数，不能产生占位指令。
	p.emit("NOP", at)
	return true
}

func (p *preprocessor) emit(text string, at sourceLine) {
	p.source.WriteString(text)
	p.source.WriteByte('\n')
	for n := strings.Count(text, "\n"); n >= 0; n-- {
		p.lines = append(p.lines, at)
		at.line++
	}
}

// 只拆分形如 A; A; 的独立对象宏。每条语句仍由 SDK 展开并解析，另限整文件拆分总数。
func repetition(body []token.Token) []string {
	if len(body) < 4 || len(body)%2 != 0 {
		return nil
	}
	var names []string
	for i := 0; i < len(body); i += 2 {
		if body[i].Kind != token.Ident || body[i+1].Kind != token.Semicolon {
			return nil
		}
		names = append(names, body[i].Text)
	}
	return names
}

// SDK 的宏预算逐行重置。拆行前累计每个叶子宏及其全部对象宏依赖的展开成本。
// 带实参的宏不能用简单的词数界定替换成本，遇到它时不以拆行方式放大预算。
func (p *preprocessor) charge(name string, depth int) error {
	p.work++
	p.textWork += len(name)
	if p.parameterized[name] {
		return fmt.Errorf("cannot bound repeated parameterized macro %q", name)
	}
	if p.work > 1<<20 || p.textWork > 8<<20 || depth > 64 {
		return fmt.Errorf("repeated macro work budget exceeded")
	}
	for _, t := range p.bodies[name] {
		if t.Kind == token.Ident {
			if err := p.charge(t.Text, depth+1); err != nil {
				return err
			}
		} else {
			p.work++
			p.textWork += len(t.Text)
			if p.work > 1<<20 || p.textWork > 8<<20 {
				return fmt.Errorf("repeated macro work budget exceeded")
			}
		}
	}
	return nil
}

func (p *preprocessor) expand(name string, site token.Token, at sourceLine, depth int) error {
	p.steps++
	if p.steps > maxRepeatSteps || depth > 32 {
		return fmt.Errorf("repeated macro expansion budget exceeded")
	}
	if children := p.repeated[name]; children != nil {
		previous, pushed := p.macro.enter(name, site, at, len(p.lines)+1)
		defer func() { p.macro.leave(previous, pushed) }()
		for i, child := range children {
			if err := p.expand(child, p.childSite(name, i), at, depth+1); err != nil {
				return err
			}
		}
	} else {
		if err := p.charge(name, 0); err != nil {
			return err
		}
		p.emit(name+";", at)
		p.macro.leaf(name, site, len(p.lines))
	}
	return nil
}

func (p *preprocessor) condition(op string, args []token.Token) (bool, error) {
	if op == "if" {
		if len(args) == 1 && (args[0].Text == "0" || args[0].Text == "1") {
			return args[0].Text == "1", nil
		}
		op = "ifdef"
		if len(args) > 0 && args[0].Text == "!" {
			op, args = "ifndef", args[1:]
		}
		if len(args) != 4 || args[0].Text != "defined" || args[1].Kind != token.LParen || args[3].Kind != token.RParen {
			return false, fmt.Errorf("expected #if 0/1 or [!]defined(NAME)")
		}
		args = args[2:3]
	}
	if len(args) != 1 || args[0].Kind != token.Ident {
		return false, fmt.Errorf("malformed #%s", op)
	}
	return p.defined[args[0].Text] != (op == "ifndef"), nil
}

// stripInlineBlockComments 用等宽空白替换已闭合的 /*...*/ 块注释（保留换行与列号），
// 避免 gasm-sdk 把行内块注释当作语句分隔符而截断后续操作数；未闭合 /* 与 // 行注释保持原样。
func stripInlineBlockComments(raw string, baseOffset int, orig []token.Token) string {
	hasBlock := false
	for _, tok := range orig {
		if tok.Kind == token.Comment && len(tok.Text) >= 4 &&
			strings.HasPrefix(tok.Text, "/*") && strings.HasSuffix(tok.Text, "*/") {
			hasBlock = true
			break
		}
	}
	if !hasBlock {
		return raw
	}
	var b strings.Builder
	b.Grow(len(raw))
	pos := 0
	for _, tok := range orig {
		if tok.Kind != token.Comment || len(tok.Text) < 4 ||
			!strings.HasPrefix(tok.Text, "/*") || !strings.HasSuffix(tok.Text, "*/") {
			continue
		}
		s, e := tok.Pos.Offset-baseOffset, tok.End.Offset-baseOffset
		if s < pos || e > len(raw) {
			continue
		}
		b.WriteString(raw[pos:s])
		for _, r := range raw[s:e] {
			if r == '\r' || r == '\n' {
				b.WriteRune(r)
			} else {
				b.WriteByte(' ')
			}
		}
		pos = e
	}
	b.WriteString(raw[pos:])
	return b.String()
}

// 条件分支在访问头文件前求值。保留有效宏定义的原始拼写，避免改变参数列表和续行的含义。
func (p *preprocessor) file(file, src string, builtin bool) error {
	p.stack = append(p.stack, file)
	defer func() { p.stack = p.stack[:len(p.stack)-1] }()
	type branch struct{ parent, seenElse bool }
	var conditions []branch
	active := true
	tokens := lexer.Tokenize(src)
	start, offset, ln := 0, 0, 1
	for i, t := range tokens {
		if t.Kind != token.Newline && t.Kind != token.EOF {
			continue
		}
		raw, at := src[offset:t.Pos.Offset], sourceLine{file, ln}
		orig := tokens[start:i]
		emittedRaw := raw
		var directive []token.Token
		if len(orig) > 0 && orig[0].Kind == token.Hash {
			// 宏定义正文按 SDK 规则处理注释，须在 DeleteFunc 原地改写切片之前保留原始记号。
			directive = slices.Clone(orig)
		} else if len(orig) > 0 {
			emittedRaw = stripInlineBlockComments(raw, offset, orig)
		}
		line := slices.DeleteFunc(orig, func(x token.Token) bool { return x.Kind == token.Comment })
		start, offset, ln = i+1, t.End.Offset, t.End.Line
		if len(line) == 0 {
			continue
		}
		if file == p.entry {
			p.line = at.line
		}
		for j, x := range line {
			if x.Kind == token.Hash && j != 0 {
				return fmt.Errorf("%s:%d: embedded directive", file, x.Pos.Line)
			}
		}
		if active && p.header != nil && !builtin {
			if err := p.checkGenerated(line); err != nil {
				if p.isolateOperand(line, raw, at, err) {
					continue
				}
				p.includeError = true
				return fmt.Errorf("%s:%d: %w", file, at.line, err)
			}
		}
		if line[0].Kind != token.Hash {
			if !active {
				continue
			}
			name := line[0].Text
			if (len(line) == 1 || len(line) == 2 && line[1].Kind == token.Semicolon) && p.repeated[name] != nil {
				if err := p.expand(name, line[0], at, 0); err != nil {
					return err
				}
			} else {
				first := len(p.lines) + 1
				p.emit(emittedRaw, at)
				p.macro.scan(file, src, line, at, first)
			}
			continue
		}
		if len(line) < 2 || line[1].Kind != token.Ident {
			return fmt.Errorf("%s:%d: malformed directive", file, at.line)
		}
		op, args := line[1].Text, line[2:]
		switch op {
		case "if", "ifdef", "ifndef":
			truth, err := p.condition(op, args)
			if err != nil {
				return fmt.Errorf("%s:%d: %w", file, at.line, err)
			}
			conditions = append(conditions, branch{parent: active})
			active = active && truth
		case "else", "endif":
			if len(args) != 0 || len(conditions) == 0 {
				return fmt.Errorf("%s:%d: unexpected #%s", file, at.line, op)
			}
			top := &conditions[len(conditions)-1]
			if op == "else" {
				if top.seenElse {
					return fmt.Errorf("%s:%d: duplicate #else", file, at.line)
				}
				top.seenElse = true
				active = top.parent && !active
			} else {
				active = top.parent
				conditions = conditions[:len(conditions)-1]
			}
		case "define", "undef":
			if len(args) == 0 || args[0].Kind != token.Ident || op == "undef" && len(args) != 1 {
				return fmt.Errorf("%s:%d: malformed #%s", file, at.line, op)
			}
			if !active {
				continue
			}
			name := args[0].Text
			p.defined[name] = op == "define"
			p.repeated[name] = repetition(args[1:])
			p.bodies[name] = args[1:]
			p.parameterized[name] = len(args) > 1 && args[1].Kind == token.LParen && args[0].End.Offset == args[1].Pos.Offset
			p.userMacros = p.userMacros || !builtin
			p.emit(raw, at)
			p.macro.directive(op == "define", name, file, args[0], directive, src)
		case "include":
			if !active {
				continue
			}
			p.includeError = true
			if len(args) != 1 || args[0].Kind != token.String {
				return fmt.Errorf("%s:%d: malformed include", file, at.line)
			}
			name, err := strconv.Unquote(args[0].Text)
			if err == nil {
				err = p.include(name)
			}
			if err != nil {
				return fmt.Errorf("%s:%d: include: %w", file, at.line, err)
			}
			p.includeError = false
		default:
			return fmt.Errorf("%s:%d: unsupported #%s", file, at.line, op)
		}
	}
	if len(conditions) != 0 {
		return fmt.Errorf("%s: unclosed conditional", file)
	}
	return nil
}

func (p *preprocessor) location(line int) sourceLine {
	if line > 0 && line <= len(p.lines) {
		return p.lines[line-1]
	}
	return sourceLine{p.entry, line}
}

// CFG 的文件仍为显式选中的 .s。指令若来自头文件，另记该头文件与真实行号。
func (p *preprocessor) restore(fn *function) {
	// 指令此时仍带预处理源的行列，先关联宏来源，再改回原始行号。
	p.macro.attach(fn)
	at := p.location(fn.Line)
	fn.Line = at.line
	if at.file != p.entry {
		fn.SourceFile = at.file
	}
	for i := range fn.Blocks {
		b := &fn.Blocks[i]
		b.StartLine, b.EndLine = p.location(b.StartLine).line, p.location(b.EndLine).line
		for j := range b.Instructions {
			ins := &b.Instructions[j]
			at := p.location(ins.Line)
			ins.Line = at.line
			if at.file != p.entry {
				ins.SourceFile = at.file
			}
		}
	}
	for i := range fn.Edges {
		e := &fn.Edges[i]
		if fn.MacroIncomplete && e.TargetKind == "pc-relative" {
			e.To, e.TargetLine, e.UnresolvedReason = "", 0, "pc-relative-target"
		}
		e.Line, e.TargetLine = p.location(e.Line).line, p.location(e.TargetLine).line
	}
}
