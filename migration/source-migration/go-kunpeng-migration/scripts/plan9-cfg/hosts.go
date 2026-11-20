package main

import (
	"bytes"
	"crypto/sha256"
	"fmt"
	"go/ast"
	"go/build"
	"go/format"
	"go/parser"
	"go/token"
	"go/types"
	"go/version"
	"os"
	"path/filepath"
	"slices"
	"strconv"
	"strings"
)

type buildOptions struct {
	Tags       string `json:"tags"`
	GoVersion  string `json:"go_version"`
	Cgo        bool   `json:"cgo"`
	AMD64Level int    `json:"amd64_level"`
}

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

func (o buildOptions) context(arch string) build.Context {
	ctx := build.Default
	ctx.GOOS, ctx.GOARCH, ctx.CgoEnabled = "linux", arch, o.Cgo
	ctx.BuildTags = strings.FieldsFunc(o.Tags, func(c rune) bool { return c == ',' || c == ' ' })
	ctx.ToolTags = nil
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

type goGuard struct {
	Condition string `json:"condition"`
	Branch    bool   `json:"branch"`
	Line      int    `json:"line"`
}
type goCall struct {
	Target    string    `json:"target"`
	Line      int       `json:"line"`
	Column    int       `json:"column"`
	Arguments []string  `json:"arguments"`
	Guards    []goGuard `json:"lexical_guards,omitempty"`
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

type goHost struct {
	ID             string            `json:"id"`
	Name           string            `json:"name"`
	Package        string            `json:"package"`
	File           string            `json:"file"`
	Arch           string            `json:"goarch"`
	Line           int               `json:"line"`
	Signature      string            `json:"signature"`
	Receiver       string            `json:"receiver,omitempty"`
	Assembly       []string          `json:"assembly,omitempty"`
	Calls          []goCall          `json:"calls,omitempty"`
	Imports        map[string]string `json:"imports,omitempty"`
	GCPointerSlots []gcPointerSlot   `json:"gc_pointer_slots,omitempty"`
}
type hostFacts struct {
	Functions   []goHost          `json:"functions"`
	Files       map[string]string `json:"source_sha256"`
	Diagnostics []diagnostic      `json:"diagnostics"`
	Inactive    []string          `json:"inactive_assembly,omitempty"`
}

func goText(set *token.FileSet, x any) string {
	var b bytes.Buffer
	if format.Node(&b, set, x) != nil {
		return ""
	}
	return b.String()
}

func directCalls(set *token.FileSet, body *ast.BlockStmt, targets map[string][]string) []goCall {
	var calls []goCall
	var walk func(ast.Node, []goGuard)
	walk = func(root ast.Node, guards []goGuard) {
		ast.Inspect(root, func(n ast.Node) bool {
			switch s := n.(type) {
			case *ast.FuncLit:
				return false // The closure has a separate execution context.
			case *ast.IfStmt:
				if s.Init != nil {
					walk(s.Init, guards)
				}
				walk(s.Cond, guards)
				g := goGuard{goText(set, s.Cond), true, set.Position(s.If).Line}
				walk(s.Body, append(slices.Clone(guards), g))
				if s.Else != nil {
					g.Branch = false
					walk(s.Else, append(slices.Clone(guards), g))
				}
				return false
			case *ast.CallExpr:
				id, ok := s.Fun.(*ast.Ident)
				if !ok || (id.Obj != nil && id.Obj.Kind != ast.Fun) {
					return true
				}
				if dest := targets[id.Name]; len(dest) == 1 {
					p := set.Position(s.Pos())
					call := goCall{Target: dest[0], Line: p.Line, Column: p.Column, Guards: slices.Clone(guards)}
					for _, a := range s.Args {
						call.Arguments = append(call.Arguments, goText(set, a))
					}
					calls = append(calls, call)
				}
			}
			return true
		})
	}
	walk(body, nil)
	return calls
}

// Type-check local declarations without loading dependency export data. Slots are
// reported only for known layouts, even if an unrelated declaration has errors.
type localLayoutImporter struct{}

func (localLayoutImporter) Import(path string) (*types.Package, error) {
	if path == "unsafe" {
		return types.Unsafe, nil
	}
	return nil, fmt.Errorf("cannot resolve external layout %q", path)
}

func knownLayout(typ types.Type) bool {
	if _, ok := types.Unalias(typ).(*types.TypeParam); ok {
		return false
	}
	switch t := typ.Underlying().(type) {
	case *types.Basic:
		return t.Kind() != types.Invalid && t.Info()&types.IsUntyped == 0
	case *types.Array:
		return knownLayout(t.Elem())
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

func pointerSlots(set *token.FileSet, sig *types.Signature, sizes types.Sizes) []gcPointerSlot {
	params := knownPrefix(sig.Params().Len(), sig.Params().At, sizes)
	offsets := sizes.Offsetsof(params)
	word := sizes.Sizeof(types.Typ[types.Uintptr])
	var slots []gcPointerSlot
	for i, param := range params {
		ptr, ok := param.Type().Underlying().(*types.Pointer)
		if !ok || param.Name() == "" || param.Name() == "_" || offsets[i] < 0 {
			continue
		}
		// Walk inline structs, without following pointers or expanding arrays.
		var visit func(types.Type, token.Pos, string, int64)
		visit = func(typ types.Type, pos token.Pos, field string, offset int64) {
			if offset < 0 || offset > (1<<63-1)-word {
				return
			}
			record := func(suffix string, offset int64) {
				position := set.Position(pos)
				slots = append(slots, gcPointerSlot{
					Param: param.Name(), ParamFPOffset: offsets[i], Offset: offset, Size: word,
					Field: strings.TrimPrefix(field+suffix, "."), File: position.Filename, Line: position.Line,
				})
			}
			switch t := typ.Underlying().(type) {
			case *types.Struct:
				fields := knownPrefix(t.NumFields(), t.Field, sizes)
				for j, rel := range sizes.Offsetsof(fields) {
					if rel >= 0 && rel <= (1<<63-1)-offset {
						member := fields[j]
						if member.Name() != "_" {
							visit(member.Type(), member.Pos(), field+"."+member.Name(), offset+rel)
						}
					}
				}
			case *types.Pointer, *types.Map, *types.Chan, *types.Signature:
				record("", offset)
			case *types.Slice:
				record(".data", offset)
			case *types.Interface:
				record(".data", offset+word)
			case *types.Basic:
				switch t.Kind() {
				case types.String:
					record(".data", offset)
				case types.UnsafePointer:
					record("", offset)
				}
			}
		}
		visit(ptr.Elem(), param.Pos(), "", 0)
	}
	return slots
}

func collectHosts(root string, out *result) hostFacts {
	h := hostFacts{Functions: []goHost{}, Files: map[string]string{}, Diagnostics: []diagnostic{}}
	// Limit the project scan to packages that contribute an explicitly selected TEXT.
	type scope struct{ dir, arch string }
	packages := map[scope]map[string][]string{}
	addGap := func(file string, err error) {
		h.Diagnostics = append(h.Diagnostics, diagnostic{File: file, Kind: "go-host", Message: err.Error()})
	}
	for _, f := range out.Functions {
		path := filepath.FromSlash(f.File)
		if !filepath.IsAbs(path) {
			path = filepath.Join(root, path)
		}
		k := scope{filepath.Dir(path), f.Arch}
		ctx := out.Build.context(f.Arch)
		ok, err := ctx.MatchFile(k.dir, filepath.Base(path))
		if err != nil {
			addGap(f.File, err)
		}
		if err != nil || !ok {
			h.Inactive = append(h.Inactive, f.ID)
			continue
		}
		if packages[k] == nil {
			packages[k] = map[string][]string{}
		}
		if !f.Symbol.Static && f.Symbol.Package == "" && (f.Symbol.ABI == "" || f.Symbol.ABI == "ABI0") {
			packages[k][f.Name] = append(packages[k][f.Name], f.ID)
		}
	}
	keys := make([]scope, 0, len(packages))
	for k := range packages {
		keys = append(keys, k)
	}
	slices.SortFunc(keys, func(a, b scope) int {
		if v := strings.Compare(a.dir, b.dir); v != 0 {
			return v
		}
		return strings.Compare(a.arch, b.arch)
	})
	for _, k := range keys {
		entry, err := os.ReadDir(k.dir)
		if err != nil {
			addGap(displayPath(root, k.dir), err)
			continue
		}
		ctx := out.Build.context(k.arch)
		type parsed struct {
			file string
			ast  *ast.File
		}
		set := token.NewFileSet()
		var files []parsed
		// Only bind Go calls to a real declaration in this build of this package.
		declared := map[string]map[string][]string{}
		for _, e := range entry {
			if e.IsDir() || !strings.HasSuffix(e.Name(), ".go") || strings.HasSuffix(e.Name(), "_test.go") {
				continue
			}
			path := filepath.Join(k.dir, e.Name())
			name := displayPath(root, path)
			if e.Type()&os.ModeSymlink != 0 {
				addGap(name, fmt.Errorf("symlink in package Go sources"))
				continue
			}
			active, err := ctx.MatchFile(k.dir, e.Name())
			if err != nil {
				addGap(name, err)
				continue
			}
			if !active {
				continue
			}
			data, err := readSelected(path)
			if err != nil {
				addGap(name, err)
				continue
			}
			sum := fmt.Sprintf("%x", sha256.Sum256(data))
			if old, exists := h.Files[name]; exists && old != sum {
				addGap(name, fmt.Errorf("Go source changed between architecture selections"))
				continue
			}
			h.Files[name] = sum
			tree, err := parser.ParseFile(set, name, data, 0)
			if err != nil {
				addGap(name, err)
				continue
			}
			if !ctx.CgoEnabled && slices.ContainsFunc(tree.Imports, func(i *ast.ImportSpec) bool { return i.Path.Value == "\"C\"" }) {
				continue
			}
			files = append(files, parsed{name, tree})
			pkg := tree.Name.Name
			if declared[pkg] == nil {
				declared[pkg] = map[string][]string{}
			}
			for _, decl := range tree.Decls {
				f, ok := decl.(*ast.FuncDecl)
				if !ok || f.Recv != nil || f.Body != nil {
					continue
				}
				declared[pkg][f.Name.Name] = append(declared[pkg][f.Name.Name], packages[k][f.Name.Name]...)
			}
		}
		sizes := types.SizesFor("gc", k.arch)
		typeInfo := map[string]*types.Info{}
		pkgFiles := map[string][]*ast.File{}
		for _, p := range files {
			pkgFiles[p.ast.Name.Name] = append(pkgFiles[p.ast.Name.Name], p.ast)
		}
		for name, list := range pkgFiles {
			info := &types.Info{Defs: map[*ast.Ident]types.Object{}}
			config := types.Config{
				IgnoreFuncBodies: true, Sizes: sizes, Importer: localLayoutImporter{}, Error: func(error) {},
			}
			_, _ = config.Check(name, set, list, info)
			typeInfo[name] = info
		}
		for _, p := range files {
			pkg := p.ast.Name.Name
			imports := map[string]string{}
			for _, i := range p.ast.Imports {
				s, err := strconv.Unquote(i.Path.Value)
				if err == nil {
					name := filepath.Base(s)
					if i.Name != nil {
						name = i.Name.Name
					}
					imports[name] = s
				}
			}
			for _, decl := range p.ast.Decls {
				f, ok := decl.(*ast.FuncDecl)
				if !ok {
					continue
				}
				line := set.Position(f.Pos()).Line
				item := goHost{Name: f.Name.Name, Package: pkg, File: p.file, Arch: k.arch, Line: line, Signature: goText(set, f.Type), Imports: imports, ID: fmt.Sprintf("go:%s:%s:%d:%d", k.arch, p.file, line, set.Position(f.Pos()).Column)}
				if f.Recv != nil {
					item.Receiver = goText(set, f.Recv.List[0].Type)
				}
				if f.Body == nil && f.Recv == nil {
					item.Assembly = declared[pkg][f.Name.Name]
					if fn, ok := typeInfo[pkg].Defs[f.Name].(*types.Func); len(item.Assembly) == 1 && ok {
						item.GCPointerSlots = pointerSlots(set, fn.Type().(*types.Signature), sizes)
					}
				}
				if f.Body != nil {
					item.Calls = directCalls(set, f.Body, declared[pkg])
				}
				if len(item.Assembly) == 1 || len(item.Calls) > 0 {
					h.Functions = append(h.Functions, item)
				}
			}
		}
	}
	slices.Sort(h.Inactive)
	return h
}
