package main

import (
	"go/ast"
	"go/constant"
	"go/token"
	"go/types"
	"slices"
)

// goDispatchSite 是两种构建必须一致的源码位置和调用目标。位置采用物理文件坐标。
type goDispatchSite struct {
	slicePartition
	File       string `json:"file"`
	Guard      string `json:"guard"`
	Line       int    `json:"line"`
	Column     int    `json:"column"`
	Asm        string `json:"asm"`
	AsmLine    int    `json:"asm_line"`
	AsmColumn  int    `json:"asm_column"`
	Go         string `json:"go"`
	GoLine     int    `json:"go_line"`
	GoColumn   int    `json:"go_column"`
	GoFile     string `json:"go_file"`
	GoDeclLine int    `json:"go_decl_line"`
}

// goDispatchCandidate 只记录源端调用点和声明，不能作为目标端已实现的证据。
type goDispatchCandidate struct {
	goDispatchSite
	WholeAMD64Text string   `json:"whole_amd64_text,omitempty"`
	WholeAMD64Host string   `json:"whole_amd64_host,omitempty"`
	Arguments      []string `json:"arguments"`
	Query          string   `json:"query"`
	AMD64Text      string   `json:"amd64_text"`
	AMD64Host      string   `json:"amd64_host"`
}

// goDispatchPair 补充已经配对的目标端调用。Host 指无体声明，Caller 指共享调用方。
type goDispatchPair struct {
	goDispatchCandidate
	WholeARM64Text string `json:"whole_arm64_text,omitempty"`
	WholeARM64Host string `json:"whole_arm64_host,omitempty"`
	ARM64Text      string `json:"arm64_text"`
	ARM64Host      string `json:"arm64_host"`
	ARM64Caller    string `json:"arm64_caller"`
	ConstantFile   string `json:"constant_file"`
	ConstantLine   int    `json:"constant_line"`
	// 同一包、同一架构共享，逐项扣除已证实的引用。
	remaining    map[string]int
	prior        []ast.Expr // 供负向标签用同一 AST 重新核对分派前的条件。
	BaselineFile string     `json:"baseline_file,omitempty"`
	BaselineLine int        `json:"baseline_line,omitempty"`
	BaselineTag  string     `json:"baseline_tag,omitempty"`
}

// dispatchArg 只接受宿主内同一变量或它的一层选择。没有函数体类型信息时不推断字段布局。
func dispatchArg(x ast.Expr) (*ast.Ident, string) {
	if sel, ok := x.(*ast.SelectorExpr); ok {
		id, _ := sel.X.(*ast.Ident)
		return id, "." + sel.Sel.Name
	}
	id, _ := x.(*ast.Ident)
	return id, ""
}

