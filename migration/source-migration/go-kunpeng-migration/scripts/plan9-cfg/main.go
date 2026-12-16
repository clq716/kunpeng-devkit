package main

import (
	"crypto/sha256"
	"encoding/json"
	"flag"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"slices"
	"strconv"
	"strings"

	"sourcedock.dev/petrbalvin/gasm-sdk/arch"
	"sourcedock.dev/petrbalvin/gasm-sdk/ast"
	"sourcedock.dev/petrbalvin/gasm-sdk/lexer"
	"sourcedock.dev/petrbalvin/gasm-sdk/parser"
	"sourcedock.dev/petrbalvin/gasm-sdk/token"
)

const parserVersion = "gasm-sdk v0.38.0 (bounded source preprocessing)"

type result struct {
	Module      string            `json:"module"`
	Revision    string            `json:"source_revision"`
	Parser      string            `json:"parser"`
	OS          string            `json:"goos"`
	Arch        string            `json:"goarch"`
	Status      string            `json:"status"`
	Files       []string          `json:"files"`
	FileDigests map[string]string `json:"source_sha256"`
	Functions   []function        `json:"functions"`
	Diagnostics []diagnostic      `json:"diagnostics"`
	Hosts       hostFacts         `json:"go_host_facts"`
	Build       buildOptions      `json:"build_context"`
}

type diagnostic struct {
	File    string `json:"file"`
	Line    int    `json:"line"`
	Kind    string `json:"kind"`
	Message string `json:"message"`
}

type function struct {
	ID     string    `json:"id"`
	Name   string    `json:"name"`
	File   string    `json:"file"`
	Arch   string    `json:"goarch"`
	Line   int       `json:"line"`
	Entry  string    `json:"entry"`
	Blocks []block   `json:"blocks"`
	Edges  []edge    `json:"edges"`
	Symbol asmSymbol `json:"symbol"`
	Flags  []string  `json:"text_flags,omitempty"`
	Frame  string    `json:"frame,omitempty"`
}

type block struct {
	ID           string        `json:"id"`
	StartLine    int           `json:"start_line"`
	EndLine      int           `json:"end_line"`
	Labels       []string      `json:"labels"`
	Instructions []instruction `json:"instructions"`
}

type instruction struct {
	Line     int          `json:"line"`
	Op       string       `json:"op"`
	Args     []string     `json:"args"`
	Text     string       `json:"text"`
	ID       string       `json:"id"`
	Column   int          `json:"column"`
	Operands []asmOperand `json:"operands"`
}

type edge struct {
	From             string `json:"from"`
	To               string `json:"to"`
	Kind             string `json:"kind"`
	Line             int    `json:"line"`
	Opcode           string `json:"opcode,omitempty"`
	Target           string `json:"target,omitempty"`
	TargetLine       int    `json:"target_line,omitempty"`
	TargetKind       string `json:"target_kind,omitempty"`
	UnresolvedReason string `json:"unresolved_reason,omitempty"`
}

type pathFlags []string

// String 将重复传入的路径参数拼接为逗号分隔字符串，满足 flag.Value 接口。
func (p *pathFlags) String() string { return strings.Join(*p, ", ") }

// Set 追加一个非空汇编源文件路径到参数列表。
func (p *pathFlags) Set(path string) error {
	if path == "" {
		return fmt.Errorf("empty source path")
	}
	*p = append(*p, path)
	return nil
}

// addDiagnostic 记录提取过程中的静态缺口诊断，并将整体结果状态降级为 partial。
func (out *result) addDiagnostic(file string, line int, kind, message string) {
	out.Diagnostics = append(out.Diagnostics, diagnostic{file, line, kind, message})
	out.Status = "partial"
}

