package main

import (
	"crypto/sha256"
	"fmt"
	"go/ast"
	"go/parser"
	"go/token"
	"io/fs"
	"maps"
	"os"
	"path"
	"path/filepath"
	"slices"
	"strconv"
	"strings"
)

type crossPackageCall struct {
	Target         string    `json:"target"`
	CallerPackage  string    `json:"caller_package"`
	CallerFunction string    `json:"caller_function"`
	CallerReceiver string    `json:"caller_receiver,omitempty"`
	File           string    `json:"file"`
	Line           int       `json:"line"`
	Column         int       `json:"column"`
	Guards         []goGuard `json:"lexical_guards,omitempty"`
	// Via 是被调用的导出薄包装：调用经它到达入口。
	Via string `json:"via,omitempty"`
}

type crossPackageDispatch struct {
	Target         string    `json:"target"`
	CallerPackage  string    `json:"caller_package"`
	CallerFunction string    `json:"caller_function"`
	File           string    `json:"file"`
	Line           int       `json:"line"`
	Column         int       `json:"column"`
	Variable       string    `json:"variable"`
	Guards         []goGuard `json:"lexical_guards,omitempty"`
}

type crossPackageValueUse struct {
	Target         string `json:"target"`
	CallerPackage  string `json:"caller_package"`
	CallerFunction string `json:"caller_function"`
	File           string `json:"file"`
	Line           int    `json:"line"`
	Column         int    `json:"column"`
	Use            string `json:"use"`
	Variable       string `json:"variable,omitempty"`
	Text           string `json:"text"`
	Via            string `json:"via,omitempty"`
}

type callerCandidateFile struct {
	dir     string
	absPath string
	relFile string
	data    []byte
	sum     string
	aliases map[string]string
}

type parsedCallerFile struct {
	relFile string
	aliases map[string]string
	tree    *ast.File
}

// readRepoModule reads the module path from root/go.mod, tolerating replace directives.
func readRepoModule(root string) string {
	if root == "" {
		return ""
	}
	modPath := filepath.Join(root, "go.mod")
	stat, err := os.Lstat(modPath)
	if err != nil || !stat.Mode().IsRegular() || stat.Size() > 1<<20 {
		return ""
	}
	data, err := readSelected(modPath)
	if err != nil {
		return ""
	}
	for _, line := range strings.Split(string(data), "\n") {
		text, _, _ := strings.Cut(line, "//")
		fields := strings.Fields(text)
		if len(fields) >= 2 && fields[0] == "module" {
			mod := fields[1]
			if strings.HasPrefix(mod, "\"") || strings.HasPrefix(mod, "`") {
				unquoted, err := strconv.Unquote(mod)
				if err != nil {
					return ""
				}
				mod = unquoted
			}
			if mod == "" || mod == "." || mod == "unsafe" || !filepath.IsLocal(mod) || filepath.Clean(mod) != mod {
				return ""
			}
			return filepath.ToSlash(mod)
		}
	}
	return ""
}

// repoModule 是仓库里的一个 Go 模块：dir 是模块目录，path 是 go.mod 声明的模块路径。
type repoModule struct{ dir, path string }

// readRepoWork 读出根目录 go.work 的 use 目录；没有 go.work 或读不了时返回空。
func readRepoWork(root string) []string {
	data, err := readSelected(filepath.Join(root, "go.work"))
	if err != nil || len(data) > 1<<20 {
		return nil
	}
	var dirs []string
	inUse := false
	for _, line := range strings.Split(string(data), "\n") {
		text, _, _ := strings.Cut(line, "//")
		fields := strings.Fields(text)
		if len(fields) == 0 {
			continue
		}
		if !inUse {
			if fields[0] != "use" {
				continue
			}
			if len(fields) > 1 && fields[len(fields)-1] != "(" {
				fields = fields[1:]
			} else {
				inUse = true
				continue
			}
		} else if fields[0] == ")" {
			inUse = false
			continue
		}
		closing := false
		for _, field := range fields {
			// 块的右括号可以和最后一个目录写在同一行。
			if inUse && strings.HasSuffix(field, ")") {
				field, closing = strings.TrimSuffix(field, ")"), true
			}
			if strings.HasPrefix(field, "\"") || strings.HasPrefix(field, "`") {
				if unquoted, err := strconv.Unquote(field); err == nil {
					field = unquoted
				}
			}
			if field == "" {
				continue
			}
			dirs = append(dirs, filepath.Clean(filepath.Join(root, filepath.FromSlash(field))))
		}
		if closing {
			inUse = false
		}
	}
	return dirs
}

