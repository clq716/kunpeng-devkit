package main

import (
	"bytes"
	"crypto/sha256"
	"fmt"
	"go/ast"
	"go/build"
	"go/build/constraint"
	"go/format"
	"go/parser"
	"go/token"
	"go/types"
	"go/version"
	"io"
	"maps"
	"os"
	"path/filepath"
	"runtime"
	"slices"
	"strconv"
	"strings"
)

type buildOptions struct {
	Tags        string `json:"tags"`
	GoVersion   string `json:"go_version"`
	Cgo         bool   `json:"cgo"`
	AMD64Level  int    `json:"amd64_level"`
	BaselineTag string `json:"baseline_tag,omitempty"`
}

// validate 校验 GOAMD64 等级范围与目标 Go 版本号语法，并自动补全 `go` 前缀。
func (o *buildOptions) validate() error {
	if o.AMD64Level < 1 || o.AMD64Level > 4 {
		return fmt.Errorf("-amd64-level must be between 1 and 4")
	}
	if o.GoVersion != "" {
		if !strings.HasPrefix(o.GoVersion, "go") {
			o.GoVersion = "go" + o.GoVersion
		}
		if !version.IsValid(o.GoVersion) {
			return fmt.Errorf("invalid -go-version %q", o.GoVersion)
		}
	}
	return nil
}

// context 构造对应目标架构、构建标签与 Go 发行标签的 `go/build.Context`，用于静态筛选生效源码。
func (o buildOptions) context(arch string) build.Context {
	ctx := build.Default
	ctx.GOOS, ctx.GOARCH, ctx.CgoEnabled = "linux", arch, o.Cgo
	ctx.BuildTags = strings.FieldsFunc(o.Tags, func(c rune) bool { return c == ',' || c == ' ' })
	ctx.ToolTags = nil
	if o.sameToolchain() {
		// 保留当前工具链的实验开关。宿主架构等级由目标选项替换。
		for _, tag := range build.Default.ToolTags {
			if strings.HasPrefix(tag, "goexperiment.") {
				ctx.ToolTags = append(ctx.ToolTags, tag)
			}
		}
	}
	if arch == "amd64" {
		for i := 1; i <= o.AMD64Level; i++ {
			ctx.ToolTags = append(ctx.ToolTags, fmt.Sprintf("amd64.v%d", i))
		}
	}
	if arch == "arm64" {
		ctx.ToolTags = append(ctx.ToolTags, "arm64.v8.0")
	}
	if o.GoVersion != "" {
		ctx.ReleaseTags = nil
		for i := 1; i < 1000 && version.Compare(fmt.Sprintf("go1.%d", i), o.GoVersion) <= 0; i++ {
			ctx.ReleaseTags = append(ctx.ReleaseTags, fmt.Sprintf("go1.%d", i))
		}
	}
	return ctx
}

func (o buildOptions) sameToolchain() bool {
	return o.GoVersion == "" || o.GoVersion == runtime.Version() || o.GoVersion == version.Lang(runtime.Version())
}

// 版本不同时，禁止把未知的工具链实验标签默认为关闭。只检查 MatchFile 实际读取的文件头。
func (o buildOptions) matchFile(ctx build.Context, dir, name string) (bool, error) {
	if o.sameToolchain() {
		return ctx.MatchFile(dir, name)
	}
	var header bytes.Buffer
	open := ctx.OpenFile
	if open == nil {
		open = func(path string) (io.ReadCloser, error) { return os.Open(path) }
	}
	ctx.OpenFile = func(path string) (io.ReadCloser, error) {
		f, err := open(path)
		if err != nil {
			return nil, err
		}
		return struct {
			io.Reader
			io.Closer
		}{io.TeeReader(f, &header), f}, nil
	}
	active, err := ctx.MatchFile(dir, name)
	if err == nil && bytes.Contains(header.Bytes(), []byte("goexperiment.")) {
		for _, line := range strings.Split(header.String(), "\n") {
			line = strings.TrimSpace(line)
			if strings.Contains(line, "goexperiment.") && (constraint.IsGoBuild(line) || constraint.IsPlusBuild(line)) {
				return false, fmt.Errorf("cannot verify goexperiment tags for %s with %s", o.GoVersion, runtime.Version())
			}
		}
	}
	return active, err
}

// 在解析前按入口和架构判定一次，构建约束、摘要与解析器必须使用同一份源码。
func (o buildOptions) matchAssembly(path, arch string, data []byte) (bool, error) {
	ctx := o.context(arch)
	opened := false
	ctx.OpenFile = func(string) (io.ReadCloser, error) {
		opened = true
		return io.NopCloser(bytes.NewReader(data)), nil
	}
	dir, name := filepath.Split(path)
	active, err := o.matchFile(ctx, dir, name)
	if !active && err == nil && !opened {
		// 文件名已被架构或系统后缀排除时，MatchFile 不会读头。仍需报告损坏的构建约束。
		ctx.UseAllFiles = true
		_, err = o.matchFile(ctx, dir, name)
	}
	return active, err
}

// baselineContext 在主构建配置上追加基线标签，用来找出同一宿主函数在纯 Go 基线构建下的实现。
func (o buildOptions) baselineContext(arch string) build.Context {
	ctx := o.context(arch)
	if o.BaselineTag != "" && !slices.Contains(ctx.BuildTags, o.BaselineTag) {
		ctx.BuildTags = append(slices.Clone(ctx.BuildTags), o.BaselineTag)
	}
	return ctx
}

type goGuard struct {
	Condition string `json:"condition"`
	Branch    bool   `json:"branch"`
	Line      int    `json:"line"`
}
type goStatement struct {
	Kind string `json:"kind"`
	Text string `json:"text"`
	Line int    `json:"line"`
}
type goCall struct {
	Target    string    `json:"target"`
	Line      int       `json:"line"`
	Column    int       `json:"column"`
	Arguments []string  `json:"arguments"`
	Guards    []goGuard `json:"lexical_guards,omitempty"`
	// CallKind 区分直接调用与经局部别名的调用。
	CallKind string   `json:"call_kind"`
	Results []string `json:"results,omitempty"`
	// Returned 表示调用结果直接作为宿主函数的返回值。
	Returned bool `json:"returned,omitempty"`
	// Variable 是包含该调用的闭包被赋给的包级变量名，空串表示不属于这类闭包。
	Variable string `json:"variable,omitempty"`
	// AlternateCalls 列出与调用条件互补的分支里出现的被调函数；
	// Continuation 概括被调函数返回后顺序执行的语句及其中的调用。
	AlternateCalls    []string      `json:"alternate_calls,omitempty"`
	Continuation      []goStatement `json:"continuation,omitempty"`
	ContinuationCalls []string      `json:"continuation_calls,omitempty"`
	// AlternateSites 与 ContinuationSites 记录互补分支和续写路径里每个被调函数的名字与行号。
	AlternateSites    []goCallee `json:"alternate_sites,omitempty"`
	ContinuationSites []goCallee `json:"continuation_sites,omitempty"`
}

// goCallee 是语句里出现的一个被调函数。
type goCallee struct {
	Name string `json:"name"`
	Line int    `json:"line"`
	// Plain 表示按名字直接调用的函数；方法或跨包调用解析不到接收者类型，不能当作函数参考。
	Plain bool `json:"plain"`
}

// goDispatch 是经包级函数变量发起的调用，Targets 列出该变量可能持有的汇编入口。
type goDispatch struct {
	Variable          string        `json:"variable"`
	Targets           []string      `json:"targets"`
	Callee            string        `json:"callee"`
	Line              int           `json:"line"`
	Column            int           `json:"column"`
	Arguments         []string      `json:"arguments"`
	Guards            []goGuard     `json:"lexical_guards,omitempty"`
	Continuation      []goStatement `json:"continuation,omitempty"`
	ContinuationCalls []string      `json:"continuation_calls,omitempty"`
}