// control 按架构和助记符家族识别控制流转移类型，避免仅凭首字母误判（如 arm64 BIC）。
func control(goarch, op string) string {
	switch op {
	case "CALL":
		return "call"
	case "JMP":
		return "jump"
	case "RET":
		return "return"
	case "UNDEF":
		return "trap"
	case "BYTE", "LONG", "WORD", "QUAD", "DWORD":
		return "opaque"
	}
	if goarch == "arm64" {
		switch op {
		case "B", "BR", "BRAA", "BRAB", "BRAAZ", "BRABZ":
			return "jump"
		case "BL", "BLR", "BLRAA", "BLRAB", "BLRAAZ", "BLRABZ":
			return "call"
		case "BEQ", "BNE", "BCS", "BHS", "BCC", "BLO", "BMI", "BPL", "BVS", "BVC",
			"BHI", "BLS", "BGE", "BLT", "BGT", "BLE",
			"B.EQ", "B.NE", "B.CS", "B.HS", "B.CC", "B.LO", "B.MI", "B.PL",
			"B.VS", "B.VC", "B.HI", "B.LS", "B.GE", "B.LT", "B.GT", "B.LE",
			"CBZ", "CBZW", "CBNZ", "CBNZW", "TBZ", "TBNZ":
			return "conditional"
		case "RETAA", "RETAB", "ERET", "ERETAA", "ERETAB", "DRPS":
			return "return"
		case "BRK", "HLT":
			return "trap"
		case "SVC", "HVC", "SMC":
			return "opaque"
		}
		if strings.HasPrefix(op, "B") || strings.HasPrefix(op, "CB") || strings.HasPrefix(op, "TB") {
			if _, known := arch.ForArch(arch.ARM64).Lookup(op); !known {
				return "opaque"
			}
		}
		return ""
	}
	switch op {
	case "CALLQ", "LCALL":
		return "call"
	case "JMPQ", "LJMP":
		return "jump"
	case "JA", "JAE", "JB", "JBE", "JC", "JCC", "JCS", "JE", "JEQ", "JG", "JGE",
		"JGT", "JHI", "JL", "JLE", "JLO", "JLS", "JLT", "JMI", "JNA", "JNAE",
		"JNB", "JNBE", "JNC", "JNE", "JNG", "JNGE", "JNL", "JNLE", "JNO", "JNP",
		"JNS", "JNZ", "JO", "JOC", "JOS", "JP", "JPC", "JPE", "JPL", "JPO", "JPS",
		"JS", "JZ", "JCXZ", "JECXZ", "JRCXZ", "JCXZW", "JCXZL", "JCXZQ",
		"LOOP", "LOOPE", "LOOPZ", "LOOPNE", "LOOPNZ", "XBEGIN":
		return "conditional"
	case "RETQ", "IRET", "IRETL", "IRETQ", "IRETW", "LRET", "LRETQ", "SYSRET", "SYSRETQ":
		return "return"
	case "UD2", "HLT", "INT3":
		return "trap"
	case "INT", "INTO", "SYSCALL", "SYSENTER", "SYSEXIT", "XABORT":
		return "opaque"
	}
	if strings.HasPrefix(op, "J") || strings.HasPrefix(op, "LOOP") {
		return "opaque"
	}
	return ""
}

type label struct {
	name string
	line int
}

type destination struct {
	block string
	line  int
}

