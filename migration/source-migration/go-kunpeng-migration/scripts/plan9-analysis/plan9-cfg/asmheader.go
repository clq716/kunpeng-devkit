package main

import (
	"fmt"
	"go/ast"
	"go/constant"
	"go/token"
	"go/types"
	"maps"
	"path/filepath"
	"slices"
	"strconv"
	"strings"
)

// generatedHeader 只包含本包在目标构建下可静态求值的宏。无法证明的名字不能传给汇编解析器当作符号。
type generatedHeader struct {
	err     error
	text    string
	types   map[string]bool
	blocked map[string]bool
}

func (h *generatedHeader) unresolved(name string) bool {
	if h.blocked[name] || strings.HasPrefix(name, "const_") || strings.HasSuffix(name, "__size") {
		return true
	}
	for i, r := range name {
		if r == '_' && h.types[name[:i]] {
			return true
		}
	}
	return false
}

// 按单个声明建立类型错误的传递依赖。同一括号内的其他独立声明仍可用。
func checkedDecls(files []*ast.File, info *types.Info, errors []token.Pos) (map[types.Object]bool, map[types.Object][]*types.Var) {
	owners := map[types.Object]ast.Spec{}
	bad := map[ast.Spec]bool{}
	users := map[ast.Spec][]ast.Spec{}
	var specs []ast.Spec
	for _, file := range files {
		for _, d := range file.Decls {
			decl, ok := d.(*ast.GenDecl)
			if !ok {
				continue
			}
			for i, spec := range decl.Specs {
				specs = append(specs, spec)
				if obj := info.Implicits[spec]; obj != nil {
					owners[obj] = spec
				}
				// 省略表达式的 const 依赖上一条，包括 iota 的连续定义。
				if v, ok := spec.(*ast.ValueSpec); ok && decl.Tok == token.CONST && len(v.Values) == 0 && i > 0 {
					prev := decl.Specs[i-1]
					users[prev] = append(users[prev], spec)
				}
				ast.Inspect(spec, func(n ast.Node) bool {
					if id, ok := n.(*ast.Ident); ok && info.Defs[id] != nil {
						owners[info.Defs[id]] = spec
					}
					return true
				})
			}
		}
	}
	slices.Sort(errors)
	hasError := func(n ast.Node) bool {
		i, _ := slices.BinarySearch(errors, n.Pos())
		return i < len(errors) && errors[i] <= n.End()
	}
	var todo []ast.Spec
	for _, spec := range specs {
		imp, imported := spec.(*ast.ImportSpec)
		if hasError(spec) || imported && imp.Path.Value != "\"unsafe\"" {
			todo = append(todo, spec)
		}
		ast.Inspect(spec, func(n ast.Node) bool {
			if id, ok := n.(*ast.Ident); ok {
				if dep := owners[info.Uses[id]]; dep != nil && dep != spec {
					users[dep] = append(users[dep], spec)
				}
			}
			return true
		})
	}
	for len(todo) > 0 {
		d := todo[0]
		todo = todo[1:]
		if !bad[d] {
			bad[d] = true
			todo = append(todo, users[d]...)
		}
	}
	valid := map[types.Object]bool{}
	for obj, spec := range owners {
		valid[obj] = !bad[spec]
	}
	// 后续字段的未知类型不影响之前字段。只保留连续可定大小和对齐的字段，不能推断总大小。
	prefix := map[types.Object][]*types.Var{}
	for spec := range bad {
		t, ok := spec.(*ast.TypeSpec)
		if !ok || hasError(t.Name) {
			continue
		}
		st, ok := t.Type.(*ast.StructType)
		if !ok {
			continue
		}
		obj := info.Defs[t.Name]
		if obj == nil {
			continue
		}
		typed, ok := obj.Type().Underlying().(*types.Struct)
		if !ok {
			continue
		}
	fields:
		for _, f := range st.Fields.List {
			trusted := !hasError(f)
			ast.Inspect(f.Type, func(n ast.Node) bool {
				if id, ok := n.(*ast.Ident); ok && bad[owners[info.Uses[id]]] {
					trusted = false
				}
				return trusted
			})
			// 引用槽的长度与对齐不依赖元素布局。只使用显式写出的外层类型，
			// 由目标 types.Sizes 计算偏移，不据此推断被引用类型或结构总长。
			_, pointer := ast.Unparen(f.Type).(*ast.StarExpr)
			for j := 0; j < max(1, len(f.Names)) && len(prefix[obj]) < typed.NumFields(); j++ {
				member := typed.Field(len(prefix[obj]))
				if member.Pos() < f.Pos() || member.Pos() > f.End() {
					break fields
				}
				if !trusted && !pointer {
					switch member.Type().(type) {
					case *types.Slice, *types.Map, *types.Chan, *types.Signature:
						// 已由 go/types 保留外层类型，不能把别名或未知的按值字段当引用槽。
					default:
						break fields
					}
				}
				if pointer {
					// Go 在未解析 *pkg.T 时可能连指针类型也标为 invalid。只替换 Offsetsof 的占位槽。
					member = types.NewField(member.Pos(), member.Pkg(), member.Name(), types.Typ[types.Uintptr], false)
				}
				prefix[obj] = append(prefix[obj], member)
			}
		}
	}
	return valid, prefix
}