// goIndirect 是解析不到目标的间接调用；只有同一函数把汇编函数当值使用时才保留。
type goIndirect struct {
	Callee string `json:"callee"`
	Line   int    `json:"line"`
	Column int    `json:"column"`
	Reason string `json:"reason"`
}
type goValueUse struct {
	File   string `json:"file,omitempty"`
	Target string `json:"target"`
	// Use 为 assign 表示汇编函数被赋给变量，Variable 给出包级变量名。
	Use      string `json:"use"`
	Variable string `json:"variable,omitempty"`
	Text     string `json:"text"`
	Line     int    `json:"line"`
	Column   int    `json:"column"`
}

// goAssign 是对包级变量的函数值赋值，Value 为函数名或闭包占位。
type goAssign struct {
	Variable string `json:"variable"`
	Value    string `json:"value"`
	File     string `json:"file"`
	Line     int    `json:"line"`
}
type goReference struct {
	Function  string   `json:"function"`
	Receiver  string   `json:"receiver,omitempty"`
	File      string   `json:"file"`
	Line      int      `json:"line"`
	EndLine   int      `json:"end_line"`
	Signature string   `json:"signature"`
	Relation  []string `json:"relation"`
	Via       []string `json:"via"`
	// Sites 记录每条关系是在哪里发现的：调用点或赋值点所在的文件与行号。
	Sites []goReferenceSite `json:"sites"`
}

// goReferenceSite 是一条参考关系的发现位置。
type goReferenceSite struct {
	Relation string `json:"relation"`
	Via      string `json:"via"`
	File     string `json:"file"`
	Line     int    `json:"line"`
}
type goLocation struct {
	File    string `json:"file"`
	Line    int    `json:"line"`
	EndLine int    `json:"end_line"`
}
type goSlot struct {
	Name   string `json:"name"`
	Type   string `json:"type"`
	Offset int64  `json:"offset"`
	Size   int64  `json:"size"`
}
type goFrame struct {
	Params   []goSlot `json:"params"`
	Results  []goSlot `json:"results"`
	Complete bool     `json:"complete"`
}
type gcPointerSlot struct {
	Param         string `json:"param"`
	ParamFPOffset int64  `json:"param_fp_offset"`
	Offset        int64  `json:"offset"`
	Size          int64  `json:"size"`
	Field         string `json:"field"`
	File          string `json:"file"`
	Line          int    `json:"line"`
}

type goHost struct {
	ID        string `json:"id"`
	Name      string `json:"name"`
	Package   string `json:"package"`
	File      string `json:"file"`
	Arch      string `json:"goarch"`
	Line      int    `json:"line"`
	EndLine   int    `json:"end_line"`
	Signature string `json:"signature"`
	Receiver  string `json:"receiver,omitempty"`
	// Role 区分汇编声明（无函数体）与 Go 实现（有函数体），只有 Go 实现能充当语义参考。
	Role           string            `json:"role"`
	Assembly       []string          `json:"assembly,omitempty"`
	Calls          []goCall          `json:"calls,omitempty"`
	Dispatches     []goDispatch      `json:"function_value_dispatches,omitempty"`
	Imports        map[string]string `json:"imports,omitempty"`
	GCPointerSlots []gcPointerSlot   `json:"gc_pointer_slots,omitempty"`
	// Frame 给出汇编声明的 ABI0 栈帧布局，用来区分 ABI 返回槽写入与业务状态写入。
	Frame      *goFrame      `json:"frame,omitempty"`
	ValueUses  []goValueUse  `json:"function_value_uses,omitempty"`
	Unresolved []goIndirect  `json:"unresolved_calls,omitempty"`
	References []goReference `json:"go_references,omitempty"`
	// DispatchVariables 列出分发到该汇编入口的包级函数变量。
	DispatchVariables []string `json:"dispatch_variables,omitempty"`
	// Baseline 指向调用汇编的宿主函数在纯 Go 基线构建下的同名实现。
	Baseline *goLocation `json:"baseline_counterpart,omitempty"`
}
type hostFacts struct {
	Functions   []goHost          `json:"functions"`
	Files       map[string]string `json:"source_sha256"`
	Diagnostics []diagnostic      `json:"diagnostics"`
	Inactive    []string          `json:"inactive_assembly,omitempty"`
	// PackageValueUses 记录包级变量初始化时把汇编函数当值使用的位置，这类入口的调用路径无法静态确定。
	PackageValueUses []goValueUse `json:"package_function_value_uses,omitempty"`
}

type hostScope struct{ dir, arch string }

type parsedGoFile struct {
	file string
	ast  *ast.File
}

// baselineFunc 是只在基线构建下生效的 Go 实现，按 `接收者|函数名` 索引。
type baselineFunc struct {
	location  goLocation
	signature string
}

type packageSource struct {
	set             *token.FileSet
	files           []parsedGoFile
	declared        map[string]map[string][]string
	baseline        map[string]map[string][]baselineFunc
	baselineAssigns map[string]map[string][]goAssign
	// activeInBaseline 记录主构建下生效的文件在基线构建下是否仍生效。
	activeInBaseline map[string]bool
	// initializers 记录包级变量初始化时直接指向的汇编入口。
	initializers map[string][]initializerRef
}

// initializerRef 是以汇编函数作为初值的包级变量。
type initializerRef struct {
	id       string
	variable string
}

const (
	continuationLimit = 8
	alternateLimit    = 8
	statementTextMax  = 240
	closureValue      = "<closure>"
)

// goText 将 Go AST 节点格式化为源码文本，格式化失败时返回空串。
func goText(set *token.FileSet, x any) string {
	var b bytes.Buffer
	if format.Node(&b, set, x) != nil {
		return ""
	}
	return b.String()
}

// shorten 截断过长文本，避免单个语句撑大摘要。
func shorten(text string) string {
	if len(text) <= statementTextMax {
		return text
	}
	return text[:statementTextMax] + " …"
}

func calleeName(fun ast.Expr) string {
	switch f := fun.(type) {
	case *ast.Ident:
		return f.Name
	case *ast.SelectorExpr:
		return f.Sel.Name
	}
	return ""
}

// statementSpans 收集文件内全部函数体与闭包体的源码区间，用来区分包级变量与局部变量。
func statementSpans(tree *ast.File) [][2]token.Pos {
	var spans [][2]token.Pos
	ast.Inspect(tree, func(n ast.Node) bool {
		switch node := n.(type) {
		case *ast.FuncDecl:
			if node.Body != nil {
				spans = append(spans, [2]token.Pos{node.Body.Lbrace, node.Body.Rbrace})
			}
		case *ast.FuncLit:
			spans = append(spans, [2]token.Pos{node.Body.Lbrace, node.Body.Rbrace})
		}
		return true
	})
	return spans
}

// isPackageVar 判断标识符是否指向包级变量：跨文件引用解析不到对象，同文件声明要求位于全部函数体之外。
func isPackageVar(spans [][2]token.Pos, ident *ast.Ident) bool {
	obj := ident.Obj
	if obj == nil {
		return true
	}
	if obj.Kind != ast.Var {
		return false
	}
	spec, ok := obj.Decl.(*ast.ValueSpec)
	if !ok {
		return false
	}
	for _, span := range spans {
		if spec.Pos() >= span[0] && spec.End() <= span[1] {
			return false
		}
	}
	return true
}