// resolveTarget 解析跳转或调用指令的目标操作数，区分局部标签、外部符号、PC 相对与间接跳转。
func resolveTarget(e *edge, node *ast.Instr, targets map[string]destination, registers *arch.Table) {
	if len(node.Operands) == 0 {
		e.UnresolvedReason = "missing-target"
		return
	}
	switch e.Opcode {
	case "BR", "BRAA", "BRAB", "BRAAZ", "BRABZ", "BLR", "BLRAA", "BLRAB", "BLRAAZ", "BLRABZ":
		args := make([]string, 0, len(node.Operands))
		for _, operand := range node.Operands {
			args = append(args, operand.Raw)
		}
		e.Target = strings.Join(args, ", ")
		e.TargetKind, e.UnresolvedReason = "indirect", "indirect-target"
		return
	}
	operand := node.Operands[len(node.Operands)-1]
	e.Target = operand.Raw
	a := operand.Addr
	switch {
	case strings.HasPrefix(operand.Raw, "*"):
		e.TargetKind, e.UnresolvedReason = "indirect", "indirect-target"
	case a.Base == "PC" || (a.Sym != nil && a.Sym.Pseudo == "PC"):
		e.TargetKind, e.UnresolvedReason = "pc-relative", "pc-relative-target"
	case a.Base != "" || a.Index != "" || registers.IsRegister(operand.Raw):
		e.TargetKind, e.UnresolvedReason = "indirect", "indirect-target"
	case a.Sym != nil && a.Sym.Pseudo == "SB":
		// 已知外部符号边界，不指向当前函数内基本块。
		e.TargetKind = "symbol"
	case a.Sym != nil && a.Sym.Pseudo == "" && a.Sym.Pkg == "" &&
		!a.Sym.HasOff && !a.Sym.Static && a.Sym.ABI == "":
		e.TargetKind = "local-label"
		if target, ok := targets[a.Sym.Name]; ok {
			e.To, e.TargetLine = target.block, target.line
		} else {
			e.UnresolvedReason = "unknown-local-label"
		}
	default:
		e.UnresolvedReason = "unsupported-target"
	}
}

// partitionBlocks 根据标签与控制流指令边界切分函数基本块，并返回各块切片、边界下标与标签目标表。
func partitionBlocks(f *function, goarch string, ins []*ast.Instr, labels map[int][]label) ([]int, map[string]destination, error) {
	starts := []int{0}
	for i := 1; i < len(ins); i++ {
		if len(labels[i]) != 0 || control(goarch, strings.ToUpper(ins[i-1].Mnemonic.Text)) != "" {
			starts = append(starts, i)
		}
	}
	starts = append(starts, len(ins))

	targets := map[string]destination{}
	for i, start := range starts[:len(starts)-1] {
		end := starts[i+1]
		b := block{
			ID: fmt.Sprintf("b%03d", i), StartLine: ins[start].Pos().Line, EndLine: ins[end-1].Pos().Line,
			Labels: []string{}, Instructions: make([]instruction, 0, end-start),
		}
		for _, lab := range labels[start] {
			if _, exists := targets[lab.name]; exists {
				return nil, nil, fmt.Errorf("line %d: duplicate label %s in %s", lab.line, lab.name, f.Name)
			}
			b.Labels = append(b.Labels, lab.name)
			targets[lab.name] = destination{b.ID, lab.line}
			b.StartLine = min(b.StartLine, lab.line)
		}
		for ordinal, node := range ins[start:end] {
			op := strings.ToUpper(node.Mnemonic.Text)
			args := make([]string, 0, len(node.Operands))
			for _, operand := range node.Operands {
				args = append(args, operand.Raw)
			}
			repr := op
			if len(args) != 0 {
				repr += " " + strings.Join(args, ", ")
			}
			operands := make([]asmOperand, 0, len(node.Operands))
			for _, v := range node.Operands {
				operands = append(operands, operandFacts(v, goarch))
			}
			b.Instructions = append(b.Instructions, instruction{
				Line: node.Pos().Line, Column: node.Pos().Column, Op: op, Args: args, Text: repr,
				ID: fmt.Sprintf("%s/%s/i%d", f.ID, b.ID, ordinal), Operands: operands,
			})
		}
		f.Blocks = append(f.Blocks, b)
	}
	if trailing := labels[len(ins)]; len(trailing) > 0 {
		return nil, nil, fmt.Errorf("line %d: label %s has no following instruction", trailing[0].line, trailing[0].name)
	}
	return starts, targets, nil
}

