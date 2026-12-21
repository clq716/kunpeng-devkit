package main

import (
	"fmt"
	"go/ast"
	"go/constant"
	"go/token"
	"go/types"
	"go/version"
	"maps"
	"path/filepath"
	"runtime"
	"slices"
	"strconv"
)

// 依赖目录必须由调用方显式选定。按各自架构为生成头提供直接字段偏移，
// 常规声明、调用和其他生成宏仍按原有的包内证据判定。
type headerLayout struct {
	layoutProof
	Arch         string   `json:"goarch"`
	HeaderSHA256 string   `json:"header_sha256"`
	Owner        string   `json:"owner"`
	Imports      []string `json:"imports"`
}

type headerSources struct {
	index   *layoutIndex
	dirs    map[string]string
	checked map[hostScope]*types.Package
	inputs  map[hostScope]goPackage
}

func newHeaderSources(root string, dirs []string, o *result) *headerSources {
	if len(dirs) == 0 || o.Build.Cgo || o.Build.GoVersion == "" {
		return nil
	}
	idx := layoutCandidates(root)
	if idx == nil || o.Module != "" && idx.module != o.Module || idx.module == "std" && (o.Module != "std" || filepath.Base(root) != "src") {
		return nil
	}
	if !version.IsValid(idx.goVersion) || version.Compare(idx.goVersion, o.Build.GoVersion) > 0 || version.Compare(idx.goVersion, runtime.Version()) > 0 {
		return nil
	}
	h := &headerSources{idx, map[string]string{}, map[hostScope]*types.Package{}, map[hostScope]goPackage{}}
	for _, dir := range dirs {
		rel := displayPath(root, dir)
		if !idx.validDirectory(rel) {
			continue
		}
		path := h.importPath(rel)
		if path != "unsafe" && path != "." && path != "C" {
			h.dirs[path] = rel
		}
	}
	return h
}

func (h *headerSources) importPath(dir string) string {
	if h.index.module == "std" {
		return filepath.ToSlash(dir)
	}
	return filepath.ToSlash(filepath.Join(h.index.module, dir))
}

// 按本次目标构建选出声明。目录无效、类型不完整或还需导入其他包时拒绝。
func (h *headerSources) load(path, arch string, out *result) *types.Package {
	k := hostScope{filepath.Join(h.index.root, h.dirs[path]), arch}
	if lib, ok := h.checked[k]; ok {
		return lib
	}
	h.checked[k] = nil
	var failed bool
	source := parsePackageFiles(h.index.root, k, out, nil, &hostFacts{Files: map[string]string{}}, func(string, error) { failed = true })
	if failed || len(source.files) == 0 {
		return nil
	}
	var files []*ast.File
	for _, f := range source.files {
		if f.ast.Name.Name == "main" {
			return nil
		}
		files = append(files, f.ast)
	}
	cfg := h.config(arch, nil)
	lib, err := cfg.Check(path, source.set, files, nil)
	if err != nil {
		return nil
	}
	h.inputs[hostScope{source.pkg.Directory, arch}] = source.pkg
	h.checked[k] = lib
	return lib
}

func (h *headerSources) config(arch string, libs map[string]*types.Package) types.Config {
	return types.Config{IgnoreFuncBodies: true, Sizes: types.SizesFor("gc", arch),
		GoVersion: h.index.goVersion, Importer: localLayoutImporter{libraries: libs, used: map[string]bool{}}}
}