func statementKind(s ast.Stmt) string {
	switch s.(type) {
	case *ast.ReturnStmt:
		return "return"
	case *ast.IfStmt:
		return "if"
	case *ast.ForStmt:
		return "for"
	case *ast.RangeStmt:
		return "range"
	case *ast.SwitchStmt, *ast.TypeSwitchStmt:
		return "switch"
	case *ast.SelectStmt:
		return "select"
	case *ast.AssignStmt:
		return "assign"
	case *ast.GoStmt:
		return "go"
	case *ast.DeferStmt:
		return "defer"
	}
	name := strings.TrimPrefix(fmt.Sprintf("%T", s), "*ast.")
	return strings.ToLower(strings.TrimSuffix(name, "Stmt"))
}

// terminating 判断语句执行后同层后续语句是否不再顺序执行。
func terminating(s ast.Stmt) bool {
	switch node := s.(type) {
	case *ast.ReturnStmt:
		return true
	case *ast.ExprStmt:
		call, ok := node.X.(*ast.CallExpr)
		return ok && calleeName(call.Fun) == "panic"
	}
	return false
}

func useKind(s ast.Stmt) string {
	switch node := s.(type) {
	case *ast.AssignStmt:
		return "assign"
	case *ast.ReturnStmt:
		return "return"
	case *ast.SendStmt:
		return "send"
	case *ast.DeclStmt:
		if decl, ok := node.Decl.(*ast.GenDecl); ok && decl.Tok == token.VAR {
			return "assign"
		}
	}
	return "expression"
}

// typeSwitchTag 返回类型 switch 的被判断表达式。
func typeSwitchTag(node *ast.TypeSwitchStmt) ast.Expr {
	assign, ok := node.Assign.(*ast.AssignStmt)
	if !ok || len(assign.Rhs) != 1 {
		return nil
	}
	assert, ok := assign.Rhs[0].(*ast.TypeAssertExpr)
	if !ok {
		return nil
	}
	return assert.X
}

// caseCondition 把分支列表还原成 `tag == v1 || tag == v2` 形式的条件文本。
func caseCondition(set *token.FileSet, tag ast.Expr, clause *ast.CaseClause) string {
	if len(clause.List) == 0 {
		return "default"
	}
	var parts []string
	for _, expr := range clause.List {
		text := goText(set, expr)
		if tag != nil {
			text = goText(set, tag) + " == " + text
		}
		parts = append(parts, text)
	}
	return strings.Join(parts, " || ")
}

func caseClauses(body []ast.Stmt) []*ast.CaseClause {
	clauses := make([]*ast.CaseClause, 0, len(body))
	for _, stmt := range body {
		clauses = append(clauses, stmt.(*ast.CaseClause))
	}
	return clauses
}

func asNodes[T ast.Node](nodes []T) []ast.Node {
	out := make([]ast.Node, 0, len(nodes))
	for _, node := range nodes {
		out = append(out, node)
	}
	return out
}

type guardLevel struct {
	guard   goGuard
	sibling []ast.Node
}

// callWalker 在单个 Go 函数体内记录对汇编函数的调用、把汇编函数当值使用的位置、
// 包级变量的函数值赋值和解析不到目标的间接调用。
type callWalker struct {
	set          *token.FileSet
	file         string
	targets      map[string][]string
	spans        [][2]token.Pos
	aliases      map[string]string
	closureVar   string
	calls        []goCall
	uses         []goValueUse
	indirect     []goIndirect
	candidates   []goDispatch
	assigns      []goAssign
}

func newCallWalker(set *token.FileSet, file string, targets map[string][]string, spans [][2]token.Pos) *callWalker {
	return &callWalker{set: set, file: file, targets: targets, spans: spans, aliases: map[string]string{}}
}

func (w *callWalker) isAsmFunction(ident *ast.Ident) bool {
	return len(w.targets[ident.Name]) == 1 && (ident.Obj == nil || ident.Obj.Kind == ast.Fun)
}

// use 记录汇编函数被当作值（而非直接调用）使用的位置。
func (w *callWalker) use(ident *ast.Ident, kind, variable, text string) {
	p := w.set.Position(ident.Pos())
	w.uses = append(w.uses, goValueUse{Target: w.targets[ident.Name][0], Use: kind, Variable: variable, Text: shorten(text), Line: p.Line, Column: p.Column})
}

// valueUsesIn 列出表达式里把汇编函数当值使用的标识符，用于包级变量初始化。
func (w *callWalker) valueUsesIn(root ast.Node, variable, text string) {
	ast.Inspect(root, func(n ast.Node) bool {
		if ident, ok := n.(*ast.Ident); ok && w.isAsmFunction(ident) {
			w.use(ident, "assign", variable, text)
		}
		return true
	})
}

// block 顺序处理语句列表，每条语句获得各层块内其后顺序执行的语句，供续写路径使用。
func (w *callWalker) block(stmts []ast.Stmt, guards []guardLevel, tail [][]ast.Stmt) {
	for i, s := range stmts {
		w.statement(s, guards, append(slices.Clone(tail), stmts[i+1:]))
	}
}

// continuation 概括被调函数返回后顺序执行的语句，遇到终止语句即停。
func (w *callWalker) continuation(tail [][]ast.Stmt) ([]goStatement, []goCallee) {
	var steps []goStatement
	var callees []goCallee
	for _, level := range tail {
		for _, s := range level {
			if len(steps) >= continuationLimit {
				return steps, callees
			}
			steps = append(steps, goStatement{Kind: statementKind(s), Text: shorten(goText(w.set, s)), Line: w.set.Position(s.Pos()).Line})
			callees = append(callees, w.functionsIn(s)...)
			if terminating(s) {
				return steps, callees
			}
		}
	}
	return steps, callees
}

// functionsIn 列出节点内直接调用的函数与赋给包级变量的函数，用于概括另一分支与续写路径。
func (w *callWalker) functionsIn(root ast.Node) []goCallee {
	var callees []goCallee
	seen := map[goCallee]bool{}
	add := func(callee goCallee) {
		if callee.Name != "" && !seen[callee] {
			seen[callee] = true
			callees = append(callees, callee)
		}
	}
	ast.Inspect(root, func(n ast.Node) bool {
		switch node := n.(type) {
		case *ast.CallExpr:
			if ident, ok := node.Fun.(*ast.Ident); ok {
				add(goCallee{Name: ident.Name, Line: w.set.Position(node.Pos()).Line, Plain: true})
			} else {
				add(goCallee{Name: calleeName(node.Fun), Line: w.set.Position(node.Pos()).Line})
			}
		case *ast.AssignStmt:
			if len(node.Lhs) == 1 && len(node.Rhs) == 1 {
				lhs, ok := node.Lhs[0].(*ast.Ident)
				rhs, isIdent := node.Rhs[0].(*ast.Ident)
				if ok && isIdent && isPackageVar(w.spans, lhs) {
					add(goCallee{Name: rhs.Name, Line: w.set.Position(node.Pos()).Line, Plain: true})
				}
			}
		}
		return true
	})
	return callees
}

// calleeNames 取被调函数的名字列表。
func calleeNames(callees []goCallee) []string {
	var names []string
	for _, callee := range callees {
		names = append(names, callee.Name)
	}
	return names
}

// alternates 自内向外收集与调用条件互补的分支里出现的函数，最多看两层。
func (w *callWalker) alternates(guards []guardLevel) []goCallee {
	var callees []goCallee
	levels := 0
	for i := len(guards) - 1; i >= 0 && levels < 2 && len(callees) < alternateLimit; i-- {
		if len(guards[i].sibling) == 0 {
			continue
		}
		levels++
		for _, node := range guards[i].sibling {
			for _, callee := range w.functionsIn(node) {
				if !slices.ContainsFunc(callees, func(other goCallee) bool { return other == callee }) && len(callees) < alternateLimit {
					callees = append(callees, callee)
				}
			}
		}
	}
	return callees
}