// buildBlockEdges 根据每个基本块末尾指令的控制流语义构造跳转、条件、顺序与返回边。
func buildBlockEdges(f *function, goarch string, ins []*ast.Instr, starts []int, targets map[string]destination) {
	registers := arch.ForArch(arch.Arch(goarch))
	for i, b := range f.Blocks {
		node := ins[starts[i+1]-1]
		op := strings.ToUpper(node.Mnemonic.Text)
		from := edge{From: b.ID, Line: node.Pos().Line}
		follow := func(kind string) {
			e := from
			e.Kind = kind
			if i+1 < len(f.Blocks) {
				e.To = f.Blocks[i+1].ID
				e.TargetLine = f.Blocks[i+1].Instructions[0].Line
			} else {
				e.UnresolvedReason = "no-in-function-successor"
			}
			f.Edges = append(f.Edges, e)
		}
		switch kind := control(goarch, op); kind {
		case "jump", "conditional", "call":
			from.Opcode = op
			e := from
			e.Kind = kind
			if kind == "conditional" {
				e.Kind = "taken"
			}
			resolveTarget(&e, node, targets, registers)
			f.Edges = append(f.Edges, e)
			if kind == "conditional" {
				follow("fallthrough")
			} else if kind == "call" {
				follow("next")
			}
		case "return", "trap":
			from.Kind, from.Opcode = kind, op
			f.Edges = append(f.Edges, from)
		case "opaque":
			from.Kind, from.Opcode = "unresolved", op
			from.UnresolvedReason = "opaque-control-flow"
			f.Edges = append(f.Edges, from)
		default:
			follow("next")
		}
	}
}

// buildCFG 将单个 Plan 9 TEXT 函数 AST 节点转换为基本块控制流图结构。
func buildCFG(file, goarch string, text *ast.Text) (function, error) {
	f := function{File: file, Arch: goarch, Line: text.Pos().Line, Blocks: []block{}, Edges: []edge{}}
	if text.Name == nil || text.Name.Name == "" {
		return f, fmt.Errorf("TEXT has no symbol")
	}
	f.ID = goarch + ":" + file + ":" + text.Name.Raw
	f.Name = text.Name.Name
	f.Symbol = symbolFacts(text.Name)
	f.Flags = text.Flags
	if text.Frame != nil {
		f.Frame = text.Frame.Raw
	}

	var ins []*ast.Instr
	labels := map[int][]label{}
	for _, stmt := range text.Body {
		switch s := stmt.(type) {
		case *ast.Label:
			labels[len(ins)] = append(labels[len(ins)], label{s.Name.Text, s.Pos().Line})
		case *ast.Instr:
			switch strings.ToUpper(s.Mnemonic.Text) {
			case "FUNCDATA", "PCDATA", "PCALIGN", "PCALIGNMAX":
				continue
			}
			ins = append(ins, s)
		default:
			return f, fmt.Errorf("line %d: unexpected statement %T", stmt.Pos().Line, stmt)
		}
	}
	if len(ins) == 0 {
		return f, fmt.Errorf("%s has no executable instructions", f.Name)
	}
	starts, targets, err := partitionBlocks(&f, goarch, ins, labels)
	if err != nil {
		return f, err
	}
	f.Entry = f.Blocks[0].ID
	buildBlockEdges(&f, goarch, ins, starts, targets)
	return f, nil
}

type replacement struct {
	start int
	end   int
	text  string
}

// normalizedCondition 将简单 `#if 0/1` 或 `#if [!]defined(NAME)` 规整为 `#ifdef`/`#ifndef` 形式。
func normalizedCondition(args []token.Token, absentName string) (string, bool) {
	if len(args) == 1 {
		switch args[0].Text {
		case "0":
			return "#ifdef " + absentName, true
		case "1":
			return "#ifndef " + absentName, true
		}
	}
	directive := "#ifdef "
	if len(args) > 0 && args[0].Text == "!" {
		directive, args = "#ifndef ", args[1:]
	}
	if len(args) == 4 && args[0].Text == "defined" && args[1].Kind == token.LParen &&
		args[2].Kind == token.Ident && args[3].Kind == token.RParen {
		return directive + args[2].Text, true
	}
	return "", false
}

