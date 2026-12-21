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
	"sourcedock.dev/petrbalvin/gasm-sdk/parser"
	"sourcedock.dev/petrbalvin/gasm-sdk/token"
)

const parserVersion = "gasm-sdk v0.38.0 (bounded source preprocessing)"

type result struct {
	DataDeclarationFiles []string     `json:"data_declaration_files"`
	DataSymbolReferences []string     `json:"data_symbol_references,omitempty"`
	InactiveDiagnostics  []diagnostic `json:"inactive_diagnostics,omitempty"`

	headerSources *headerSources
	HeaderLayouts []headerLayout `json:"header_layouts,omitempty"`
	generated     map[hostScope]*generatedHeader
	Derived       map[string]string `json:"generated_include_sha256,omitempty"`
	Missing       map[string]bool   `json:"missing_include_paths,omitempty"`
	Module        string            `json:"module"`
	ModuleProof   *layoutProof      `json:"module_proof,omitempty"`
	Revision      string            `json:"source_revision"`
	Parser        string            `json:"parser"`
	OS            string            `json:"goos"`
	Arch          string            `json:"goarch"`
	Status        string            `json:"status"`
	Files         []string          `json:"files"`
	FileDigests   map[string]string `json:"source_sha256"`
	Includes      map[string]string `json:"include_sha256"`
	Builtins      map[string]string `json:"builtin_include_sha256"`
	Functions     []function        `json:"functions"`
	Diagnostics   []diagnostic      `json:"diagnostics"`
	Hosts         hostFacts         `json:"go_host_facts"`
	Build         buildOptions      `json:"build_context"`
}

type diagnostic struct {
	Arch    string `json:"goarch,omitempty"`
	File    string `json:"file"`
	Line    int    `json:"line"`
	Kind    string `json:"kind"`
	Message string `json:"message"`
}

// 保留伪指令在原始指令流中的位置，不能从基本块的相邻关系还原。
type stackDirective struct {
	Op       string       `json:"op"`
	Before   int          `json:"before"`
	Operands []asmOperand `json:"operands"`
}

type function struct {
	inactive   bool
	SourceFile string    `json:"source_file,omitempty"`
	ID         string    `json:"id"`
	Name       string    `json:"name"`
	File       string    `json:"file"`
	Arch       string    `json:"goarch"`
	Line       int       `json:"line"`
	Entry      string    `json:"entry"`
	Blocks     []block   `json:"blocks"`
	Edges      []edge    `json:"edges"`
	Symbol     asmSymbol `json:"symbol"`
	Flags      []string  `json:"text_flags,omitempty"`
	Frame      string    `json:"frame,omitempty"`
	ArgsSize   *int64    `json:"args_size,omitempty"`
	// 仅在合法帧显式省略参数区时为真。缺少 args_size 的旧图不能自行推断。
	ArgsSizeOmitted bool `json:"args_size_omitted,omitempty"`
	// 单跳入口不能丢弃栈图或其他运行时元数据。旧图没有这个字段。
	HasStackMetadata bool             `json:"has_stack_metadata"`
	StackMetadata    []stackDirective `json:"stack_metadata,omitempty"`
	// 未过滤指令之间的伪指令时，才能从同块相邻推断机器前缀紧邻。
	CompleteOrder bool `json:"complete_instruction_order,omitempty"`
	// 仅标记全部对齐指令均在带标签的非入口块前的情形，不证明相邻机器字节。
	BlockAlignment map[string]int64 `json:"block_alignment,omitempty"`

	// 私有入口只能由同一翻译单元引用。重放时据此识别缺失的 TEXT。
	PrivateTextCount int `json:"private_text_count,omitempty"`

	MacroTemplates  []macroTemplate `json:"macro_templates,omitempty"`
	MacroCalls      []macroCallInfo `json:"macro_calls,omitempty"`
	MacroIncomplete bool            `json:"macro_incomplete,omitempty"`
	// 同翻译单元只读静态表中该函数内存操作数实际引用的部分：键为裸静态名，值为全表小写小端 hex。
	StaticBytes map[string]string `json:"static_bytes,omitempty"`
}

