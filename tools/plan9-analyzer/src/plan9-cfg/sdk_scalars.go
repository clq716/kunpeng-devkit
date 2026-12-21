package main

import (
	"crypto/sha256"
	"fmt"
	"go/ast"
	"go/parser"
	"go/token"
	"go/types"
	"maps"
	"os"
	"path/filepath"
	"runtime"
	"slices"
	"strings"
)

// 受限候选只来自架构资产登记：标准库包路径、导出类型名与声明写的底层类型名。
// 资产只给资格，补帧结论必须以实际生效 SDK 的源码核验为准；prepare 生成的
// headers.go 在 init 中填充，候选名与包名不写在代码里。
type stdScalarCandidate struct {
	Name       string
	Underlying string
}

var stdScalarCandidates = map[string][]stdScalarCandidate{}

// builtinGOROOT 由 prepare 写入构建工具链的 GOROOT：-trimpath 构建抹掉运行时默认值。绝对路径只用于定位，不进入输出证据。
var builtinGOROOT string

// stdSlotProof 是一个结果槽的逐槽证明：槽名、声明文本、导入别名、预声明底层类型与 SDK 内定义位置。
type stdSlotProof struct {
	Index      int    `json:"index"`
	Slot       string `json:"slot"`
	Type       string `json:"type"`
	Alias      string `json:"alias"`
	Underlying string `json:"underlying"`
	File       string `json:"file"`
	Line       int    `json:"line"`
}

// stdPackageProof 记录一个命中的标准库包：全部非测试 Go 文件的相对路径与摘要，及本帧经该包补齐的逐槽证明。
type stdPackageProof struct {
	Package string            `json:"package"`
	Files   map[string]string `json:"files"`
	Types   []stdSlotProof    `json:"types"`
}

// stdFrameProof 是补帧依赖的构建 SDK 证据：严格同版本的工具链与全部生效构建条件，不含绝对路径。
type stdFrameProof struct {
	GoVersion string            `json:"go_version"`
	Build     buildOptions      `json:"build"`
	Packages  []stdPackageProof `json:"packages"`
}

// verifiedStdPackage 按包缓存核验结果：lib 只含已证类型，files 是源码集合摘要，defs 是定义证据。
type verifiedStdPackage struct {
	lib   *types.Package
	files map[string]string
	defs  map[string]stdSlotProof
}

// stdScalarIndex 只缓存本批次实际用到的 SDK 包。nil 条目表示无法核实，不重复读取。
type stdScalarIndex struct {
	options  buildOptions
	verified map[string]*verifiedStdPackage
}

func newStdScalarIndex(out *result) *stdScalarIndex {
	if len(stdScalarCandidates) == 0 || out.Build.Cgo || out.Build.GoVersion != runtime.Version() || !filepath.IsAbs(builtinGOROOT) {
		return nil
	}
	options := out.Build
	// 与重放端相同，标签次序及逗号、空格分隔方式不改变证明。
	tags := options.context("amd64").BuildTags
	slices.Sort(tags)
	options.Tags = strings.Join(tags, ",")
	return &stdScalarIndex{options, map[string]*verifiedStdPackage{}}
}