// safePreprocessor 启用预处理展开前按白名单校验所有 `#` 指令，仅放行内置 `textflag.h` 与简单条件宏。
func safePreprocessor(src string, file string, out *result) (string, bool) {
	tokens := lexer.Tokenize(src)
	identifiers := map[string]bool{}
	for _, t := range tokens {
		if t.Kind == token.Ident {
			identifiers[t.Text] = true
		}
	}
	absentName := "__PLAN9_CFG_ABSENT__"
	for identifiers[absentName] {
		absentName += "_"
	}
	offset := len(out.Diagnostics)
	var changes []replacement
	checkLine := func(line []token.Token) {
		for i, t := range line {
			if t.Kind == token.Hash && i != 0 {
				out.addDiagnostic(file, t.Pos.Line, "unsupported-directive",
					"macro-produced and embedded preprocessor directives are outside the source allowlist")
			}
		}
		if len(line) == 0 || line[0].Kind != token.Hash {
			return
		}
		line = slices.Clone(line)
		line = slices.DeleteFunc(line, func(t token.Token) bool { return t.Kind == token.Comment })
		if len(line) < 2 || line[1].Kind != token.Ident {
			out.addDiagnostic(file, line[0].Pos.Line, "unsupported-directive", "missing preprocessor directive name")
			return
		}
		first := line[0]
		switch line[1].Text {
		case "include":
			if len(line) == 3 && line[2].Kind == token.String {
				if header, err := strconv.Unquote(line[2].Text); err == nil && header == "textflag.h" {
					return
				}
			}
			out.addDiagnostic(file, first.Pos.Line, "unsupported-include",
				"only the built-in #include \"textflag.h\" is accepted")
		case "define", "undef", "ifdef", "ifndef":
			decl := line[1].Text
			if len(line) >= 3 && line[2].Kind == token.Ident && (decl == "define" || len(line) == 3) {
				return
			}
			out.addDiagnostic(file, first.Pos.Line, "unsupported-directive", "malformed #"+decl)
		case "else", "endif":
			if len(line) != 2 {
				out.addDiagnostic(file, first.Pos.Line, "unsupported-directive", "unexpected words after #"+line[1].Text)
			}
		case "if":
			last := line[len(line)-1]
			if rewritten, ok := normalizedCondition(line[2:], absentName); ok && first.Pos.Line == last.End.Line {
				changes = append(changes, replacement{first.Pos.Offset, last.End.Offset, rewritten})
				return
			}
			out.addDiagnostic(file, first.Pos.Line, "unsupported-directive",
				"#if requires a same-line literal 0/1 or [!]defined(NAME)")
		default:
			out.addDiagnostic(file, first.Pos.Line, "unsupported-directive", "unsupported #"+line[1].Text)
		}
	}
	start := 0
	for i, t := range tokens {
		if t.Kind == token.Newline || t.Kind == token.EOF {
			checkLine(tokens[start:i])
			start = i + 1
		}
	}
	if len(out.Diagnostics) != offset {
		return "", false
	}

	var rewritten strings.Builder
	start = 0
	for _, change := range changes {
		rewritten.WriteString(src[start:change.start])
		rewritten.WriteString(change.text)
		start = change.end
	}
	rewritten.WriteString(src[start:])
	return rewritten.String(), true
}

