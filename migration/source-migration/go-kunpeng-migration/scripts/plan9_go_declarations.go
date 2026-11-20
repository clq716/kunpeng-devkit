// Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
// SPDX-License-Identifier: MulanPSL-2.0

// Reads assembly-facing Go declarations without loading or building the project.
package main

import (
	"bytes"
	"encoding/json"
	"fmt"
	"go/ast"
	"go/build"
	"go/format"
	"go/parser"
	"go/token"
	"go/types"
	"io"
	"os"
	"path/filepath"
	"sort"
	"strconv"
	"strings"
)

type request struct {
	Root     string
	Dirs     []string
	Selected map[string][]string
}

type declaration struct {
	Name      string `json:"name"`
	Signature string `json:"signature"`
	File      string `json:"file"`
	Line      int    `json:"line"`
}

type response struct {
	Declarations map[string][]declaration `json:"declarations"`
	Diagnostics  map[string]string        `json:"diagnostics"`
}

func readDeclarations(req request) response {
	c := build.Default
	c.GOOS, c.GOARCH = "linux", "amd64"
	c.BuildTags, c.CgoEnabled = nil, false
	result := response{
		Declarations: make(map[string][]declaration),
		Diagnostics:  make(map[string]string),
	}
	for _, dir := range req.Dirs {
		path := filepath.Join(req.Root, dir)
		names := req.Selected[dir]
		if req.Selected == nil {
			files, err := os.ReadDir(path)
			if err != nil {
				result.Diagnostics[dir] = err.Error()
				continue
			}
			for _, file := range files {
				name := file.Name()
				if file.IsDir() || filepath.Ext(name) != ".go" || strings.HasSuffix(name, "_test.go") {
					continue
				}
				ok, err := c.MatchFile(path, name)
				if err != nil {
					result.Diagnostics[filepath.Join(dir, name)] = err.Error()
				} else if ok {
					names = append(names, name)
				}
			}
		}
		for _, name := range names {
			rel := filepath.ToSlash(filepath.Join(dir, name))
			fset := token.NewFileSet()
			f, err := parser.ParseFile(fset, filepath.Join(path, name), nil, 0)
			if err != nil {
				result.Diagnostics[rel] = err.Error()
				continue
			}
			for _, d := range f.Decls {
				fn, ok := d.(*ast.FuncDecl)
				if !ok || fn.Recv != nil || fn.Body != nil {
					continue
				}
				var signature bytes.Buffer
				if err := format.Node(&signature, fset, fn.Type); err != nil {
					result.Diagnostics[rel] = err.Error()
					continue
				}
				result.Declarations[dir] = append(result.Declarations[dir], declaration{
					Name: fn.Name.Name, File: rel, Line: fset.Position(fn.Pos()).Line,
					Signature: "func " + fn.Name.Name + signature.String()[len("func"):],
				})
			}
		}
	}
	return result
}

func main() {
	if len(os.Args) == 2 && os.Args[1] == "--abi-dependencies" {
		if err := abiDependencies(); err != nil {
			fmt.Fprintln(os.Stderr, err)
			os.Exit(1)
		}
		return
	}
	if len(os.Args) == 2 && os.Args[1] == "--kernel-declaration" {
		source, err := io.ReadAll(os.Stdin)
		if err == nil {
			err = kernelDeclaration(source)
		}
		if err != nil {
			fmt.Fprintln(os.Stderr, err)
			os.Exit(1)
		}
		return
	}
	var req request
	if err := json.NewDecoder(os.Stdin).Decode(&req); err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(1)
	}
	if err := json.NewEncoder(os.Stdout).Encode(readDeclarations(req)); err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(1)
	}
}

// Follow package-local names in the source ABI into their original declarations.
// Include complete const groups because iota and omitted expressions depend on order.
func abiDependencies() error {
	var req struct {
		Symbol       string
		Files        map[string]string
		Goos, Goarch string
		Tags         []string
	}
	if err := json.NewDecoder(os.Stdin).Decode(&req); err != nil {
		return err
	}
	type decl struct {
		File   string `json:"file"`
		Line   int    `json:"line"`
		Source string `json:"source"`
	}
	context := build.Default
	context.GOOS, context.GOARCH, context.BuildTags, context.CgoEnabled = req.Goos, req.Goarch, req.Tags, false
	context.OpenFile = func(name string) (io.ReadCloser, error) {
		if source, ok := req.Files[filepath.Base(name)]; ok {
			return io.NopCloser(strings.NewReader(source)), nil
		}
		return nil, os.ErrNotExist
	}
	fset := token.NewFileSet()
	names := map[string][]ast.Node{}
	source := map[ast.Node]decl{}
	var roots []ast.Node
	for file, raw := range req.Files {
		selected, err := context.MatchFile(".", file)
		if err != nil {
			return err
		}
		if !selected {
			continue
		}
		parsed, err := parser.ParseFile(fset, file, raw, 0)
		if err != nil {
			return err
		}
		for _, item := range parsed.Decls {
			switch d := item.(type) {
			case *ast.FuncDecl:
				if d.Recv == nil && d.Body == nil && d.Name.Name == req.Symbol {
					roots = append(roots, d.Type)
				}
			case *ast.GenDecl:
				for _, spec := range d.Specs {
					var ids []*ast.Ident
					var node ast.Node
					var prefix string
					switch s := spec.(type) {
					case *ast.TypeSpec:
						ids, node, prefix = []*ast.Ident{s.Name}, s, "type "
					case *ast.ValueSpec:
						if d.Tok != token.CONST {
							continue
						}
						ids, node = s.Names, d
					default:
						continue
					}
					for _, id := range ids {
						names[id.Name] = append(names[id.Name], node)
					}
					start, end := fset.Position(node.Pos()), fset.Position(node.End())
					source[node] = decl{file, start.Line, prefix + raw[start.Offset:end.Offset]}
				}
			}
		}
	}
	var out []decl
	seen := map[ast.Node]bool{}
	for i := 0; i < len(roots); i++ {
		ast.Inspect(roots[i], func(node ast.Node) bool {
			if id, ok := node.(*ast.Ident); ok {
				for _, next := range names[id.Name] {
					if !seen[next] {
						seen[next] = true
						roots = append(roots, next)
						out = append(out, source[next])
					}
				}
			}
			return true
		})
	}
	sort.Slice(out, func(i, j int) bool {
		if out[i].File != out[j].File {
			return out[i].File < out[j].File
		}
		return out[i].Line < out[j].Line
	})
	return json.NewEncoder(os.Stdout).Encode(out)
}

