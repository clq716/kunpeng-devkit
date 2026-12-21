package main

import (
	"crypto/sha256"
	"fmt"
	"go/ast"
	"go/token"
	"go/types"
	"go/version"
	"maps"
	"os"
	"path/filepath"
	"slices"
	"strings"
)

// 仅索引本轮已选中、同一架构和构建条件下的包，不加载模块缓存或额外源码。
type layoutProof struct {
	Path     string   `json:"path"`
	SHA256   string   `json:"sha256"`
	Packages []string `json:"packages"`
}

type pendingLayout struct {
	files       []parsedGoFile
	set         *token.FileSet
	start, end  int
	packageText map[string]bool
}

type layoutIndex struct {
	root, module, sha, goVersion string
	packages, values             map[string]map[string]*types.Package
	pending                      []pendingLayout
	assemblyDirs                 []string
}

func layoutCandidates(root string) *layoutIndex {
	if root == "" {
		return nil
	}
	if _, err := os.Lstat(filepath.Join(root, "go.work")); !os.IsNotExist(err) {
		return nil
	}
	path := filepath.Join(root, "go.mod")
	stat, err := os.Lstat(path)
	if err != nil || !stat.Mode().IsRegular() || stat.Size() > 1<<20 {
		return nil
	}
	data, err := readSelected(path)
	if err != nil {
		return nil
	}
	// 只接受单一、未加引号的 module 路径。遇到本地替换或嵌套依赖时保持原帧。
	var module, goversion string
	for _, line := range strings.Split(string(data), "\n") {
		text, _, _ := strings.Cut(line, "//")
		fields := strings.Fields(text)
		if len(fields) == 0 {
			continue
		}
		if module == "" && fields[0] != "module" {
			return nil
		}
		if fields[0] == "module" {
			if module != "" || len(fields) != 2 || strings.ContainsAny(fields[1], "\\\"`") || !filepath.IsLocal(fields[1]) || filepath.Clean(fields[1]) != fields[1] {
				return nil
			}
			module = fields[1]
		}
		if fields[0] == "go" {
			if len(fields) != 2 || goversion != "" || !version.IsValid("go"+fields[1]) {
				goversion = "invalid"
			} else {
				goversion = "go" + fields[1]
			}
		}
		if fields[0] == "replace" || module != "" && slices.ContainsFunc(fields, func(f string) bool { return strings.HasPrefix(f, module+"/") }) {
			return nil
		}
	}
	if module == "" || module == "." || module == "unsafe" {
		return nil
	}
	return &layoutIndex{
		root: root, module: module, goVersion: goversion, sha: fmt.Sprintf("%x", sha256.Sum256(data)),
		packages: map[string]map[string]*types.Package{}, values: map[string]map[string]*types.Package{},
	}
}

func (idx *layoutIndex) validDirectory(dir string) bool {
	if !filepath.IsLocal(dir) || filepath.Clean(dir) != dir {
		return false
	}
	for sub := dir; sub != "."; sub = filepath.Dir(sub) {
		path := filepath.Join(idx.root, sub)
		if st, err := os.Lstat(path); err != nil || !st.IsDir() || filepath.Base(sub) == "vendor" {
			return false
		}
		if _, err := os.Lstat(filepath.Join(path, "go.mod")); !os.IsNotExist(err) {
			return false
		}
	}
	return true
}