// extract 对单个汇编文件内容做白名单预处理、AST 解析并逐函数构建 CFG。
func (out *result) extract(file, goarch string, data []byte) {
	source, ok := safePreprocessor(string(data), file, out)
	if !ok {
		return
	}
	defines := map[string]string{"GOOS_linux": "", "GOARCH_" + goarch: ""}
	if goarch == "amd64" {
		defines[fmt.Sprintf("GOAMD64_v%d", out.Build.AMD64Level)] = ""
	}
	tree, errors := parser.ParseWithOptions(file, source, parser.Options{
		Expand: true, Predefines: defines,
	})
	badLines := []int{}
	for _, err := range errors {
		line := 0
		if diagnostic, ok := err.(parser.Error); ok {
			line = diagnostic.Pos.Line
		}
		out.addDiagnostic(file, line, "parse-error", err.Error())
		badLines = append(badLines, line)
	}
	// 无宏定义且仅含内置头文件时，单个 TEXT 内指令报错不影响其他 TEXT 独立提取。
	if len(errors) != 0 {
		if slices.Contains(badLines, 0) || tree == nil {
			return
		}
		for _, line := range strings.Split(source, "\n") {
			v := strings.TrimSpace(line)
			if strings.HasPrefix(v, "#") && v != `#include "textflag.h"` {
				return
			}
		}
		for _, n := range badLines {
			if n <= 0 || len(tree.Decls) == 0 || n < tree.Decls[0].Pos().Line {
				return
			}
		}
	}
	if len(tree.Orphans) != 0 {
		out.addDiagnostic(file, tree.Orphans[0].Pos().Line, "orphan-statement",
			fmt.Sprintf("%d assembly statements occur outside any TEXT", len(tree.Orphans)))
	}
	seen := map[string]bool{}
	for idx, decl := range tree.Decls {
		text, ok := decl.(*ast.Text)
		if !ok {
			continue
		}
		if len(badLines) > 0 {
			start := text.Pos().Line
			end := strings.Count(source, "\n") + 2
			if idx+1 < len(tree.Decls) {
				end = tree.Decls[idx+1].Pos().Line
			}
			if slices.ContainsFunc(badLines, func(n int) bool { return n >= start && n < end }) {
				continue
			}
		}
		f, err := buildCFG(file, goarch, text)
		if err != nil {
			out.addDiagnostic(file, f.Line, "function-error", err.Error())
			continue
		}
		if seen[f.ID] {
			out.addDiagnostic(file, f.Line, "function-error", "duplicate TEXT "+f.Name)
			continue
		}
		seen[f.ID] = true
		for _, edge := range f.Edges {
			if edge.UnresolvedReason != "" {
				out.Status = "partial"
			}
		}
		out.Functions = append(out.Functions, f)
	}
}

// displayPath 优先返回相对于项目根目录的 POSIX 路径，位于根外时返回规范化原路径。
func displayPath(root, path string) string {
	if root != "" {
		if rel, err := filepath.Rel(root, path); err == nil && filepath.IsLocal(rel) {
			return filepath.ToSlash(rel)
		}
	}
	return filepath.ToSlash(path)
}

// selectedPath 校验输入 `.s` 文件路径不越出 `-root` 且不穿越符号链接，返回规范化绝对路径。
func selectedPath(root, path string) (string, error) {
	if root != "" && !filepath.IsAbs(path) {
		if !filepath.IsLocal(path) {
			return "", fmt.Errorf("relative path must remain under -root")
		}
		path = filepath.Join(root, path)
	}
	absolute, err := filepath.Abs(path)
	if err != nil {
		return "", err
	}
	if filepath.Ext(absolute) != ".s" {
		return absolute, fmt.Errorf("expected a selected .s file")
	}
	resolved, err := filepath.EvalSymlinks(absolute)
	if err != nil {
		return absolute, err
	}
	if resolved != absolute {
		return absolute, fmt.Errorf("selected file path crosses a symlink")
	}
	return absolute, nil
}

// readSelected 核对目标为普通文件且打开前后 inode 一致后再读入字节内容，防范 TOCTOU 替换。
func readSelected(path string) ([]byte, error) {
	expected, err := os.Lstat(path)
	if err != nil {
		return nil, err
	}
	if !expected.Mode().IsRegular() {
		return nil, fmt.Errorf("selected file is not a regular file")
	}
	f, err := os.Open(path)
	if err != nil {
		return nil, err
	}
	defer f.Close()
	current, err := f.Stat()
	if err != nil {
		return nil, err
	}
	if !os.SameFile(expected, current) {
		return nil, fmt.Errorf("selected file changed during open")
	}
	return io.ReadAll(f)
}