// readRepoModules 列出仓库里的 Go 模块：根模块、go.work 的 use 目录与根目录下的嵌套 go.mod。
// 既没有可读的根 go.mod 也没有 go.work 时返回空，调用方按单模块仓库处理不了时直接跳过。
func readRepoModules(root string) []repoModule {
	modules := []repoModule{}
	seen := map[string]bool{}
	add := func(dir string) {
		clean := filepath.Clean(dir)
		if seen[clean] {
			return
		}
		seen[clean] = true
		if modulePath := readRepoModule(clean); modulePath != "" {
			modules = append(modules, repoModule{dir: clean, path: modulePath})
		}
	}
	rootModule := readRepoModule(root)
	workspace := readRepoWork(root)
	if rootModule == "" && len(workspace) == 0 {
		return nil
	}
	if rootModule != "" {
		add(root)
	}
	for _, dir := range workspace {
		add(dir)
	}
	cleanRoot := filepath.Clean(root)
	_ = filepath.WalkDir(cleanRoot, func(p string, d fs.DirEntry, err error) error {
		if err != nil {
			return nil
		}
		if !d.IsDir() {
			return nil
		}
		if p != cleanRoot {
			name := d.Name()
			if strings.HasPrefix(name, ".") || strings.HasPrefix(name, "_") || name == "vendor" || name == "testdata" {
				return filepath.SkipDir
			}
			if _, modErr := os.Lstat(filepath.Join(p, "go.mod")); modErr == nil {
				add(p)
			}
		}
		return nil
	})
	slices.SortStableFunc(modules, func(a, b repoModule) int { return strings.Compare(a.dir, b.dir) })
	return modules
}

// moduleImportPath 给出包目录的导入路径：取包含它的最深模块，模块路径加上模块内的相对目录。
func moduleImportPath(modules []repoModule, dir string) string {
	best, bestDepth := "", -1
	for _, module := range modules {
		inside, err := filepath.Rel(module.dir, dir)
		if err != nil || inside == ".." || strings.HasPrefix(inside, ".."+string(filepath.Separator)) {
			continue
		}
		if depth := len(module.dir); depth > bestDepth {
			best, bestDepth = module.path, depth
			if inside != "." {
				best = module.path + "/" + filepath.ToSlash(inside)
			}
		}
	}
	return best
}

func resolveImportedTarget(aliases map[string]string, targetByImport map[string]map[string]string, expr ast.Expr) (string, *ast.SelectorExpr, bool) {
	sel, ok := ast.Unparen(expr).(*ast.SelectorExpr)
	if !ok {
		return "", nil, false
	}
	id, ok := ast.Unparen(sel.X).(*ast.Ident)
	if !ok || id.Obj != nil {
		return "", nil, false
	}
	impPath, ok := aliases[id.Name]
	if !ok {
		return "", nil, false
	}
	target := targetByImport[impPath][sel.Sel.Name]
	if target == "" {
		return "", nil, false
	}
	return target, sel, true
}

func addVarTarget(m map[string]map[string]bool, name, target string) {
	if name == "" || name == "_" || target == "" {
		return
	}
	if m[name] == nil {
		m[name] = map[string]bool{}
	}
	m[name][target] = true
}

func collectLocalNames(fn *ast.FuncDecl) map[string]bool {
	locals := map[string]bool{}
	addFieldList := func(fl *ast.FieldList) {
		if fl == nil {
			return
		}
		for _, field := range fl.List {
			for _, id := range field.Names {
				if id.Name != "_" {
					locals[id.Name] = true
				}
			}
		}
	}
	addFieldList(fn.Recv)
	if fn.Type != nil {
		addFieldList(fn.Type.Params)
		addFieldList(fn.Type.Results)
	}
	ast.Inspect(fn.Body, func(n ast.Node) bool {
		switch stmt := n.(type) {
		case *ast.FuncLit:
			return false
		case *ast.AssignStmt:
			if stmt.Tok == token.DEFINE {
				for _, lhs := range stmt.Lhs {
					if id, ok := lhs.(*ast.Ident); ok && id.Name != "_" {
						locals[id.Name] = true
					}
				}
			}
		case *ast.DeclStmt:
			if gen, ok := stmt.Decl.(*ast.GenDecl); ok && gen.Tok == token.VAR {
				for _, spec := range gen.Specs {
					if vs, ok := spec.(*ast.ValueSpec); ok {
						for _, id := range vs.Names {
							if id.Name != "_" {
								locals[id.Name] = true
							}
						}
					}
				}
			}
		}
		return true
	})
	return locals
}

