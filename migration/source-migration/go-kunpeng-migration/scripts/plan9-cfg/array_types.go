package main

import (
	"go/ast"
	"go/token"
	"go/types"
)

// 数组长度只接受正整数字面量，或同包唯一、显式由整数字面量初始化的常量。
// 长度的值由 go/types 计算，不再解析数字文本。
func arrayLengthSource(expr ast.Expr, names map[string]*ast.Ident, info *types.Info) bool {
	if id, ok := expr.(*ast.Ident); ok {
		def := names[id.Name]
		if def == nil || def.Obj == nil || info.Uses[id] != info.Defs[def] {
			return false
		}
		if _, ok := info.Uses[id].(*types.Const); !ok {
			return false
		}
		vs, ok := def.Obj.Decl.(*ast.ValueSpec)
		if !ok || len(vs.Names) != 1 || len(vs.Values) != 1 || vs.Type != nil {
			return false
		}
		expr = vs.Values[0]
	}
	lit, ok := expr.(*ast.BasicLit)
	return ok && lit.Kind == token.INT
}

func arrayExports(path, name string, files []parsedGoFile, info *types.Info, sizes types.Sizes) *types.Package {
	names := uniquePackageNames(files)
	pkg := types.NewPackage(path, name)
	for key, id := range names {
		if id == nil || id.Obj == nil || !token.IsExported(key) {
			continue
		}
		spec, ok := id.Obj.Decl.(*ast.TypeSpec)
		if !ok || spec.Assign != token.NoPos || spec.TypeParams != nil {
			continue
		}
		arr, ok := spec.Type.(*ast.ArrayType)
		if !ok || !arrayLengthSource(arr.Len, names, info) {
			continue
		}
		elem, ok := arr.Elt.(*ast.Ident)
		if !ok || info.Uses[elem] != types.Universe.Lookup(elem.Name) {
			continue
		}
		object, ok := info.Uses[elem].(*types.TypeName)
		if !ok {
			continue
		}
		basic, ok := object.Type().(*types.Basic)
		if !ok || basic.Info()&types.IsInteger == 0 {
			continue
		}
		typ, ok := info.Defs[id].(*types.TypeName)
		if !ok || typ.IsAlias() {
			continue
		}
		array, ok := typ.Type().Underlying().(*types.Array)
		if !ok || array.Len() <= 0 || !types.Identical(array.Elem(), basic) || sizes.Sizeof(array) <= 0 {
			continue
		}
		// 未命名的整型数组不含包级引用。只复用其布局，类型身份归属于真实导入路径。
		def := types.NewTypeName(token.NoPos, pkg, key, nil)
		types.NewNamed(def, array, nil)
		pkg.Scope().Insert(def)
	}
	if pkg.Scope().Len() == 0 {
		return nil
	}
	pkg.MarkComplete()
	return pkg
}