// process 遍历指定架构的选中 `.s` 文件，完成去重、哈希一致性核验与 CFG 提取。
func (out *result) process(root, goarch string, paths []string, files map[string]bool) {
	seen := map[string]bool{}
	for _, input := range paths {
		path, err := selectedPath(root, input)
		file := filepath.ToSlash(input)
		if path != "" {
			file = displayPath(root, path)
		}
		if seen[file] {
			continue
		}
		seen[file] = true
		if !files[file] {
			files[file] = true
			out.Files = append(out.Files, file)
		}
		if err != nil {
			out.addDiagnostic(file, 0, "source-error", err.Error())
			continue
		}

		data, err := readSelected(path)
		if err != nil {
			out.addDiagnostic(file, 0, "source-error", err.Error())
			continue
		}
		digest := fmt.Sprintf("%x", sha256.Sum256(data))
		if previous, ok := out.FileDigests[file]; ok && previous != digest {
			out.addDiagnostic(file, 0, "source-error", "source bytes changed between architecture reads")
			continue
		}
		out.FileDigests[file] = digest
		out.extract(file, goarch, data)
	}
}

// run 解析命令行参数、提取选定架构汇编 CFG 与 Go 宿主信息并向 stdout 输出格式化 JSON。
func run() error {
	var amd64, arm64 pathFlags
	flag.Var(&amd64, "amd64", "selected Linux/amd64 Go Plan 9 .s file (repeatable)")
	flag.Var(&arm64, "arm64", "selected Linux/arm64 Go Plan 9 .s file (repeatable)")
	root := flag.String("root", "", "absolute project root used for relative file names")
	module := flag.String("module", "", "project module name for the report")
	revision := flag.String("revision", "", "source revision for the report")
	opts := buildOptions{}
	flag.StringVar(&opts.Tags, "tags", "", "effective comma-separated project build tags")
	flag.StringVar(&opts.GoVersion, "go-version", "", "target project Go version for go1.x build constraints")
	flag.BoolVar(&opts.Cgo, "cgo", false, "project enables cgo")
	flag.IntVar(&opts.AMD64Level, "amd64-level", 1, "project GOAMD64 feature level (1..4)")
	flag.StringVar(&opts.BaselineTag, "baseline-tag", "", "negative build tag selecting the pure-Go baseline build (locates baseline Go implementations; empty disables)")
	flag.Parse()
	if err := opts.validate(); err != nil {
		return err
	}
	if flag.NArg() != 0 || len(amd64)+len(arm64) == 0 {
		return fmt.Errorf("provide explicitly selected files with -amd64 and/or -arm64")
	}
	if *root != "" {
		if !filepath.IsAbs(*root) {
			return fmt.Errorf("-root must be an absolute directory")
		}
		canonical, err := filepath.EvalSymlinks(*root)
		if err != nil {
			return fmt.Errorf("-root: %w", err)
		}
		info, err := os.Stat(canonical)
		if err != nil || !info.IsDir() {
			return fmt.Errorf("-root must identify an existing directory")
		}
		*root = canonical
	}
	out := result{
		Build: opts, Module: *module, Revision: *revision, Parser: parserVersion, OS: "linux", Status: "complete",
		Files: []string{}, FileDigests: map[string]string{}, Functions: []function{}, Diagnostics: []diagnostic{},
	}
	files := map[string]bool{}
	if len(amd64) != 0 {
		out.Arch = "amd64"
		slices.Sort(amd64)
		out.process(*root, "amd64", amd64, files)
	}
	if len(arm64) != 0 {
		if out.Arch == "" {
			out.Arch = "arm64"
		} else {
			out.Arch += ",arm64"
		}
		slices.Sort(arm64)
		out.process(*root, "arm64", arm64, files)
	}
	slices.Sort(out.Files)
	out.Hosts = collectHosts(*root, &out)
	encoder := json.NewEncoder(os.Stdout)
	encoder.SetIndent("", "  ")
	encoder.SetEscapeHTML(false)
	return encoder.Encode(out)
}

// main 为提取器程序入口，出错时写 stderr 并以退出码 1 结束。
func main() {
	if err := run(); err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(1)
	}
}