type repoCallerWalker struct {
	set            *token.FileSet
	pkgName        string
	file           string
	aliases        map[string]string
	targetByImport map[string]map[string]string
	wrappers       map[string]map[string]bool
	pkgVars        map[string]map[string]bool
	localVars      map[string]map[string]bool
	localNames     map[string]bool
	callerFunc     string
	callerRecv     string
	h              *hostFacts
}

// via 给出被调用的导出薄包装名：调用经它到达入口时记录，其余返回空串。
func (w *repoCallerWalker) via(sel *ast.SelectorExpr) string {
	if id, ok := ast.Unparen(sel.X).(*ast.Ident); ok && w.wrappers[w.aliases[id.Name]][sel.Sel.Name] {
		return sel.Sel.Name
	}
	return ""
}

func (w *repoCallerWalker) lookupVarTargets(id *ast.Ident) []string {
	var set map[string]bool
	if w.localNames[id.Name] {
		set = w.localVars[id.Name]
	} else if id.Obj == nil || (id.Obj.Kind == ast.Var && w.pkgVars[id.Name] != nil) {
		// Top-level var in same or sibling file of this package.
		set = w.pkgVars[id.Name]
	}
	if len(set) == 0 {
		return nil
	}
	return slices.Sorted(maps.Keys(set))
}

func (w *repoCallerWalker) scanNode(root ast.Node, guards []goGuard, stmtCtx ast.Stmt) {
	if root == nil {
		return
	}
	called := map[*ast.SelectorExpr]bool{}
	argNodes := map[ast.Node]bool{}
	ast.Inspect(root, func(n ast.Node) bool {
		switch node := n.(type) {
		case *ast.FuncLit:
			sub := *w
			sub.localVars = map[string]map[string]bool{}
			sub.localNames = map[string]bool{}
			sub.walkStmts(node.Body.List, nil)
			return false
		case *ast.CallExpr:
			for _, arg := range node.Args {
				argNodes[arg] = true
			}
			if target, sel, ok := resolveImportedTarget(w.aliases, w.targetByImport, node.Fun); ok {
				called[sel] = true
				pos := w.set.Position(node.Pos())
				w.h.CrossCalls = append(w.h.CrossCalls, crossPackageCall{
					Target: target, CallerPackage: w.pkgName, CallerFunction: w.callerFunc,
					CallerReceiver: w.callerRecv, File: w.file, Line: pos.Line, Column: pos.Column,
					Guards: slices.Clone(guards), Via: w.via(sel),
				})
				return true
			}
			if id, ok := ast.Unparen(node.Fun).(*ast.Ident); ok {
				for _, target := range w.lookupVarTargets(id) {
					pos := w.set.Position(node.Pos())
					w.h.CrossDispatches = append(w.h.CrossDispatches, crossPackageDispatch{
						Target: target, CallerPackage: w.pkgName, CallerFunction: w.callerFunc,
						File: w.file, Line: pos.Line, Column: pos.Column,
						Variable: id.Name, Guards: slices.Clone(guards),
					})
				}
			}
		}
		return true
	})

	useType := "value"
	varName := ""
	textNode := root
	if stmtCtx != nil {
		textNode = stmtCtx
		switch s := stmtCtx.(type) {
		case *ast.ReturnStmt:
			useType = "return"
		case *ast.AssignStmt:
			useType = "assign"
			if len(s.Lhs) == 1 && len(s.Rhs) == 1 {
				if id, ok := s.Lhs[0].(*ast.Ident); ok && id.Name != "_" {
					varName = id.Name
				}
			}
		case *ast.DeclStmt:
			useType = "assign"
			if gen, ok := s.Decl.(*ast.GenDecl); ok {
				for _, spec := range gen.Specs {
					if vs, ok := spec.(*ast.ValueSpec); ok && len(vs.Names) == 1 && len(vs.Values) == 1 && vs.Names[0].Name != "_" {
						varName = vs.Names[0].Name
					}
				}
			}
		}
	}
	snippet := shorten(goText(w.set, textNode))

	var walkExpr func(n ast.Node, insideArg bool)
	walkExpr = func(n ast.Node, insideArg bool) {
		if n == nil {
			return
		}
		if _, ok := n.(*ast.FuncLit); ok {
			return
		}
		if sel, ok := n.(*ast.SelectorExpr); ok {
			if target, calledSel, hit := resolveImportedTarget(w.aliases, w.targetByImport, sel); hit && !called[calledSel] {
				u := useType
				if u == "value" && insideArg {
					u = "arg"
				}
				pos := w.set.Position(sel.Pos())
				w.h.CrossValueUses = append(w.h.CrossValueUses, crossPackageValueUse{
					Target: target, CallerPackage: w.pkgName, CallerFunction: w.callerFunc,
					File: w.file, Line: pos.Line, Column: pos.Column,
					Use: u, Variable: varName, Text: snippet, Via: w.via(calledSel),
				})
				return
			}
		}
		ast.Inspect(n, func(child ast.Node) bool {
			if child == n {
				return true
			}
			if _, ok := child.(*ast.FuncLit); ok {
				return false
			}
			childArg := insideArg || argNodes[child]
			if sel, ok := child.(*ast.SelectorExpr); ok {
				if target, calledSel, hit := resolveImportedTarget(w.aliases, w.targetByImport, sel); hit {
					if !called[calledSel] {
						u := useType
						if u == "value" && childArg {
							u = "arg"
						}
						pos := w.set.Position(sel.Pos())
						w.h.CrossValueUses = append(w.h.CrossValueUses, crossPackageValueUse{
							Target: target, CallerPackage: w.pkgName, CallerFunction: w.callerFunc,
							File: w.file, Line: pos.Line, Column: pos.Column,
							Use: u, Variable: varName, Text: snippet, Via: w.via(calledSel),
						})
					}
					return false
				}
			}
			if childArg && !insideArg {
				walkExpr(child, true)
				return false
			}
			return true
		})
	}
	walkExpr(root, false)
}