// 只认 unsafe.Offsetof(包名.包变量.直接字段)，不沿指针或嵌入字段猜测布局。
func directOffset(expr ast.Expr, info *types.Info) bool {
	call, ok := ast.Unparen(expr).(*ast.CallExpr)
	if !ok || len(call.Args) != 1 {
		return false
	}
	fun, ok := ast.Unparen(call.Fun).(*ast.SelectorExpr)
	if !ok || info.Uses[fun.Sel] != types.Unsafe.Scope().Lookup("Offsetof") {
		return false
	}
	field, ok := ast.Unparen(call.Args[0]).(*ast.SelectorExpr)
	if !ok {
		return false
	}
	sel := info.Selections[field]
	if sel == nil || sel.Kind() != types.FieldVal || sel.Indirect() || len(sel.Index()) != 1 {
		return false
	}
	obj, ok := ast.Unparen(field.X).(*ast.SelectorExpr)
	if !ok {
		return false
	}
	name, ok := ast.Unparen(obj.X).(*ast.Ident)
	if !ok {
		return false
	}
	pkg, ok := info.Uses[name].(*types.PkgName)
	v, isVar := info.Uses[obj.Sel].(*types.Var)
	if !ok || !isVar || v.Pkg() != pkg.Imported() || v.Parent() != pkg.Imported().Scope() {
		return false
	}
	// 即使选择器本身只走一层，Offsetof 也可能对包级指针隐式解引用。
	_, direct := v.Type().Underlying().(*types.Struct)
	return direct
}

func (h *headerSources) offsets(out *result, source packageSource, files []*ast.File, define func(string, string)) {
	arch := source.pkg.Arch
	if h == nil || (arch != "amd64" && arch != "arm64") || !h.index.validDirectory(source.pkg.Directory) {
		return
	}
	owner := h.importPath(source.pkg.Directory)
	libs := map[string]*types.Package{}
	var dirs []string
	for _, f := range files {
		for _, imp := range f.Imports {
			path, err := strconv.Unquote(imp.Path.Value)
			if err != nil || path == owner {
				return
			}
			if path == "unsafe" || libs[path] != nil {
				continue
			}
			dir, ok := h.dirs[path]
			if !ok {
				return
			}
			lib := h.load(path, arch, out)
			if lib == nil {
				return
			}
			dirs = append(dirs, dir)
			libs[path] = lib
		}
	}
	if len(libs) == 0 {
		return
	}
	cfg := h.config(arch, libs)
	info := &types.Info{Uses: map[*ast.Ident]types.Object{}, Defs: map[*ast.Ident]types.Object{}, Selections: map[*ast.SelectorExpr]*types.Selection{}}
	if _, err := cfg.Check(owner, source.set, files, info); err != nil {
		return
	}
	added := false
	for _, f := range files {
		for _, decl := range f.Decls {
			group, ok := decl.(*ast.GenDecl)
			if !ok || group.Tok != token.CONST {
				continue
			}
			for _, spec := range group.Specs {
				v := spec.(*ast.ValueSpec)
				if len(v.Names) != 1 || len(v.Values) != 1 || v.Names[0].Name == "_" || !directOffset(v.Values[0], info) {
					continue
				}
				c, ok := info.Defs[v.Names[0]].(*types.Const)
				if ok && c.Val().Kind() == constant.Int {
					define("const_"+c.Name(), c.Val().ExactString())
					added = true
				}
			}
		}
	}
	if added {
		slices.Sort(dirs)
		h.inputs[hostScope{source.pkg.Directory, arch}] = source.pkg
		out.HeaderLayouts = append(out.HeaderLayouts, headerLayout{
			layoutProof: layoutProof{h.index.module, h.index.sha, dirs}, Arch: arch,
			Owner: source.pkg.Directory, Imports: slices.Sorted(maps.Keys(libs))})
	}
}

// 两次读取期间，新增、删除、切换构建标签或改变任一生效源都不得发布旧偏移。
func (h *headerSources) verify(out *result) error {
	if h == nil || len(out.HeaderLayouts) == 0 {
		return nil
	}
	for _, pkg := range out.Hosts.Packages {
		key := hostScope{pkg.Directory, pkg.Arch}
		before, ok := h.inputs[key]
		if !ok {
			continue
		}
		if !maps.EqualFunc(before.Sources, pkg.Sources, func(a, b goPackageSource) bool {
			if b.SHA256 == "" {
				return false
			}
			if a.Role == roleMain {
				return a == b
			}
			return b.Role != roleMain
		}) {
			return fmt.Errorf("layout sources changed during extraction: %s", pkg.Directory)
		}
		delete(h.inputs, key)
	}
	if len(h.inputs) > 0 {
		return fmt.Errorf("missing Go package for generated header layout")
	}
	return nil
}