// Return byte offsets in the original source, so binding the assembler entry
// changes only the declared identifier and preserves its ABI and directives.
// Some package-local value types are not present in a generated declaration. Keep
// their names; defer unproved offsets to the native package's full asmdecl check.
func frameArguments(fn *ast.FuncType) (map[string]int64, []string) {
	sizes := types.SizesFor("gc", "arm64")
	word := sizes.Sizeof(types.Typ[types.Uintptr])
	offset := int64(0)
	names := map[string]int64{}
	var roots []string
	add := func(list *ast.FieldList, prefix string) {
		if list == nil {
			return
		}
		position := 0
		for _, field := range list.List {
			var t types.Type
			components := []string{}
			switch expr := field.Type.(type) {
			case *ast.Ident:
				if obj := types.Universe.Lookup(expr.Name); obj != nil {
					if basic, ok := obj.Type().(*types.Basic); ok {
						t = basic
						if basic.Kind() == types.String {
							components = []string{"base", "len"}
						}
					}
				}
			case *ast.StarExpr, *ast.MapType, *ast.ChanType, *ast.FuncType:
				t = types.Typ[types.Uintptr]
			case *ast.ArrayType:
				if expr.Len == nil {
					t = types.NewSlice(types.Typ[types.Byte])
					components = []string{"base", "len", "cap"}
				}
			case *ast.Ellipsis:
				t = types.NewSlice(types.Typ[types.Byte])
				components = []string{"base", "len", "cap"}
			}
			ids := field.Names
			if len(ids) == 0 {
				name := prefix
				if position > 0 {
					name += strconv.Itoa(position)
				}
				ids = []*ast.Ident{ast.NewIdent(name)}
			}
			for _, id := range ids {
				roots = append(roots, id.Name)
				if offset >= 0 && t != nil {
					align := sizes.Alignof(t)
					offset += -offset & (align - 1)
					names[id.Name] = offset
					for i, suffix := range components {
						names[id.Name+"_"+suffix] = offset + int64(i)*word
					}
					offset += sizes.Sizeof(t)
				} else if t == nil {
					offset = -1
				}
				position++
			}
		}
	}
	add(fn.Params, "arg")
	if offset >= 0 {
		offset += -offset & (word - 1)
	}
	add(fn.Results, "ret")
	return names, roots
}

func kernelDeclaration(source []byte) error {
	set := token.NewFileSet()
	f, err := parser.ParseFile(set, "kernel_arm64.go", source, parser.ParseComments)
	if err != nil {
		return err
	}
	for _, group := range f.Comments {
		for _, comment := range group.List {
			if strings.HasPrefix(comment.Text, "//go:linkname") {
				return fmt.Errorf("kernel declaration must bind directly to its own symbol")
			}
		}
	}
	var name *ast.Ident
	var signature *ast.FuncType
	for _, d := range f.Decls {
		fn, ok := d.(*ast.FuncDecl)
		if !ok {
			continue
		}
		if name != nil || fn.Recv != nil || fn.Body != nil {
			return fmt.Errorf("expected exactly one bodyless Go kernel function")
		}
		name = fn.Name
		signature = fn.Type
	}
	if name == nil {
		return fmt.Errorf("missing bodyless Go kernel function")
	}
	references := 0
	ast.Inspect(f, func(n ast.Node) bool {
		if id, ok := n.(*ast.Ident); ok && id.Name == name.Name && id != name {
			references++
		}
		return true
	})
	frameOffsets, frameRoots := frameArguments(signature)
	return json.NewEncoder(os.Stdout).Encode(map[string]interface{}{
		"frame_offsets": frameOffsets, "frame_roots": frameRoots,
		"package": f.Name.Name, "name": name.Name, "other_references": references,
		"start": set.PositionFor(name.Pos(), false).Offset, "end": set.PositionFor(name.End(), false).Offset,
	})
}