// dispatchSites 复用包级对象、已绑定的直接调用和签名，不把一般分支归入查询豁免的 guard。
func dispatchSites(set *token.FileSet, files []parsedGoFile, sizes types.Sizes, info *types.Info, names map[string]*ast.Ident, packageText map[string]bool, items []goHost, inits []goVarInit) bool {
	queries := map[string]string{}
	for _, init := range inits {
		if !init.Exported && init.Type == "bool" && len(init.Queries) == 0 {
			queries[init.Variable] = init.Function
		}
	}
	if len(items) == 0 || items[0].Arch == "amd64" && len(queries) == 0 {
		return false
	}
	funcs := map[string]*goHost{}
	for i := range items {
		f := &items[i]
		if f.node.Recv == nil && f.node.Type.TypeParams == nil && names[f.Name] == f.node.Name {
			funcs[f.Name] = f
		}
	}
	var bodies *types.Info
	watched := map[string]*ast.Ident{}
	remaining := map[string]int{}
	for i := range items {
		host := &items[i]
		if funcs[host.Name] != host || len(host.Calls) == 0 || host.Imports["."] != "" {
			continue
		}
		// 文件内同名局部、导入名和重名声明都不能作为包级调用或条件。
		bound := func(id *ast.Ident) bool {
			if id == nil || host.Imports[id.Name] != "" {
				return false
			}
			def := names[id.Name]
			return def != nil && def.Obj != nil && (id.Obj == nil || id.Obj == def.Obj)
		}
		var prior []ast.Expr
		// 只认顶层顺序执行的分派。允许之前有条件返回，不越过跳转、标签或其他复杂控制流。
	sites:
		for _, stmt := range host.node.Body.List {
			if terminating(stmt) {
				break
			}
			switch stmt.(type) {
			case *ast.AssignStmt, *ast.DeclStmt, *ast.ExprStmt, *ast.IncDecStmt, *ast.EmptyStmt:
				continue
			case *ast.IfStmt:
			default:
				break sites
			}
			branch := stmt.(*ast.IfStmt)
			if branch.Else == nil {
				prior = append(prior, branch.Cond)
				continue
			}
			if branch.Init != nil {
				break
			}
			guard, _ := branch.Cond.(*ast.Ident)
			if !bound(guard) || guard.IsExported() {
				break sites
			}
			var p goDispatchPair
			if host.Arch == "amd64" {
				p.Query = queries[guard.Name]
				if p.Query == "" {
					break sites
				}
			} else {
				def := names[guard.Name]
				c, ok := info.Defs[def].(*types.Const)
				if !ok || c.Val().Kind() != constant.Bool || !constant.BoolVal(c.Val()) {
					break sites
				}
				pos := set.PositionFor(def.Pos(), false)
				p.ConstantFile, p.ConstantLine = pos.Filename, pos.Line
			}
			if _, split := branch.Else.(*ast.IfStmt); split {
				if bodies == nil {
					bodies = checkHostFiles(host.Package, set, sizes, files, true)
				}
				site, arg, ok := sliceSite(set, host, bodies, names, false)
				if !ok || site.Guard != guard.Name {
					break sites
				}
				p.goDispatchSite = site
				p.Arguments = []string{arg}
				for n, id := range []string{p.Asm, p.Whole} {
					asm := funcs[id]
					line, col := p.AsmLine, p.AsmColumn
					if n == 1 {
						line, col = p.WholeLine, p.WholeColumn
					}
					if asm == nil || asm.node.Body != nil || len(asm.Assembly) != 1 || !packageText[asm.Assembly[0]] ||
						asm.Frame == nil || !asm.Frame.Complete || !slices.ContainsFunc(host.Calls, func(c goCall) bool {
						return c.CallKind == "direct" && c.Target == asm.Assembly[0] && c.Line == line && c.Column == col
					}) {
						break sites
					}
					if host.Arch == "amd64" {
						if n == 0 {
							p.AMD64Text, p.AMD64Host = asm.Assembly[0], asm.ID
						} else {
							p.WholeAMD64Text, p.WholeAMD64Host = asm.Assembly[0], asm.ID
						}
					} else if n == 0 {
						p.ARM64Text, p.ARM64Host, p.ARM64Caller = asm.Assembly[0], asm.ID, host.ID
					} else {
						p.WholeARM64Text, p.WholeARM64Host = asm.Assembly[0], asm.ID
					}
				}
				for _, name := range p.references() {
					watched[name] = names[name]
				}
				p.remaining = remaining
				host.DispatchPairs = append(host.DispatchPairs, p)
				break sites
			}
			other, _ := branch.Else.(*ast.BlockStmt)
			left, a := soleCall(branch.Body)
			right, b := soleCall(other)
			if !bound(left) || !bound(right) || len(a.Args) != len(b.Args) {
				break sites
			}
			asm, ref := funcs[left.Name], funcs[right.Name]
			if asm == nil || ref == nil || ref == host || ref.node.Body == nil || asm.node.Body != nil ||
				len(asm.Assembly) != 1 || !packageText[asm.Assembly[0]] || asm.Frame == nil || !asm.Frame.Complete {
				break sites
			}
			x, y := info.Defs[asm.node.Name], info.Defs[ref.node.Name]
			if x == nil || y == nil || !types.Identical(x.Type(), y.Type()) {
				break sites
			}
			sig, ok := x.Type().(*types.Signature)
			if !ok || sig.Results().Len() != 0 || sig.Variadic() || sig.Params().Len() != len(a.Args) {
				break sites
			}
			p.Arguments = make([]string, len(a.Args))
			for i, arg := range a.Args {
				// 不把方法值或动态回调当成数据字段。
				switch sig.Params().At(i).Type().Underlying().(type) {
				case *types.Signature, *types.Interface:
					break sites
				}
				l, field := dispatchArg(arg)
				r, otherField := dispatchArg(b.Args[i])
				if l == nil || r == nil || l.Obj == nil || l.Obj.Kind != ast.Var || l.Obj != r.Obj ||
					field != otherField || l.Obj.Pos() <= host.node.Pos() || l.Obj.Pos() >= branch.Pos() {
					break sites
				}
				p.Arguments[i] = l.Name + field
			}
			pos := set.PositionFor(guard.Pos(), false)
			first, second := set.PositionFor(left.Pos(), false), set.PositionFor(right.Pos(), false)
			if !slices.ContainsFunc(host.Calls, func(c goCall) bool {
				return c.CallKind == "direct" && c.Target == asm.Assembly[0] && c.Line == first.Line &&
					c.Column == first.Column && slices.Equal(c.Arguments, p.Arguments)
			}) {
				break sites
			}
			if len(prior) > 0 {
				if bodies == nil {
					bodies = checkHostFiles(host.Package, set, sizes, files, true)
				}
				if constantBranchTaken(prior, bodies) {
					break
				}
			}
			p.File, p.Guard, p.Line, p.Column = host.File, guard.Name, pos.Line, pos.Column
			p.Asm, p.AsmLine, p.AsmColumn = left.Name, first.Line, first.Column
			p.Go, p.GoLine, p.GoColumn = right.Name, second.Line, second.Column
			p.GoFile, p.GoDeclLine = ref.File, set.PositionFor(ref.node.Pos(), false).Line
			if host.Arch == "amd64" {
				p.AMD64Text, p.AMD64Host = asm.Assembly[0], asm.ID
			} else {
				p.ARM64Text, p.ARM64Host, p.ARM64Caller = asm.Assembly[0], asm.ID, host.ID
				p.prior = prior
			}
			for _, id := range []*ast.Ident{guard, left, right} {
				watched[id.Name] = names[id.Name]
			}
			p.remaining = remaining
			host.DispatchPairs = append(host.DispatchPairs, p)
		}
	}
	if len(watched) == 0 {
		return false
	}
	visitPackageReferences(files, info, watched, func(_ string, id *ast.Ident) {
		remaining[id.Name]++
	})
	return true
}

