package main

import (
	"go/ast"
	"go/token"
	"go/types"
	"sync"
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

// arrayParam 记录指针形参指向的同包定长无符号整型数组布局，供核对汇编访问的完整对象长度。
type arrayParam struct {
	Name    string `json:"name"`
	Element string `json:"element"`
	Length  int64  `json:"length"`
	Bytes   int64  `json:"bytes"`
}

// wordLayout 记录双端核实的具名无符号 64 位整型布局，两端须是同包唯一声明的 type T uint 或 type T uint64。
type wordLayout struct {
	Name       string `json:"name"`
	Underlying string `json:"underlying"`
	Bytes      int64  `json:"bytes"`
	Align      int64  `json:"align"`
}

// 导出和同包指针共享数组声明检查。返回原始元素名以区分 byte 与 uint8。
func arrayTypeSource(id *ast.Ident, names map[string]*ast.Ident, info *types.Info, sizes types.Sizes) (*types.Array, string) {
	if id == nil || id.Obj == nil {
		return nil, ""
	}
	spec, ok := id.Obj.Decl.(*ast.TypeSpec)
	if !ok || spec.Assign != token.NoPos || spec.TypeParams != nil {
		return nil, ""
	}
	arr, ok := spec.Type.(*ast.ArrayType)
	if !ok || !arrayLengthSource(arr.Len, names, info) {
		return nil, ""
	}
	elem, ok := arr.Elt.(*ast.Ident)
	if !ok || info.Uses[elem] != types.Universe.Lookup(elem.Name) {
		return nil, ""
	}
	object, ok := info.Uses[elem].(*types.TypeName)
	if !ok {
		return nil, ""
	}
	basic, ok := object.Type().(*types.Basic)
	if !ok || basic.Info()&types.IsInteger == 0 {
		return nil, ""
	}
	typ, ok := info.Defs[id].(*types.TypeName)
	if !ok || typ.IsAlias() {
		return nil, ""
	}
	array, ok := typ.Type().Underlying().(*types.Array)
	if !ok || array.Len() <= 0 || !types.Identical(array.Elem(), basic) || sizes.Sizeof(array) <= 0 {
		return nil, ""
	}
	return array, elem.Name
}

func arrayExports(path, name string, files []parsedGoFile, info *types.Info, sizes types.Sizes) *types.Package {
	names := uniquePackageNames(files)
	pkg := types.NewPackage(path, name)
	for key, id := range names {
		if !token.IsExported(key) {
			continue
		}
		array, _ := arrayTypeSource(id, names, info, sizes)
		if array == nil {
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

func arrayShape(id *ast.Ident, names map[string]*ast.Ident, info *types.Info, sizes types.Sizes) *arrayParam {
	array, elem := arrayTypeSource(id, names, info, sizes)
	if array == nil {
		return nil
	}
	switch elem {
	case "uint8", "uint16", "uint32", "uint64":
		return &arrayParam{Name: id.Name, Element: elem, Length: array.Len(), Bytes: sizes.Sizeof(array)}
	}
	return nil
}

// 类型布局事实只取自无条件生效、不依赖 cgo 的文件：生成文件的生效标签可能比当前提取宽。
func fixedSourceFile(pos token.Pos, files []parsedGoFile) bool {
	for _, file := range files {
		tree := file.ast
		if pos < tree.Pos() || pos > tree.End() {
			continue
		}
		_, _, constraint := headerConstraints(tree)
		if constraint != "" {
			return false
		}
		for _, imp := range tree.Imports {
			if imp.Path.Value == "\"C\"" || imp.Name != nil && imp.Name.Name == "." {
				return false
			}
		}
		return true
	}
	return false
}

// 生成文件的生效标签可能比当前提取宽。长度及类型声明均不得依赖显式标签或 cgo。
func fixedArraySource(id *ast.Ident, names map[string]*ast.Ident, files []parsedGoFile) bool {
	if !fixedSourceFile(id.Pos(), files) {
		return false
	}
	// 只在 arrayShape 确认了原始数组声明和长度来源后调用。
	length := id.Obj.Decl.(*ast.TypeSpec).Type.(*ast.ArrayType).Len
	if ref, ok := length.(*ast.Ident); ok {
		def := names[ref.Name]
		return def != nil && fixedSourceFile(def.Pos(), files)
	}
	return true
}

// packageTypeFacts 汇集目标端按实际生效文件核对出的数组与整字布局，按声明名索引。
type packageTypeFacts struct {
	arrays map[string]*arrayParam
	words  map[string]*wordLayout
}

// 有候选时才按目标构建的实际生效文件核对数组与整字定义。复用包级预算，并比对原图已记录的源码摘要。
func targetTypeFacts(src packageSource, dir, pkg string) *packageTypeFacts {
	var failed bool
	other := parsePackageFiles(dir, hostScope{dir, "arm64"}, &result{Build: src.options}, nil, &hostFacts{Files: map[string]string{}}, func(string, error) { failed = true })
	if failed || other.arrayLayoutUncertain || len(other.files) == 0 || len(other.pkg.Sources) != len(src.pkg.Sources) {
		return nil
	}
	for name, file := range other.pkg.Sources {
		before, ok := src.pkg.Sources[name]
		if !ok || before.SHA256 == "" || file.Role == roleMain && file.SHA256 != before.SHA256 {
			return nil
		}
	}
	for _, f := range other.files {
		if f.ast.Name.Name != pkg {
			return nil
		}
	}
	sizes := types.SizesFor("gc", "arm64")
	info := checkHostFiles(pkg, other.set, sizes, other.files, false)
	names := uniquePackageNames(other.files)
	facts := &packageTypeFacts{arrays: map[string]*arrayParam{}, words: map[string]*wordLayout{}}
	for name, id := range names {
		if shape := arrayShape(id, names, info, sizes); shape != nil && fixedArraySource(id, names, other.files) {
			facts.arrays[name] = shape
		}
		if word := wordTypeSource(id, names, info, sizes); word != nil && fixedSourceFile(id.Pos(), other.files) {
			facts.words[name] = word
		}
	}
	return facts
}

// wordTypeSource 核对同包唯一声明的 type T uint 或 type T uint64：非别名、非泛型、底层是显式内建
// 无符号整型且宽 8 字节对齐 8。遮蔽内建名、声明链、指针与别包引用都不产生布局。
func wordTypeSource(id *ast.Ident, names map[string]*ast.Ident, info *types.Info, sizes types.Sizes) *wordLayout {
	if id == nil || id.Obj == nil || types.Universe.Lookup(id.Name) != nil {
		return nil
	}
	spec, ok := id.Obj.Decl.(*ast.TypeSpec)
	if !ok || spec.Assign != token.NoPos || spec.TypeParams != nil {
		return nil
	}
	base, ok := spec.Type.(*ast.Ident)
	if !ok || base.Name != "uint" && base.Name != "uint64" {
		return nil
	}
	if info.Uses[base] != types.Universe.Lookup(base.Name) {
		return nil
	}
	object, ok := info.Uses[base].(*types.TypeName)
	if !ok {
		return nil
	}
	basic, ok := object.Type().(*types.Basic)
	if !ok || basic.Info()&(types.IsInteger|types.IsUnsigned) != types.IsInteger|types.IsUnsigned {
		return nil
	}
	typ, ok := info.Defs[id].(*types.TypeName)
	if !ok || typ.IsAlias() {
		return nil
	}
	under, ok := typ.Type().Underlying().(*types.Basic)
	if !ok || !types.Identical(under, basic) {
		return nil
	}
	if sizes.Sizeof(typ.Type()) != 8 || sizes.Alignof(typ.Type()) != 8 {
		return nil
	}
	return &wordLayout{Name: id.Name, Underlying: base.Name, Bytes: 8, Align: 8}
}

// slotNamedType 接受槽位类型的裸命名类型或元素为命名类型的切片；指针与数组走既有数组证据。
func slotNamedType(t types.Type) *types.Named {
	switch t := t.(type) {
	case *types.Named:
		return t
	case *types.Slice:
		named, _ := t.Elem().(*types.Named)
		return named
	}
	return nil
}

// wordSlotShape 从形参或结果的 T / []T 中取出本端核实的整字布局；类型层、AST 标识与唯一包级声明
// 三者一致才算真实候选，之后才允许触发目标端解析。
func wordSlotShape(v *types.Var, fields *ast.FieldList, index int, host *ast.FuncDecl, names map[string]*ast.Ident, info *types.Info, sizes types.Sizes, files []parsedGoFile) *wordLayout {
	if v == nil || v.Name() == "_" {
		return nil
	}
	named := slotNamedType(v.Type())
	if named == nil {
		return nil
	}
	basic, ok := named.Underlying().(*types.Basic)
	if !ok || basic.Info()&(types.IsInteger|types.IsUnsigned) != types.IsInteger|types.IsUnsigned ||
		sizes.Sizeof(named) != 8 || sizes.Alignof(named) != 8 {
		return nil
	}
	if names[host.Name.Name] != host.Name {
		return nil
	}
	switch expr := ast.Unparen(explicitSlotType(fields, index)).(type) {
	case *ast.Ident:
		return wordIdentLayout(expr, named, names, info, sizes, files)
	case *ast.ArrayType:
		if expr.Len != nil {
			return nil
		}
		elem, ok := ast.Unparen(expr.Elt).(*ast.Ident)
		if !ok {
			return nil
		}
		return wordIdentLayout(elem, named, names, info, sizes, files)
	}
	return nil
}

// wordIdentLayout 校验槽位类型标识符解析到唯一包级声明，再取该声明的整字布局并要求声明文件无条件生效。
func wordIdentLayout(id *ast.Ident, named *types.Named, names map[string]*ast.Ident, info *types.Info, sizes types.Sizes, files []parsedGoFile) *wordLayout {
	def := names[id.Name]
	if def == nil || named.Obj() != info.Uses[id] || info.Uses[id] != info.Defs[def] {
		return nil
	}
	layout := wordTypeSource(def, names, info, sizes)
	if layout == nil || !fixedSourceFile(def.Pos(), files) {
		return nil
	}
	return layout
}

// attachTypeLayouts 把双端核实的数组与整字布局挂到帧槽位：数组只补充 amd64 上指向定长无符号整型
// 数组的指针形参，整字补充按值传入 T 或 []T 的形参和结果。amd64 仅记录目标端确认的布局。
func attachTypeLayouts(items []goHost, files []parsedGoFile, info *types.Info, names map[string]*ast.Ident, src packageSource, dir, pkg, arch string) {
	if src.arrayLayoutUncertain {
		return
	}
	target := sync.OnceValue(func() *packageTypeFacts { return targetTypeFacts(src, dir, pkg) })
	sizes := types.SizesFor("gc", arch)
	for i := range items {
		host := &items[i]
		f := host.node
		if f == nil || host.Frame == nil || !host.Frame.Complete || len(host.Assembly) != 1 ||
			f.Body != nil || f.Recv != nil || f.Type.TypeParams != nil || f.Type.Params == nil {
			continue
		}
		fn, ok := info.Defs[f.Name].(*types.Func)
		if !ok {
			continue
		}
		sig := fn.Type().(*types.Signature)
		for j := range host.Frame.Params {
			v := sig.Params().At(j)
			ptr, ok := v.Type().(*types.Pointer)
			if !ok || v.Name() == "" || v.Name() == "_" {
				continue
			}
			named, ok := ptr.Elem().(*types.Named)
			if !ok {
				continue
			}
			if _, ok := named.Underlying().(*types.Array); !ok {
				continue
			}
			star, ok := ast.Unparen(explicitSlotType(f.Type.Params, j)).(*ast.StarExpr)
			if !ok {
				continue
			}
			id, ok := star.X.(*ast.Ident)
			if !ok {
				continue
			}
			if names == nil {
				names = uniquePackageNames(files)
			}
			if names[f.Name.Name] != f.Name || named.Obj() != info.Uses[id] || info.Uses[id] != info.Defs[names[id.Name]] {
				continue
			}
			shape := arrayShape(names[id.Name], names, info, sizes)
			if shape == nil || !fixedArraySource(names[id.Name], names, files) {
				continue
			}
			if arch == "amd64" {
				facts := target()
				if facts == nil {
					return
				}
				if other := facts.arrays[id.Name]; other == nil || *other != *shape {
					continue
				}
			}
			host.Frame.Params[j].Array = shape
		}
		if names == nil {
			names = uniquePackageNames(files)
		}
		attach := func(slots []goSlot, tuple *types.Tuple, fields *ast.FieldList) {
			for j := range slots {
				word := wordSlotShape(tuple.At(j), fields, j, f, names, info, sizes, files)
				if word == nil {
					continue
				}
				if arch == "arm64" {
					slots[j].Word = word
				} else if facts := target(); arch == "amd64" && facts != nil {
					if other := facts.words[word.Name]; other != nil && *other == *word {
						slots[j].Word = word
					}
				}
			}
		}
		attach(host.Frame.Params, sig.Params(), f.Type.Params)
		attach(host.Frame.Results, sig.Results(), f.Type.Results)
	}
}