// call 解析单个调用表达式的目标：直接、经局部别名或解析不到的间接调用。
func (w *callWalker) call(expr *ast.CallExpr, guards []guardLevel, tail [][]ast.Stmt, results []string, returned bool) {
	p := w.set.Position(expr.Pos())
	target, kind := "", ""
	switch fun := expr.Fun.(type) {
	case *ast.Ident:
		if w.isAsmFunction(fun) {
			target, kind = w.targets[fun.Name][0], "direct"
		} else if alias, ok := w.aliases[fun.Name]; ok {
			target, kind = alias, "aliased"
		} else {
			// 经包级名字发起的调用可能是函数值分发：先记下完整上下文，能否到达汇编入口要等全部赋值收齐后才能判定。
			if isPackageVar(w.spans, fun) {
				candidate := goDispatch{Variable: fun.Name, Callee: fun.Name, Line: p.Line, Column: p.Column}
				for _, a := range expr.Args {
					candidate.Arguments = append(candidate.Arguments, goText(w.set, a))
				}
				for _, level := range guards {
					candidate.Guards = append(candidate.Guards, level.guard)
				}
				if !returned {
					continuation, continuationSites := w.continuation(tail)
					candidate.Continuation, candidate.ContinuationCalls = continuation, calleeNames(continuationSites)
				}
				w.candidates = append(w.candidates, candidate)
			}
			w.indirect = append(w.indirect, goIndirect{Callee: fun.Name, Line: p.Line, Column: p.Column, Reason: "indirect-call"})
			return
		}
	case *ast.SelectorExpr:
		return // 方法或跨包调用不指向本包汇编入口。
	default:
		w.indirect = append(w.indirect, goIndirect{Callee: shorten(goText(w.set, expr.Fun)), Line: p.Line, Column: p.Column, Reason: "indirect-call"})
		return
	}
	call := goCall{Target: target, Line: p.Line, Column: p.Column, CallKind: kind, Results: results, Returned: returned, Variable: w.closureVar}
	for _, a := range expr.Args {
		call.Arguments = append(call.Arguments, goText(w.set, a))
	}
	for _, level := range guards {
		call.Guards = append(call.Guards, level.guard)
	}
	if !returned {
		call.AlternateSites = w.alternates(guards)
		call.AlternateCalls = calleeNames(call.AlternateSites)
		call.Continuation, call.ContinuationSites = w.continuation(tail)
		call.ContinuationCalls = calleeNames(call.ContinuationSites)
	}
	w.calls = append(w.calls, call)
}

// scan 记录一个语句或条件表达式里的汇编调用与函数值使用；闭包体单独遍历，不沿用外层守卫。
func (w *callWalker) scan(root ast.Node, guards []guardLevel, tail [][]ast.Stmt, results []string, returned bool) {
	if root == nil {
		return
	}
	callees := map[*ast.Ident]bool{}
	ast.Inspect(root, func(n ast.Node) bool {
		switch node := n.(type) {
		case *ast.FuncLit:
			w.block(node.Body.List, nil, nil)
			return false
		case *ast.CallExpr:
			if ident, ok := node.Fun.(*ast.Ident); ok && w.isAsmFunction(ident) {
				callees[ident] = true
			}
			w.call(node, guards, tail, results, returned)
		}
		return true
	})
	stmt, isStmt := root.(ast.Stmt)
	if !isStmt {
		return
	}
	variable := w.assignedVariable(stmt)
	ast.Inspect(root, func(n ast.Node) bool {
		switch node := n.(type) {
		case *ast.FuncLit:
			return false
		case *ast.Ident:
			if w.isAsmFunction(node) && !callees[node] {
				w.use(node, useKind(stmt), variable, shorten(goText(w.set, stmt)))
			}
		}
		return true
	})
}

// assignedVariable 返回把函数值赋给包级变量的赋值语句里的变量名，其他语句返回空串。
func (w *callWalker) assignedVariable(s ast.Stmt) string {
	assign, ok := s.(*ast.AssignStmt)
	if !ok || len(assign.Lhs) != 1 || len(assign.Rhs) != 1 {
		return ""
	}
	lhs, ok := assign.Lhs[0].(*ast.Ident)
	if !ok || lhs.Name == "_" || !isPackageVar(w.spans, lhs) {
		return ""
	}
	return lhs.Name
}

// statement 按控制流结构分派：分支语句压入守卫层，循环与分支体内的续写路径只看到本层的后续语句。
func (w *callWalker) statement(s ast.Stmt, guards []guardLevel, tail [][]ast.Stmt) {
	if s == nil {
		return
	}
	switch node := s.(type) {
	case *ast.IfStmt:
		if node.Init != nil {
			w.statement(node.Init, guards, nil)
		}
		w.scan(node.Cond, guards, nil, nil, false)
		level := guardLevel{guard: goGuard{Condition: goText(w.set, node.Cond), Branch: true, Line: w.set.Position(node.If).Line}}
		if node.Else != nil {
			level.sibling = []ast.Node{node.Else}
		}
		w.block(node.Body.List, append(slices.Clone(guards), level), tail)
		level.guard.Branch = false
		level.sibling = []ast.Node{node.Body}
		switch other := node.Else.(type) {
		case *ast.BlockStmt:
			w.block(other.List, append(slices.Clone(guards), level), tail)
		case *ast.IfStmt:
			w.statement(other, append(slices.Clone(guards), level), tail)
		}
	case *ast.SwitchStmt:
		if node.Init != nil {
			w.statement(node.Init, guards, nil)
		}
		w.scan(node.Tag, guards, nil, nil, false)
		w.clauses(caseClauses(node.Body.List), node.Tag, guards, tail)
	case *ast.TypeSwitchStmt:
		if node.Init != nil {
			w.statement(node.Init, guards, nil)
		}
		w.scan(node.Assign, guards, nil, nil, false)
		w.clauses(caseClauses(node.Body.List), typeSwitchTag(node), guards, tail)
	case *ast.ForStmt:
		if node.Init != nil {
			w.statement(node.Init, guards, nil)
		}
		w.scan(node.Cond, guards, nil, nil, false)
		if node.Post != nil {
			w.statement(node.Post, guards, nil)
		}
		w.block(node.Body.List, guards, nil)
	case *ast.RangeStmt:
		if node.Key != nil {
			w.scan(node.Key, guards, nil, nil, false)
		}
		if node.Value != nil {
			w.scan(node.Value, guards, nil, nil, false)
		}
		w.scan(node.X, guards, nil, nil, false)
		w.block(node.Body.List, guards, nil)
	case *ast.SelectStmt:
		for _, stmt := range node.Body.List {
			w.block(stmt.(*ast.CommClause).Body, guards, nil)
		}
	case *ast.BlockStmt:
		w.block(node.List, guards, tail)
	case *ast.LabeledStmt:
		w.statement(node.Stmt, guards, tail)
	default:
		w.simple(s, guards, tail)
	}
}

// clauses 处理 switch 的各分支：分支条件作为守卫，其他分支作为互补分支，分支体沿用 switch 之后的续写路径。
func (w *callWalker) clauses(clauses []*ast.CaseClause, tag ast.Expr, guards []guardLevel, tail [][]ast.Stmt) {
	for i, clause := range clauses {
		others := asNodes(append(slices.Clone(clauses[:i]), clauses[i+1:]...))
		level := guardLevel{guard: goGuard{Condition: caseCondition(w.set, tag, clause), Branch: true, Line: w.set.Position(clause.Case).Line}, sibling: others}
		w.block(clause.Body, append(slices.Clone(guards), level), tail)
	}
}