type block struct {
	ID           string        `json:"id"`
	StartLine    int           `json:"start_line"`
	EndLine      int           `json:"end_line"`
	Labels       []string      `json:"labels"`
	Instructions []instruction `json:"instructions"`
}

type instruction struct {
	SourceFile string       `json:"source_file,omitempty"`
	Line       int          `json:"line"`
	Op         string       `json:"op"`
	Args       []string     `json:"args"`
	Text       string       `json:"text"`
	ID         string       `json:"id"`
	Column     int          `json:"column"`
	Operands   []asmOperand `json:"operands"`

	MacroID   string `json:"macro_id,omitempty"`
	RawPrevID string `json:"raw_prev_id,omitempty"`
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
	out.Diagnostics = append(out.Diagnostics, diagnostic{File: file, Line: line, Kind: kind, Message: message})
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
		"LOOP", "LOOPEQ", "LOOPE", "LOOPZ", "LOOPNE", "LOOPNZ", "XBEGIN":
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
	case a.Base != "" || a.Index != "" || registers.IsRegister(operand.Raw) ||
		registers.Arch == arch.AMD64 && amd64RegisterAliases[operand.Raw] != "":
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

// pcBranches 的键和值都是当前 TEXT 内的指令序号。Go 汇编器以分支本身为 PC，
// 不计标签和行号；函数含不透明控制流，或跳转区间 (min(i, target), max(i, target)]
// 内含被跳过的 FUNCDATA/PCDATA/PCALIGN/PCALIGNMAX 时，保留未解析边。
func pcBranches(ins []*ast.Instr, skippedAt map[int]bool) map[int]int {
	var result map[int]int
	for i, node := range ins {
		kind := control("amd64", strings.ToUpper(node.Mnemonic.Text))
		if kind == "opaque" {
			return nil
		}
		if (kind != "jump" && kind != "conditional") || len(node.Operands) != 1 {
			continue
		}
		arg := node.Operands[0]
		a := arg.Addr
		if a.Base != "PC" || a.Sym != nil || !a.HasOff || a.Index != "" || a.Shift != "" {
			continue
		}
		// SDK 在数字和符号之间插入空格。独立复核字面量，拒绝表达式和溢出。
		raw, found := strings.CutSuffix(strings.ReplaceAll(arg.Raw, " ", ""), "(PC)")
		d, err := strconv.ParseInt(raw, 0, 64)
		if !found || err != nil || d != a.Offset || d < -int64(i) || d >= int64(len(ins)-i) {
			continue
		}
		target := i + int(d)
		// cmd/asm 会把跳 Span 内的 FUNCDATA/PCDATA/PCALIGN/PCALIGNMAX 计入 n(PC)，仅在区间内无此类伪指令时解析。
		lo, hi := min(i, target), max(i, target)
		blocked := false
		for pos := lo + 1; pos <= hi; pos++ {
			if skippedAt[pos] {
				blocked = true
				break
			}
		}
		if blocked {
			continue
		}
		if result == nil {
			result = make(map[int]int)
		}
		result[i] = target
	}
	return result
}

// partitionBlocks 根据标签与控制流指令边界切分函数基本块，并返回各块切片、边界下标与标签目标表。
func partitionBlocks(f *function, goarch string, ins []*ast.Instr, labels map[int][]label, relative map[int]int) ([]int, map[string]destination, error) {
	relativeStarts := make(map[int]bool, len(relative))
	for _, target := range relative {
		relativeStarts[target] = true
	}
	starts := []int{0}
	for i := 1; i < len(ins); i++ {
		if relativeStarts[i] || len(labels[i]) != 0 || control(goarch, strings.ToUpper(ins[i-1].Mnemonic.Text)) != "" {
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
			// Text 保留源码记法。Args 与 Operands 按 Go 汇编器的顺序供分析使用。
			operands := make([]asmOperand, 0, len(node.Operands))
			for _, v := range node.Operands {
				if goarch == "amd64" && strings.Contains(v.Raw, ":") {
					if right, left, ok := registerPair(v.Raw); ok {
						operands = append(operands, right, left)
						continue
					}
				}
				if goarch == "amd64" && node.Mnemonic.Text == "CALL" && len(node.Operands) == 1 {
					if operand, ok := indirectPackageCall(v.Raw); ok {
						operands = append(operands, operand)
						continue
					}
				}
				operands = append(operands, operandFacts(v, goarch, op))
			}
			if len(operands) != len(args) {
				args = args[:0]
				for _, operand := range operands {
					args = append(args, operand.Raw)
				}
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
func buildBlockEdges(f *function, goarch string, ins []*ast.Instr, starts []int, targets map[string]destination, relative map[int]int) {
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
			if dst, ok := relative[starts[i+1]-1]; ok && e.TargetKind == "pc-relative" {
				if j, found := slices.BinarySearch(starts, dst); found {
					e.To, e.TargetLine, e.UnresolvedReason = f.Blocks[j].ID, ins[dst].Pos().Line, ""
					// 直接 PC 目标不能建成访存读取。保留原文与相对距离。
					arg := &b.Instructions[len(b.Instructions)-1].Operands[0]
					*arg = asmOperand{Raw: e.Target, Kind: "symbol", Symbol: &asmSymbol{
						Name: "PC", Pseudo: "PC", Offset: node.Operands[0].Addr.Offset,
					}}
				}
			}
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

// validTextSize 复核 SDK 已拆出的大小字面量。SDK 的 parseInt 在转换失败时也会标记 HasVal 并返回零。
func validTextSize(part *ast.Operand, prefix string) bool {
	if part == nil || part.Kind != ast.OpImmediate || !part.Imm.HasVal {
		return false
	}
	raw, ok := strings.CutPrefix(part.Raw, prefix)
	// SDK 在帧大小的符号与数字之间插入空格，例如 "$ - 0"。
	n, err := strconv.ParseInt(strings.ReplaceAll(raw, " ", ""), 0, 64)
	return ok && err == nil && n == part.Imm.Val
}

// buildCFG 将单个 Plan 9 TEXT 函数 AST 节点转换为基本块控制流图结构。
func buildCFG(file, goarch string, text *ast.Text) (function, error) {
	f := function{File: file, Arch: goarch, Line: text.Pos().Line, Blocks: []block{}, Edges: []edge{}}
	if text.Name == nil || text.Name.Name == "" {
		return f, fmt.Errorf("TEXT has no symbol")
	}
	f.ID = goarch + ":" + file + ":" + text.Name.Raw
	f.Symbol = symbolFacts(text.Name)
	f.Name = f.Symbol.Name
	f.Flags = text.Flags
	if !validTextSize(text.Frame, "$") {
		return f, fmt.Errorf("TEXT %s: invalid or unknown frame size", f.Name)
	}
	f.Frame = text.Frame.Raw
	if text.Args == nil {
		f.ArgsSizeOmitted = true
	} else {
		if !validTextSize(text.Args, "-") || text.Args.Imm.Val < 0 {
			return f, fmt.Errorf("TEXT %s: invalid argument size %q", f.Name, text.Args.Raw)
		}
		f.ArgsSize = &text.Args.Imm.Val
	}

	var ins []*ast.Instr
	labels := map[int][]label{}
	rawContinuation := map[int]bool{}
	prevRaw := false
	hasPC := false
	var alignments map[int]int64
	skippedAt := map[int]bool{}
	alignOnly := goarch == "amd64"
	f.CompleteOrder = true
	for _, stmt := range text.Body {
		switch s := stmt.(type) {
		case *ast.Label:
			prevRaw = false
			labels[len(ins)] = append(labels[len(ins)], label{s.Name.Text, s.Pos().Line})
		case *ast.Instr:
			// 必须在过滤对齐等伪指令之前判断相邻性，不能从分块或源码行号推断字节连续。
			op := strings.ToUpper(s.Mnemonic.Text)
			raw := goarch == "amd64" && (op == "BYTE" || op == "WORD" || op == "LONG")
			if raw && prevRaw {
				rawContinuation[len(ins)] = true
			}
			prevRaw = raw
			for _, operand := range s.Operands {
				if operand.Addr.Base == "PC" {
					hasPC = true
				}
			}
			switch op {
			case "FUNCDATA", "PCDATA":
				f.HasStackMetadata = true
				if goarch == "amd64" {
					directive := stackDirective{Op: op, Before: len(ins)}
					for _, v := range s.Operands {
						directive.Operands = append(directive.Operands, operandFacts(v, goarch, op))
					}
					f.StackMetadata = append(f.StackMetadata, directive)
				}
				f.CompleteOrder = false
				skippedAt[len(ins)] = true
				continue
			case "PCALIGN", "PCALIGNMAX":
				f.CompleteOrder = false
				skippedAt[len(ins)] = true
				if op != "PCALIGN" || len(labels[len(ins)]) != 0 || len(s.Operands) != 1 || !validTextSize(s.Operands[0], "$") {
					alignOnly = false
					continue
				}
				if alignments == nil {
					alignments = make(map[int]int64)
				}
				if _, exists := alignments[len(ins)]; exists {
					alignOnly = false
				}
				alignments[len(ins)] = s.Operands[0].Imm.Val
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
	var relative map[int]int
	if hasPC && goarch == "amd64" {
		relative = pcBranches(ins, skippedAt)
	}
	starts, targets, err := partitionBlocks(&f, goarch, ins, labels, relative)
	if err != nil {
		return f, err
	}
	// 每条数据伪指令都结束一个基本块，相邻的下一条从新块开始。
	if len(rawContinuation) > 0 {
		for i := 1; i < len(f.Blocks); i++ {
			if rawContinuation[starts[i]] {
				prev := f.Blocks[i-1].Instructions
				f.Blocks[i].Instructions[0].RawPrevID = prev[len(prev)-1].ID
			}
		}
	}
	if alignOnly && !hasPC && !f.HasStackMetadata && len(alignments) > 0 {
		aligned := make(map[string]int64)
		for i := 1; i < len(f.Blocks); i++ {
			if size, ok := alignments[starts[i]]; ok && len(f.Blocks[i].Labels) != 0 {
				aligned[f.Blocks[i].ID] = size
			}
		}
		if len(aligned) == len(alignments) {
			f.BlockAlignment = aligned
		}
	}
	f.Entry = f.Blocks[0].ID
	buildBlockEdges(&f, goarch, ins, starts, targets, relative)
	return f, nil
}

// incompleteTexts 要求每个未证明行只属于一个有明确名称的 TEXT。
func incompleteTexts(tree *ast.File, missing []missingOperand) (map[*ast.Text]bool, bool) {
	if tree == nil || len(tree.Orphans) != 0 {
		return nil, false
	}
	lines := make(map[int]bool, len(missing))
	for _, m := range missing {
		lines[m.line] = true
	}
	reject := map[*ast.Text]bool{}
	seen := map[string]bool{}
	for _, decl := range tree.Decls {
		text, ok := decl.(*ast.Text)
		if !ok {
			continue
		}
		if text.Name == nil || text.Name.Name == "" || seen[text.Name.Name] {
			return nil, false
		}
		seen[text.Name.Name] = true
		for _, stmt := range text.Body {
			if !lines[stmt.Pos().Line] {
				continue
			}
			ins, ok := stmt.(*ast.Instr)
			if !ok || ins.Mnemonic.Text != "NOP" || len(ins.Operands) != 0 {
				return nil, false
			}
			delete(lines, stmt.Pos().Line)
			reject[text] = true
		}
	}
	return reject, len(lines) == 0
}

// AMD64 的 NOFRAME 禁用隐式保存 BP，仍允许分配局部帧。SDK 的这条
// 诊断未区分架构。仅在每条诊断都与原文中的独立 TEXT 帧完全对应时忽略。
func amd64FrameDiagnostics(source string, tree *ast.File, errors []error) bool {
	if tree == nil || len(errors) == 0 {
		return false
	}
	lines := strings.Split(source, "\n")
	expected := make(map[token.Position]string)
	for _, decl := range tree.Decls {
		text, ok := decl.(*ast.Text)
		if !ok || !slices.Contains(text.Flags, "NOFRAME") || !validTextSize(text.Frame, "$") {
			continue
		}
		size, pos := text.Frame.Imm.Val, text.Frame.Pos
		if size <= 0 || size >= 1<<31 || size%8 != 0 || pos.Line < 1 || pos.Line > len(lines) {
			continue
		}
		line := []rune(lines[pos.Line-1])
		if pos.Column < 1 || pos.Column > len(line) {
			continue
		}
		// 列按字符计。限定源码字面量，拒绝宏展开后与原始位置不符的帧。
		tail := string(line[pos.Column-1:])
		literal := strings.ReplaceAll(text.Frame.Raw, " ", "")
		rest, ok := strings.CutPrefix(tail, literal)
		if !ok || (rest != "" && !strings.ContainsAny(rest[:1], "- \t\r;/")) || expected[pos] != "" {
			return false
		}
		expected[pos] = fmt.Sprintf("NOFRAME functions must have a frame size of 0, not %d", size)
	}
	for _, err := range errors {
		d, ok := err.(parser.Error)
		if !ok || d.Msg == "" || expected[d.Pos] != d.Msg {
			return false
		}
		delete(expected, d.Pos)
	}
	return true
}

// extract 在受限根目录内预处理，再由 SDK 展开宏并构建每个 TEXT 的 CFG。
func (out *result) extract(root, file, goarch string, data []byte, active bool) {
	beforeDiagnostics := len(out.Diagnostics)
	report := func(line int, kind, message string) {
		if active {
			out.addDiagnostic(file, line, kind, message)
			return
		}
		out.InactiveDiagnostics = append(out.InactiveDiagnostics, diagnostic{
			Arch: goarch, File: file, Line: line, Kind: kind, Message: message,
		})
	}
	defines := []string{"GOOS_linux", "GOARCH_" + goarch}
	if goarch == "amd64" {
		defines = append(defines, fmt.Sprintf("GOAMD64_v%d", out.Build.AMD64Level))
	}
	pp := preprocessor{
		root: root, entry: file, arch: goarch, out: out,
		defined: map[string]bool{}, bodies: map[string][]token.Token{},
		parameterized: map[string]bool{}, repeated: map[string][]string{},
	}
	// cmd/asm 的 -D NAME 等价于定义 1。让 SDK 走普通宏定义，避免预定义值尾部带入 EOF。
	for _, key := range defines {
		pp.defined[key] = true
		pp.emit("#define "+key+" 1", sourceLine{file, 1})
		pp.macro.predefine(key, file)
	}
	if err := pp.file(file, string(data), false); err != nil {
		kind := "unsupported-directive"
		if pp.includeError {
			kind = "unsupported-include"
		}
		report(pp.line, kind, err.Error())
		return
	}
	for _, m := range pp.missing {
		report(m.at.line, "unsupported-include", fmt.Sprintf("%s:%d: %s", file, m.at.line, m.issue))
	}
	if len(pp.missing) > 0 && (pp.userMacros || pp.externalSource) {
		return
	}
	source := pp.source.String()
	tree, errors := parser.ParseWithOptions(file, source, parser.Options{
		Expand: true,
	})
	if goarch == "amd64" && amd64FrameDiagnostics(source, tree, errors) {
		errors = nil
	}
	badLines := []int{}
	for _, err := range errors {
		line := 0
		if diagnostic, ok := err.(parser.Error); ok {
			line = diagnostic.Pos.Line
		}
		at := pp.location(line)
		msg := err.Error()
		if diagnostic, ok := err.(parser.Error); ok {
			msg = fmt.Sprintf("%s:%d:%d: %s", at.file, at.line, diagnostic.Pos.Column, diagnostic.Msg)
		}
		report(at.line, "parse-error", msg)
		badLines = append(badLines, line)
	}
	var omitted map[*ast.Text]bool
	if len(pp.missing) > 0 {
		if len(errors) != 0 {
			return
		}
		var ok bool
		omitted, ok = incompleteTexts(tree, pp.missing)
		if !ok {
			return
		}
	}
	// 无宏定义且仅含内置头文件时，单个 TEXT 内指令报错不影响其他 TEXT 独立提取。
	if len(errors) != 0 {
		if slices.Contains(badLines, 0) || tree == nil {
			return
		}
		if pp.userMacros {
			return
		}
		for _, n := range badLines {
			if n <= 0 || len(tree.Decls) == 0 || n < tree.Decls[0].Pos().Line {
				return
			}
		}
	}
	if len(tree.Orphans) != 0 {
		report(pp.location(tree.Orphans[0].Pos().Line).line, "orphan-statement",
			fmt.Sprintf("%d assembly statements occur outside any TEXT", len(tree.Orphans)))
	}
	seen := map[string]bool{}
	hasData := false
	first := len(out.Functions)
	for idx, decl := range tree.Decls {
		switch decl.(type) {
		case *ast.Data, *ast.Globl:
			hasData = true
		}
		// DATA 中保存的函数或变量地址不进入 TEXT 指令表，源端处置需要单独排查。
		if d, ok := decl.(*ast.Data); ok && active && d.Value != nil {
			if sym := operandFacts(d.Value, goarch, "DATA").Symbol; sym != nil && sym.Pseudo == "SB" {
				out.DataSymbolReferences = append(out.DataSymbolReferences, sym.Name)
			}
		}
		text, ok := decl.(*ast.Text)
		if !ok || omitted[text] {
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
		pp.restore(&f)
		if err != nil {
			report(f.Line, "function-error", err.Error())
			continue
		}
		if seen[f.ID] {
			report(f.Line, "function-error", "duplicate TEXT "+f.Name)
			continue
		}
		seen[f.ID] = true
		for _, edge := range f.Edges {
			if active && edge.UnresolvedReason != "" {
				out.Status = "partial"
			}
		}
		f.inactive = !active
		out.Functions = append(out.Functions, f)
	}
	if active && hasData {
		// include 的声明也属于被选中的 .s 构建入口，不能以头文件路径代替。
		out.DataDeclarationFiles = append(out.DataDeclarationFiles, file)
	}
	if active && goarch == "amd64" && len(out.Diagnostics) == beforeDiagnostics {
		unit := out.Functions[first:]
		for i := range unit {
			if unit[i].Symbol.Static {
				unit[i].PrivateTextCount = len(unit)
			}
		}
		if hasData {
			attachStaticTables(unit, tree)
		}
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
	return selectedPathExt(root, path, ".s")
}

// selectedPathExt 按给定扩展名白名单校验输入路径不越出 `-root` 且不穿越符号链接，
// 返回规范化绝对路径。classify 模式不限扩展名（同样判定 `.go` 头部约束）。
func selectedPathExt(root, path string, exts ...string) (string, error) {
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
	if len(exts) != 0 && !slices.Contains(exts, filepath.Ext(absolute)) {
		return absolute, fmt.Errorf("expected a selected %s file", strings.Join(exts, "/"))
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

// classifyFiles 批量判定候选 `.s` 文件在各构建上下文下的生效性并输出 JSON。
// 逐个文件独立报告读取失败，不因单个候选中断整批；同一文件去重后只判定一次。
func classifyFiles(root string, opts buildOptions, candidates []string) error {
	out := make([]classification, 0, len(candidates))
	hosts := hostCache{}
	seen := map[string]bool{}
	for _, input := range candidates {
		path, err := selectedPathExt(root, input)
		file := filepath.ToSlash(input)
		if path != "" {
			file = displayPath(root, path)
		}
		if seen[file] {
			continue
		}
		seen[file] = true
		entry := classification{File: file, Active: map[string]bool{}, Errors: map[string]string{}}
		var data []byte
		readErr := err
		if readErr == nil {
			data, readErr = readSelected(path)
		}
		if readErr != nil {
			entry.Verdict = "unknown"
			entry.Errors["read"] = readErr.Error()
			out = append(out, entry)
			continue
		}
		out = append(out, opts.classify(root, path, file, data, hosts))
	}
	encoder := json.NewEncoder(os.Stdout)
	encoder.SetIndent("", "  ")
	encoder.SetEscapeHTML(false)
	return encoder.Encode(map[string][]classification{"classifications": out})
}

// process 遍历指定架构的选中 `.s` 文件，完成去重、哈希一致性核验与 CFG 提取。
func (out *result) process(root, goarch string, paths []string, files map[string]bool) {
	hosts := hostCache{}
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
		entry := out.Build.classify(root, path, file, data, hosts)
		if reason := entry.Errors[goarch]; reason != "" {
			out.addDiagnostic(file, 0, "build-constraint", reason)
			continue
		}
		out.extract(root, file, goarch, data, entry.Active[goarch])
	}
}

func newResult(opts buildOptions) *result {
	return &result{
		Build: opts, Parser: parserVersion, OS: "linux", Status: "complete",
		Includes: map[string]string{}, Builtins: map[string]string{},
		generated: map[hostScope]*generatedHeader{}, Derived: map[string]string{}, Missing: map[string]bool{},
		Hosts: hostFacts{Files: map[string]string{}}, DataDeclarationFiles: []string{},
		Files: []string{}, FileDigests: map[string]string{}, Functions: []function{}, Diagnostics: []diagnostic{},
	}
}

// run 解析命令行参数、提取选定架构汇编 CFG 与 Go 宿主信息并向 stdout 输出格式化 JSON。
func run() error {
	var amd64, arm64, layoutDirs pathFlags
	flag.Var(&layoutDirs, "layout-dir", "Go package directory for AMD64 frames and selected architectures’ go_asm.h offsets only (repeatable)")
	flag.Var(&amd64, "amd64", "selected Linux/amd64 Go Plan 9 .s file (repeatable)")
	flag.Var(&arm64, "arm64", "selected Linux/arm64 Go Plan 9 .s file (repeatable)")
	candidates := &pathFlags{}
	flag.Var(candidates, "classify-file", "candidate .s file classified by build constraints (repeatable)")
	classify := flag.Bool("classify", false, "classify -classify-file candidates by real go/build contexts instead of extracting")
	paired := flag.Bool("paired-go-hosts", false, "also inspect arm64 Go declarations matching active amd64 TEXT names")
	autoHeader := flag.Bool("auto-header-layout", false, "discover nested standard-library modules (nearest go.mod named src declaring module std) for go_asm.h offsets of AMD64 discovery inputs")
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
	if *classify && (len(*candidates) == 0 || len(amd64)+len(arm64) != 0) {
		return fmt.Errorf("-classify requires at least one -classify-file and cannot combine with -amd64/-arm64")
	}
	if flag.NArg() != 0 || (len(amd64)+len(arm64) == 0 && !*classify) {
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
	if len(layoutDirs) != 0 && (*root == "" || *classify || *paired || len(amd64) == 0) {
		return fmt.Errorf("-layout-dir requires -root and -amd64 without classification or paired hosts")
	}
	for i, dir := range layoutDirs {
		parts := strings.Split(filepath.ToSlash(dir), "/")
		if !filepath.IsLocal(dir) || slices.Contains(parts, "..") || slices.Contains(parts, "vendor") {
			return fmt.Errorf("-layout-dir must be local to the current module: %q", dir)
		}
		path, err := selectedPathExt(*root, dir)
		if err != nil {
			return fmt.Errorf("-layout-dir: %w", err)
		}
		if st, err := os.Stat(path); err != nil || !st.IsDir() {
			return fmt.Errorf("-layout-dir must identify a directory: %q", dir)
		}
		layoutDirs[i] = path
	}
	if *autoHeader && (*root == "" || *classify || *paired || len(arm64) != 0 || len(layoutDirs) != 0 || len(amd64) == 0) {
		return fmt.Errorf("-auto-header-layout requires -root and -amd64 without -arm64, -layout-dir, classification or paired hosts")
	}
	if *classify {
		return classifyFiles(*root, opts, *candidates)
	}
	out := newResult(opts)
	out.Module, out.Revision = *module, *revision
	// 生成头的导入路径依赖显式模块，必须在设置模块后解析。
	var owners []string
	if *autoHeader {
		owners = amd64
	}
	out.headerSources = newHeaderSources(*root, layoutDirs, owners, out)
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
	out.DataDeclarationFiles = sortedUnique(out.DataDeclarationFiles)
	for i, hdr := range out.HeaderLayouts {
		key := hdr.Arch + ":" + filepath.Join(hdr.Owner, "go_asm.h")
		out.HeaderLayouts[i].HeaderSHA256 = out.Derived[key]
	}
	out.Hosts = collectHosts(*root, out, *paired, layoutDirs)
	if err := out.headerSources.verify(out); err != nil {
		return err
	}
	encoder := json.NewEncoder(os.Stdout)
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