func (idx *layoutIndex) collect(pkg string, source packageSource, info *types.Info, start int, hosts []goHost, layoutOnly bool) {
	for _, file := range source.pkg.Sources {
		if file.SHA256 == "" {
			return
		}
	}
	dir := source.pkg.Directory
	if !idx.validDirectory(dir) {
		return
	}
	// 导入名和包名允许不同，身份取自模块路径和实际目录。
	path := filepath.ToSlash(filepath.Join(idx.module, dir))
	arch := source.pkg.Arch
	if arch == "amd64" && !layoutOnly && pkg != "main" {
		idx.assemblyDirs = append(idx.assemblyDirs, dir)
	}
	sizes := types.SizesFor("gc", arch)
	names := uniquePackageNames(source.files)
	register := func(index map[string]map[string]*types.Package, lib *types.Package) {
		if lib != nil {
			if index[arch] == nil {
				index[arch] = map[string]*types.Package{}
			}
			index[arch][path] = lib
		}
	}
	register(idx.packages, arrayExports(path, pkg, names, info, sizes))
	// 按值结构体不应改变原有的指针目标或数组布局证据。
	if pkg != "main" && idx.goVersion != "invalid" {
		register(idx.values, valueExports(path, pkg, names, info, sizes))
	}
	for _, h := range hosts {
		if len(h.Assembly) != 1 || h.Frame == nil || h.Frame.Complete {
			continue
		}
		pointer := slices.ContainsFunc(h.Frame.Params, func(slot goSlot) bool {
			alias, _, qualified := strings.Cut(strings.TrimPrefix(slot.Type, "*"), ".")
			return qualified && strings.HasPrefix(slot.Type, "*") && h.Imports[alias] != ""
		})
		if pointer || (source.packageText[h.Assembly[0]] && idx.hasValue(&h, names[h.Name])) {
			// 宿主和分派证据已经完成。附加类型检查仅使用声明，提前释放函数体。
			for _, file := range source.files {
				for _, decl := range file.ast.Decls {
					if fn, ok := decl.(*ast.FuncDecl); ok {
						fn.Body = nil
					}
				}
			}
			idx.pending = append(idx.pending, pendingLayout{source.files, source.set, start, start + len(hosts), source.packageText})
			return
		}
	}
}

// 只复算原本不完整且直接引用同模块布局的无体声明。不改调用、分派或生成头证据。
func (idx *layoutIndex) complete(h *hostFacts, textArgs map[string]*int64) {
	for _, part := range idx.pending {
		hosts := h.Functions[part.start:part.end]
		pkg, arch := hosts[0].Package, hosts[0].Arch
		local, values := idx.packages[arch], idx.values[arch]
		if len(local) == 0 && len(values) == 0 {
			continue
		}
		names := uniquePackageNames(part.files)
		sizes := types.SizesFor("gc", arch)
		var info, valueInfo *types.Info
		valueImports := localLayoutImporter{libraries: values, used: map[string]bool{}}
		imports := localLayoutImporter{libraries: local, used: map[string]bool{}}
		for i := range hosts {
			host := &hosts[i]
			id := names[host.Name]
			if host.Frame == nil || host.Frame.Complete || len(host.Assembly) != 1 || id == nil || id.Obj == nil {
				continue
			}
			decl, ok := id.Obj.Decl.(*ast.FuncDecl)
			if !ok || decl.Body != nil || decl.Recv != nil || decl.Type.TypeParams != nil {
				continue
			}
			if len(values) != 0 && part.packageText[host.Assembly[0]] && idx.hasValue(host, id) {
				if valueInfo == nil {
					valueInfo = checkPackageTypes(pkg, part.set, sizes, part.files, false, valueImports)
				}
				idx.completeValue(host, decl, part.set, names, sizes, valueInfo, valueImports)
				continue
			}
			if len(local) == 0 {
				continue
			}
			if info == nil {
				info = checkPackageTypes(pkg, part.set, sizes, part.files, false, imports)
			}
			fn, ok := info.Defs[id].(*types.Func)
			if !ok {
				continue
			}
			sig, ok := fn.Type().(*types.Signature)
			if !ok {
				continue
			}
			frame := frameLayout(sig, sizes, decl.Type, part.set)
			if !frame.Complete || len(frame.Params) != len(host.Frame.Params) || sig.Results().Len() != 0 {
				continue
			}
			direct := make(map[*types.Named]string)
			for j := range frame.Params {
				old := host.Frame.Params[j]
				typ := sig.Params().At(j).Type()
				ptr, ok := typ.(*types.Pointer)
				if !ok {
					continue
				}
				named, ok := ptr.Elem().(*types.Named)
				if !ok || named.Obj().Pkg() == nil {
					continue
				}
				dep := named.Obj().Pkg()
				if local[dep.Path()] != dep {
					continue
				}
				alias, typeName, found := strings.Cut(strings.TrimPrefix(old.Type, "*"), ".")
				if !found || host.Imports[alias] != dep.Path() || typeName != named.Obj().Name() {
					direct = nil
					break
				}
				direct[named] = alias
				frame.Params[j].Type = old.Type
			}
			if len(direct) == 0 || !sameArraySlots(host.Frame.Params, frame.Params, decl.Type.Params, sig.Params(), info, direct, textArgs[host.Assembly[0]]) {
				continue
			}
			// 结构体内字段也可能引用另一个包。仅补齐声明，不改变已有 GC 槽。
			if !slices.Equal(host.GCPointerSlots, pointerSlots(part.set, sig, sizes)) {
				continue
			}
			if frame.Module = idx.proof(host, imports.used); frame.Module != nil {
				host.Frame = frame
			}
		}
	}
}