// constantBranchTaken 沿用不跨过恒真分支的限制，按当前构建核对局部和包级常量。
func constantBranchTaken(prior []ast.Expr, info *types.Info) bool {
	for _, expr := range prior {
		if v := info.Types[expr].Value; v != nil && v.Kind() == constant.Bool && constant.BoolVal(v) {
			return true
		}
	}
	return false
}

// pureGoReference 仅跟随当前基线下唯一绑定的包内直接调用。允许内建函数和类型转换，
// 不把无体声明、函数值、动态调用或未解析的外部函数认作 Go 实现。
func pureGoReference(root *ast.Ident, names map[string]*ast.Ident, info *types.Info) bool {
	todo := []*ast.Ident{root}
	seen := map[*ast.Ident]bool{}
	for len(todo) > 0 {
		def := todo[0]
		todo = todo[1:]
		if seen[def] {
			continue
		}
		seen[def] = true
		if def == nil || def.Obj == nil {
			return false
		}
		fn, ok := def.Obj.Decl.(*ast.FuncDecl)
		if !ok || fn.Body == nil || fn.Recv != nil {
			return false
		}
		direct := map[*ast.Ident]bool{}
		valid := true
		ast.Inspect(fn.Body, func(n ast.Node) bool {
			if !valid {
				return false
			}
			switch x := n.(type) {
			case *ast.CallExpr:
				if t := info.Types[x.Fun]; t.IsType() || t.IsBuiltin() {
					return true
				}
				id, ok := ast.Unparen(x.Fun).(*ast.Ident)
				if !ok {
					valid = false
					return false
				}
				target, ok := info.Uses[id].(*types.Func)
				if !ok || target != info.Defs[names[id.Name]] {
					valid = false
					return false
				}
				direct[id] = true
				todo = append(todo, names[id.Name])
			case *ast.Ident:
				if t := info.Types[x]; t.IsValue() && t.Type != nil && !direct[x] {
					_, function := t.Type.Underlying().(*types.Signature)
					valid = !function
				}
			case *ast.FuncLit:
				valid = false
			}
			return valid
		})
		if !valid {
			return false
		}
	}
	return true
}

