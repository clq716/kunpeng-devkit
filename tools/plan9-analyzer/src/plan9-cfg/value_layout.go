package main

import (
	"go/ast"
	"go/token"
	"go/types"
	"slices"
	"strings"
)

// 按值类型在首次解析时可能截断整个参数或结果列表，不能从存留的前缀发现它。
func (idx *layoutIndex) hasValue(h *goHost, id *ast.Ident) bool {
	if id == nil || id.Obj == nil || h.Role != "declaration" {
		return false
	}
	decl, ok := id.Obj.Decl.(*ast.FuncDecl)
	if !ok || decl.Body != nil || decl.Recv != nil || decl.Type.TypeParams != nil {
		return false
	}
	for _, list := range []*ast.FieldList{decl.Type.Params, decl.Type.Results} {
		if list == nil {
			continue
		}
		for _, f := range list.List {
			if sel, ok := ast.Unparen(f.Type).(*ast.SelectorExpr); ok {
				if name, ok := sel.X.(*ast.Ident); ok {
					path := h.Imports[name.Name]
					if path == idx.module || strings.HasPrefix(path, idx.module+"/") {
						return true
					}
				}
			}
		}
	}
	return false
}

// 包内检查允许无关声明含不可用的外部依赖。逐项核对实际使用的类型声明，
// 不接受类型检查器从残缺结构中恢复的部分字段，也不跟随跨包指针。
type valueSource struct {
	names   map[string]*ast.Ident
	info    *types.Info
	checked map[*types.Named]bool
	owner   bool
}

func (src valueSource) named(t *types.Named) bool {
	if valid, seen := src.checked[t]; seen {
		return valid
	}
	src.checked[t] = false
	id := src.names[t.Obj().Name()]
	if id == nil || id.Obj == nil || src.info.Defs[id] != t.Obj() || t.TypeArgs().Len() != 0 {
		return false
	}
	spec, ok := id.Obj.Decl.(*ast.TypeSpec)
	if !ok || spec.Assign.IsValid() || spec.TypeParams != nil {
		return false
	}
	valid := src.matches(spec.Type, t.Underlying())
	src.checked[t] = valid
	return valid
}

func (src valueSource) matches(expr ast.Expr, t types.Type) bool {
	switch e := ast.Unparen(expr).(type) {
	case *ast.Ident:
		obj, ok := src.info.Uses[e].(*types.TypeName)
		if !ok || obj.Type() != t {
			return false
		}
		if named, ok := t.(*types.Named); ok {
			return src.named(named)
		}
		basic, ok := t.(*types.Basic)
		return ok && obj == types.Universe.Lookup(e.Name) && basic.Info()&(types.IsInteger|types.IsBoolean) != 0
	case *ast.SelectorExpr:
		return src.info.Uses[e.Sel] == types.Unsafe.Scope().Lookup("Pointer") && t == types.Typ[types.UnsafePointer]
	case *ast.StructType:
		st, ok := t.(*types.Struct)
		if !ok || st.NumFields() == 0 || st.NumFields() != e.Fields.NumFields() {
			return false
		}
		i := 0
		for _, field := range e.Fields.List {
			for j := 0; j < max(1, len(field.Names)); j++ {
				member := st.Field(i)
				if member.Embedded() != (len(field.Names) == 0) ||
					!member.Embedded() && src.info.Defs[field.Names[j]] != member ||
					!src.matches(field.Type, member.Type()) {
					return false
				}
				i++
			}
		}
		return true
	case *ast.StarExpr:
		// 仅宿主自身的指针供 pointerSlots 展开，位置始终属于宿主的 FileSet。
		ptr, ok := t.(*types.Pointer)
		return src.owner && ok && src.matches(e.X, ptr.Elem())
	case *ast.ArrayType:
		// 只核实宿主原有的切片和整型数组，不把未解析元素当作已知布局。
		if !src.owner {
			return false
		}
		if e.Len == nil {
			slice, ok := t.(*types.Slice)
			return ok && src.matches(e.Elt, slice.Elem())
		}
		arr, ok := t.(*types.Array)
		if !ok || arr.Len() <= 0 || !arrayLengthSource(e.Len, src.names, src.info) {
			return false
		}
		basic, ok := arr.Elem().(*types.Basic)
		return ok && basic.Info()&types.IsInteger != 0 && src.matches(e.Elt, basic)
	}
	return false
}