// 只补齐同一声明中已有直接指针证据的数组切片，不引入新的导入路径。
// 旧槽和复算槽除未解析的类型名外必须逐项相同，返回区与 GC 槽另行核对。
func sameArraySlots(old, current []goSlot, fields *ast.FieldList, params *types.Tuple, info *types.Info, direct map[*types.Named]string, argsSize *int64) bool {
	invalid := types.Typ[types.Invalid].String()
	for i, slot := range old {
		if slot == current[i] && !strings.HasSuffix(slot.Type, invalid) {
			continue
		}
		// 仅恢复缺失的切片类型时要求 TEXT 明示完整参数区。此分支无结果槽，不向上取整。
		last := current[len(current)-1]
		if argsSize == nil || *argsSize != last.Offset+last.Size {
			return false
		}
		expr := explicitSlotType(fields, i)
		typ := params.At(i).Type()
		depth := 0
		for {
			layer, ok := ast.Unparen(expr).(*ast.ArrayType)
			if !ok {
				break
			}
			slice, ok := typ.(*types.Slice)
			if !ok || layer.Len != nil {
				return false
			}
			expr, typ = layer.Elt, slice.Elem()
			depth++
		}
		prefix := strings.Repeat("[]", depth)
		sel, ok := ast.Unparen(expr).(*ast.SelectorExpr)
		if !ok || depth == 0 || slot.Type != prefix+invalid {
			return false
		}
		alias, ok := ast.Unparen(sel.X).(*ast.Ident)
		named, resolved := typ.(*types.Named)
		if !ok || !resolved || direct[named] != alias.Name || info.Uses[sel.Sel] != named.Obj() {
			return false
		}
		bind, ok := info.Uses[alias].(*types.PkgName)
		if !ok || bind.Imported() != named.Obj().Pkg() {
			return false
		}
		slot.Type = types.TypeString(params.At(i).Type(), nil)
		if slot != current[i] {
			return false
		}
		current[i].Type = prefix + alias.Name + "." + sel.Sel.Name
	}
	return true
}

func (idx *layoutIndex) proof(host *goHost, paths map[string]bool) *layoutProof {
	used := map[string]bool{}
	for path := range paths {
		dir := strings.TrimPrefix(path, idx.module+"/")
		if path == idx.module {
			dir = "."
		}
		used[dir] = true
	}
	if len(used) == 0 || used[filepath.Dir(host.File)] {
		return nil
	}
	return &layoutProof{idx.module, idx.sha, slices.Sorted(maps.Keys(used))}
}

// transferProof 只证明同一模块下的包目录。符号拆分、ABI 与目标唯一性由 CPG 解析。
// 使用原文前缀寻找需要证明的调用者，不从未验证的符号拼接文件系统路径。
func (idx *layoutIndex) transferProof(out *result) *layoutProof {
	if idx == nil || len(idx.assemblyDirs) < 2 || idx.module == "std" || idx.goVersion == "invalid" ||
		(out.Module != "" && out.Module != idx.module) {
		return nil
	}
	prefix := strings.NewReplacer(".", "·", "/", "∕").Replace(idx.module)
	callers := map[string]bool{}
	for i := range out.Functions {
		f := &out.Functions[i]
		if f.inactive || f.Arch != "amd64" {
			continue
		}
		for _, e := range f.Edges {
			if e.TargetKind == "symbol" && (e.Kind == "call" || e.Kind == "jump") &&
				(strings.HasPrefix(e.Target, prefix+"∕") || strings.HasPrefix(e.Target, prefix+"·")) {
				callers[filepath.ToSlash(filepath.Dir(f.File))] = true
				break
			}
		}
	}
	if len(callers) == 0 {
		return nil
	}
	var dirs []string
	hasCaller := false
	for _, dir := range idx.assemblyDirs {
		// collect 已按当前架构、有效 Go 源、唯一包名与最近 go.mod 核验。
		if dir == "." || nestedHeaderDir(idx.root, dir) {
			dirs = append(dirs, dir)
			hasCaller = hasCaller || callers[dir]
		}
	}
	if !hasCaller || len(dirs) < 2 {
		return nil
	}
	slices.Sort(dirs)
	return &layoutProof{idx.module, idx.sha, dirs}
}