// simple 处理不含分支结构的语句：记录汇编调用，并维护局部别名与包级变量的函数值赋值。
func (w *callWalker) simple(s ast.Stmt, guards []guardLevel, tail [][]ast.Stmt) {
	var results []string
	if assign, ok := s.(*ast.AssignStmt); ok && len(assign.Rhs) == 1 {
		if _, isCall := assign.Rhs[0].(*ast.CallExpr); isCall {
			for _, lhs := range assign.Lhs {
				if ident, ok := lhs.(*ast.Ident); ok && ident.Name != "_" {
					results = append(results, ident.Name)
				}
			}
		}
	}
	_, returned := s.(*ast.ReturnStmt)
	_, asynchronous := s.(*ast.GoStmt)
	_, deferred := s.(*ast.DeferStmt)
	if returned || asynchronous || deferred {
		tail = nil
	}
	// 赋给包级变量的闭包里的调用记在该变量名下，供函数值分发溯源。
	closure := ""
	if variable := w.assignedVariable(s); variable != "" {
		if assign, ok := s.(*ast.AssignStmt); ok {
			line := w.set.Position(s.Pos()).Line
			switch rhs := assign.Rhs[0].(type) {
			case *ast.FuncLit:
				closure = variable
				w.assigns = append(w.assigns, goAssign{Variable: variable, Value: closureValue, File: w.file, Line: line})
			case *ast.Ident:
				w.assigns = append(w.assigns, goAssign{Variable: variable, Value: rhs.Name, File: w.file, Line: line})
			}
		}
	}
	// 闭包体内的语句不重置所属变量：内层 simple 只在外层赋值语句处拿到非空变量名。
	outer := w.closureVar
	if closure != "" {
		w.closureVar = closure
	}
	w.scan(s, guards, tail, results, returned)
	w.closureVar = outer
	if assign, ok := s.(*ast.AssignStmt); ok && len(assign.Lhs) == 1 && len(assign.Rhs) == 1 {
		if lhs, ok := assign.Lhs[0].(*ast.Ident); ok && lhs.Name != "_" && !isPackageVar(w.spans, lhs) {
			// 把汇编函数赋给局部变量即建立别名；该变量改指其他值后别名失效。
			w.aliases[lhs.Name] = ""
			if rhs, ok := assign.Rhs[0].(*ast.Ident); ok && w.isAsmFunction(rhs) {
				w.aliases[lhs.Name] = w.targets[rhs.Name][0]
			}
		}
	}
}

// hostCalls 遍历 Go 函数体，返回汇编调用、函数值使用、包级变量函数值赋值、可能的函数值分发调用，
// 以及仅在汇编函数被当值使用时才保留的间接调用。
func hostCalls(w *callWalker, body *ast.BlockStmt) ([]goCall, []goValueUse, []goAssign, []goDispatch, []goIndirect) {
	w.block(body.List, nil, nil)
	slices.SortStableFunc(w.calls, func(a, b goCall) int { return a.Line - b.Line })
	if len(w.uses) == 0 {
		return w.calls, w.uses, w.assigns, w.candidates, nil
	}
	return w.calls, w.uses, w.assigns, w.candidates, w.indirect
}

// localLayoutImporter 仅解析 `unsafe` 的轻量导入器，在不加载外部依赖导出数据的前提下推导本地结构体布局。
type localLayoutImporter struct{}

// Import 为 `go/types` 提供本地布局推导，仅放行 `unsafe`，其余外部包保守报错。
func (localLayoutImporter) Import(path string) (*types.Package, error) {
	if path == "unsafe" {
		return types.Unsafe, nil
	}
	return nil, fmt.Errorf("cannot resolve external layout %q", path)
}

// knownLayout 判断类型是否完全由本地可求值内存布局构成，排除泛型参数与未解析外部类型。
func knownLayout(typ types.Type) bool {
	if _, ok := types.Unalias(typ).(*types.TypeParam); ok {
		return false
	}
	switch t := typ.Underlying().(type) {
	case *types.Basic:
		return t.Kind() != types.Invalid && t.Info()&types.IsUntyped == 0
	case *types.Array:
		return t.Len() >= 0 && knownLayout(t.Elem())
	case *types.Struct:
		for i := 0; i < t.NumFields(); i++ {
			if !knownLayout(t.Field(i).Type()) {
				return false
			}
		}
		return true
	case *types.Pointer, *types.Slice, *types.Interface, *types.Map, *types.Chan, *types.Signature:
		return true
	}
	return false
}

// knownPrefix 截取参数或字段列表中连续布局已知的前缀，遇到未知布局即停止以保证偏移准确。
func knownPrefix(count int, at func(int) *types.Var, sizes types.Sizes) []*types.Var {
	var vars []*types.Var
	for i := 0; i < count; i++ {
		v := at(i)
		if !knownLayout(v.Type()) || sizes.Sizeof(v.Type()) < 0 {
			break
		}
		vars = append(vars, v)
	}
	return vars
}

// explicitPointer 只信任签名中明确写出的 *T，不把未解析的命名类型猜成指针。
func explicitPointer(fields *ast.FieldList, index int) ast.Expr {
	if fields != nil {
		for _, f := range fields.List {
			index -= max(1, len(f.Names))
			if index < 0 {
				if _, ok := ast.Unparen(f.Type).(*ast.StarExpr); ok {
					return f.Type
				}
				break
			}
		}
	}
	return nil
}

// ABI0 参数区结束后按机器字对齐。结果区内部仍按各返回类型自身的对齐规则排列。
func frameLayout(sig *types.Signature, sizes types.Sizes, syntax *ast.FuncType, set *token.FileSet) *goFrame {
	frame := &goFrame{Params: []goSlot{}, Results: []goSlot{}}
	word := sizes.Sizeof(types.Typ[types.Uintptr])
	groups := []struct {
		tuple *types.Tuple
		slots *[]goSlot
	}{{sig.Params(), &frame.Params}, {sig.Results(), &frame.Results}}
	offset := int64(0)
	partial := false
	for g, group := range groups {
		if g == 1 {
			if partial || offset > (1<<63-1)-(word-1) {
				return frame
			}
			offset = (offset + word - 1) / word * word
		}
		for i := 0; i < group.tuple.Len(); i++ {
			v := group.tuple.At(i)
			t := v.Type()
			label := types.TypeString(t, nil)
			ptr, isPointer := t.Underlying().(*types.Pointer)
			if !knownLayout(t) || isPointer && ptr.Elem().Underlying() == types.Typ[types.Invalid] {
				if g != 0 {
					return frame
				}
				expr := explicitPointer(syntax.Params, i)
				if expr == nil {
					return frame
				}
				// 仅获知指针本身的宽度，保留可证输入前缀。不得推导目标布局或完整返回区。
				partial, t, label = true, types.Typ[types.Uintptr], goText(set, expr)
			}
			size, align := sizes.Sizeof(t), sizes.Alignof(t)
			if size < 0 || align <= 0 || offset > (1<<63-1)-(align-1) {
				return frame
			}
			offset = (offset + align - 1) / align * align
			if offset > (1<<63-1)-size {
				return frame
			}
			name := v.Name()
			if name == "" || name == "_" {
				name = fmt.Sprintf("arg%d", i+1)
			}
			*group.slots = append(*group.slots, goSlot{Name: name, Type: label, Offset: offset, Size: size})
			offset += size
		}
	}
	frame.Complete = true
	return frame
}