// dispatchBaselines 只补充基线证据。缺少证据不删除已配对的主构建调用。
// 共享文件复用同一 AST，调用方和备选函数都必须仍是基线下唯一的原声明。
func dispatchBaselines(pkg string, source packageSource, sizes types.Sizes, names map[string]*ast.Ident, items []goHost) {
	tag := source.options.BaselineTag
	if tag == "" || len(source.baselineOnly) == 0 {
		return
	}
	files := slices.Clone(source.baselineOnly)
	for _, f := range source.files {
		active, decided := source.activeInBaseline[f.file]
		if !decided {
			return
		}
		if active {
			files = append(files, f)
		}
	}
	for _, f := range files {
		if f.ast.Name.Name != pkg {
			return
		}
	}
	base := uniquePackageNames(files)
	info := checkHostFiles(pkg, source.set, sizes, files, true)
	located := map[string]bool{}
	for i := range items {
		h := &items[i]
		if h.BaselineState == baselineLocated && h.node.Name == names[h.Name] {
			located[h.Name] = true
		}
	}
	for i := range items {
		h := &items[i]
		if len(h.DispatchPairs) == 0 || base[h.Name] != h.node.Name {
			continue
		}
		for j := range h.DispatchPairs {
			p := &h.DispatchPairs[j]
			if !located[p.Asm] || base[p.Go] == nil || base[p.Go] != names[p.Go] {
				continue
			}
			// 同名桩只满足编译要求。必须由同一处条件选择原来的 Go 备选函数。
			stub, okStub := info.Defs[base[p.Asm]].(*types.Func)
			ref, okRef := info.Defs[base[p.Go]].(*types.Func)
			def := base[p.Guard]
			flag, ok := info.Defs[def].(*types.Const)
			if !okStub || !okRef || !types.Identical(stub.Type(), ref.Type()) ||
				!ok || flag.Val().Kind() != constant.Bool || constant.BoolVal(flag.Val()) ||
				constantBranchTaken(p.prior, info) {
				continue
			}
			if p.Whole != "" {
				site, arg, ok := sliceSite(source.set, h, info, base, true)
				if !ok || !located[p.Whole] || site != p.goDispatchSite || !slices.Equal(p.Arguments, []string{arg}) {
					continue
				}
			} else if !pureGoReference(base[p.Go], base, info) {
				continue
			}
			pos := source.set.PositionFor(def.Pos(), false)
			p.BaselineFile, p.BaselineLine, p.BaselineTag = pos.Filename, pos.Line, tag
		}
	}
}

// matchDispatchPairs 两端必须落在同一共享文件位置，且 Go 实现、参数顺序一致。只在 amd64 调用方保留一份。
func matchDispatchPairs(hosts []goHost) {
	arm := map[goDispatchSite]goDispatchPair{}
	for i := range hosts {
		if hosts[i].Arch == "arm64" {
			for _, p := range hosts[i].DispatchPairs {
				arm[p.goDispatchSite] = p
			}
			hosts[i].DispatchPairs = nil
		}
	}
	finishDispatchSites(hosts, arm)
}

// finishDispatchSites 仅在只选 AMD64 时传 nil。双端分析即使没有配对，也不得降为源端候选。
func finishDispatchSites(hosts []goHost, arm map[goDispatchSite]goDispatchPair) {
	for i := range hosts {
		keep := hosts[i].DispatchPairs[:0]
		for _, p := range hosts[i].DispatchPairs {
			q, ok := arm[p.goDispatchSite]
			if arm != nil {
				if !ok || !slices.Equal(p.Arguments, q.Arguments) {
					continue
				}
				p.ARM64Text, p.ARM64Host, p.ARM64Caller = q.ARM64Text, q.ARM64Host, q.ARM64Caller
				p.ConstantFile, p.ConstantLine = q.ConstantFile, q.ConstantLine
				p.WholeARM64Text, p.WholeARM64Host = q.WholeARM64Text, q.WholeARM64Host
				p.BaselineFile, p.BaselineLine, p.BaselineTag = q.BaselineFile, q.BaselineLine, q.BaselineTag
			}
			for _, name := range p.references() {
				p.remaining[name]--
				if ok {
					q.remaining[name]--
				}
			}
			keep = append(keep, p)
		}
		hosts[i].DispatchPairs = keep
	}
	// 未配对的引用（含函数值、额外回退和单侧调用）使共用该对象的分派一并失效。
	for changed := true; changed; {
		changed = false
		for i := range hosts {
			hosts[i].DispatchPairs = slices.DeleteFunc(hosts[i].DispatchPairs, func(p goDispatchPair) bool {
				q := arm[p.goDispatchSite]
				names := p.references()
				for _, name := range names {
					if p.remaining[name] != 0 || q.remaining[name] != 0 {
						for _, id := range names {
							p.remaining[id]++
						}
						changed = true
						return true
					}
				}
				return false
			})
		}
	}
	if arm == nil {
		for i := range hosts {
			h := &hosts[i]
			for _, p := range h.DispatchPairs {
				h.DispatchCandidates = append(h.DispatchCandidates, p.goDispatchCandidate)
			}
			h.DispatchPairs = nil
		}
	}
}