func (p *preprocessor) asmHeader() (header *generatedHeader, err error) {
	k := hostScope{filepath.Join(p.root, filepath.Dir(p.entry)), p.arch}
	if h := p.out.generated[k]; h != nil {
		return h, h.err
	}
	defer func() {
		if err != nil {
			p.out.generated[k] = &generatedHeader{err: err}
		}
	}()
	var gap error
	hosts := hostFacts{Files: p.out.Hosts.Files}
	source := parsePackageFiles(p.root, k, p.out, nil, &hosts, func(file string, err error) {
		if gap == nil {
			gap = fmt.Errorf("%s: %w", file, err)
		}
	})
	if gap != nil {
		return nil, gap
	}
	if len(source.files) == 0 {
		return nil, fmt.Errorf("missing generated go_asm.h and active Go package sources")
	}
	pkg := source.files[0].ast.Name.Name
	var files []*ast.File
	for _, f := range source.files {
		if f.ast.Name.Name != pkg {
			return nil, fmt.Errorf("multiple active packages for go_asm.h")
		}
		for _, imp := range f.ast.Imports {
			if imp.Path.Value == "\"C\"" {
				return nil, fmt.Errorf("go_asm.h requires generated cgo declarations")
			}
		}
		files = append(files, f.ast)
	}
	sizes := types.SizesFor("gc", k.arch)
	info := &types.Info{Implicits: map[ast.Node]types.Object{}, Defs: map[*ast.Ident]types.Object{}, Uses: map[*ast.Ident]types.Object{}}
	var positions []token.Pos
	cfg := types.Config{IgnoreFuncBodies: true, Sizes: sizes, Importer: localLayoutImporter{}, Error: func(err error) {
		if e, ok := err.(types.Error); ok {
			positions = append(positions, e.Pos)
		}
	}}
	checked, _ := cfg.Check(pkg, source.set, files, info)
	valid, prefix := checkedDecls(files, info, positions)
	h := &generatedHeader{types: map[string]bool{}, blocked: map[string]bool{}}
	defs := map[string]string{}
	define := func(name, value string) {
		if _, exists := defs[name]; exists {
			h.blocked[name] = true
		}
		defs[name] = value
	}
	for _, name := range checked.Scope().Names() {
		obj := checked.Scope().Lookup(name)
		switch x := obj.(type) {
		case *types.Const:
			if valid[x] && x.Val().Kind() == constant.Int {
				if _, signed := constant.Int64Val(x.Val()); signed || constant.BitLen(x.Val()) <= 64 && constant.Sign(x.Val()) >= 0 {
					define("const_"+name, x.Val().ExactString())
				}
			}
		case *types.TypeName:
			h.types[name] = true
			typ, ok := x.Type().(*types.Named)
			if !ok || x.IsAlias() || typ.TypeParams().Len() != 0 {
				continue
			}
			st, ok := typ.Underlying().(*types.Struct)
			if !ok {
				continue
			}
			var fields []*types.Var
			if valid[x] {
				fields = knownPrefix(st.NumFields(), st.Field, sizes)
			} else if candidates := prefix[x]; len(candidates) > 0 {
				fields = knownPrefix(len(candidates), func(i int) *types.Var { return candidates[i] }, sizes)
			}
			if valid[x] && len(fields) == st.NumFields() {
				if size := sizes.Sizeof(st); size >= 0 {
					define(name+"__size", strconv.FormatInt(size, 10))
				}
			}
			offsets := sizes.Offsetsof(fields)
			for i, f := range fields {
				if f.Name() != "_" && offsets[i] >= 0 {
					define(name+"_"+f.Name(), strconv.FormatInt(offsets[i], 10))
				}
			}
		}
	}
	p.out.headerSources.offsets(p.out, source, files, define)
	var text strings.Builder
	for _, name := range slices.Sorted(maps.Keys(defs)) {
		if !h.blocked[name] {
			fmt.Fprintf(&text, "#define %s %s\n", name, defs[name])
		}
	}
	h.text = text.String()
	p.out.generated[k] = h
	return h, nil
}