// pointerSlots 展开函数签名中指针参数所指内联结构体的全部 GC 指针字段偏移槽位。
func pointerSlots(set *token.FileSet, sig *types.Signature, sizes types.Sizes) []gcPointerSlot {
	params := knownPrefix(sig.Params().Len(), sig.Params().At, sizes)
	offsets := sizes.Offsetsof(params)
	word := sizes.Sizeof(types.Typ[types.Uintptr])
	var slots []gcPointerSlot
	for i, param := range params {
		ptr, ok := param.Type().Underlying().(*types.Pointer)
		if !ok || param.Name() == "" || param.Name() == "_" || offsets[i] < 0 {
			continue
		}
		// 仅展开值嵌入结构体，不解引用嵌套指针或展开定长数组。
		var visit func(types.Type, token.Pos, string, int64)
		visit = func(typ types.Type, pos token.Pos, field string, offset int64) {
			if offset < 0 || offset > (1<<63-1)-word {
				return
			}
			record := func(suffix string, offset int64) {
				position := set.Position(pos)
				slots = append(slots, gcPointerSlot{
					Param: param.Name(), ParamFPOffset: offsets[i], Offset: offset, Size: word,
					Field: strings.TrimPrefix(field+suffix, "."), File: position.Filename, Line: position.Line,
				})
			}
			switch t := typ.Underlying().(type) {
			case *types.Struct:
				fields := knownPrefix(t.NumFields(), t.Field, sizes)
				for j, rel := range sizes.Offsetsof(fields) {
					if rel >= 0 && rel <= (1<<63-1)-offset {
						member := fields[j]
						if member.Name() != "_" {
							visit(member.Type(), member.Pos(), field+"."+member.Name(), offset+rel)
						}
					}
				}
			case *types.Pointer, *types.Map, *types.Chan, *types.Signature:
				record("", offset)
			case *types.Slice:
				record(".data", offset)
			case *types.Interface:
				record(".data", offset+word)
			case *types.Basic:
				switch t.Kind() {
				case types.String:
					record(".data", offset)
				case types.UnsafePointer:
					record("", offset)
				}
			}
		}
		visit(ptr.Elem(), param.Pos(), "", 0)
	}
	return slots
}

// collectActivePackages 根据构建约束筛选生效的汇编函数所属包，并登记不生效的汇编 ID。
func collectActivePackages(root string, out *result, h *hostFacts) (map[hostScope]map[string][]string, []hostScope) {
	packages := map[hostScope]map[string][]string{}
	for _, f := range out.Functions {
		path := filepath.FromSlash(f.File)
		if !filepath.IsAbs(path) {
			path = filepath.Join(root, path)
		}
		k := hostScope{filepath.Dir(path), f.Arch}
		if f.inactive {
			h.Inactive = append(h.Inactive, f.ID)
			continue
		}
		if packages[k] == nil {
			packages[k] = map[string][]string{}
		}
		if !f.Symbol.Static && f.Symbol.Package == "" && (f.Symbol.ABI == "" || f.Symbol.ABI == "ABI0") {
			packages[k][f.Name] = append(packages[k][f.Name], f.ID)
		}
	}
	keys := make([]hostScope, 0, len(packages))
	for k := range packages {
		keys = append(keys, k)
	}
	slices.SortFunc(keys, func(a, b hostScope) int {
		if v := strings.Compare(a.dir, b.dir); v != 0 {
			return v
		}
		return strings.Compare(a.arch, b.arch)
	})
	return packages, keys
}

func receiverText(set *token.FileSet, f *ast.FuncDecl) string {
	if f.Recv == nil || len(f.Recv.List) == 0 {
		return ""
	}
	return goText(set, f.Recv.List[0].Type)
}

// baselineAssignments 收集基线构建文件里各函数对包级变量的函数值赋值。
func baselineAssignments(set *token.FileSet, name string, f *ast.FuncDecl, spans [][2]token.Pos) []goAssign {
	w := newCallWalker(set, name, nil, spans)
	w.block(f.Body.List, nil, nil)
	return w.assigns
}

// parsePackageFiles 扫描并解析单个生效包目录内的非测试 Go 源码，返回文件 AST、无体汇编声明表、
// 基线构建下的 Go 实现及其对包级变量的函数值赋值。
func parsePackageFiles(root string, k hostScope, out *result, asmTargets map[string][]string, h *hostFacts, addGap func(string, error)) packageSource {
	source := packageSource{
		declared:         map[string]map[string][]string{},
		baseline:         map[string]map[string][]baselineFunc{},
		baselineAssigns:  map[string]map[string][]goAssign{},
		initializers:     map[string][]initializerRef{},
		activeInBaseline: map[string]bool{},
	}
	entry, err := os.ReadDir(k.dir)
	if err != nil {
		addGap(displayPath(root, k.dir), err)
		return source
	}
	ctx := out.Build.context(k.arch)
	baseline := out.Build.baselineContext(k.arch)
	set := token.NewFileSet()
	var generatedInputBytes int64
	// 仅把 Go 调用绑定到当前构建配置下真实存在的无体汇编声明。
	for _, e := range entry {
		if e.IsDir() || !strings.HasSuffix(e.Name(), ".go") || strings.HasSuffix(e.Name(), "_test.go") {
			continue
		}
		path := filepath.Join(k.dir, e.Name())
		name := displayPath(root, path)
		if !e.Type().IsRegular() {
			addGap(name, fmt.Errorf("symlink or nonregular file in package Go sources"))
			continue
		}
		active, err := out.Build.matchFile(ctx, k.dir, e.Name())
		if err != nil {
			addGap(name, err)
			continue
		}
		isBaseline := false
		if !active {
			// 主构建不生效的文件只在基线标签下生效时才解析，用于定位纯 Go 基线实现。
			if asmTargets == nil || out.Build.BaselineTag == "" {
				continue
			}
			if isBaseline, err = out.Build.matchFile(baseline, k.dir, e.Name()); err != nil || !isBaseline {
				continue
			}
		}
		// 推导生成头仅需当前包的声明，限制增量解析工作，不加载外部包或基线源码。
		if asmTargets == nil {
			meta, err := e.Info()
			if err != nil {
				addGap(name, err)
				return source
			}
			if len(source.files) >= 2048 || meta.Size() > (32<<20)-generatedInputBytes {
				addGap(name, fmt.Errorf("go_asm.h package source budget exceeded"))
				return source
			}
			generatedInputBytes += meta.Size()
		}
		data, err := readSelected(path)
		if err != nil {
			addGap(name, err)
			continue
		}
		sum := fmt.Sprintf("%x", sha256.Sum256(data))
		tree, err := parser.ParseFile(set, name, data, 0)
		if err != nil {
			addGap(name, err)
			continue
		}
		if !ctx.CgoEnabled && slices.ContainsFunc(tree.Imports, func(i *ast.ImportSpec) bool { return i.Path.Value == "\"C\"" }) {
			continue
		}
		var spans [][2]token.Pos
		if asmTargets != nil {
			spans = statementSpans(tree)
		}
		pkg := tree.Name.Name
		if isBaseline {
			if source.baseline[pkg] == nil {
				source.baseline[pkg], source.baselineAssigns[pkg] = map[string][]baselineFunc{}, map[string][]goAssign{}
			}
			for _, decl := range tree.Decls {
				f, ok := decl.(*ast.FuncDecl)
				if !ok || f.Body == nil {
					continue
				}
				key := receiverText(set, f) + "|" + f.Name.Name
				source.baseline[pkg][key] = append(source.baseline[pkg][key], baselineFunc{
					location:  goLocation{File: name, Line: set.Position(f.Pos()).Line, EndLine: set.Position(f.End()).Line},
					signature: goText(set, f.Type),
				})
				for _, assign := range baselineAssignments(set, name, f, spans) {
					source.baselineAssigns[pkg][assign.Variable] = append(source.baselineAssigns[pkg][assign.Variable], assign)
				}
			}
			continue
		}
		if old, exists := h.Files[name]; exists && old != sum {
			addGap(name, fmt.Errorf("Go source changed between architecture selections"))
			continue
		}
		h.Files[name] = sum
		source.files = append(source.files, parsedGoFile{name, tree})
		if asmTargets == nil {
			continue
		}
		if stillBaseline, err := out.Build.matchFile(baseline, k.dir, e.Name()); err == nil {
			source.activeInBaseline[name] = stillBaseline
		}
		if source.declared[pkg] == nil {
			source.declared[pkg] = map[string][]string{}
		}
		for _, decl := range tree.Decls {
			switch d := decl.(type) {
			case *ast.FuncDecl:
				if d.Recv == nil && d.Body == nil {
					source.declared[pkg][d.Name.Name] = append(source.declared[pkg][d.Name.Name], asmTargets[d.Name.Name]...)
				}
			case *ast.GenDecl:
				if d.Tok != token.VAR {
					continue
				}
				for _, spec := range d.Specs {
					value := spec.(*ast.ValueSpec)
					w := newCallWalker(set, name, asmTargets, spans)
					names := make([]string, 0, len(value.Names))
					for _, ident := range value.Names {
						names = append(names, ident.Name)
					}
					w.valueUsesIn(ast.Node(value), strings.Join(names, ","), shorten(goText(set, value)))
					for i, use := range w.uses {
						w.uses[i].File = name
						// 只有变量名唯一时才能把该变量当作分发变量。
						if len(value.Names) == 1 {
							source.initializers[tree.Name.Name] = append(source.initializers[tree.Name.Name], initializerRef{id: use.Target, variable: value.Names[0].Name})
						}
					}
					h.PackageValueUses = append(h.PackageValueUses, w.uses...)
				}
			}
		}
	}
	source.set = set
	return source
}