func (w *repoCallerWalker) walkStmt(s ast.Stmt, guards []goGuard) {
	if s == nil {
		return
	}
	switch node := s.(type) {
	case *ast.IfStmt:
		if node.Init != nil {
			w.walkStmt(node.Init, guards)
		}
		w.scanNode(node.Cond, guards, nil)
		g := goGuard{Condition: goText(w.set, node.Cond), Branch: true, Line: w.set.Position(node.If).Line}
		w.walkStmts(node.Body.List, append(slices.Clone(guards), g))
		g.Branch = false
		switch other := node.Else.(type) {
		case *ast.BlockStmt:
			w.walkStmts(other.List, append(slices.Clone(guards), g))
		case *ast.IfStmt:
			w.walkStmt(other, append(slices.Clone(guards), g))
		}
	case *ast.SwitchStmt:
		if node.Init != nil {
			w.walkStmt(node.Init, guards)
		}
		w.scanNode(node.Tag, guards, nil)
		for _, raw := range node.Body.List {
			clause := raw.(*ast.CaseClause)
			g := goGuard{Condition: caseCondition(w.set, node.Tag, clause), Branch: true, Line: w.set.Position(clause.Case).Line}
			w.walkStmts(clause.Body, append(slices.Clone(guards), g))
		}
	case *ast.TypeSwitchStmt:
		if node.Init != nil {
			w.walkStmt(node.Init, guards)
		}
		w.scanNode(node.Assign, guards, nil)
		tag := typeSwitchTag(node)
		for _, raw := range node.Body.List {
			clause := raw.(*ast.CaseClause)
			g := goGuard{Condition: caseCondition(w.set, tag, clause), Branch: true, Line: w.set.Position(clause.Case).Line}
			w.walkStmts(clause.Body, append(slices.Clone(guards), g))
		}
	case *ast.ForStmt:
		if node.Init != nil {
			w.walkStmt(node.Init, guards)
		}
		w.scanNode(node.Cond, guards, nil)
		if node.Post != nil {
			w.walkStmt(node.Post, guards)
		}
		w.walkStmts(node.Body.List, guards)
	case *ast.RangeStmt:
		w.scanNode(node.Key, guards, nil)
		w.scanNode(node.Value, guards, nil)
		w.scanNode(node.X, guards, nil)
		w.walkStmts(node.Body.List, guards)
	case *ast.SelectStmt:
		for _, stmt := range node.Body.List {
			w.walkStmts(stmt.(*ast.CommClause).Body, guards)
		}
	case *ast.BlockStmt:
		w.walkStmts(node.List, guards)
	case *ast.LabeledStmt:
		w.walkStmt(node.Stmt, guards)
	default:
		w.scanNode(s, guards, s)
	}
}