func valueExports(path, name string, names map[string]*ast.Ident, info *types.Info, sizes types.Sizes) *types.Package {
	src := valueSource{names, info, map[*types.Named]bool{}, false}
	pkg := types.NewPackage(path, name)
	for key, id := range names {
		if id == nil || !token.IsExported(key) {
			continue
		}
		obj, ok := info.Defs[id].(*types.TypeName)
		if !ok || obj.IsAlias() {
			continue
		}
		named, ok := obj.Type().(*types.Named)
		if !ok || !src.named(named) || sizes.Sizeof(named) <= 0 {
			continue
		}
		def := types.NewTypeName(token.NoPos, pkg, key, nil)
		types.NewNamed(def, named.Underlying(), nil)
		pkg.Scope().Insert(def)
	}
	if pkg.Scope().Len() == 0 {
		return nil
	}
	pkg.MarkComplete()
	return pkg
}

func (idx *layoutIndex) completeValue(host *goHost, decl *ast.FuncDecl, set *token.FileSet, names map[string]*ast.Ident, sizes types.Sizes, info *types.Info, imports localLayoutImporter) {
	fn, ok := info.Defs[decl.Name].(*types.Func)
	if !ok {
		return
	}
	sig, ok := fn.Type().(*types.Signature)
	if !ok || sig.Variadic() {
		return
	}
	src := valueSource{names, info, map[*types.Named]bool{}, true}
	paths := map[string]bool{}
	frame := frameLayout(sig, sizes, decl.Type, set)
	if !frame.Complete {
		return
	}
	for _, group := range []struct {
		fields        *ast.FieldList
		types         *types.Tuple
		slots, prefix []goSlot
	}{
		{decl.Type.Params, sig.Params(), frame.Params, host.Frame.Params},
		{decl.Type.Results, sig.Results(), frame.Results, host.Frame.Results},
	} {
		if len(group.slots) != group.fields.NumFields() || len(group.slots) < len(group.prefix) {
			return
		}
		for i := range group.slots {
			expr := ast.Unparen(explicitSlotType(group.fields, i))
			typ := group.types.At(i).Type()
			slot := &group.slots[i]
			sel, imported := expr.(*ast.SelectorExpr)
			if !imported || typ == types.Typ[types.UnsafePointer] {
				if !src.matches(expr, typ) {
					return
				}
				// 不允许由打印出的包名和同名导入别名误推类型身份。
				alias, _, qualified := strings.Cut(strings.TrimPrefix(slot.Type, "*"), ".")
				if qualified && host.Imports[alias] != "" && host.Imports[alias] != "unsafe" {
					return
				}
				continue
			}
			alias, ok := sel.X.(*ast.Ident)
			named, isNamed := typ.(*types.Named)
			// 本地具名类型的打印形式也可能是 pkg.Type，无法由槽位文本区分时保留缺口。
			if !ok || alias.Name == host.Package || !isNamed || info.Uses[sel.Sel] != named.Obj() {
				return
			}
			path := host.Imports[alias.Name]
			dep := imports.libraries[path]
			bind, ok := info.Uses[alias].(*types.PkgName)
			if !ok || dep == nil || bind.Imported() != dep || named.Obj().Pkg() != dep || !imports.used[path] {
				return
			}
			paths[path] = true
			slot.Type = alias.Name + "." + sel.Sel.Name
		}
		if !slices.Equal(group.prefix, group.slots[:len(group.prefix)]) {
			return
		}
	}
	frame.Module = idx.proof(host, paths)
	if frame.Module == nil {
		return
	}
	slots := pointerSlots(set, sig, sizes)
	old := host.GCPointerSlots
	if len(slots) < len(old) || !slices.Equal(old, slots[:len(old)]) {
		return
	}
	// 值参数的地址相对 FP，不能与指针形参所指对象内的 GC 槽共用坐标。
	for i, slot := range frame.Params {
		param := sig.Params().At(i)
		switch t := param.Type().Underlying().(type) {
		case *types.Slice:
			if integerWord(t.Elem(), sizes) {
				frame.IntegerSlices = append(frame.IntegerSlices, slot.Offset)
			}
			continue
		case *types.Struct:
		default:
			if integerWord(t, sizes) {
				frame.IntegerWords = append(frame.IntegerWords, slot.Offset)
			}
			continue
		}
		start, integers := len(frame.ValuePointers), len(frame.IntegerWords)
		if !visitFrameWords(param.Type(), param.Pos(), sizes, func(_ token.Pos, field string, rel int64) {
			frame.ValuePointers = append(frame.ValuePointers, valuePointerSlot{
				Param: slot.Name, ParamFPOffset: slot.Offset, Field: field, FPOffset: slot.Offset + rel,
			})
		}, func(rel int64) {
			frame.IntegerWords = append(frame.IntegerWords, slot.Offset+rel)
		}) {
			frame.ValuePointers = frame.ValuePointers[:start]
			frame.IntegerWords = frame.IntegerWords[:integers]
		}
	}
	if len(frame.ValuePointers) == 0 {
		frame.IntegerWords, frame.IntegerSlices = nil, nil
	}
	host.Frame, host.GCPointerSlots = frame, slots
}