// extractFileHosts 对包内已解析的 Go 文件做本地类型检查，抽取汇编宿主声明、调用路径、函数值分发、Go 参考实现与基线实现。
func extractFileHosts(k hostScope, source packageSource, h *hostFacts) {
	if len(source.files) == 0 {
		return
	}
	set := source.set
	sizes := types.SizesFor("gc", k.arch)
	pkgFiles := map[string][]parsedGoFile{}
	for _, p := range source.files {
		pkgFiles[p.ast.Name.Name] = append(pkgFiles[p.ast.Name.Name], p)
	}
	for _, pkg := range slices.Sorted(maps.Keys(pkgFiles)) {
		info := &types.Info{Defs: map[*ast.Ident]types.Object{}}
		config := types.Config{
			IgnoreFuncBodies: true, Sizes: sizes, Importer: localLayoutImporter{}, Error: func(error) {},
		}
		asts := make([]*ast.File, 0, len(pkgFiles[pkg]))
		for _, p := range pkgFiles[pkg] {
			asts = append(asts, p.ast)
		}
		_, _ = config.Check(pkg, set, asts, info)
		analyzePackage(pkg, k.arch, set, sizes, pkgFiles[pkg], info, source, h)
	}
}

// analyzePackage 处理单个 Go 包：建立宿主记录，解析函数值分发，并为汇编声明汇总可达的 Go 参考。
func analyzePackage(pkg, arch string, set *token.FileSet, sizes types.Sizes, files []parsedGoFile, info *types.Info, source packageSource, h *hostFacts) {
	targets := map[string][]string{}
	for name, ids := range source.declared[pkg] {
		if len(ids) == 1 {
			targets[name] = ids
		}
	}
	var items []goHost
	// implementations 索引主构建下有函数体的 Go 实现，按 `接收者|函数名` 区分同名的方法与函数；
	// 同名冲突时不作为参考，避免把无关函数当作语义参考。
	implementations := map[string][]goReference{}
	// assignedValues 记录包级函数变量被赋过的函数值（函数名或闭包占位）。
	assignedValues := map[string]map[string]bool{}
	candidates := map[string][]goDispatch{}
	for _, p := range files {
		imports := map[string]string{}
		for _, i := range p.ast.Imports {
			s, err := strconv.Unquote(i.Path.Value)
			if err == nil {
				name := filepath.Base(s)
				if i.Name != nil {
					name = i.Name.Name
				}
				imports[name] = s
			}
		}
		spans := statementSpans(p.ast)
		for _, decl := range p.ast.Decls {
			f, ok := decl.(*ast.FuncDecl)
			if !ok {
				continue
			}
			line := set.Position(f.Pos()).Line
			item := goHost{
				Name: f.Name.Name, Package: pkg, File: p.file, Arch: arch, Line: line,
				EndLine:   set.Position(f.End()).Line,
				Signature: goText(set, f.Type), Imports: imports,
				ID: fmt.Sprintf("go:%s:%s:%d:%d", arch, p.file, line, set.Position(f.Pos()).Column),
			}
			if f.Recv != nil {
				item.Receiver = receiverText(set, f)
			}
			key := item.Receiver + "|" + item.Name
			if f.Body == nil {
				item.Role, item.Assembly = "declaration", source.declared[pkg][f.Name.Name]
				// 同名函数在基线构建下的实现是这个汇编入口的纯 Go 参考。
				if found := source.baseline[pkg][key]; f.Recv == nil && len(found) == 1 {
					item.Baseline = &found[0].location
				}
				if fn, ok := info.Defs[f.Name].(*types.Func); ok && f.Recv == nil {
					if sig, ok := fn.Type().(*types.Signature); ok {
						item.Frame = frameLayout(sig, sizes, f.Type, set)
						if len(item.Assembly) == 1 {
							item.GCPointerSlots = pointerSlots(set, sig, sizes)
						}
					}
				}
			} else {
				item.Role = "implementation"
				var ownAssigns []goAssign
				item.Calls, item.ValueUses, ownAssigns, candidates[item.ID], item.Unresolved = hostCalls(newCallWalker(set, p.file, targets, spans), f.Body)
				for _, assign := range ownAssigns {
					if assignedValues[assign.Variable] == nil {
						assignedValues[assign.Variable] = map[string]bool{}
					}
					assignedValues[assign.Variable][assign.Value] = true
				}
				if found := source.baseline[pkg][key]; len(found) == 1 && item.Name != "init" {
					item.Baseline = &found[0].location
				}
				implementations[key] = append(implementations[key], goReference{
					Function: item.Name, Receiver: item.Receiver, File: item.File, Line: item.Line,
					EndLine: item.EndLine, Signature: item.Signature,
				})
			}
			items = append(items, item)
		}
	}
	// dispatch 把包级函数变量映射到它可能持有的汇编入口：直接赋值（含包级初始化），或调用汇编的闭包被赋给该变量。
	dispatch := map[string][]string{}
	for variable, values := range assignedValues {
		for value := range values {
			if ids := targets[value]; len(ids) == 1 {
				dispatch[variable] = append(dispatch[variable], ids[0])
			}
		}
	}
	for _, target := range source.initializers[pkg] {
		dispatch[target.variable] = append(dispatch[target.variable], target.id)
	}
	for _, item := range items {
		for _, call := range item.Calls {
			if call.Variable != "" {
				dispatch[call.Variable] = append(dispatch[call.Variable], call.Target)
			}
		}
	}
	for variable := range dispatch {
		dispatch[variable] = sortedUnique(dispatch[variable])
	}
	// 经包级函数变量发起且能到达汇编入口的调用归入 function_value_dispatches，其余解析不到的调用保留为未知。
	for i := range items {
		if items[i].Role != "implementation" {
			continue
		}
		var unknown []goIndirect
		for _, call := range items[i].Unresolved {
			if len(dispatch[call.Callee]) == 0 {
				unknown = append(unknown, call)
			}
		}
		items[i].Unresolved = unknown
		for _, candidate := range candidates[items[i].ID] {
			candidate.Targets = dispatch[candidate.Variable]
			if len(candidate.Targets) > 0 {
				items[i].Dispatches = append(items[i].Dispatches, candidate)
			}
		}
	}
	// 为每个汇编声明汇总可达的 Go 参考：互补分支与续写路径里的 Go 实现、同一分发变量的其他取值，以及调用方在基线构建下的实现。
	declarations := map[string]*goHost{}
	for i := range items {
		if items[i].Role == "declaration" && len(items[i].Assembly) == 1 {
			declarations[items[i].Assembly[0]] = &items[i]
		}
	}
	addReference := func(target string, reference goReference, relation, via string, site goReferenceSite) {
		host, ok := declarations[target]
		if !ok {
			return
		}
		for i := range host.References {
			same := host.References[i].File == reference.File && host.References[i].Line == reference.Line && host.References[i].Function == reference.Function
			if !same {
				continue
			}
			if !slices.Contains(host.References[i].Relation, relation) {
				host.References[i].Relation = append(host.References[i].Relation, relation)
			}
			if !slices.Contains(host.References[i].Via, via) {
				host.References[i].Via = append(host.References[i].Via, via)
			}
			if !slices.Contains(host.References[i].Sites, site) {
				host.References[i].Sites = append(host.References[i].Sites, site)
			}
			return
		}
		reference.Relation, reference.Via, reference.Sites = []string{relation}, []string{via}, []goReferenceSite{site}
		host.References = append(host.References, reference)
	}
	for _, item := range items {
		if item.Role != "implementation" {
			continue
		}
		for _, call := range item.Calls {
			for _, path := range []struct {
				relation string
				callees  []goCallee
			}{{"alternate-branch", call.AlternateSites}, {"continuation", call.ContinuationSites}} {
				for _, callee := range path.callees {
					// 方法调用解析不到接收者类型，不能绑定到同名的普通函数。
					if !callee.Plain {
						continue
					}
					if refs := implementations["|"+callee.Name]; len(refs) == 1 {
						addReference(call.Target, refs[0], path.relation, item.Name, goReferenceSite{Relation: path.relation, Via: item.Name, File: item.File, Line: callee.Line})
					}
				}
			}
			if item.Baseline != nil {
				addReference(call.Target, baselineReference(item, source), "baseline-counterpart", item.Name,
					goReferenceSite{Relation: "baseline-counterpart", Via: item.Name, File: item.Baseline.File, Line: item.Baseline.Line})
			}
		}
		if item.Baseline == nil {
			continue
		}
		for _, via := range item.Dispatches {
			for _, target := range via.Targets {
				addReference(target, baselineReference(item, source), "baseline-counterpart", via.Variable,
					goReferenceSite{Relation: "baseline-counterpart", Via: via.Variable, File: item.Baseline.File, Line: item.Baseline.Line})
			}
		}
	}
	for i := range items {
		item := &items[i]
		if item.Role != "declaration" || len(item.Assembly) != 1 {
			continue
		}
		target := item.Assembly[0]
		// 同名函数在基线构建下的实现：这个入口自己的纯 Go 参考。
		if item.Baseline != nil {
			addReference(target, baselineReference(*item, source), "baseline-implementation", item.Name,
				goReferenceSite{Relation: "baseline-implementation", Via: item.Name, File: item.Baseline.File, Line: item.Baseline.Line})
		}
		for _, variable := range slices.Sorted(maps.Keys(dispatch)) {
			if slices.Contains(dispatch[variable], target) {
				item.DispatchVariables = append(item.DispatchVariables, variable)
			}
		}
		for _, variable := range item.DispatchVariables {
			for value := range assignedValues[variable] {
				if value == closureValue || len(targets[value]) > 0 {
					continue // 闭包本身或另一个汇编入口都不是 Go 参考。
				}
				if reference, relation, ok := goImplementation(source, pkg, "|"+value, implementations, false); ok {
					addReference(target, reference, relation, variable, goReferenceSite{Relation: relation, Via: variable, File: reference.File, Line: reference.Line})
				}
			}
			for _, assign := range source.baselineAssigns[pkg][variable] {
				if reference, relation, ok := goImplementation(source, pkg, "|"+assign.Value, implementations, true); ok {
					addReference(target, reference, relation, variable, goReferenceSite{Relation: relation, Via: variable, File: reference.File, Line: reference.Line})
				}
			}
		}
	}
	for _, item := range items {
		if len(item.Assembly) == 1 || len(item.Calls) > 0 || len(item.ValueUses) > 0 || len(item.Dispatches) > 0 || len(item.Unresolved) > 0 {
			h.Functions = append(h.Functions, item)
		}
	}
}