// 核验候选包中唯一、直接且未被遮蔽的预声明标量。与宿主共用选源、类型检查和包级唯一性判断。
func (idx *stdScalarIndex) verifyPackage(pkg string) *verifiedStdPackage {
	parts := strings.Split(pkg, "/")
	if parts[0] == "cmd" || slices.Contains(parts, "vendor") || slices.Contains(parts, "testdata") {
		return nil
	}
	for sub := filepath.Join("src", pkg); ; sub = filepath.Dir(sub) {
		if info, err := os.Lstat(filepath.Join(builtinGOROOT, sub)); err != nil || !info.IsDir() {
			return nil
		}
		if sub == "." {
			break
		}
	}
	dir := filepath.Join(builtinGOROOT, "src", pkg)
	entries, err := os.ReadDir(dir)
	if err != nil {
		return nil
	}
	ctx := idx.options.context("amd64")
	set := token.NewFileSet()
	var files []parsedGoFile
	digests := map[string]string{}
	for _, entry := range entries {
		if !goSource(entry) {
			continue
		}
		path := filepath.Join(dir, entry.Name())
		data, err := readSelected(path)
		if err != nil {
			return nil
		}
		// 构建条件、摘要及声明均读取同一份字节。未生效文件也参与重放核对。
		name := "src/" + pkg + "/" + entry.Name()
		digests[name] = fmt.Sprintf("%x", sha256.Sum256(data))
		active, err := idx.options.matchAssemblyIn(ctx, path, data)
		if err != nil {
			return nil
		}
		if !active {
			continue
		}
		tree, err := parser.ParseFile(set, name, data, 0)
		if err != nil {
			return nil
		}
		if !importsC(tree) {
			if tree.Name.Name == "main" || len(files) > 0 && tree.Name.Name != files[0].ast.Name.Name {
				return nil
			}
			files = append(files, parsedGoFile{name, tree})
		}
	}
	if len(files) == 0 {
		return nil
	}
	names := uniquePackageNames(files)
	info := checkHostFiles(pkg, set, types.SizesFor("gc", "amd64"), files, false)
	lib := types.NewPackage(pkg, files[0].ast.Name.Name)
	defs := map[string]stdSlotProof{}
	for _, cand := range stdScalarCandidates[pkg] {
		id := names[cand.Name]
		if id == nil || id.Obj == nil {
			return nil
		}
		ts, ok := id.Obj.Decl.(*ast.TypeSpec)
		if !ok || ts.Assign.IsValid() || ts.TypeParams != nil {
			return nil
		}
		expr, direct := ast.Unparen(ts.Type).(*ast.Ident)
		universe, _ := types.Universe.Lookup(cand.Underlying).(*types.TypeName)
		tn, ok := info.Defs[id].(*types.TypeName)
		if !direct || universe == nil || info.Uses[expr] != universe || !ok || tn.IsAlias() {
			return nil
		}
		basic, ok := tn.Type().Underlying().(*types.Basic)
		if !ok || !types.Identical(basic, universe.Type()) {
			return nil
		}
		// 独立导入包中只发布已核实的类型，不带出 SDK 的其他局部声明。
		def := types.NewTypeName(token.NoPos, lib, cand.Name, nil)
		types.NewNamed(def, basic, nil)
		lib.Scope().Insert(def)
		pos := set.PositionFor(ts.Pos(), false)
		defs[cand.Name] = stdSlotProof{Underlying: cand.Underlying, File: pos.Filename, Line: pos.Line}
	}
	lib.MarkComplete()
	return &verifiedStdPackage{lib, digests, defs}
}

// 仅对含直接候选结果的声明启动 SDK 核验，同一个宿主包最多重算一次声明类型。
func (idx *stdScalarIndex) complete(source packageSource, pkg string, sizes types.Sizes, hosts []goHost) {
	for _, file := range source.pkg.Sources {
		if file.SHA256 == "" {
			return
		}
	}
	var names map[string]*ast.Ident
	libraries := map[string]*types.Package{}
	pending := map[*goHost]*ast.FuncDecl{}
	for i := range hosts {
		host := &hosts[i]
		if host.Frame == nil || host.Frame.Complete || host.Role != "declaration" ||
			len(host.Assembly) != 1 || !source.packageText[host.Assembly[0]] || host.Imports["."] != "" {
			continue
		}
		if names == nil {
			names = uniquePackageNames(source.files)
		}
		id := names[host.Name]
		if id == nil || id.Obj == nil {
			continue
		}
		decl, ok := id.Obj.Decl.(*ast.FuncDecl)
		if !ok || decl.Body != nil || decl.Recv != nil || decl.Type.TypeParams != nil || decl.Type.Results == nil {
			continue
		}
		for _, field := range decl.Type.Results.List {
			sel, ok := ast.Unparen(field.Type).(*ast.SelectorExpr)
			if !ok {
				continue
			}
			alias, ok := sel.X.(*ast.Ident)
			if !ok {
				continue
			}
			path := host.Imports[alias.Name]
			if len(stdScalarCandidates[path]) == 0 {
				continue
			}
			if _, seen := idx.verified[path]; !seen {
				idx.verified[path] = idx.verifyPackage(path)
			}
			if verified := idx.verified[path]; verified != nil {
				libraries[path], pending[host] = verified.lib, decl
			}
		}
	}
	if len(pending) == 0 {
		return
	}
	importer := localLayoutImporter{libraries: libraries, used: map[string]bool{}}
	info := checkPackageTypes(pkg, source.set, sizes, source.files, false, importer)
	src := valueSource{names, info, map[*types.Named]bool{}, true}
	for host, decl := range pending {
		idx.completeHost(host, decl, source, src, sizes)
	}
}

