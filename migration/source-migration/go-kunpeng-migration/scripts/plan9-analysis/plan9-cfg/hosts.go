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
	return o.matchHeader(ctx, dir, name, new(bytes.Buffer))
}

// 复用 MatchFile 读取的同一份文件头，按需核对实验标签、包名和隐式 cgo 条件。
func (o buildOptions) matchHeader(ctx build.Context, dir, name string, header *bytes.Buffer) (bool, error) {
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
		}{io.TeeReader(f, header), f}, nil
	}
	active, err := ctx.MatchFile(dir, name)
	if err == nil && !o.sameToolchain() && bytes.Contains(header.Bytes(), []byte("goexperiment.")) {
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
func (o buildOptions) matchAssemblyIn(ctx build.Context, path string, data []byte) (bool, error) {
	opened := false
	ctx.OpenFile = func(string) (io.ReadCloser, error) {
		opened = true
		return io.NopCloser(bytes.NewReader(data)), nil
	}
	dir, name := filepath.Split(path)
	active, err := o.matchFile(ctx, dir, name)
	if !active && err == nil && !opened && filepath.Ext(path) == ".s" {
		// 文件名已被架构或系统后缀排除时，MatchFile 不会读头。仍需报告损坏的构建约束。
		ctx.UseAllFiles = true
		_, err = o.matchFile(ctx, dir, name)
	}
	return active, err
}

// matchAssemblyIn 在给定的构建配置下判定汇编文件是否生效，数据与解析器使用同一份源码。
// neutralArch 中性对照使用的伪架构名：不是任何已知 GOARCH，因此架构标签与文件名后缀规则都不生效。
const neutralArch = "neutral"

// neutralContext 构造中性对照上下文：GOOS、构建标签、版本标签与实验开关与主配置一致，
// 但 GOARCH 是伪架构且没有 amd64/arm64 工具标签。仅约束里不含架构条件（如 `!arm64`、纯系统标签）的文件在此生效。
func (o buildOptions) neutralContext() build.Context {
	ctx := o.context("amd64")
	ctx.GOARCH = neutralArch
	tool := make([]string, 0, len(ctx.ToolTags))
	for _, tag := range ctx.ToolTags {
		if !strings.HasPrefix(tag, "amd64.v") {
			tool = append(tool, tag)
		}
	}
	ctx.ToolTags = tool
	return ctx
}

func goSource(e os.DirEntry) bool {
	name := e.Name()
	return !e.IsDir() && strings.HasSuffix(name, ".go") && !strings.HasSuffix(name, "_test.go")
}

func importsC(tree *ast.File) bool {
	return slices.ContainsFunc(tree.Imports, func(i *ast.ImportSpec) bool {
		path, err := strconv.Unquote(i.Path.Value)
		return err == nil && path == "C"
	})
}

// 一轮探针按目录和架构复用。纯汇编输入保留文件探针，Go 生产文件
// 全部被排除时复核源端声明，不能把无关的生成器或回退函数当作排除证据。
type hostAvailability struct {
	eligible bool
	declared map[string]bool
	err      error
}

type hostCache map[hostScope]hostAvailability

func (c hostCache) lookup(o buildOptions, path, arch string) hostAvailability {
	k := hostScope{filepath.Dir(path), arch}
	if cached, ok := c[k]; ok {
		return cached
	}
	var h hostAvailability
	h.err = h.check(o, k)
	c[k] = h
	return h
}

func (h *hostAvailability) check(o buildOptions, k hostScope) error {
	entries, err := os.ReadDir(k.dir)
	if err != nil {
		return err
	}
	ctx := o.context(k.arch)
	var sources []os.DirEntry
	var nonregular string
	for _, e := range entries {
		name := e.Name()
		if !goSource(e) || strings.HasPrefix(name, "_") || strings.HasPrefix(name, ".") {
			continue
		}
		if !e.Type().IsRegular() {
			nonregular = name
			continue
		}
		sources = append(sources, e)
		var header bytes.Buffer
		active, err := o.matchHeader(ctx, k.dir, name, &header)
		if err != nil {
			return err
		}
		if !active {
			continue
		}
		tree, err := parser.ParseFile(token.NewFileSet(), name, header.Bytes(), parser.ImportsOnly)
		if err != nil {
			return err
		}
		if tree.Name.Name != "documentation" && (ctx.CgoEnabled || !importsC(tree)) {
			h.eligible = true
		}
	}
	// 已有活动的普通文件可证明包存在。非普通文件不参与判断，收集宿主时仍须报告证据缺口。
	if nonregular != "" && !h.eligible {
		return fmt.Errorf("nonregular Go source %s", nonregular)
	}
	if len(sources) == 0 {
		h.eligible = true
	}
	if h.eligible || k.arch != "amd64" {
		return nil
	}
	// 只在没有活动 Go 源时解析被排除的声明。每个汇编文件仍须逐一核对 TEXT。
	var total int64
	h.declared = map[string]bool{}
	for _, e := range sources {
		stat, err := e.Info()
		if err != nil {
			return err
		}
		if stat.Size() > (32<<20)-total {
			return fmt.Errorf("inactive Go declarations exceed size limit in %s", k.dir)
		}
		total += stat.Size()
		p := filepath.Join(k.dir, e.Name())
		data, err := readSelected(p)
		if err != nil {
			return err
		}
		tree, err := parser.ParseFile(token.NewFileSet(), p, data, parser.SkipObjectResolution)
		if err != nil {
			return err
		}
		for _, d := range tree.Decls {
			if fn, ok := d.(*ast.FuncDecl); ok && fn.Recv == nil && fn.Body == nil {
				h.declared[fn.Name.Name] = true
			}
		}
	}
	return nil
}

// Go 声明只能绑定当前包的普通 ABI0 入口。裸名同样没有包前缀，但链接范围不同。
func (s asmSymbol) packageEntry() bool {
	return s.Linkage == "package" && !s.Static && s.Package == "" &&
		s.Offset == 0 && (s.ABI == "" || s.ABI == "ABI0")
}

// 缺省保留未能关联宿主的独立汇编。数据文件、宏未解、混合文件仍需复查。
func (h hostAvailability) excludes(o buildOptions, root, file string, data []byte) bool {
	if len(h.declared) == 0 {
		return false
	}
	probe := newResult(o)
	probe.extract(root, file, "amd64", data, true)
	if len(probe.Diagnostics) != 0 || len(probe.Functions) == 0 || len(probe.DataDeclarationFiles) != 0 {
		return false
	}
	for _, f := range probe.Functions {
		if !f.Symbol.packageEntry() || !h.declared[f.Name] {
			return false
		}
	}
	return true
}

// classification 记录一个候选汇编文件在 amd64、arm64 与中性对照下的生效性判定。
type classification struct {
	SHA256  string            `json:"sha256,omitempty"`
	File    string            `json:"file"`
	Verdict string            `json:"verdict"`
	Active  map[string]bool   `json:"active"`
	Errors  map[string]string `json:"errors,omitempty"`
}

// classify 用同一份源码字节按真实 go/build 上下文判定架构归属，归纳为：
// amd64（对本次判定的三个探针独占：amd64 生效、arm64 与中性对照不生效）、
// arm64（仅 arm64 探针生效）、shared（amd64 与其他探针同时生效）、
// inactive（amd64 探针不生效）、unknown（任一探针判定出错，如约束缺损或跨工具链无法核实的 goexperiment）。
// amd64 判定只覆盖本次架构对（amd64 对 arm64）加中性对照：`amd64 || 386` 也归 amd64
// 并可按本次架构对列为迁移候选，但对 386 等其他架构同样生效，不得声称全球独占。
// `!arm64` 等约束在中性对照下生效，归入 shared，不等价于 amd64。
func (o buildOptions) classify(root, path, file string, data []byte, hosts hostCache) classification {
	amd64, amd64Err := o.matchAssemblyIn(o.context("amd64"), path, data)
	arm64, arm64Err := o.matchAssemblyIn(o.context("arm64"), path, data)
	neutral, neutralErr := o.matchAssemblyIn(o.neutralContext(), path, data)
	if filepath.Ext(path) == ".s" {
		both := amd64 && arm64
		if amd64 && amd64Err == nil {
			h := hosts.lookup(o, path, "amd64")
			amd64Err = h.err
			if amd64Err == nil && !h.eligible {
				amd64 = !h.excludes(o, root, file, data)
			}
		}
		if arm64 && arm64Err == nil {
			h := hosts.lookup(o, path, "arm64")
			arm64, arm64Err = h.eligible, h.err
		}
		if both && amd64 != arm64 && amd64Err == nil && arm64Err == nil {
			// 不能把共享指令当作架构专用来源，补齐另一端 Go 文件后它仍会参编。
			amd64Err = fmt.Errorf("shared assembly has different Go source availability across architectures")
			arm64Err = amd64Err
		}
	}
	out := classification{
		SHA256: fmt.Sprintf("%x", sha256.Sum256(data)),
		File:   file, Active: map[string]bool{"amd64": amd64, "arm64": arm64, "neutral": neutral},
		Errors: map[string]string{},
	}
	for _, pair := range []struct {
		name string
		err  error
	}{{"amd64", amd64Err}, {"arm64", arm64Err}, {"neutral", neutralErr}} {
		if pair.err != nil {
			out.Errors[pair.name] = pair.err.Error()
		}
	}
	switch {
	case len(out.Errors) != 0:
		out.Verdict = "unknown"
	case amd64 && !arm64 && !neutral:
		out.Verdict = "amd64"
	case !amd64 && arm64 && !neutral:
		out.Verdict = "arm64"
	case amd64:
		out.Verdict = "shared"
	default:
		out.Verdict = "inactive"
	}
	return out
}

// suffixKind 用文件名后缀规则判断名字是否为构建工具链认识的 GOOS 或 GOARCH 值。
//
// matchTag 对 GOOS 与 GOARCH 一视同仁，只把名字换进 GOARCH 再看文件是否生效，会把已知系统名误判成架构。
// 两段后缀 `x_<name>_<arch>.go` 只在 name 是已知系统名时要求 GOOS 等于 name，据此识别系统名；
// 单段后缀 `x_<name>.go` 在不匹配的架构下被排除、换成该架构后恢复生效，据此识别架构名。未知名字不受后缀规则影响。
func (o buildOptions) suffixKind(arch, name string) (isArch, isOS bool) {
	ctx := o.context(arch)
	goos := ctx.GOOS
	ctx.OpenFile = func(string) (io.ReadCloser, error) {
		return io.NopCloser(strings.NewReader("package p\n")), nil
	}
	active := func(file, goarch, system string) bool {
		probe := ctx
		probe.GOARCH, probe.GOOS = goarch, system
		matched, err := probe.MatchFile("", file)
		return err == nil && matched
	}
	if system := "x_" + name + "_" + arch + ".go"; !active(system, arch, goos) && active(system, arch, name) {
		return false, true
	}
	single := "x_" + name + ".go"
	return !active(single, arch, goos) && active(single, name, goos), false
}

// headerConstraints 汇总文件头构建约束里的正标签和 go1.x 版本标签，并返回约束原文。
// 同时存在时 `//go:build` 优先，与 go/build 的判定一致；多行 `// +build` 逐行解析后按与关系合并。
func headerConstraints(tree *ast.File) (map[string]bool, map[string]bool, string) {
	tags, releases := map[string]bool{}, map[string]bool{}
	var plus []string
	for _, group := range tree.Comments {
		if group.Pos() > tree.Package {
			break
		}
		for _, comment := range group.List {
			line := strings.TrimSpace(comment.Text)
			switch {
			case constraint.IsGoBuild(line):
				if expr, err := constraint.Parse(line); err == nil {
					collectTags(expr, false, tags, releases)
					return tags, releases, strings.TrimSpace(strings.TrimPrefix(line, "//go:build:"))
				}
			case constraint.IsPlusBuild(line):
				if expr, err := constraint.Parse(line); err == nil {
					collectTags(expr, false, tags, releases)
					plus = append(plus, line)
				}
			}
		}
	}
	return tags, releases, strings.Join(plus, " ")
}

// collectTags 收集约束表达式里的正标签；negated 为真时跳过被否定的名字，它们不是生效所需的条件。
func collectTags(expr constraint.Expr, negated bool, tags, releases map[string]bool) {
	switch e := expr.(type) {
	case *constraint.TagExpr:
		if !negated {
			if strings.HasPrefix(e.Tag, "go1.") {
				releases[e.Tag] = true
			} else {
				tags[e.Tag] = true
			}
		}
	case *constraint.NotExpr:
		collectTags(e.X, true, tags, releases)
	case *constraint.AndExpr:
		collectTags(e.X, negated, tags, releases)
		collectTags(e.Y, negated, tags, releases)
	case *constraint.OrExpr:
		collectTags(e.X, negated, tags, releases)
		collectTags(e.Y, negated, tags, releases)
	}
}

// buildConditions 列出让一个当前不生效的文件变为生效的单项构建条件：切换 GOARCH、增加一个构建标签、
// 启用 cgo 或提高 Go 版本。只描述条件供回查，不替调用方打开任何标签。
func (o buildOptions) buildConditions(arch, dir, name string, tree *ast.File) []string {
	tags, releases, text := headerConstraints(tree)
	ctx := o.context(arch)
	matches := func(change func(*build.Context)) bool {
		probe := ctx
		change(&probe)
		active, err := o.matchFile(probe, dir, name)
		return err == nil && active
	}
	var conditions []string
	// 架构候选：迁移目标 arm64 排最前，其后是文件名后缀和约束里按字母序出现的架构名。
	archs := []string{"arm64"}
	if stem := strings.TrimSuffix(name, ".go"); strings.Contains(stem, "_") {
		archs = append(archs, stem[strings.LastIndex(stem, "_")+1:])
	}
	seenArch := map[string]bool{}
	for _, candidate := range append(archs, slices.Sorted(maps.Keys(tags))...) {
		if seenArch[candidate] {
			continue
		}
		seenArch[candidate] = true
		// arm64 是迁移目标，总是试探；其余名字只在它是已知架构时才按 GOARCH 试探。
		if isArch, _ := o.suffixKind(arch, candidate); candidate != "arm64" && !isArch {
			continue
		}
		if matches(func(c *build.Context) { c.GOARCH = candidate }) {
			conditions = append(conditions, "GOARCH="+candidate)
		}
	}
	for _, tag := range slices.Sorted(maps.Keys(tags)) {
		// 编译器标签与工具链实验标签不由 -tags 设置；系统名换 GOOS 才生效。各按自己的开关试探并标注。
		isArch, isOS := o.suffixKind(arch, tag)
		switch {
		case isArch:
		case isOS:
			if matches(func(c *build.Context) { c.GOOS = tag }) {
				conditions = append(conditions, "GOOS="+tag)
			}
		case tag == "cgo":
			if matches(func(c *build.Context) { c.CgoEnabled = true }) {
				conditions = append(conditions, "cgo enabled")
			}
		case tag == "gc" || tag == "gccgo":
			if matches(func(c *build.Context) { c.Compiler = tag }) {
				conditions = append(conditions, "compiler "+tag)
			}
		case strings.HasPrefix(tag, "goexperiment."):
			if matches(func(c *build.Context) { c.ToolTags = append(slices.Clone(c.ToolTags), tag) }) {
				conditions = append(conditions, "experiment "+tag)
			}
		default:
			if matches(func(c *build.Context) { c.BuildTags = append(slices.Clone(c.BuildTags), tag) }) {
				conditions = append(conditions, "tags "+tag)
			}
		}
	}
	for _, release := range slices.Sorted(maps.Keys(releases)) {
		var all []string
		for minor := 1; ; minor++ {
			all = append(all, fmt.Sprintf("go1.%d", minor))
			if all[len(all)-1] == release {
				break
			}
		}
		if matches(func(c *build.Context) { c.ReleaseTags = append(slices.Clone(c.ReleaseTags), all...) }) {
			conditions = append(conditions, release+" or later")
		}
	}
	if len(conditions) == 0 {
		if text != "" {
			conditions = append(conditions, "requires "+text)
		} else {
			conditions = append(conditions, "excluded by file name")
		}
	}
	return conditions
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
	Results  []string `json:"results,omitempty"`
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

// goWrapperCall 是薄包装的一个调用点。Call 与调用方宿主上的直接调用记录同一形态，Target 是薄包装自己的名字；
// Function、Receiver、File 与 Baseline 取自调用方。
type goWrapperCall struct {
	Function string `json:"function"`
	Receiver string `json:"receiver,omitempty"`
	File     string `json:"file"`
	// Kind 区分直接调用与经局部别名的调用。
	Kind     string      `json:"kind"`
	Baseline *goLocation `json:"baseline_counterpart,omitempty"`
	Call     goCall      `json:"call"`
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

// goVarInit 记录包级初始化 `var V = C()`。直接调用汇编声明时 Queries 为空，
// 只有初始化函数内部的局部布尔判断才列出所调用的查询。
type goVarInit struct {
	Variable string   `json:"variable"`
	Function string   `json:"function"`
	File     string   `json:"file"`
	Line     int      `json:"line"`
	Exported bool     `json:"exported"`
	Type     string   `json:"type"`
	Queries  []string `json:"queries"`
}

// goNameReference 记录实际使用位置，精确区分查询、初始化、分派和其他用法。
type goNameReference struct {
	Name    string   `json:"name"`
	File    string   `json:"file"`
	Line    int      `json:"line"`
	Column  int      `json:"column"`
	Kind    string   `json:"kind"`
	Owner   string   `json:"owner,omitempty"`
	Targets []string `json:"targets,omitempty"`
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
	// Conditions 列出参考生效所需的构建条件，只出现在两种构建下都不生效的互补实现上。
	Conditions []string `json:"conditions,omitempty"`
	// Chain 是从汇编入口到参考所在函数的唯一调用链，由外向内排列；参考不在调用链上时为空。
	Chain []goChainHop `json:"chain,omitempty"`
}

// goReferenceSite 是一条参考关系的发现位置。
type goReferenceSite struct {
	Relation string `json:"relation"`
	Via      string `json:"via"`
	File     string `json:"file"`
	Line     int    `json:"line"`
}

// goChainHop 是调用链上的一跳：From 在 File:Line 调用 To，Guards 是调用点的词法守卫。
type goChainHop struct {
	From   string    `json:"from"`
	To     string    `json:"to"`
	Kind   string    `json:"kind"`
	File   string    `json:"file"`
	Line   int       `json:"line"`
	Guards []goGuard `json:"lexical_guards,omitempty"`
}

// goReferenceGap 说明沿调用链回查时无法继续唯一解析的位置。
type goReferenceGap struct {
	Reason   string `json:"reason"`
	Function string `json:"function"`
	File     string `json:"file"`
	Line     int    `json:"line"`
}

// goPackageSource 是包目录内一个非测试 Go 文件在主构建与基线构建下的归属。
type goPackageSource struct {
	// Role 为 main、baseline 或 excluded：主构建生效、仅基线构建生效、两种构建都不生效。
	Role         string `json:"role"`
	SHA256       string `json:"sha256,omitempty"`
	Declarations int    `json:"declarations,omitempty"` // 仅配对命中文件，按非 import 的顶层声明组计数。
}

// goPackage 记录一个含生效汇编的包目录内的 Go 文件集，供带源码重放核对构建配置与候选文件集。
type goPackage struct {
	Directory string                     `json:"directory"`
	Arch      string                     `json:"goarch"`
	Sources   map[string]goPackageSource `json:"sources"`
	// 仅配对时记录目标包同名定义。空数组表示查过但没有命中，字段缺失不能当成无匹配。
	TargetDefinitions *[]targetDefinition `json:"target_definitions,omitempty"`
}

type targetDefinition struct {
	Name      string `json:"name"`
	File      string `json:"file"`
	Line      int    `json:"line"`
	Kind      string `json:"kind"`
	Main      bool   `json:"main"`
	Signature string `json:"signature,omitempty"`
	Baseline  *bool  `json:"baseline"` // 未配置基线或无法判定时为 null。
}

// 汇编声明的 baseline_state 取值。
const (
	baselineLocated     = "located"
	baselineAbsent      = "absent"
	baselineAmbiguous   = "ambiguous"
	baselineEntryActive = "entry-active-in-baseline"
	baselineForwardsAsm = "forwards-to-assembly"
	baselineDisabled    = "disabled"
	roleMain            = "main"
	roleBaseline        = "baseline"
	roleExcluded        = "excluded"
	relationWrapperBase = "wrapper-baseline-counterpart"
	relationOtherBuild  = "other-build-implementation"
	hopFunctionValue    = "function-value"
)

type goJumpBody struct {
	goLocation
	Function  string `json:"function"`
	Signature string `json:"signature"`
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
	// 匿名 bool 结果的 arg1 是布局占位，区别于显式命名为 arg1 的结果。
	Unnamed bool `json:"unnamed,omitempty"`
	// 显示名 argN 可能来自声明、匿名槽或空白槽。单独保留 asmdecl 使用的 FP 名称。
	FPName string `json:"fp_name,omitempty"`
	// Array 记录指针形参指向的同包定长无符号整型数组，供核对汇编访问的完整对象长度。
	Array *arrayParam `json:"array,omitempty"`
	// Word 记录双端核实的具名无符号 64 位整型布局：形参或结果按值传入 T 或 []T。
	Word *wordLayout `json:"word,omitempty"`
}
type goFrame struct {
	Module   *layoutProof `json:"module,omitempty"`
	Params   []goSlot     `json:"params"`
	Results  []goSlot     `json:"results"`
	Complete bool         `json:"complete"`
	// ValuePointers 列出按值形参结构体内已证指针字段的 FP 绝对偏移，只有 completeValue 的完整证明帧附带。
	ValuePointers []valuePointerSlot `json:"value_pointers,omitempty"`
	// 与指针同时参与寻址时，只允许有正向类型证据的整数字和整数字切片。
	IntegerWords  []int64 `json:"integer_words,omitempty"`
	IntegerSlices []int64 `json:"integer_slices,omitempty"`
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

// valuePointerSlot 记录按值形参结构体内一个已证指针字段的 FP 绝对偏移与参数身份。
// 仅正向证据：列出的偏移整字读出必得指针，未列出的偏移不声称不是指针；
// 与描述指针形参指向对象内部槽位的 gc_pointer_slots 互不相干。
type valuePointerSlot struct {
	Param         string `json:"param"`
	ParamFPOffset int64  `json:"param_fp_offset"`
	Field         string `json:"field"`
	FPOffset      int64  `json:"fp_offset"`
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
	Role               string                `json:"role"`
	EmptyBody          bool                  `json:"empty_body,omitempty"`
	Assembly           []string              `json:"assembly,omitempty"`
	Calls              []goCall              `json:"calls,omitempty"`
	Dispatches         []goDispatch          `json:"function_value_dispatches,omitempty"`
	DispatchCandidates []goDispatchCandidate `json:"dispatch_candidates,omitempty"`
	DispatchPairs      []goDispatchPair      `json:"dispatch_pairs,omitempty"`
	Imports            map[string]string     `json:"imports,omitempty"`
	GCPointerSlots     []gcPointerSlot       `json:"gc_pointer_slots,omitempty"`
	// 空列表表示已检查本文件的指令和本包的符号改名，字段缺失表示没有证据。
	FileDirectives *[]string `json:"file_directives,omitempty"`
	// Frame 给出汇编声明的 ABI0 栈帧布局，用来区分 ABI 返回槽写入与业务状态写入。
	Frame *goFrame `json:"frame,omitempty"`
	// NumericTypes 给出汇编声明签名里各数值类型展平后的布局，键与签名文本的写法一致。
	NumericTypes map[string]string `json:"numeric_types,omitempty"`
	// SameSignature 列出同包内签名完全相同、有 Go 函数体的包级函数，只作参考的候选，不代表语义相同。
	SameSignature []string      `json:"same_signature,omitempty"`
	ValueUses     []goValueUse  `json:"function_value_uses,omitempty"`
	Unresolved    []goIndirect  `json:"unresolved_calls,omitempty"`
	References    []goReference `json:"go_references,omitempty"`
	// 同名 Go 实现的位置，跳转形态由指令图核对。不能作为链接或等价证明。
	JumpBody *goJumpBody `json:"jump_body,omitempty"`
	// DispatchVariables 列出分发到该汇编入口的包级函数变量。
	DispatchVariables []string `json:"dispatch_variables,omitempty"`
	// VarInitCalls 是严格资格表内的包级初值直调记录，按本构建文件集提取并附在唯一目标声明上；
	// 另一构建未提取到的记录不会出现在该端。
	VarInitCalls []goVarInit `json:"var_init_calls,omitempty"`
	// InitCallCandidates 列出未达严格资格表的包级初值调用位置：保留位置供复核，不宣称直接调用资格或执行时机。
	InitCallCandidates []goInitCallCandidate `json:"init_call_candidates,omitempty"`
	// Baseline 指向调用汇编的宿主函数在纯 Go 基线构建下的同名实现。
	Baseline *goLocation `json:"baseline_counterpart,omitempty"`
	// BaselineState 只出现在汇编声明上，说明同名基线实现能否充当入口基线：located（唯一实现且基线构建
	// 排除该入口）、absent、ambiguous、entry-active-in-baseline、forwards-to-assembly 或 disabled。
	BaselineState string `json:"baseline_state,omitempty"`
	// OtherBuildImplementations 列出同包内只在其他架构或未配置标签下生效的同名 Go 实现，仅供回查。
	OtherBuildImplementations []goReference `json:"other_build_implementations,omitempty"`
	// ReferenceGaps 列出沿调用链回查时无法继续唯一解析的位置。
	ReferenceGaps []goReferenceGap `json:"reference_gaps,omitempty"`
	// PlainCalls 记录对包级名字的调用，供调用链回查；名字指向谁要等全部声明收齐后才能判定。
	PlainCalls []goCall `json:"-"`
	// WrapperFor 非空表示该宿主是薄包装，值是它转发的汇编入口。薄包装对入口的调用不带守卫，入口的执行条件
	// 只取决于薄包装的调用方：WrapperCallers 是这些调用方的调用点，代替薄包装自己的调用成为入口的调用点；
	// WrapperValueUses 是薄包装被当作函数值使用的位置，这些位置的调用方无法静态确定。
	WrapperFor       string           `json:"wrapper_for,omitempty"`
	WrapperCallers   []goWrapperCall  `json:"wrapper_callers,omitempty"`
	WrapperValueUses []goReferenceGap `json:"wrapper_value_uses,omitempty"`
	// node 是该宿主对应的函数声明，供调用链回查函数体内的值使用。
	node *ast.FuncDecl
}
type hostFacts struct {
	Functions   []goHost          `json:"functions"`
	Files       map[string]string `json:"source_sha256"`
	Diagnostics []diagnostic      `json:"diagnostics"`
	Inactive    []string          `json:"inactive_assembly,omitempty"`
	// PackageValueUses 记录包级变量初始化时把汇编函数当值使用的位置，这类入口的调用路径无法静态确定。
	PackageValueUses []goValueUse `json:"package_function_value_uses,omitempty"`
	// VarInits 记录以单个包级函数调用为初值的包级变量：`var V = C()`。
	VarInits []goVarInit `json:"package_var_init_calls,omitempty"`
	// NameReferences 记录无体汇编声明名与这类初值变量、初始化函数在全包的每个引用点，
	// 引用完整性用于核对查询结果没有被分派之外的路径观察。
	NameReferences []goNameReference `json:"package_name_references,omitempty"`
	// ProbeFlags 记录 AMD64 构建里接收无参汇编查询结果的包级变量及其全部引用。
	ProbeFlags []goProbeFlag `json:"package_probe_flags,omitempty"`
	// Packages 记录每个含生效汇编的包目录在主构建与基线构建下的 Go 文件集，供重放核对候选文件集。
	Packages []goPackage `json:"packages,omitempty"`
	// CrossCalls, CrossDispatches, CrossValueUses, CrossCallFiles record repo-wide non-test Go callers.
	CrossCalls      []crossPackageCall     `json:"cross_package_calls,omitempty"`
	CrossDispatches []crossPackageDispatch `json:"cross_package_dispatches,omitempty"`
	CrossValueUses  []crossPackageValueUse `json:"cross_package_value_uses,omitempty"`
	CrossCallFiles  map[string]string      `json:"cross_package_call_sha256,omitempty"`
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
	// assembly 列出函数体直接调用或当值使用的汇编入口名；非空说明该实现转发到汇编。
	assembly []string
}

// otherBuildFunc 是两种构建下都不生效的文件里的 Go 实现，仅供回查。
type otherBuildFunc struct {
	location   goLocation
	signature  string
	conditions []string
}

type packageSource struct {
	set             *token.FileSet
	files           []parsedGoFile
	declared        map[string]map[string][]string
	pairedTargets   map[string][]string // 仅临时对照时保留两端与活动 AMD64 TEXT 同名的包级声明和实现。
	packageText     map[string]bool     // 已核对链接作用域和零偏移的包内 TEXT ID。
	jumpTargets     map[string]string   // 源入口 ID 到单次跳转引用的同包名字。
	amd64Only       bool                // 本次只提取源端，不能声称已验证目标端。
	dualAssembly    bool                // 当前包两种架构都选中了真实汇编。
	baseline        map[string]map[string][]baselineFunc
	baselineAssigns map[string]map[string][]goAssign
	baselineOnly    []parsedGoFile // 双架构分析或目标声明核对时保留 ARM64 基线独有的声明。
	// activeInBaseline 记录主构建下生效的文件在基线构建下是否仍生效。
	activeInBaseline map[string]bool
	// otherBuild 按包与 `接收者|函数名` 索引两种构建下都不生效的同名实现。
	otherBuild map[string]map[string][]otherBuildFunc
	// pkg 记录目录内全部非测试 Go 文件的归属与摘要。
	pkg goPackage
	// baselineCtx 是追加基线标签后的构建配置；asmExcluded 记录各汇编入口文件在基线构建下是否不生效。
	baselineCtx          build.Context
	arrayLayoutUncertain bool // 不能排除其他文件遮蔽内建整型时不补充数组事实。
	options              buildOptions
	asmExcluded          map[string]bool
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

// 仅确认变量能到达汇编后才格式化实参和续写语句。tail 在 block 中按层复制，
// AST 和作用域区间在整个包的遍历与解析期间保持不变。
type pendingDispatch struct {
	call  goDispatch
	args  []ast.Expr
	tail  [][]ast.Stmt
	spans [][2]token.Pos
}

func (p pendingDispatch) resolve(set *token.FileSet, targets []string) goDispatch {
	call := p.call
	call.Targets = targets
	for _, arg := range p.args {
		call.Arguments = append(call.Arguments, goText(set, arg))
	}
	if p.tail != nil {
		w := callWalker{set: set, spans: p.spans}
		steps, sites := w.continuation(p.tail)
		call.Continuation, call.ContinuationCalls = steps, calleeNames(sites)
	}
	return call
}

// callWalker 在单个 Go 函数体内记录对汇编函数的调用、把汇编函数当值使用的位置、
// 包级变量的函数值赋值和解析不到目标的间接调用。
type callWalker struct {
	set        *token.FileSet
	file       string
	targets    map[string][]string
	spans      [][2]token.Pos
	aliases    map[string]string
	closureVar string
	calls      []goCall
	uses       []goValueUse
	indirect   []goIndirect
	candidates []pendingDispatch
	assigns    []goAssign
	plain      []goCall
}

func newCallWalker(set *token.FileSet, file string, targets map[string][]string, spans [][2]token.Pos) *callWalker {
	return &callWalker{set: set, file: file, targets: targets, spans: spans, aliases: map[string]string{}}
}

// packageLevel 判断标识符是否指向包级名字：局部变量、参数等在文件内已解析到声明对象的不算。
func packageLevel(ident *ast.Ident) bool {
	return ident.Obj == nil || ident.Obj.Kind == ast.Fun
}

func (w *callWalker) isAsmFunction(ident *ast.Ident) bool {
	return len(w.targets[ident.Name]) == 1 && packageLevel(ident)
}

// use 记录汇编函数被当作值（而非直接调用）使用的位置。
func (w *callWalker) use(ident *ast.Ident, kind, variable, text string) {
	p := w.set.Position(ident.Pos())
	w.uses = append(w.uses, goValueUse{Target: w.targets[ident.Name][0], Use: kind, Variable: variable, Text: shorten(text), Line: p.Line, Column: p.Column})
}

// goInitCallCandidate 是包级初值里未达严格资格表的调用位置：保留确切位置与目标名供复核，
// 不宣称直接调用资格，也不宣称在包初始化时执行。
type goInitCallCandidate struct {
	Name     string `json:"name"`
	File     string `json:"file"`
	Line     int    `json:"line"`
	Column   int    `json:"column"`
	Variable string `json:"variable,omitempty"`
	Text     string `json:"text"`
}

// 包级初值含闭包时才需要额外核实函数体内的绑定，避免把同名参数当作汇编入口。
func hasInitClosure(files []parsedGoFile) bool {
	for _, p := range files {
		for _, decl := range p.ast.Decls {
			if gen, ok := decl.(*ast.GenDecl); ok && gen.Tok == token.VAR {
				for n := range ast.Preorder(gen) {
					if _, ok := n.(*ast.FuncLit); ok {
						return true
					}
				}
			}
		}
	}
	return false
}

// packageInitEvidence 复核包级变量初值。取值只有经类型检查证明与本包唯一无体汇编声明是同一对象
// 时才登记函数值使用和分派，一一对应的多赋值里变量各指其名；未达严格资格表的调用位置保留候选。
// 已证明指向其他对象的标识符不生成本包记录；解析失败的未绑定名保守保留候选，不按名字归属。
func packageInitEvidence(set *token.FileSet, files []parsedGoFile, info *types.Info, marks map[*ast.Ident]goNameReference, declared map[string][]string, packageText map[string]bool) ([]goValueUse, []goInitCallCandidate, map[string]string) {
	names := uniquePackageNames(files)
	target := func(id *ast.Ident) (string, bool) {
		if localAsmDecl(id, names, info) == nil || len(declared[id.Name]) != 1 || !packageText[declared[id.Name][0]] {
			return "", false
		}
		return declared[id.Name][0], true
	}
	// 解析到其他对象的一律不保留；解析失败时按唯一无体声明的形状保守保留候选。
	potential := func(id *ast.Ident) bool {
		if _, ok := target(id); ok {
			return true
		}
		if info.Uses[id] != nil || !packageLevel(id) {
			return false
		}
		def := names[id.Name]
		if def == nil || def.Obj == nil {
			return false
		}
		fn, ok := def.Obj.Decl.(*ast.FuncDecl)
		return ok && fn.Body == nil && fn.Recv == nil && fn.Type.TypeParams == nil &&
			len(declared[id.Name]) == 1 && packageText[declared[id.Name][0]]
	}
	var uses []goValueUse
	var candidates []goInitCallCandidate
	pairs := map[string]string{}
	for _, p := range files {
		for _, decl := range p.ast.Decls {
			gen, ok := decl.(*ast.GenDecl)
			if !ok || gen.Tok != token.VAR {
				continue
			}
			for _, spec := range gen.Specs {
				value := spec.(*ast.ValueSpec)
				joined := make([]string, 0, len(value.Names))
				for _, name := range value.Names {
					joined = append(joined, name.Name)
				}
				var text string
				render := func() string {
					if text == "" {
						text = shorten(goText(set, value))
					}
					return text
				}
				paired := len(value.Names) == len(value.Values)
				for i, expr := range value.Values {
					owner := strings.Join(joined, ",")
					if paired {
						owner = value.Names[i].Name
					}
					if id, ok := ast.Unparen(expr).(*ast.Ident); ok && paired && value.Names[i].Name != "_" {
						variable, _ := info.Defs[value.Names[i]].(*types.Var)
						if entry, ok := target(id); ok && variable != nil {
							typ := variable.Type()
							if _, callable := typ.Underlying().(*types.Signature); callable && types.AssignableTo(info.Uses[id].Type(), typ) {
								pairs[owner] = entry
							}
						}
					}
					called := map[*ast.Ident]bool{}
					ast.Inspect(expr, func(n ast.Node) bool {
						if call, ok := n.(*ast.CallExpr); ok {
							if id, ok := ast.Unparen(call.Fun).(*ast.Ident); ok {
								called[id] = true
							}
						}
						return true
					})
					ast.Inspect(expr, func(n ast.Node) bool {
						id, ok := n.(*ast.Ident)
						if !ok {
							return true
						}
						if entry, ok := target(id); ok && !called[id] {
							pos := set.Position(id.Pos())
							uses = append(uses, goValueUse{Target: entry, Use: "assign", Variable: owner, File: p.file, Text: render(), Line: pos.Line, Column: pos.Column})
							return true
						}
						if called[id] && potential(id) && marks[id].Kind != "init" {
							pos := set.Position(id.Pos())
							candidates = append(candidates, goInitCallCandidate{Name: id.Name, File: p.file, Line: pos.Line, Column: pos.Column, Variable: owner, Text: render()})
						}
						return true
					})
				}
			}
		}
	}
	return uses, candidates, pairs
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
				// 局部变量或参数遮蔽了同名包级函数时，调用不指向那个函数。
				add(goCallee{Name: ident.Name, Line: w.set.Position(node.Pos()).Line, Plain: packageLevel(ident)})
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
			if packageLevel(fun) {
				// 普通的包级调用与汇编直接调用用同一套记录：薄包装的调用方要带实参、守卫、续写与互补分支。
				w.plain = append(w.plain, w.callRecord(expr, guards, tail, results, returned, fun.Name, kindPlain))
			}
			if isPackageVar(w.spans, fun) {
				candidate := pendingDispatch{
					call: goDispatch{Variable: fun.Name, Callee: fun.Name, Line: p.Line, Column: p.Column},
					args: expr.Args, spans: w.spans,
				}
				for _, level := range guards {
					candidate.call.Guards = append(candidate.call.Guards, level.guard)
				}
				if !returned {
					candidate.tail = tail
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
	w.calls = append(w.calls, w.callRecord(expr, guards, tail, results, returned, target, kind))
}

// callRecord 记录一个调用点：目标、实参与各层词法守卫，以及被调函数返回后的续写与互补分支。
func (w *callWalker) callRecord(expr *ast.CallExpr, guards []guardLevel, tail [][]ast.Stmt, results []string, returned bool, target, kind string) goCall {
	p := w.set.Position(expr.Pos())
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
	return call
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
	// 方法调用 `d.F()`、字面量的键和接口里的方法名只是与汇编函数同名，不是把它当值使用。
	skipped := nonReferenceIdents(root)
	ast.Inspect(root, func(n ast.Node) bool {
		switch node := n.(type) {
		case *ast.FuncLit:
			return false
		case *ast.Ident:
			if w.isAsmFunction(node) && !callees[node] && !skipped[node] {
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

// hostCalls 遍历 Go 函数体，返回汇编调用、函数值使用、包级变量函数值赋值、可能的函数值分发调用、
// 对包级名字的调用，以及仅在汇编函数被当值使用时才保留的间接调用。
func hostCalls(w *callWalker, body *ast.BlockStmt) ([]goCall, []goValueUse, []goAssign, []pendingDispatch, []goCall, []goIndirect) {
	w.block(body.List, nil, nil)
	slices.SortStableFunc(w.calls, func(a, b goCall) int { return a.Line - b.Line })
	slices.SortStableFunc(w.plain, func(a, b goCall) int { return a.Line - b.Line })
	if len(w.uses) == 0 {
		return w.calls, w.uses, w.assigns, w.candidates, w.plain, nil
	}
	return w.calls, w.uses, w.assigns, w.candidates, w.plain, w.indirect
}

// nonReferenceIdents 收集 root 里写着名字却不引用包级对象的标识符：选择器的字段或方法名、
// 复合字面量的键，以及类型字面量里声明的字段名和方法名。
func nonReferenceIdents(root ast.Node) map[*ast.Ident]bool {
	found := map[*ast.Ident]bool{}
	ast.Inspect(root, func(n ast.Node) bool {
		switch node := n.(type) {
		case *ast.SelectorExpr:
			found[node.Sel] = true
		case *ast.KeyValueExpr:
			if ident, ok := node.Key.(*ast.Ident); ok {
				found[ident] = true
			}
		case *ast.Field:
			for _, name := range node.Names {
				found[name] = true
			}
		}
		return true
	})
	return found
}

// valueUseIdents 列出 root 里被当作值使用的包级名字：不是调用的被调函数，也不是 nonReferenceIdents 排除的名字。
func valueUseIdents(root ast.Node) []*ast.Ident {
	called, skipped := map[*ast.Ident]bool{}, nonReferenceIdents(root)
	ast.Inspect(root, func(n ast.Node) bool {
		if call, ok := n.(*ast.CallExpr); ok {
			if ident, ok := call.Fun.(*ast.Ident); ok {
				called[ident] = true
			}
		}
		return true
	})
	var idents []*ast.Ident
	ast.Inspect(root, func(n ast.Node) bool {
		ident, ok := n.(*ast.Ident)
		if !ok || called[ident] || skipped[ident] || !packageLevel(ident) {
			return true
		}
		idents = append(idents, ident)
		return true
	})
	return idents
}

// kindPlain 标记对包级名字的调用，名字指向谁要等全部声明收齐后才能判定。
const kindPlain = "plain"

// thinWrapperTarget 判定同包薄包装并返回它转发的汇编入口，其余返回空串。薄包装是无接收者、非泛型的函数，
// 函数体只有一条语句，把形参按原顺序原样传给直接调用的汇编入口，结果直接返回或没有结果。
func thinWrapperTarget(item *goHost, nameOf map[string]string) string {
	if item.Role != "implementation" || item.Receiver != "" || item.node == nil || item.node.Body == nil {
		return ""
	}
	if len(item.Calls) != 1 || len(item.Dispatches) != 0 {
		return ""
	}
	forward, f := item.Calls[0], item.node
	if f.Type.TypeParams != nil || len(f.Body.List) != 1 || forward.CallKind != "direct" || len(forward.Guards) != 0 || nameOf[forward.Target] == "" {
		return ""
	}
	var expr ast.Expr
	switch stmt := f.Body.List[0].(type) {
	case *ast.ReturnStmt:
		if len(stmt.Results) != 1 {
			return ""
		}
		expr = stmt.Results[0]
	case *ast.ExprStmt:
		expr = stmt.X
	default:
		return ""
	}
	invoke, ok := ast.Unparen(expr).(*ast.CallExpr)
	if !ok || invoke.Ellipsis.IsValid() {
		return ""
	}
	if fun, ok := invoke.Fun.(*ast.Ident); !ok || nameOf[forward.Target] != fun.Name {
		return ""
	}
	var params []string
	for _, field := range f.Type.Params.List {
		if len(field.Names) == 0 {
			return ""
		}
		for _, ident := range field.Names {
			params = append(params, ident.Name)
		}
	}
	if len(params) != len(invoke.Args) {
		return ""
	}
	for index, arg := range invoke.Args {
		ident, ok := ast.Unparen(arg).(*ast.Ident)
		if !ok || ident.Name != params[index] {
			return ""
		}
	}
	return forward.Target
}

func assemblyTargetNames(targets map[string][]string) map[string]string {
	byID := make(map[string]string, len(targets))
	for name, ids := range targets {
		for _, id := range ids {
			byID[id] = name
		}
	}
	return byID
}

// assemblyNames 返回函数体直接调用、建立别名或当值使用的汇编入口名，用于判断一个 Go 实现是否转发到汇编。
func assemblyNames(w *callWalker, byID map[string]string) []string {
	var names []string
	for _, call := range w.calls {
		names = append(names, byID[call.Target])
	}
	for _, use := range w.uses {
		names = append(names, byID[use.Target])
	}
	for _, assign := range w.assigns {
		names = append(names, byID[assign.Value])
	}
	return sortedUnique(slices.DeleteFunc(names, func(name string) bool { return name == "" }))
}

// 常规检查只解析 unsafe。跨包帧和生成头各自只传入已核对的布局依赖。
type localLayoutImporter struct {
	libraries map[string]*types.Package
	used      map[string]bool
}

func (local localLayoutImporter) Import(path string) (*types.Package, error) {
	if pkg := local.libraries[path]; pkg != nil {
		local.used[path] = true
		return pkg, nil
	}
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

// 槽位索引按签名中各组形参与返回值的实际数量展开。
func explicitSlotType(fields *ast.FieldList, index int) ast.Expr {
	if fields != nil {
		for _, f := range fields.List {
			index -= max(1, len(f.Names))
			if index < 0 {
				return f.Type
			}
		}
	}
	return nil
}

// 保持原始布局与 GC 报告的显示名。只有可能与占位名冲突时才补 FP 名称。
func slotNames(declared string, index int, result bool) (string, string) {
	display := "arg" + strconv.Itoa(index+1)
	if declared != "" {
		if declared == "_" || declared == display {
			return display, declared
		}
		return declared, ""
	}
	name := "arg"
	if result {
		name = "ret"
	}
	if index > 0 {
		name += strconv.Itoa(index)
	}
	return display, name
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
			if !knownLayout(t) || isPointer && !knownLayout(ptr.Elem()) {
				if g != 0 {
					return frame
				}
				// 只保留可证输入前缀。已识别的本地类型必须保留限定名，供补帧时核对。
				partial = true
				if !isPointer || ptr.Elem().Underlying() == types.Typ[types.Invalid] {
					expr := explicitSlotType(syntax.Params, i)
					if _, ok := ast.Unparen(expr).(*ast.StarExpr); !ok {
						return frame
					}
					t, label = types.Typ[types.Uintptr], goText(set, expr)
				}
			}
			size, align := sizes.Sizeof(t), sizes.Alignof(t)
			if size < 0 || align <= 0 || offset > (1<<63-1)-(align-1) {
				return frame
			}
			offset = (offset + align - 1) / align * align
			if offset > (1<<63-1)-size {
				return frame
			}
			name, fpName := slotNames(v.Name(), i, g == 1)
			*group.slots = append(*group.slots, goSlot{
				Name: name, Type: label, Offset: offset, Size: size, FPName: fpName,
				Unnamed: g == 1 && v.Name() == "" && types.Identical(v.Type(), types.Typ[types.Bool]),
			})
			offset += size
		}
	}
	frame.Complete = true
	return frame
}

// layoutLanesMax 限制展平后的基本数值个数，超出时按不能展平处理。
const layoutLanesMax = 4096

// flatLayout 把数值、数组和结构体展平为基本类型名与个数；不能展平时个数为 0。
// 结构体的字段全是同一种数值时按那种数值展平，字段类型不一时交给 mixedLayout。
func flatLayout(typ types.Type, sizes types.Sizes) (string, int64) {
	switch t := typ.Underlying().(type) {
	case *types.Basic:
		if t.Info()&(types.IsInteger|types.IsFloat|types.IsBoolean) != 0 && t.Info()&types.IsUntyped == 0 {
			return types.Typ[t.Kind()].Name(), 1
		}
	case *types.Array:
		name, lanes := flatLayout(t.Elem(), sizes)
		if lanes > 0 && t.Len() > 0 && t.Len() <= layoutLanesMax/lanes {
			return name, lanes * t.Len()
		}
	case *types.Struct:
		name, total := "", int64(0)
		for i := 0; i < t.NumFields(); i++ {
			field, lanes := flatLayout(t.Field(i).Type(), sizes)
			if lanes == 0 || name != "" && field != name {
				return mixedLayout(t, sizes)
			}
			name, total = field, total+lanes
		}
		if total > 0 && total <= layoutLanesMax {
			return name, total
		}
	}
	return "", 0
}

// mixedLayout 展平字段类型不一的结构体：叶子全是整数且任何一层都没有填充时，按与结构体对齐同宽的
// 无符号整数计数，这样按元素类型分配的缓冲区自然满足结构体的对齐。填充字节的内容没有保证，
// 布尔与浮点不能按整数随意填写，uintptr 可能存着地址，遇到这些都不展平。
func mixedLayout(typ *types.Struct, sizes types.Sizes) (string, int64) {
	size, align := sizes.Sizeof(typ), sizes.Alignof(typ)
	name := map[int64]string{1: "uint8", 2: "uint16", 4: "uint32", 8: "uint64"}[align]
	if name == "" || size <= 0 || integerBytes(typ, sizes) != size || size/align > layoutLanesMax {
		return "", 0
	}
	return name, size / align
}

// integerBytes 给出类型里整数叶子的总字节数，与 Sizeof 相等就说明没有填充；含其他叶子时为 -1。
func integerBytes(typ types.Type, sizes types.Sizes) int64 {
	switch t := typ.Underlying().(type) {
	case *types.Basic:
		if t.Info()&types.IsInteger != 0 && t.Info()&types.IsUntyped == 0 && t.Kind() != types.Uintptr {
			return sizes.Sizeof(t)
		}
	case *types.Array:
		// 个数上限乘最宽的 8 字节就是能展平的最大字节数，更长的数组不必再算。
		if elem := integerBytes(t.Elem(), sizes); elem >= 0 && t.Len() <= layoutLanesMax*8 {
			return elem * t.Len()
		}
	case *types.Struct:
		total := int64(0)
		for i := 0; i < t.NumFields(); i++ {
			field := integerBytes(t.Field(i).Type(), sizes)
			if field < 0 {
				return -1
			}
			total += field
		}
		return total
	}
	return -1
}

// layoutText 写出展平布局：数值写基本类型名，数组与结构体写成一维数组。
func layoutText(typ types.Type, sizes types.Sizes) string {
	name, lanes := flatLayout(typ, sizes)
	if lanes == 0 {
		return ""
	}
	if _, basic := typ.Underlying().(*types.Basic); basic {
		return name
	}
	return fmt.Sprintf("[%d]%s", lanes, name)
}

// typeKey 按签名解析器的写法给出类型文本，byte 与 rune 换成对应的整数类型。
func typeKey(set *token.FileSet, expr ast.Expr, info *types.Info) string {
	switch t := expr.(type) {
	case *ast.ParenExpr:
		return typeKey(set, t.X, info)
	case *ast.ArrayType:
		if t.Len != nil {
			return "[" + goText(set, t.Len) + "]" + typeKey(set, t.Elt, info)
		}
	case *ast.Ident:
		if basic, ok := types.Unalias(info.TypeOf(expr)).(*types.Basic); ok {
			return types.Typ[basic.Kind()].Name()
		}
	}
	return goText(set, expr)
}

// sameSignature 按名称序列出同包内与 sig 完全相同的 Go 函数，汇编声明除外。
func sameSignature(fn *types.Func, sig *types.Signature, declared map[string][]string) []string {
	var found []string
	scope := fn.Pkg().Scope()
	for _, name := range scope.Names() {
		other, ok := scope.Lookup(name).(*types.Func)
		if _, assembly := declared[name]; ok && !assembly && types.Identical(other.Type(), sig) {
			found = append(found, name)
		}
	}
	return found
}

// numericLayouts 给出签名里具名数值、命名长度数组与不含指针的数值结构体展平后的布局，键与签名文本的写法一致。
// 类型取自函数对象：不检查函数体时 types.Info 只记录标识符，数组字面类型查不到。
func numericLayouts(set *token.FileSet, fn *ast.FuncType, sig *types.Signature, info *types.Info, sizes types.Sizes) map[string]string {
	found := map[string]string{}
	collect := func(list *ast.FieldList, vars *types.Tuple) {
		if list == nil {
			return
		}
		index := 0
		for _, field := range list.List {
			expr, typ, prefix := field.Type, vars.At(index).Type(), ""
			index += max(len(field.Names), 1)
			switch t := expr.(type) {
			case *ast.StarExpr:
				expr = t.X
			case *ast.Ellipsis:
				expr = t.Elt
			case *ast.ArrayType:
				if t.Len == nil {
					expr = t.Elt
				}
			default:
				// 具名切片直接作参数时，展开成切片写法。
				if slice, ok := typ.Underlying().(*types.Slice); ok {
					typ, prefix = slice.Elem(), "[]"
				}
			}
			if outer, ok := typ.(interface{ Elem() types.Type }); ok && expr != field.Type {
				typ = outer.Elem()
			}
			key := typeKey(set, expr, info)
			if layout := layoutText(typ, sizes); layout != "" && prefix+layout != key {
				found[key] = prefix + layout
			}
		}
	}
	collect(fn.Params, sig.Params())
	collect(fn.Results, sig.Results())
	return found
}

func integerWord(typ types.Type, sizes types.Sizes) bool {
	basic, ok := typ.Underlying().(*types.Basic)
	return ok && basic.Info()&types.IsInteger != 0 && sizes.Sizeof(typ) == sizes.Sizeof(types.Typ[types.Uintptr])
}

// visitFrameWords 只递归内联结构体，既不解引用嵌套指针，也不展开数组。
// 按值参数必须完整且工作量有界。原有 GC 检查仍遍历所有可证前缀，不能截掉潜在写屏障。
func visitFrameWords(typ types.Type, pos token.Pos, sizes types.Sizes, emit func(token.Pos, string, int64), integer func(int64)) bool {
	byValue := integer != nil
	word := sizes.Sizeof(types.Typ[types.Uintptr])
	remaining := 256
	var visit func(types.Type, token.Pos, string, int64, int) bool
	visit = func(typ types.Type, pos token.Pos, field string, offset int64, depth int) bool {
		if offset < 0 || offset > (1<<63-1)-word {
			return false
		}
		switch t := typ.Underlying().(type) {
		case *types.Struct:
			if byValue {
				remaining -= t.NumFields()
				if depth > 8 || remaining < 0 {
					return false
				}
			}
			fields := knownPrefix(t.NumFields(), t.Field, sizes)
			if byValue && len(fields) != t.NumFields() {
				return false
			}
			for j, rel := range sizes.Offsetsof(fields) {
				member := fields[j]
				if member.Name() == "_" {
					continue
				}
				if rel < 0 || rel > (1<<63-1)-offset ||
					!visit(member.Type(), member.Pos(), field+"."+member.Name(), offset+rel, depth+1) {
					if byValue {
						return false
					}
				}
			}
			return true
		case *types.Pointer, *types.Map, *types.Chan, *types.Signature:
		case *types.Slice:
			field += ".data"
		case *types.Interface:
			offset += word
			field += ".data"
		case *types.Basic:
			if byValue && integerWord(t, sizes) {
				integer(offset)
			}
			switch t.Kind() {
			case types.UnsafePointer:
			case types.String:
				field += ".data"
			default:
				return t.Kind() != types.Invalid
			}
		default:
			return false
		}
		emit(pos, strings.TrimPrefix(field, "."), offset)
		return true
	}
	return visit(typ, pos, "", 0, 0)
}

// pointerSlots 展开函数签名中指针参数所指内联结构体的全部 GC 指针字段偏移槽位。
func pointerSlots(set *token.FileSet, sig *types.Signature, sizes types.Sizes) []gcPointerSlot {
	params := knownPrefix(sig.Params().Len(), sig.Params().At, sizes)
	offsets := sizes.Offsetsof(params)
	word := sizes.Sizeof(types.Typ[types.Uintptr])
	var slots []gcPointerSlot
	for i, param := range params {
		ptr, ok := param.Type().Underlying().(*types.Pointer)
		if !ok || offsets[i] < 0 {
			continue
		}
		// 无名指针参数与宿主帧一致按 argN 命名，避免漏发槽位；匹配仍按 FP 偏移进行。
		name, _ := slotNames(param.Name(), i, false)
		visitFrameWords(ptr.Elem(), param.Pos(), sizes, func(pos token.Pos, field string, offset int64) {
			position := set.Position(pos)
			slots = append(slots, gcPointerSlot{
				Param: name, ParamFPOffset: offsets[i], Offset: offset, Size: word,
				Field: field, File: position.Filename, Line: position.Line,
			})
		}, nil)
	}
	return slots
}

// collectActivePackages 根据构建约束筛选生效的汇编函数所属包，并登记不生效的汇编 ID。
func collectActivePackages(root string, out *result, h *hostFacts, paired bool, layoutDirs []string) (map[hostScope]map[string][]string, []hostScope, map[string]bool) {
	packages := map[hostScope]map[string][]string{}
	packageText := map[string]bool{}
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
			// 补读目标端的 Go 文件，不引入虚构的汇编入口或影响已有的双架构选择。
			if paired && k.arch == "amd64" {
				other := hostScope{k.dir, "arm64"}
				if packages[other] == nil {
					packages[other] = map[string][]string{}
				}
			}
		}
		if f.Symbol.packageEntry() {
			packages[k][f.Name] = append(packages[k][f.Name], f.ID)
			packageText[f.ID] = true
		}
	}
	// nil 表示只取布局证据，不引入依赖包的汇编。即使没有活动 TEXT 也要复核生成头。
	addLayout := func(k hostScope) {
		if _, exists := packages[k]; !exists {
			packages[k] = nil
		}
	}
	for _, dir := range layoutDirs {
		addLayout(hostScope{dir, "amd64"})
	}
	if out.headerSources != nil {
		for key := range out.headerSources.inputs {
			addLayout(hostScope{filepath.Join(root, key.dir), key.arch})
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
	return packages, keys, packageText
}

func receiverText(set *token.FileSet, f *ast.FuncDecl) string {
	if f.Recv == nil || len(f.Recv.List) == 0 {
		return ""
	}
	return goText(set, f.Recv.List[0].Type)
}

// baselineFunc 描述基线构建文件里的一个有体函数：位置、签名、对包级变量的函数值赋值，
// 以及函数体直接调用或当值使用的汇编入口名。
func baselineFuncs(set *token.FileSet, name string, f *ast.FuncDecl, asmTargets map[string][]string, byID map[string]string, spans [][2]token.Pos) (baselineFunc, []goAssign) {
	w := newCallWalker(set, name, asmTargets, spans)
	w.block(f.Body.List, nil, nil)
	return baselineFunc{
		location:  goLocation{File: name, Line: set.Position(f.Pos()).Line, EndLine: set.Position(f.End()).Line},
		signature: goText(set, f.Type),
		assembly:  assemblyNames(w, byID),
	}, w.assigns
}

// baselineExcludedFiles 判断各生效汇编入口文件在基线构建下是否不生效；读取或判定失败时不认为已排除。
func baselineExcludedFiles(root string, k hostScope, out *result, ids []string) map[string]bool {
	wanted := map[string]bool{}
	for _, id := range ids {
		wanted[id] = true
	}
	excluded, decided := map[string]bool{}, map[string]bool{}
	baseline := out.Build.baselineContext(k.arch)
	for _, f := range out.Functions {
		if f.inactive || !wanted[f.ID] {
			continue
		}
		// 构建约束属于文件：每个汇编文件只判定一次，结果赋给该文件里的全部入口。
		if _, done := decided[f.File]; !done {
			path := filepath.Join(root, filepath.FromSlash(f.File))
			data, err := readSelected(path)
			active, matchErr := out.Build.matchAssemblyIn(baseline, path, data)
			decided[f.File] = err == nil && matchErr == nil && !active
		}
		excluded[f.ID] = decided[f.File]
	}
	return excluded
}

// parsePackageFiles 扫描并解析单个生效包目录内的非测试 Go 源码，返回文件 AST、无体汇编声明表、
// 基线构建下的 Go 实现及其对包级变量的函数值赋值、两种构建下都不生效的同名实现，以及目录内文件集。
func parsePackageFiles(root string, k hostScope, out *result, asmTargets map[string][]string, h *hostFacts, addGap func(string, error)) packageSource {
	source := packageSource{
		declared:        map[string]map[string][]string{},
		baseline:        map[string]map[string][]baselineFunc{},
		baselineAssigns: map[string]map[string][]goAssign{},

		activeInBaseline: map[string]bool{},
		otherBuild:       map[string]map[string][]otherBuildFunc{},
		pkg:              goPackage{Directory: displayPath(root, k.dir), Arch: k.arch, Sources: map[string]goPackageSource{}},
		options:          out.Build,
	}
	var byID map[string]string
	source.baselineCtx = out.Build.baselineContext(k.arch)
	entry, err := os.ReadDir(k.dir)
	if err != nil {
		addGap(displayPath(root, k.dir), err)
		return source
	}
	ctx := out.Build.context(k.arch)
	set := token.NewFileSet()
	var generatedInputBytes, excludedInputBytes int64
	// 仅把 Go 调用绑定到当前构建配置下真实存在的无体汇编声明。
	for _, e := range entry {
		if !goSource(e) {
			continue
		}
		path := filepath.Join(k.dir, e.Name())
		name := displayPath(root, path)
		// 目录内每个非测试 Go 文件都先登记，重放时据此核对候选文件集；读取成功的再补内容摘要。
		source.pkg.Sources[e.Name()] = goPackageSource{Role: roleExcluded}
		if !e.Type().IsRegular() {
			addGap(name, fmt.Errorf("symlink or nonregular file in package Go sources"))
			continue
		}
		active, err := out.Build.matchFile(ctx, k.dir, e.Name())
		if err != nil {
			addGap(name, err)
			continue
		}
		role, isBaseline := roleMain, false
		if !active {
			if asmTargets == nil {
				continue
			}
			role = roleExcluded
			if out.Build.BaselineTag != "" {
				// 主构建不生效的文件只在基线标签下生效时才参与定位纯 Go 基线实现。
				if isBaseline, err = out.Build.matchFile(source.baselineCtx, k.dir, e.Name()); err != nil || !isBaseline {
					isBaseline = false
				} else {
					role = roleBaseline
				}
			}
		}
		source.pkg.Sources[e.Name()] = goPackageSource{Role: role}
		meta, err := e.Info()
		if err != nil {
			addGap(name, err)
			if asmTargets == nil {
				return source
			}
			continue
		}
		switch {
		case asmTargets == nil:
			// 推导生成头仅需当前包的声明，限制增量解析工作，不加载外部包或基线源码。
			if len(source.files) >= 2048 || meta.Size() > (32<<20)-generatedInputBytes {
				addGap(name, fmt.Errorf("go_asm.h package source budget exceeded"))
				return source
			}
			generatedInputBytes += meta.Size()
		case role == roleExcluded:
			// 两种构建都不生效的文件只用于列出互补实现，超出预算时跳过而不产生诊断。
			if meta.Size() > (32<<20)-excludedInputBytes {
				continue
			}
			excludedInputBytes += meta.Size()
		}
		data, err := readSelected(path)
		if err != nil {
			if role != roleExcluded {
				addGap(name, err)
			}
			continue
		}
		sum := fmt.Sprintf("%x", sha256.Sum256(data))
		// 字节已读入：无论随后 cgo 检查或解析结果如何都登记摘要，重放时才能发现这些文件的变化。
		source.pkg.Sources[e.Name()] = goPackageSource{Role: role, SHA256: sum}
		var mode parser.Mode
		if role == roleExcluded || bytes.Contains(data, []byte("//go:")) || bytes.Contains(data, []byte("+build")) {
			mode |= parser.ParseComments
		}
		tree, err := parser.ParseFile(set, name, data, mode)
		if err != nil {
			source.arrayLayoutUncertain = true
			if role != roleExcluded {
				addGap(name, err)
			}
			continue
		}
		// 即使文件仅在其他标签下生效，包级声明也可能改变未加标签的数组元素类型。
		if tree.Scope == nil || tree.Scope.Lookup("uint") != nil || tree.Scope.Lookup("uint8") != nil || tree.Scope.Lookup("uint16") != nil ||
			tree.Scope.Lookup("uint32") != nil || tree.Scope.Lookup("uint64") != nil {
			source.arrayLayoutUncertain = true
		}
		if !ctx.CgoEnabled && importsC(tree) {
			continue
		}
		var spans [][2]token.Pos
		if isBaseline && asmTargets != nil {
			spans = statementSpans(tree)
		}
		pkg := tree.Name.Name
		if role == roleExcluded {
			if source.otherBuild[pkg] == nil {
				source.otherBuild[pkg] = map[string][]otherBuildFunc{}
			}
			var conditions []string
			for _, decl := range tree.Decls {
				f, ok := decl.(*ast.FuncDecl)
				if !ok || f.Body == nil || f.Recv != nil {
					continue
				}
				if conditions == nil {
					conditions = out.Build.buildConditions(k.arch, k.dir, e.Name(), tree)
				}
				source.otherBuild[pkg]["|"+f.Name.Name] = append(source.otherBuild[pkg]["|"+f.Name.Name], otherBuildFunc{
					location:   goLocation{File: name, Line: set.Position(f.Pos()).Line, EndLine: set.Position(f.End()).Line},
					signature:  goText(set, f.Type),
					conditions: conditions,
				})
			}
			continue
		}
		if old, exists := h.Files[name]; exists && old != sum {
			addGap(name, fmt.Errorf("Go source changed between architecture selections"))
			continue
		}
		// 主构建与基线构建实际读取的文件都进入摘要，重放时才能发现基线源码的变化。
		h.Files[name] = sum
		if isBaseline {
			// 只输入 AMD64 汇编时，仅配对模式会补读同目录的 ARM64 Go 文件。
			if k.arch == "arm64" && (out.Arch == "amd64,arm64" || out.Arch == "amd64") {
				source.baselineOnly = append(source.baselineOnly, parsedGoFile{name, tree})
			}
			if source.baseline[pkg] == nil {
				source.baseline[pkg], source.baselineAssigns[pkg] = map[string][]baselineFunc{}, map[string][]goAssign{}
			}
			if byID == nil {
				byID = assemblyTargetNames(asmTargets)
			}
			for _, decl := range tree.Decls {
				f, ok := decl.(*ast.FuncDecl)
				if !ok || f.Body == nil {
					continue
				}
				key := receiverText(set, f) + "|" + f.Name.Name
				found, assigns := baselineFuncs(set, name, f, asmTargets, byID, spans)
				source.baseline[pkg][key] = append(source.baseline[pkg][key], found)
				for _, assign := range assigns {
					source.baselineAssigns[pkg][assign.Variable] = append(source.baselineAssigns[pkg][assign.Variable], assign)
				}
			}
			continue
		}
		source.files = append(source.files, parsedGoFile{name, tree})
		if asmTargets == nil {
			continue
		}
		if stillBaseline, err := out.Build.matchFile(source.baselineCtx, k.dir, e.Name()); err == nil {
			source.activeInBaseline[name] = stillBaseline
		}
		if source.declared[pkg] == nil {
			source.declared[pkg] = map[string][]string{}
		}
		// 初值的使用、分派与候选证据在 analyzePackage 里带类型信息复核。
		for _, decl := range tree.Decls {
			if d, ok := decl.(*ast.FuncDecl); ok && d.Recv == nil && d.Body == nil {
				source.declared[pkg][d.Name.Name] = append(source.declared[pkg][d.Name.Name], asmTargets[d.Name.Name]...)
			}
		}
	}
	source.set = set
	return source
}

// checkHostFiles 复用已解析文件核对同一构建下的声明，不加载外部依赖。
func checkHostFiles(pkg string, set *token.FileSet, sizes types.Sizes, files []parsedGoFile, bodies bool) *types.Info {
	return checkPackageTypes(pkg, set, sizes, files, bodies, localLayoutImporter{})
}

func checkPackageTypes(pkg string, set *token.FileSet, sizes types.Sizes, files []parsedGoFile, bodies bool, local localLayoutImporter) *types.Info {
	// 常规提取只查包级声明。分派前置条件与基线调用链才需要函数体内的值和绑定。
	info := &types.Info{Defs: map[*ast.Ident]types.Object{}, Uses: map[*ast.Ident]types.Object{}}
	if bodies {
		info.Types = map[ast.Expr]types.TypeAndValue{}
	}
	config := types.Config{
		IgnoreFuncBodies: !bodies, Sizes: sizes, Importer: local, Error: func(error) {},
	}
	asts := make([]*ast.File, 0, len(files))
	for _, p := range files {
		asts = append(asts, p.ast)
	}
	_, _ = config.Check(pkg, set, asts, info)
	return info
}

// extractFileHosts 对包内已解析的 Go 文件做本地类型检查，抽取汇编宿主声明、调用路径、函数值分发、Go 参考实现与基线实现。
func extractFileHosts(k hostScope, source packageSource, h *hostFacts, layouts *layoutIndex, layoutOnly bool) {
	if len(source.files) == 0 {
		return
	}
	set := source.set
	sizes := types.SizesFor("gc", k.arch)
	pkgFiles := map[string][]parsedGoFile{}
	for _, p := range source.files {
		pkgFiles[p.ast.Name.Name] = append(pkgFiles[p.ast.Name.Name], p)
	}
	if len(pkgFiles) != 1 {
		// 同一目录出现多个生效包名时，不能把汇编声明唯一归到其中一个包。
		source.packageText = nil
		if source.pairedTargets != nil {
			h.Diagnostics = append(h.Diagnostics, diagnostic{Arch: k.arch, File: source.pkg.Directory,
				Kind: "go-host", Message: "multiple active Go packages in one directory"})
		}
	}
	for _, pkg := range slices.Sorted(maps.Keys(pkgFiles)) {
		info := checkHostFiles(pkg, set, sizes, pkgFiles[pkg], false)
		start := len(h.Functions)
		if !layoutOnly {
			analyzePackage(pkg, k.arch, k.dir, set, sizes, pkgFiles[pkg], info, source, h)
		}
		if layouts != nil && source.packageText != nil && len(pkgFiles) == 1 {
			layouts.collect(pkg, source, info, start, h.Functions[start:], layoutOnly)
		}
	}
}

// probeCalls 只接受无参函数中由汇编查询、局部常量和比较组成的布尔判断。
// 记录精确调用节点，调用目标是否都是合法查询叶由汇编验证器逐一核对。
func probeCalls(f *ast.FuncDecl, declared map[string][]string, info *types.Info) []*ast.Ident {
	if f.Body == nil || f.Recv != nil || f.Type.TypeParams != nil || f.Type.Params.NumFields() != 0 ||
		f.Type.Results.NumFields() != 1 || len(f.Body.List) == 0 {
		return nil
	}
	if _, ok := f.Body.List[len(f.Body.List)-1].(*ast.ReturnStmt); !ok {
		return nil
	}
	obj, ok := info.Defs[f.Name].(*types.Func)
	if !ok || obj.Pkg() == nil {
		return nil
	}
	sig, ok := obj.Type().(*types.Signature)
	if !ok || sig.Results().Len() != 1 || !types.Identical(sig.Results().At(0).Type(), types.Typ[types.Bool]) {
		return nil
	}
	var calls []*ast.Ident
	local := map[*ast.Object]bool{}
	valid := true
	ast.Inspect(f.Body, func(n ast.Node) bool {
		if !valid || n == nil {
			return false
		}
		switch x := n.(type) {
		case *ast.AssignStmt:
			if x.Tok != token.DEFINE || len(x.Rhs) != 1 {
				valid = false
				return false
			}
			call, ok := x.Rhs[0].(*ast.CallExpr)
			if !ok || call.Ellipsis.IsValid() {
				valid = false
				return false
			}
			id, ok := call.Fun.(*ast.Ident)
			if !ok || id.Obj == nil || len(declared[id.Name]) != 1 {
				valid = false
				return false
			}
			target, ok := id.Obj.Decl.(*ast.FuncDecl)
			if !ok || target.Body != nil || target.Type.Params.NumFields() != len(call.Args) ||
				target.Type.Results.NumFields() != len(x.Lhs) {
				valid = false
				return false
			}
			for _, arg := range call.Args {
				if lit, ok := arg.(*ast.BasicLit); !ok || lit.Kind != token.INT {
					valid = false
					return false
				}
			}
			for _, lhs := range x.Lhs {
				id, ok := lhs.(*ast.Ident)
				if !ok || id.Name != "_" && (id.Obj == nil || id.Obj.Decl != x) {
					valid = false
					return false
				}
				if id.Obj != nil {
					local[id.Obj] = true
				}
			}
			calls = append(calls, id)
			return false
		case *ast.GenDecl:
			valid = x.Tok == token.CONST
		case *ast.ValueSpec:
			for _, id := range x.Names {
				if id.Obj != nil {
					local[id.Obj] = true
				}
			}
		case *ast.Ident:
			valid = local[x.Obj] || x.Obj == nil && obj.Pkg().Scope().Lookup(x.Name) == nil &&
				(x.Name == "true" || x.Name == "false")
		case *ast.BasicLit:
			valid = x.Kind == token.INT
		case *ast.BinaryExpr:
			// 除法和动态移位可能抛出异常。
			switch x.Op {
			case token.QUO, token.REM:
				valid = false
			case token.SHL, token.SHR:
				_, valid = x.Y.(*ast.BasicLit)
			}
		case *ast.ReturnStmt:
			valid = len(x.Results) == 1
		case *ast.BlockStmt, *ast.DeclStmt, *ast.IfStmt, *ast.ParenExpr:
		default:
			valid = false
		}
		return valid
	})
	if !valid {
		return nil
	}
	return calls
}

// soleCall 提取分支中唯一的标识符调用。函数身份和参数约束由各使用方单独核对。
func soleCall(block *ast.BlockStmt) (*ast.Ident, *ast.CallExpr) {
	if block == nil || len(block.List) != 1 {
		return nil, nil
	}
	stmt, ok := block.List[0].(*ast.ExprStmt)
	if !ok {
		return nil, nil
	}
	call, ok := stmt.X.(*ast.CallExpr)
	if !ok || call.Ellipsis.IsValid() {
		return nil, nil
	}
	id, _ := call.Fun.(*ast.Ident)
	return id, call
}

// dispatchCall 只接受分支中唯一的直接调用，参数必须按原顺序转发宿主形参。
func dispatchCall(block *ast.BlockStmt, params []*ast.Object, declared map[string][]string, info *types.Info, owner *ast.Ident) string {
	id, call := soleCall(block)
	if id == nil || len(call.Args) != len(params) || id.Obj == nil || !packageLevel(id) || len(declared[id.Name]) != 1 {
		return ""
	}
	target, ok := id.Obj.Decl.(*ast.FuncDecl)
	if !ok || target.Body != nil {
		return ""
	}
	a, b := info.Defs[owner], info.Defs[target.Name]
	if a == nil || b == nil || !types.Identical(a.Type(), b.Type()) {
		return ""
	}
	for i, arg := range call.Args {
		if a, ok := arg.(*ast.Ident); !ok || a.Obj == nil || a.Obj != params[i] {
			return ""
		}
	}
	return id.Name
}

// visitPackageNames 保留声明顺序和重名记录，不含方法或文件作用域的导入名。
func visitPackageNames(tree *ast.File, add func(*ast.Ident, *ast.FuncDecl)) {
	for _, decl := range tree.Decls {
		switch d := decl.(type) {
		case *ast.FuncDecl:
			if d.Recv == nil {
				add(d.Name, d)
			}
		case *ast.GenDecl:
			for _, spec := range d.Specs {
				switch s := spec.(type) {
				case *ast.TypeSpec:
					add(s.Name, nil)
				case *ast.ValueSpec:
					for _, name := range s.Names {
						add(name, nil)
					}
				}
			}
		}
	}
}

// uniquePackageNames 保留唯一包级声明。局部类型检查容许错误，不能把重名时选中的第一个对象当作证明。
func uniquePackageNames(files []parsedGoFile) map[string]*ast.Ident {
	names := map[string]*ast.Ident{}
	add := func(id *ast.Ident, _ *ast.FuncDecl) {
		if _, seen := names[id.Name]; seen {
			names[id.Name] = nil
		} else {
			names[id.Name] = id
		}
	}
	for _, p := range files {
		visitPackageNames(p.ast, add)
	}
	return names
}

// pairedDefinitions 只核对源端唯一的包级 TEXT。主构建文件可能也在基线生效，不能从 role 反推。
func pairedDefinitions(source packageSource, pkg string, packageText map[string]bool) *[]targetDefinition {
	defs := []targetDefinition{}
	for _, file := range slices.Concat(source.files, source.baselineOnly) {
		if file.ast.Name.Name != pkg {
			continue
		}
		key := filepath.Base(file.file)
		record := source.pkg.Sources[key]
		main := record.Role == roleMain
		before := len(defs)
		var baseline *bool
		if source.options.BaselineTag != "" {
			active, known := source.activeInBaseline[file.file]
			if !main {
				active, known = true, true
			}
			if known {
				baseline = &active
			}
		}
		visitPackageNames(file.ast, func(id *ast.Ident, fn *ast.FuncDecl) {
			ids := source.pairedTargets[id.Name]
			if len(ids) != 1 || !packageText[ids[0]] {
				return
			}
			kind, signature := "other", ""
			if fn != nil {
				if fn.Type.TypeParams == nil {
					signature = goText(source.set, fn.Type)
				}
				kind = "declaration"
				if fn.Body != nil {
					kind = "body"
				}
			}
			defs = append(defs, targetDefinition{
				Name: id.Name, File: file.file, Line: source.set.PositionFor(id.Pos(), false).Line,
				Kind: kind, Main: main, Baseline: baseline, Signature: signature,
			})
		})
		if len(defs) != before {
			// 不能只数命中名称。方法、init、其他函数和类型或变量组也会被整文件标签排除。
			for _, decl := range file.ast.Decls {
				if d, ok := decl.(*ast.GenDecl); !ok || d.Tok != token.IMPORT {
					record.Declarations++
				}
			}
			source.pkg.Sources[key] = record
		}
	}
	return &defs
}

// localAsmDecl 校验标识符经类型检查与本包唯一声明的无体汇编函数是同一对象：唯一声明须无函数体、
// 无接收者、无类型参数，标识符解析到该声明的函数对象。返回该声明的 AST 节点。
func localAsmDecl(id *ast.Ident, names map[string]*ast.Ident, info *types.Info) *ast.FuncDecl {
	def := names[id.Name]
	if def == nil || def.Obj == nil {
		return nil
	}
	fn, ok := def.Obj.Decl.(*ast.FuncDecl)
	if !ok || fn.Body != nil || fn.Recv != nil || fn.Type.TypeParams != nil {
		return nil
	}
	target, ok := info.Uses[id].(*types.Func)
	if !ok || target != info.Defs[def] || id.Obj != nil && id.Obj != def.Obj {
		return nil
	}
	return fn
}

// directInitDecl 只绑定无参、返回单个布尔值或整数的无体汇编声明。结果类型不证明函数用途。
func directInitDecl(id, name *ast.Ident, names map[string]*ast.Ident, info *types.Info) *ast.FuncDecl {
	if name.Name == "_" || names[name.Name] != name {
		return nil
	}
	fn := localAsmDecl(id, names, info)
	if fn == nil || fn.Type.Params.NumFields() != 0 || fn.Type.Results.NumFields() != 1 {
		return nil
	}
	target, ok := info.Defs[fn.Name].(*types.Func)
	if !ok {
		return nil
	}
	sig, ok := target.Type().(*types.Signature)
	if !ok || sig.Results().Len() != 1 || sig.Params().Len() != 0 {
		return nil
	}
	result := sig.Results().At(0).Type()
	basic, ok := result.Underlying().(*types.Basic)
	variable, bound := info.Defs[name].(*types.Var)
	if !ok || basic.Info()&(types.IsBoolean|types.IsInteger) == 0 || !bound || !types.Identical(variable.Type(), result) {
		return nil
	}
	return fn
}

// packageVarInitReferences 标记精确的调用、初值与分派条件节点；其余包级引用一律保留为 value。
// 局部同名对象不计，跨文件未绑定标识符按潜在包级引用保守处理。
func packageVarInitReferences(set *token.FileSet, files []parsedGoFile, info *types.Info, declared map[string][]string, packageText map[string]bool) ([]goVarInit, []goNameReference, map[string]*ast.Ident, map[*ast.Ident]goNameReference) {
	var names map[string]*ast.Ident
	if len(declared) == 0 {
		return nil, nil, nil, nil
	}
	watched := map[string]*ast.Ident{}
	marks := map[*ast.Ident]goNameReference{}
	var inits []goVarInit
	for _, p := range files {
		for _, decl := range p.ast.Decls {
			switch d := decl.(type) {
			case *ast.FuncDecl:
				if d.Recv != nil || d.Type.TypeParams != nil {
					continue
				}
				if d.Body == nil {
					if len(declared[d.Name.Name]) > 0 {
						watched[d.Name.Name] = d.Name
					}
					continue
				}
				if len(d.Body.List) != 1 || d.Type.Results.NumFields() != 0 {
					continue
				}
				branch, ok := d.Body.List[0].(*ast.IfStmt)
				if !ok || branch.Init != nil {
					continue
				}
				guard, ok := branch.Cond.(*ast.Ident)
				if !ok {
					continue
				}
				var params []*ast.Object
				for _, field := range d.Type.Params.List {
					for _, arg := range field.Names {
						params = append(params, arg.Obj)
					}
				}
				other, _ := branch.Else.(*ast.BlockStmt)
				a := dispatchCall(branch.Body, params, declared, info, d.Name)
				b := dispatchCall(other, params, declared, info, d.Name)
				if a != "" && b != "" && a != b && len(params) == d.Type.Params.NumFields() {
					marks[guard] = goNameReference{Kind: "guard", Owner: d.Name.Name, Targets: []string{a, b}}
				}
			case *ast.GenDecl:
				if d.Tok != token.VAR {
					continue
				}
				for _, spec := range d.Specs {
					v := spec.(*ast.ValueSpec)
					if len(v.Names) != 1 || len(v.Values) != 1 {
						continue
					}
					call, ok := v.Values[0].(*ast.CallExpr)
					if !ok || len(call.Args) != 0 {
						continue
					}
					id, ok := call.Fun.(*ast.Ident)
					if !ok || call.Ellipsis.IsValid() {
						continue
					}
					name := v.Names[0]
					var fn *ast.FuncDecl
					if id.Obj != nil {
						fn, _ = id.Obj.Decl.(*ast.FuncDecl)
					}
					var queries []*ast.Ident
					if fn != nil && fn.Body != nil {
						// 包装函数仍要求原来的文件内绑定和完整判断形态。
						queries = probeCalls(fn, declared, info)
						if len(queries) == 0 {
							continue
						}
					} else {
						ids := declared[id.Name]
						if len(ids) != 1 || !packageText[ids[0]] {
							continue
						}
						if names == nil {
							names = uniquePackageNames(files)
						}
						fn = directInitDecl(id, name, names, info)
						if fn == nil {
							continue
						}
					}
					watched[name.Name], watched[id.Name] = name, fn.Name
					marks[id] = goNameReference{Kind: "init"}
					init := goVarInit{Variable: name.Name, Function: id.Name, File: p.file,
						Line: set.PositionFor(v.Pos(), false).Line, Exported: name.IsExported(), Queries: []string{}}
					if obj, ok := info.Defs[name].(*types.Var); ok {
						init.Type = obj.Type().String()
					}
					for _, q := range queries {
						marks[q] = goNameReference{Kind: "query", Owner: id.Name}
						init.Queries = append(init.Queries, q.Name)
					}
					init.Queries = sortedUnique(init.Queries)
					inits = append(inits, init)
				}
			}
		}
	}
	if len(inits) == 0 {
		return nil, nil, nil, nil
	}
	var refs []goNameReference
	visitPackageReferences(files, info, watched, func(file string, id *ast.Ident) {
		ref := marks[id]
		if ref.Kind == "" {
			ref.Kind = "value"
		}
		pos := set.PositionFor(id.Pos(), false)
		ref.Name, ref.File, ref.Line, ref.Column = id.Name, file, pos.Line, pos.Column
		refs = append(refs, ref)
	})
	return inits, refs, names, marks
}

// visitPackageReferences 两种初始化路径和分派核验共用同一套包级对象判定。
func visitPackageReferences(files []parsedGoFile, info *types.Info, watched map[string]*ast.Ident, visit func(string, *ast.Ident)) {
	for _, p := range files {
		selectors := map[*ast.Ident]bool{}
		ast.Inspect(p.ast, func(n ast.Node) bool {
			if sel, ok := n.(*ast.SelectorExpr); ok && watched[sel.Sel.Name] != nil {
				selectors[sel.Sel] = true
			}
			id, ok := n.(*ast.Ident)
			if !ok {
				return true
			}
			def := watched[id.Name]
			if def == nil || def == id || id.Obj != nil && id.Obj != def.Obj {
				return true
			}
			// 排除明确指向其他对象的包级引用、字段选择和同名声明。函数体中无法消歧的引用仍保留。
			if id == p.ast.Name || selectors[id] || info.Defs[id] != nil ||
				info.Uses[id] != nil && info.Uses[id] != info.Defs[def] {
				return true
			}
			visit(p.file, id)
			return true
		})
	}
}

func fileDirectives(files []parsedGoFile) (map[string][]string, map[string]bool) {
	// 编译指令可与声明隔空行，保守记录同文件的指令名。linkname 在包内按本地符号匹配。
	names := map[string][]string{}
	// 表中存在即有 linkname。单参数保留本包默认符号，显式改名或重复指令阻断跳转定位。
	renamed := map[string]bool{}
	for _, p := range files {
		var list []string
		for _, group := range p.ast.Comments {
			for _, comment := range group.List {
				if !strings.HasPrefix(comment.Text, "//go:") {
					continue
				}
				fields := strings.Fields(comment.Text[2:])
				if fields[0] == "go:linkname" && len(fields) >= 2 {
					_, duplicate := renamed[fields[1]]
					renamed[fields[1]] = duplicate || len(fields) != 2
				} else {
					list = append(list, fields[0])
				}
			}
		}
		slices.Sort(list)
		names[p.file] = slices.Compact(list)
	}
	return names, renamed
}

// analyzePackage 处理单个 Go 包：建立宿主记录，解析函数值分发，并为汇编声明汇总可达的 Go 参考。
func analyzePackage(pkg, arch, dir string, set *token.FileSet, sizes types.Sizes, files []parsedGoFile, info *types.Info, source packageSource, h *hostFacts) {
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
	// implItems 记录各键的宿主位置，键唯一时才能沿调用边继续回查。
	implItems := map[string][]int{}
	// assignedValues 记录包级函数变量被赋过的函数值（函数名或闭包占位）。
	assignedValues := map[string]map[string]bool{}
	candidates := map[string][]pendingDispatch{}
	directives, renamed := fileDirectives(files)
	for _, p := range files {
		imports := map[string]string{}
		for _, i := range p.ast.Imports {
			s, err := strconv.Unquote(i.Path.Value)
			if err == nil {
				name := filepath.Base(s)
				if i.Name != nil {
					name = i.Name.Name
				}
				if _, duplicate := imports[name]; duplicate && name != "_" && name != "." {
					s = ""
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
				ID:   fmt.Sprintf("go:%s:%s:%d:%d", arch, p.file, line, set.Position(f.Pos()).Column),
				node: f,
			}
			if f.Recv != nil {
				item.Receiver = receiverText(set, f)
			}
			key := item.Receiver + "|" + item.Name
			if f.Body == nil {
				item.Role = "declaration"
				if f.Recv == nil {
					item.Assembly = source.declared[pkg][f.Name.Name]
				}
				if len(item.Assembly) == 1 {
					names := append([]string{}, directives[p.file]...)
					if _, linked := renamed[item.Name]; linked {
						names = append(names, "go:linkname")
					}
					item.FileDirectives = &names
				}
				// 同名函数在基线构建下的实现是这个汇编入口的纯 Go 参考。
				if found := source.baseline[pkg][key]; f.Recv == nil && len(found) == 1 {
					item.Baseline = &found[0].location
				}
				if f.Recv == nil && len(item.Assembly) == 1 {
					item.BaselineState = baselineState(source, pkg, key, item.Assembly[0], item.File)
					item.OtherBuildImplementations = otherBuildReferences(source, pkg, key)
				}
				if fn, ok := info.Defs[f.Name].(*types.Func); ok && f.Recv == nil {
					if sig, ok := fn.Type().(*types.Signature); ok {
						item.Frame = frameLayout(sig, sizes, f.Type, set)
						if len(item.Assembly) == 1 {
							item.GCPointerSlots = pointerSlots(set, sig, sizes)
							item.NumericTypes = numericLayouts(set, f.Type, sig, info, sizes)
							item.SameSignature = sameSignature(fn, sig, source.declared[pkg])
						}
					}
				}
			} else {
				item.Role = "implementation"
				var ownAssigns []goAssign
				item.Calls, item.ValueUses, ownAssigns, candidates[item.ID], item.PlainCalls, item.Unresolved = hostCalls(newCallWalker(set, p.file, targets, spans), f.Body)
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
				implItems[key] = append(implItems[key], len(items))
			}
			items = append(items, item)
		}
	}
	// 包级变量以单个包级函数调用作初值的证据，以及被关注名字的引用完整性：关注集合为
	// 无体汇编声明名与这些初值涉及的变量和函数。测试文件不参与解析，其引用由两端全仓构建覆盖。
	varInits, nameRefs, names, initMarks := packageVarInitReferences(set, files, info, source.declared[pkg], source.packageText)
	// AMD64 复用直接初始化时按需建立的唯一声明表。ARM64 的守卫是常量，须单独查声明。
	if source.dualAssembly && arch == "arm64" && source.packageText != nil && names == nil {
		names = uniquePackageNames(files)
	}
	if names != nil && (source.amd64Only || source.dualAssembly) &&
		dispatchSites(set, files, sizes, info, names, source.packageText, items, varInits) {
		if source.amd64Only {
			finishDispatchSites(items, nil)
		} else if arch == "arm64" {
			dispatchBaselines(pkg, source, sizes, names, items)
		}
	}
	h.VarInits = append(h.VarInits, varInits...)
	h.NameReferences = append(h.NameReferences, nameRefs...)
	if arch == "amd64" {
		h.ProbeFlags = append(h.ProbeFlags, probeFlags(set, files, info, source.declared[pkg], source.packageText)...)
	}
	// 初值证据在本构建的文件集与类型信息下复核：直调记录与候选按唯一目标附在声明上，
	// 另一构建未提取到的记录不会混入该端。
	initInfo := info
	if len(source.declared[pkg]) > 0 && hasInitClosure(files) {
		initInfo = checkHostFiles(pkg, set, sizes, files, true)
	}
	initUses, initCandidates, initPairs := packageInitEvidence(set, files, initInfo, initMarks, source.declared[pkg], source.packageText)
	h.PackageValueUses = append(h.PackageValueUses, initUses...)
	initsByName := map[string][]goVarInit{}
	for _, init := range varInits {
		initsByName[init.Function] = append(initsByName[init.Function], init)
	}
	candidatesByName := map[string][]goInitCallCandidate{}
	for _, candidate := range initCandidates {
		candidatesByName[candidate.Name] = append(candidatesByName[candidate.Name], candidate)
	}
	for i := range items {
		item := &items[i]
		if item.Role != "declaration" || len(item.Assembly) != 1 || item.node == nil {
			continue
		}
		item.VarInitCalls = initsByName[item.Name]
		item.InitCallCandidates = candidatesByName[item.Name]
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
	for variable, id := range initPairs {
		dispatch[variable] = append(dispatch[variable], id)
	}
	for _, item := range items {
		for _, call := range item.Calls {
			if call.Variable != "" {
				dispatch[call.Variable] = append(dispatch[call.Variable], call.Target)
			}
		}
	}
	variablesByTarget := make(map[string][]string)
	for _, variable := range slices.Sorted(maps.Keys(dispatch)) {
		dispatch[variable] = sortedUnique(dispatch[variable])
		for _, target := range dispatch[variable] {
			variablesByTarget[target] = append(variablesByTarget[target], variable)
		}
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
			if targets := dispatch[candidate.call.Variable]; len(targets) > 0 {
				items[i].Dispatches = append(items[i].Dispatches, candidate.resolve(set, targets))
			}
		}
	}
	// 为每个汇编声明汇总可达的 Go 参考：互补分支与续写路径里的 Go 实现、沿调用链回查到的调用方基线、
	// 同一分发变量的其他取值，以及入口自己在基线构建下的实现。
	declarations := map[string]int{}
	for i := range items {
		if items[i].Role == "declaration" && len(items[i].Assembly) == 1 {
			declarations[items[i].Assembly[0]] = i
		}
	}
	addReference := func(target string, reference goReference, relation, via string, site goReferenceSite, chain []goChainHop) {
		host, ok := declarations[target]
		if !ok {
			return
		}
		references := items[host].References
		for i := range references {
			same := references[i].File == reference.File && references[i].Line == reference.Line &&
				references[i].Function == reference.Function && references[i].Receiver == reference.Receiver
			if !same {
				continue
			}
			if !slices.Contains(references[i].Relation, relation) {
				references[i].Relation = append(references[i].Relation, relation)
			}
			if !slices.Contains(references[i].Via, via) {
				references[i].Via = append(references[i].Via, via)
			}
			if !slices.Contains(references[i].Sites, site) {
				references[i].Sites = append(references[i].Sites, site)
			}
			for _, hop := range chain {
				if !slices.ContainsFunc(references[i].Chain, func(other goChainHop) bool { return chainKey(other) == chainKey(hop) }) {
					references[i].Chain = append(references[i].Chain, hop)
				}
			}
			return
		}
		reference.Relation, reference.Via, reference.Sites = []string{relation}, []string{via}, []goReferenceSite{site}
		reference.Chain = slices.Clone(chain)
		items[host].References = append(items[host].References, reference)
	}
	// 为每个汇编声明汇总调用点之后的 Go 实现：互补分支与续写路径里的同名函数。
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
						addReference(call.Target, refs[0], path.relation, item.Name, goReferenceSite{Relation: path.relation, Via: item.Name, File: item.File, Line: callee.Line}, nil)
					}
				}
			}
		}
	}
	// edges 索引对包级函数的全部调用边：直接调用、经局部别名的调用和经函数值分发的调用，键为被调函数名。
	type edge struct {
		caller, column, line int
		kind, variable       string
		guards               []goGuard
		// plain 是普通包级调用的完整记录，汇编调用与函数值分发的边没有。
		plain *goCall
	}
	nameOf := assemblyTargetNames(targets)
	// resolve 把包级名字解析成被调函数名：唯一汇编入口或唯一 Go 实现；函数值变量只有一个已知函数取值时跟随该值。
	resolve := func(name string) (string, string, bool) {
		if len(targets[name]) == 1 || len(implItems["|"+name]) == 1 {
			return name, "direct", true
		}
		if values := assignedValues[name]; len(values) == 1 && len(dispatch[name]) == 0 {
			for value := range values {
				if value != closureValue && (len(targets[value]) == 1 || len(implItems["|"+value]) == 1) {
					return value, hopFunctionValue, true
				}
			}
		}
		return "", "", false
	}
	edges := map[string][]edge{}
	for i, item := range items {
		if item.Role != "implementation" {
			continue
		}
		for _, call := range item.Calls {
			edges[nameOf[call.Target]] = append(edges[nameOf[call.Target]], edge{caller: i, column: call.Column, line: call.Line, kind: call.CallKind, variable: call.Variable, guards: call.Guards})
		}
		for _, via := range item.Dispatches {
			for _, target := range via.Targets {
				edges[nameOf[target]] = append(edges[nameOf[target]], edge{caller: i, column: via.Column, line: via.Line, kind: hopFunctionValue, variable: via.Variable, guards: via.Guards})
			}
		}
		for index := range item.PlainCalls {
			call := &item.PlainCalls[index]
			if callee, kind, ok := resolve(call.Target); ok && callee != item.Name {
				edges[callee] = append(edges[callee], edge{caller: i, column: call.Column, line: call.Line, kind: kind, variable: call.Variable, guards: call.Guards, plain: call})
			}
		}
	}
	hostName := func(item goHost) string {
		if item.Receiver != "" {
			return item.Receiver + "." + item.Name
		}
		return item.Name
	}
	sortEdges := func(list []edge) []edge {
		ordered := slices.Clone(list)
		slices.SortStableFunc(ordered, func(a, b edge) int {
			left, right := items[a.caller], items[b.caller]
			if v := strings.Compare(left.File, right.File); v != 0 {
				return v
			}
			if a.line != b.line {
				return a.line - b.line
			}
			if a.column != b.column {
				return a.column - b.column
			}
			return strings.Compare(hostName(left), hostName(right))
		})
		return ordered
	}
	// 同包薄包装对入口的调用不带任何守卫，入口的执行条件只取决于薄包装的调用方：薄包装调用方的调用点
	// 代替薄包装自己的调用成为入口的调用点。只跨一跳，薄包装的薄包装不再上溯。
	wrappers := map[string]bool{}
	for i := range items {
		if target := thinWrapperTarget(&items[i], nameOf); target != "" {
			items[i].WrapperFor = target
			wrappers[items[i].Name] = true
		}
	}
	// valueUses 索引把同包函数当值使用的位置；这些函数的调用方不能只凭调用点确定。
	valueUses := map[string][]goReferenceGap{}
	for _, item := range items {
		if item.node == nil || item.node.Body == nil {
			continue
		}
		for _, ident := range valueUseIdents(item.node.Body) {
			if callee, _, ok := resolve(ident.Name); ok && callee != item.Name {
				valueUses[callee] = append(valueUses[callee], goReferenceGap{Reason: "function-value-use", Function: callee, File: item.File, Line: set.Position(ident.Pos()).Line})
			}
		}
	}
	// 包级变量初值不在任何函数体里：薄包装在这里被当作值使用时同样记下。
	for _, parsed := range files {
		for _, decl := range parsed.ast.Decls {
			gen, ok := decl.(*ast.GenDecl)
			if !ok || gen.Tok != token.VAR {
				continue
			}
			for _, spec := range gen.Specs {
				for _, value := range spec.(*ast.ValueSpec).Values {
					for _, ident := range valueUseIdents(value) {
						if wrappers[ident.Name] {
							valueUses[ident.Name] = append(valueUses[ident.Name], goReferenceGap{Reason: "function-value-use", Function: ident.Name, File: parsed.file, Line: set.Position(ident.Pos()).Line})
						}
					}
				}
			}
		}
	}
	for i := range items {
		item := &items[i]
		if item.WrapperFor == "" {
			continue
		}
		item.WrapperValueUses = valueUses[item.Name]
		for _, e := range sortEdges(edges[item.Name]) {
			if e.plain == nil {
				continue
			}
			caller := items[e.caller]
			item.WrapperCallers = append(item.WrapperCallers, goWrapperCall{
				Function: caller.Name, Receiver: caller.Receiver, File: caller.File, Kind: e.kind, Baseline: caller.Baseline, Call: *e.plain,
			})
		}
	}
	// 自汇编入口逐层向外回查：每层只在调用边唯一可解析时继续，用已访问集合终止递归环。
	for entry := range items {
		if items[entry].Role != "declaration" || len(items[entry].Assembly) != 1 {
			continue
		}
		target := items[entry].Assembly[0]
		name := nameOf[target]
		seen := map[string]bool{"|" + name: true}
		type step struct {
			edge   edge
			callee string
			chain  []goChainHop
		}
		queue := []step{}
		for _, e := range sortEdges(edges[name]) {
			queue = append(queue, step{edge: e, callee: name})
		}
		var gaps []goReferenceGap
		for head := 0; head < len(queue); head++ {
			cur := queue[head]
			caller := items[cur.edge.caller]
			// 调用链由外向内排列：最外层的调用方在最前，汇编入口的直接调用方在最后。
			chain := append([]goChainHop{{
				From: hostName(caller), To: cur.callee, Kind: cur.edge.kind, File: caller.File, Line: cur.edge.line, Guards: cur.edge.guards,
			}}, cur.chain...)
			if caller.Baseline != nil {
				relation, via := "baseline-counterpart", caller.Name
				if len(chain) > 1 {
					// 途径从直接调用方写到基线所在函数，由内向外。
					var path []string
					for i := len(chain) - 1; i >= 0; i-- {
						path = append(path, chain[i].From)
					}
					relation, via = relationWrapperBase, strings.Join(path, ">")
				} else if cur.edge.kind == hopFunctionValue {
					via = cur.edge.variable
				}
				addReference(target, baselineReference(caller, source), relation, via,
					goReferenceSite{Relation: relation, Via: via, File: caller.Baseline.File, Line: caller.Baseline.Line}, chain)
			}
			key := caller.Receiver + "|" + caller.Name
			if seen[key] {
				continue
			}
			seen[key] = true
			switch {
			case cur.edge.variable != "" && cur.edge.kind != hopFunctionValue:
				// 调用发生在赋给包级变量的闭包里，闭包由谁调用无法静态确定。
				gaps = append(gaps, goReferenceGap{Reason: "closure-call", Function: caller.Name, File: caller.File, Line: cur.edge.line})
				continue
			case caller.Receiver != "":
				// 方法的调用方经选择器表达式发起，解析不到接收者类型。
				gaps = append(gaps, goReferenceGap{Reason: "method-caller", Function: hostName(caller), File: caller.File, Line: cur.edge.line})
				continue
			}
			if cur.edge.kind == hopFunctionValue && len(assignedValues[cur.edge.variable]) > 1 {
				gaps = append(gaps, goReferenceGap{Reason: "multiple-targets", Function: cur.edge.variable, File: caller.File, Line: cur.edge.line})
			}
			gaps = append(gaps, valueUses[caller.Name]...)
			for _, next := range sortEdges(edges[caller.Name]) {
				queue = append(queue, step{edge: next, callee: caller.Name, chain: chain})
			}
		}
		items[entry].ReferenceGaps = sortedGaps(gaps)
	}
	for i := range items {
		item := &items[i]
		if item.Role != "declaration" || len(item.Assembly) != 1 {
			continue
		}
		target := item.Assembly[0]
		// 只定位当前包唯一且活动的普通函数。物理行号供按文件读取，不受 //line 改写。
		name := source.jumpTargets[target]
		if name != "" && !renamed[name] && !renamed[item.Name] && item.node.Recv == nil {
			if names == nil {
				names = uniquePackageNames(files)
			}
			if indices := implItems["|"+name]; len(indices) == 1 && names[item.Name] == item.node.Name {
				body := &items[indices[0]]
				f := body.node
				if _, ok := info.Defs[f.Name].(*types.Func); ok && names[name] == f.Name && f.Recv == nil && f.Type.TypeParams == nil {
					location := goJumpBody{
						goLocation: goLocation{body.File, set.PositionFor(f.Pos(), false).Line, set.PositionFor(f.End(), false).Line},
						Function:   name, Signature: body.Signature,
					}
					item.JumpBody = &location
				}
			}
		}
		// 同名函数在基线构建下的实现：这个入口自己的纯 Go 参考。
		if item.Baseline != nil {
			addReference(target, baselineReference(*item, source), "baseline-implementation", item.Name,
				goReferenceSite{Relation: "baseline-implementation", Via: item.Name, File: item.Baseline.File, Line: item.Baseline.Line}, nil)
		}
		item.DispatchVariables = variablesByTarget[target]
		for _, variable := range item.DispatchVariables {
			for value := range assignedValues[variable] {
				if value == closureValue || len(targets[value]) > 0 {
					continue // 闭包本身或另一个汇编入口都不是 Go 参考。
				}
				if reference, relation, ok := goImplementation(source, pkg, "|"+value, implementations, false); ok {
					addReference(target, reference, relation, variable, goReferenceSite{Relation: relation, Via: variable, File: reference.File, Line: reference.Line}, nil)
				}
			}
			for _, assign := range source.baselineAssigns[pkg][variable] {
				if reference, relation, ok := goImplementation(source, pkg, "|"+assign.Value, implementations, true); ok {
					addReference(target, reference, relation, variable, goReferenceSite{Relation: relation, Via: variable, File: reference.File, Line: reference.Line}, nil)
				}
			}
		}
	}
	if source.pairedTargets != nil {
		if names == nil {
			names = uniquePackageNames(files)
		}
		for _, name := range slices.Sorted(maps.Keys(source.pairedTargets)) {
			if id, found := names[name]; found {
				if _, ok := info.Defs[id].(*types.Func); !ok {
					h.Diagnostics = append(h.Diagnostics, diagnostic{Arch: arch, File: source.pkg.Directory,
						Kind: "go-host", Message: "ambiguous or non-function Go name: " + name})
				}
			}
		}
	}
	attachTypeLayouts(items, files, info, names, source, dir, pkg, arch)
	for i := range items {
		item := items[i]
		sortReferences(&item)
		f := item.node
		paired := len(source.pairedTargets[item.Name]) > 0 && f.Recv == nil
		item.EmptyBody = paired && source.packageText != nil && names[item.Name] == f.Name &&
			f.Type.TypeParams == nil && f.Body != nil && len(f.Body.List) == 0
		item.node, item.PlainCalls = nil, nil
		if paired || len(item.Assembly) == 1 || len(item.Calls) > 0 || len(item.ValueUses) > 0 || len(item.Dispatches) > 0 || len(item.Unresolved) > 0 {
			h.Functions = append(h.Functions, item)
		}
	}
}

// chainKey 把调用链的一跳压成可比较的键。
func chainKey(hop goChainHop) string {
	return fmt.Sprintf("%s>%s@%s:%d:%s", hop.From, hop.To, hop.File, hop.Line, hop.Kind)
}

// baselineState 判断汇编声明的同名基线实现能否充当入口基线：实现唯一、基线构建排除汇编文件及其无体声明、
// 且实现不转发到其他汇编入口。
func baselineState(source packageSource, pkg, key, asmID, stub string) string {
	if source.options.BaselineTag == "" {
		return baselineDisabled
	}
	found := source.baseline[pkg][key]
	switch {
	case len(found) == 0:
		return baselineAbsent
	case len(found) > 1:
		return baselineAmbiguous
	case len(found[0].assembly) > 0:
		return baselineForwardsAsm
	case !source.asmExcluded[asmID]:
		return baselineEntryActive
	}
	if stubActive, ok := source.activeInBaseline[stub]; !ok || stubActive {
		return baselineEntryActive
	}
	return baselineLocated
}

// otherBuildReferences 列出两种构建下都不生效的同名实现及其生效条件，按文件与行号排序，仅供回查。
func otherBuildReferences(source packageSource, pkg, key string) []goReference {
	_, name, _ := strings.Cut(key, "|")
	var out []goReference
	for _, found := range source.otherBuild[pkg][key] {
		out = append(out, goReference{
			Function: name, File: found.location.File, Line: found.location.Line, EndLine: found.location.EndLine,
			Signature: found.signature, Relation: []string{relationOtherBuild}, Conditions: found.conditions,
		})
	}
	slices.SortStableFunc(out, func(a, b goReference) int {
		if v := strings.Compare(a.File, b.File); v != 0 {
			return v
		}
		return a.Line - b.Line
	})
	return out
}

// sortReferences 让参考列表与声明顺序无关：按来源排序，关系、途径和站点各自排序去重。
func sortReferences(item *goHost) {
	slices.SortStableFunc(item.References, func(a, b goReference) int {
		if v := strings.Compare(a.Function, b.Function); v != 0 {
			return v
		}
		if v := strings.Compare(a.Receiver, b.Receiver); v != 0 {
			return v
		}
		if v := strings.Compare(a.File, b.File); v != 0 {
			return v
		}
		return a.Line - b.Line
	})
	for i := range item.References {
		reference := &item.References[i]
		reference.Relation, reference.Via = sortedUnique(reference.Relation), sortedUnique(reference.Via)
		slices.SortStableFunc(reference.Sites, func(a, b goReferenceSite) int {
			if v := strings.Compare(a.Relation, b.Relation); v != 0 {
				return v
			}
			if v := strings.Compare(a.Via, b.Via); v != 0 {
				return v
			}
			if v := strings.Compare(a.File, b.File); v != 0 {
				return v
			}
			return a.Line - b.Line
		})
		reference.Sites = slices.Compact(reference.Sites)
	}
	item.ReferenceGaps = sortedGaps(item.ReferenceGaps)
}

// sortedGaps 去重并排序回查缺口。
func sortedGaps(gaps []goReferenceGap) []goReferenceGap {
	slices.SortStableFunc(gaps, func(a, b goReferenceGap) int {
		if v := strings.Compare(a.Reason, b.Reason); v != 0 {
			return v
		}
		if v := strings.Compare(a.Function, b.Function); v != 0 {
			return v
		}
		if v := strings.Compare(a.File, b.File); v != 0 {
			return v
		}
		return a.Line - b.Line
	})
	return slices.Compact(gaps)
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
func collectHosts(root string, out *result, paired bool, layoutDirs []string) hostFacts {
	h := hostFacts{Functions: []goHost{}, Files: out.Hosts.Files, Diagnostics: []diagnostic{}}
	addGap := func(file string, err error) {
		h.Diagnostics = append(h.Diagnostics, diagnostic{File: file, Kind: "go-host", Message: err.Error()})
	}
	packages, keys, packageText := collectActivePackages(root, out, &h, paired, layoutDirs)
	jumps := map[string]string{}
	for i := range out.Functions {
		f := &out.Functions[i]
		if f.Arch != "amd64" || f.inactive || !packageText[f.ID] {
			continue
		}
		if len(f.Blocks) != 1 || len(f.Blocks[0].Instructions) != 1 {
			continue
		}
		ins := f.Blocks[0].Instructions[0]
		if ins.Op == "JMP" && len(ins.Operands) == 1 {
			if sym := ins.Operands[0].Symbol; sym != nil && sym.Linkage == "package" && !sym.Static && sym.Package == "" {
				jumps[f.ID] = sym.Name
			}
		}
	}
	active := map[hostScope]bool{}
	if out.Arch == "amd64,arm64" {
		for k, targets := range packages {
			for _, ids := range targets {
				if len(ids) == 1 && packageText[ids[0]] {
					active[k] = true
					break
				}
			}
		}
	}
	var layouts *layoutIndex
	if len(keys) > 1 {
		layouts = layoutCandidates(root)
	}
	// collectActivePackages 按目录、架构排序，同目录先核对 AMD64 包名。
	var pairedPackages map[string]string
	if paired {
		pairedPackages = map[string]string{}
	}
	hasDual := false
	for _, k := range keys {
		before := len(h.Diagnostics)
		targets := packages[k]
		if targets == nil {
			// nil 是生成头的精简模式，会缺少被构建标签排除的文件摘要。
			// 布局依赖没有汇编目标，但重放仍须核对整个包的源文件集合。
			targets = map[string][]string{}
		}
		source := parsePackageFiles(root, k, out, targets, &h, addGap)
		if paired {
			source.pairedTargets = packages[hostScope{k.dir, "amd64"}]
			if pkg := pairedPackages[k.dir]; k.arch == "arm64" && pkg != "" && len(h.Diagnostics) == before {
				source.pkg.TargetDefinitions = pairedDefinitions(source, pkg, packageText)
			}
		}
		// 有文件未能解析时，无法证明声明唯一或引用完整。
		if len(h.Diagnostics) == before {
			source.packageText = packageText
			if k.arch == "amd64" && len(jumps) > 0 {
				source.jumpTargets = map[string]string{}
				for _, ids := range targets {
					if len(ids) != 1 {
						continue
					}
					if name := jumps[ids[0]]; name != "" && len(targets[name]) == 0 {
						source.jumpTargets[ids[0]] = name
					}
				}
			}
			source.amd64Only = out.Arch == "amd64" && k.arch == "amd64"
			source.dualAssembly = active[hostScope{k.dir, "amd64"}] && active[hostScope{k.dir, "arm64"}]
			hasDual = hasDual || source.dualAssembly
		}
		var ids []string
		for _, list := range packages[k] {
			ids = append(ids, list...)
		}
		source.asmExcluded = baselineExcludedFiles(root, k, out, ids)
		if len(source.pkg.Sources) > 0 {
			h.Packages = append(h.Packages, source.pkg)
		}
		extractFileHosts(k, source, &h, layouts, packages[k] == nil)
		if paired && k.arch == "amd64" && len(source.files) > 0 && len(h.Diagnostics) == before {
			// extractFileHosts 已排除多个生效包名、源码解析失败及声明冲突。
			pairedPackages[k.dir] = source.files[0].ast.Name.Name
		}
	}
	if layouts != nil && len(layouts.pending) > 0 {
		// 以当前构建已选中的包内 ABI0 TEXT 为准，省略参数区与显式零值必须区分。
		textArgs := make(map[string]*int64)
		for i := range out.Functions {
			f := &out.Functions[i]
			if packageText[f.ID] && !f.inactive && !f.ArgsSizeOmitted && f.ArgsSize != nil {
				textArgs[f.ID] = f.ArgsSize
			}
		}
		layouts.complete(&h, textArgs)
	}
	if hasDual {
		matchDispatchPairs(h.Functions)
	}
	collectRepoCallers(root, out, &h)
	slices.Sort(h.Inactive)
	return h
}