// sortedUnique 去重并排序字符串列表。
func sortedUnique(values []string) []string {
	slices.Sort(values)
	return slices.Compact(values)
}

// baselineReference 构造函数在基线构建下同名实现的参考记录。
func baselineReference(item goHost, source packageSource) goReference {
	signature := item.Signature
	for _, found := range source.baseline[item.Package][item.Receiver+"|"+item.Name] {
		signature = found.signature
	}
	return goReference{
		Function: item.Name, Receiver: item.Receiver, File: item.Baseline.File, Line: item.Baseline.Line,
		EndLine: item.Baseline.EndLine, Signature: signature,
	}
}

// goImplementation 查找 `接收者|函数名` 对应的 Go 实现，只在函数值赋值生效的那个构建里找。
// baseline 表示函数值取自基线构建下的赋值：先找只在基线构建下生效的实现，再找两种构建下都生效的实现。
// 主构建下的赋值不回退到基线构建下才生效的文件，基线赋值也不指向基线构建下不生效的文件。
func goImplementation(source packageSource, pkg, key string, implementations map[string][]goReference, baseline bool) (goReference, string, bool) {
	if baseline {
		if found := source.baseline[pkg][key]; len(found) == 1 {
			receiver, name, _ := strings.Cut(key, "|")
			return goReference{
				Function: name, Receiver: receiver, File: found[0].location.File, Line: found[0].location.Line,
				EndLine: found[0].location.EndLine, Signature: found[0].signature,
			}, "baseline-counterpart", true
		}
	}
	if refs := implementations[key]; len(refs) == 1 && (!baseline || source.activeInBaseline[refs[0].File]) {
		relation := "alternate-value"
		if baseline {
			relation = "baseline-counterpart"
		}
		return refs[0], relation, true
	}
	return goReference{}, "", false
}

// collectHosts 扫描所有包含选中汇编的 Go 包，汇总宿主函数声明、调用点、源文件哈希与不生效汇编列表。
func collectHosts(root string, out *result) hostFacts {
	h := hostFacts{Functions: []goHost{}, Files: out.Hosts.Files, Diagnostics: []diagnostic{}}
	addGap := func(file string, err error) {
		h.Diagnostics = append(h.Diagnostics, diagnostic{File: file, Kind: "go-host", Message: err.Error()})
	}
	packages, keys := collectActivePackages(root, out, &h)
	for _, k := range keys {
		source := parsePackageFiles(root, k, out, packages[k], &h, addGap)
		extractFileHosts(k, source, &h)
	}
	slices.Sort(h.Inactive)
	return h
}