func (w *repoCallerWalker) walkStmts(stmts []ast.Stmt, guards []goGuard) {
	for _, s := range stmts {
		w.walkStmt(s, guards)
	}
}

// collectRepoCallers scans non-test amd64 Go files across the repository for cross-package direct calls,
// CPUID/function-variable dispatches, and non-call value uses of active exported amd64 assembly entries and
// of the exported thin wrappers that forward to them.
func collectRepoCallers(root string, out *result, h *hostFacts) {
	modules := readRepoModules(root)
	if len(modules) == 0 {
		return
	}
	targetByImport := map[string]map[string]string{}
	targetPkgName := map[string]string{}
	targetDirs := map[string]bool{}
	for _, fn := range h.Functions {
		if fn.Role != "declaration" || fn.Receiver != "" || fn.Arch != "amd64" || len(fn.Assembly) != 1 || !ast.IsExported(fn.Name) {
			continue
		}
		relDir := path.Dir(filepath.ToSlash(fn.File))
		importPath := moduleImportPath(modules, filepath.Join(root, filepath.FromSlash(relDir)))
		if importPath == "" {
			continue
		}
		if targetByImport[importPath] == nil {
			targetByImport[importPath] = map[string]string{}
		}
		targetByImport[importPath][fn.Name] = fn.Assembly[0]
		if fn.Package != "" {
			targetPkgName[importPath] = fn.Package
		}
		targetDirs[filepath.Clean(filepath.Join(root, filepath.FromSlash(relDir)))] = true
	}
	// 导出的薄包装从其他包看就是它转发的入口：对它的调用、分发与取值都记到入口上，Via 标出经过的薄包装。
	// 未导出的薄包装只有同包调用方，调用点已由包内宿主记录。
	wrappers := map[string]map[string]bool{}
	for _, fn := range h.Functions {
		if fn.Role != "implementation" || fn.WrapperFor == "" || fn.Receiver != "" || fn.Arch != "amd64" || !ast.IsExported(fn.Name) {
			continue
		}
		relDir := path.Dir(filepath.ToSlash(fn.File))
		importPath := moduleImportPath(modules, filepath.Join(root, filepath.FromSlash(relDir)))
		if importPath == "" {
			continue
		}
		if targetByImport[importPath] == nil {
			targetByImport[importPath] = map[string]string{}
		}
		if wrappers[importPath] == nil {
			wrappers[importPath] = map[string]bool{}
		}
		targetByImport[importPath][fn.Name] = fn.WrapperFor
		wrappers[importPath][fn.Name] = true
		if fn.Package != "" {
			targetPkgName[importPath] = fn.Package
		}
		targetDirs[filepath.Clean(filepath.Join(root, filepath.FromSlash(relDir)))] = true
	}
	if len(targetByImport) == 0 {
		return
	}

	ctx := out.Build.context("amd64")
	var candidatePaths []string
	cleanRoot := filepath.Clean(root)
	// scan 遍历一个模块目录下的候选文件；根目录、根下的嵌套模块与 go.work 里的模块都用它。
	scan := func(moduleRoot string) {
		_ = filepath.WalkDir(moduleRoot, func(p string, d fs.DirEntry, err error) error {
			if err != nil {
				return nil
			}
			if d.Type()&fs.ModeSymlink != 0 {
				if d.IsDir() {
					return filepath.SkipDir
				}
				return nil
			}
			if d.IsDir() {
				clean := filepath.Clean(p)
				if clean != moduleRoot {
					name := d.Name()
					if strings.HasPrefix(name, ".") || strings.HasPrefix(name, "_") || name == "vendor" || name == "testdata" {
						return filepath.SkipDir
					}
					// 带 go.mod 的目录是工作区里的另一个模块，照样扫描；它的 vendor 仍按目录名跳过。
				}
				return nil
			}
			name := d.Name()
			if !strings.HasSuffix(name, ".go") || strings.HasSuffix(name, "_test.go") || !d.Type().IsRegular() {
				return nil
			}
			dir := filepath.Dir(p)
			if targetDirs[filepath.Clean(dir)] {
				return nil
			}
			active, matchErr := out.Build.matchFile(ctx, dir, name)
			if matchErr != nil || !active {
				return nil
			}
			candidatePaths = append(candidatePaths, p)
			return nil
		})
	}
	scan(cleanRoot)
	for _, module := range modules {
		// go.work 里位于根目录之外的工作区模块不在根目录的遍历里，单独扫描。
		if !strings.HasPrefix(module.dir+string(filepath.Separator), cleanRoot+string(filepath.Separator)) {
			scan(module.dir)
		}
	}
	if len(candidatePaths) == 0 {
		return
	}
	slices.Sort(candidatePaths)

	importSet := token.NewFileSet()
	byDir := map[string][]callerCandidateFile{}
	for _, absPath := range candidatePaths {
		data, err := readSelected(absPath)
		if err != nil {
			continue
		}
		tree, err := parser.ParseFile(importSet, absPath, data, parser.ImportsOnly)
		if err != nil {
			continue
		}
		aliases := map[string]string{}
		for _, imp := range tree.Imports {
			impPath, err := strconv.Unquote(imp.Path.Value)
			if err != nil || targetByImport[impPath] == nil {
				continue
			}
			var alias string
			if imp.Name != nil {
				alias = imp.Name.Name
				if alias == "_" || alias == "." {
					continue
				}
			} else {
				alias = targetPkgName[impPath]
				if alias == "" {
					alias = path.Base(impPath)
				}
			}
			aliases[alias] = impPath
		}
		if len(aliases) == 0 {
			continue
		}
		dir := filepath.Dir(absPath)
		byDir[dir] = append(byDir[dir], callerCandidateFile{
			dir:     dir,
			absPath: absPath,
			relFile: displayPath(cleanRoot, absPath),
			data:    data,
			sum:     fmt.Sprintf("%x", sha256.Sum256(data)),
			aliases: aliases,
		})
	}
	if len(byDir) == 0 {
		return
	}

	for _, dir := range slices.Sorted(maps.Keys(byDir)) {
		set := token.NewFileSet()
		byPkg := map[string][]parsedCallerFile{}
		for _, cand := range byDir[dir] {
			tree, err := parser.ParseFile(set, cand.relFile, cand.data, 0)
			if err != nil {
				continue
			}
			if !ctx.CgoEnabled && importsC(tree) {
				continue
			}
			if h.CrossCallFiles == nil {
				h.CrossCallFiles = map[string]string{}
			}
			h.CrossCallFiles[cand.relFile] = cand.sum
			byPkg[tree.Name.Name] = append(byPkg[tree.Name.Name], parsedCallerFile{
				relFile: cand.relFile,
				aliases: cand.aliases,
				tree:    tree,
			})
		}
		for _, pkgName := range slices.Sorted(maps.Keys(byPkg)) {
			files := byPkg[pkgName]
			pkgVars := map[string]map[string]bool{}
			localVarsByFunc := map[*ast.FuncDecl]map[string]map[string]bool{}
			localNamesByFunc := map[*ast.FuncDecl]map[string]bool{}

			// Pass 1: collect package-level var initializers/assignments and per-func local var assignments.
			for _, pf := range files {
				for _, decl := range pf.tree.Decls {
					switch d := decl.(type) {
					case *ast.GenDecl:
						if d.Tok != token.VAR {
							continue
						}
						for _, raw := range d.Specs {
							vs, ok := raw.(*ast.ValueSpec)
							if !ok || len(vs.Names) != len(vs.Values) {
								continue
							}
							for i, rhs := range vs.Values {
								if target, _, hit := resolveImportedTarget(pf.aliases, targetByImport, rhs); hit {
									addVarTarget(pkgVars, vs.Names[i].Name, target)
								}
							}
						}
					case *ast.FuncDecl:
						if d.Body == nil {
							continue
						}
						locals := collectLocalNames(d)
						lvars := map[string]map[string]bool{}
						localNamesByFunc[d] = locals
						localVarsByFunc[d] = lvars
						ast.Inspect(d.Body, func(n ast.Node) bool {
							switch stmt := n.(type) {
							case *ast.FuncLit:
								return false
							case *ast.AssignStmt:
								if len(stmt.Lhs) == len(stmt.Rhs) {
									for i, rhs := range stmt.Rhs {
										target, _, hit := resolveImportedTarget(pf.aliases, targetByImport, rhs)
										if !hit {
											continue
										}
										lhs, ok := ast.Unparen(stmt.Lhs[i]).(*ast.Ident)
										if !ok || lhs.Name == "_" {
											continue
										}
										if locals[lhs.Name] {
											addVarTarget(lvars, lhs.Name, target)
										} else {
											addVarTarget(pkgVars, lhs.Name, target)
										}
									}
								}
							case *ast.DeclStmt:
								if gen, ok := stmt.Decl.(*ast.GenDecl); ok && gen.Tok == token.VAR {
									for _, raw := range gen.Specs {
										if vs, ok := raw.(*ast.ValueSpec); ok && len(vs.Names) == len(vs.Values) {
											for i, rhs := range vs.Values {
												if target, _, hit := resolveImportedTarget(pf.aliases, targetByImport, rhs); hit {
													addVarTarget(lvars, vs.Names[i].Name, target)
												}
											}
										}
									}
								}
							}
							return true
						})
					}
				}
			}

			// Pass 2: emit cross-package calls, dispatches, and non-call value uses with lexical guards.
			for _, pf := range files {
				for _, decl := range pf.tree.Decls {
					switch d := decl.(type) {
					case *ast.GenDecl:
						if d.Tok != token.VAR {
							continue
						}
						for _, raw := range d.Specs {
							vs, ok := raw.(*ast.ValueSpec)
							if !ok {
								continue
							}
							varName := ""
							if len(vs.Names) == 1 && vs.Names[0].Name != "_" {
								varName = vs.Names[0].Name
							}
							text := shorten(goText(set, vs))
							w := repoCallerWalker{
								set: set, pkgName: pkgName, file: pf.relFile,
								aliases: pf.aliases, targetByImport: targetByImport, wrappers: wrappers, pkgVars: pkgVars, h: h,
							}
							for _, expr := range vs.Values {
								beforeCalls := len(h.CrossCalls)
								beforeUses := len(h.CrossValueUses)
								w.scanNode(expr, nil, nil)
								_ = beforeCalls
								for i := beforeUses; i < len(h.CrossValueUses); i++ {
									h.CrossValueUses[i].Use = "var-init"
									if varName != "" {
										h.CrossValueUses[i].Variable = varName
									}
									h.CrossValueUses[i].Text = text
								}
							}
						}
					case *ast.FuncDecl:
						if d.Body == nil {
							continue
						}
						w := repoCallerWalker{
							set: set, pkgName: pkgName, file: pf.relFile,
							aliases: pf.aliases, targetByImport: targetByImport, wrappers: wrappers,
							pkgVars: pkgVars, localVars: localVarsByFunc[d], localNames: localNamesByFunc[d],
							callerFunc: d.Name.Name, callerRecv: receiverText(set, d), h: h,
						}
						w.walkStmts(d.Body.List, nil)
					}
				}
			}
		}
	}

	slices.SortStableFunc(h.CrossCalls, func(a, b crossPackageCall) int {
		if v := strings.Compare(a.Target, b.Target); v != 0 {
			return v
		}
		if v := strings.Compare(a.File, b.File); v != 0 {
			return v
		}
		if a.Line != b.Line {
			return a.Line - b.Line
		}
		return a.Column - b.Column
	})
	slices.SortStableFunc(h.CrossDispatches, func(a, b crossPackageDispatch) int {
		if v := strings.Compare(a.Target, b.Target); v != 0 {
			return v
		}
		if v := strings.Compare(a.File, b.File); v != 0 {
			return v
		}
		if a.Line != b.Line {
			return a.Line - b.Line
		}
		if a.Column != b.Column {
			return a.Column - b.Column
		}
		return strings.Compare(a.Variable, b.Variable)
	})
	slices.SortStableFunc(h.CrossValueUses, func(a, b crossPackageValueUse) int {
		if v := strings.Compare(a.Target, b.Target); v != 0 {
			return v
		}
		if v := strings.Compare(a.File, b.File); v != 0 {
			return v
		}
		if a.Line != b.Line {
			return a.Line - b.Line
		}
		return a.Column - b.Column
	})
}