// 标准库仅补直接结果槽。其他槽位必须已能由本包或 unsafe 独立证明，包括指针和切片元素。
func sdkLocalSlot(src valueSource, expr ast.Expr, typ types.Type) bool {
	if id, ok := expr.(*ast.Ident); ok {
		if obj, ok := src.info.Uses[id].(*types.TypeName); ok && obj == types.Universe.Lookup(id.Name) {
			return obj.Type() == typ
		}
	}
	return src.matches(expr, typ)
}

func (idx *stdScalarIndex) completeHost(host *goHost, decl *ast.FuncDecl, source packageSource, src valueSource, sizes types.Sizes) {
	fn, ok := src.info.Defs[decl.Name].(*types.Func)
	if !ok {
		return
	}
	sig, ok := fn.Type().(*types.Signature)
	if !ok || sig.Variadic() || sig.Results().Len() != decl.Type.Results.NumFields() {
		return
	}
	frame := frameLayout(sig, sizes, decl.Type, source.set)
	if !frame.Complete || len(frame.Results) <= len(host.Frame.Results) ||
		!slices.Equal(host.Frame.Params, frame.Params) ||
		!slices.Equal(host.Frame.Results, frame.Results[:len(host.Frame.Results)]) ||
		!slices.Equal(host.GCPointerSlots, pointerSlots(source.set, sig, sizes)) {
		return
	}
	// 包级局部类型检查允许无关错误。拒绝本声明中同名槽和缺少唯一来源的导入别名。
	seen := map[string]bool{}
	for _, tuple := range []*types.Tuple{sig.Params(), sig.Results()} {
		for i := 0; i < tuple.Len(); i++ {
			key := tuple.At(i).Name()
			if key != "" && key != "_" {
				if seen[key] {
					return
				}
				seen[key] = true
			}
		}
	}
	for i := range frame.Params {
		expr := ast.Unparen(explicitSlotType(decl.Type.Params, i))
		if !sdkLocalSlot(src, expr, sig.Params().At(i).Type()) {
			return
		}
	}
	paths := map[string][]stdSlotProof{}
	for i := range frame.Results {
		expr := ast.Unparen(explicitSlotType(decl.Type.Results, i))
		typ := sig.Results().At(i).Type()
		slot := &frame.Results[i]
		sel, imported := expr.(*ast.SelectorExpr)
		if !imported || typ == types.Typ[types.UnsafePointer] {
			if !sdkLocalSlot(src, expr, typ) {
				return
			}
			continue
		}
		alias, ok := sel.X.(*ast.Ident)
		named, isNamed := typ.(*types.Named)
		if !ok || alias.Name == host.Package || !isNamed {
			return
		}
		path := host.Imports[alias.Name]
		std := idx.verified[path]
		bind, ok := src.info.Uses[alias].(*types.PkgName)
		_, shadow := src.names[alias.Name]
		if std == nil || shadow || !ok || bind.Imported() != std.lib || named.Obj().Pkg() != std.lib ||
			src.info.Uses[sel.Sel] != named.Obj() || named.Obj().Name() != sel.Sel.Name {
			return
		}
		slot.Type = alias.Name + "." + sel.Sel.Name
		proof := std.defs[sel.Sel.Name]
		proof.Index, proof.Slot, proof.Type, proof.Alias = i, slot.Name, slot.Type, alias.Name
		paths[path] = append(paths[path], proof)
	}
	if len(paths) == 0 {
		return
	}
	var packages []stdPackageProof
	for _, path := range slices.Sorted(maps.Keys(paths)) {
		packages = append(packages, stdPackageProof{Package: path, Files: idx.verified[path].files, Types: paths[path]})
	}
	frame.Stdlib = &stdFrameProof{GoVersion: idx.options.GoVersion, Build: idx.options, Packages: packages}
	host.Frame = frame
}
