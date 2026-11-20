// Identify exact declaration positions and every other syntactic occurrence.
package main

import (
	"encoding/json"
	"go/ast"
	"go/parser"
	"go/token"
	"os"
	"path/filepath"
	"strings"
)

type query struct {
	Root  string
	Files []string
	Names []string
}
type hit struct {
	Name, File, Kind string
	Offset, Line     int
}

func main() {
	var q query
	if err := json.NewDecoder(os.Stdin).Decode(&q); err != nil {
		panic(err)
	}
	names := map[string]bool{}
	for _, n := range q.Names {
		names[n] = true
	}
	var out []hit
	for _, file := range q.Files {
		fset := token.NewFileSet()
		tree, err := parser.ParseFile(fset, filepath.Join(q.Root, file), nil, parser.ParseComments)
		if err != nil {
			panic(err)
		}
		decl := map[*ast.Ident]bool{}
		for _, d := range tree.Decls {
			if f, ok := d.(*ast.FuncDecl); ok && f.Body == nil && f.Recv == nil {
				decl[f.Name] = true
			}
		}
		ast.Inspect(tree, func(n ast.Node) bool {
			switch x := n.(type) {
			case *ast.Ident:
				if names[x.Name] {
					kind := "reference"
					if decl[x] {
						kind = "stub"
					}
					p := fset.PositionFor(x.Pos(), false)
					out = append(out, hit{x.Name, file, kind, p.Offset, p.Line})
				}
			case *ast.BasicLit:
				if x.Kind == token.STRING {
					for name := range names {
						if strings.Contains(x.Value, name) {
							p := fset.PositionFor(x.Pos(), false)
							out = append(out, hit{name, file, "string", p.Offset, p.Line})
						}
					}
				}
			case *ast.Comment:
				if strings.HasPrefix(x.Text, "//go:") || strings.HasPrefix(x.Text, "//export") || strings.HasPrefix(x.Text, "// #cgo") {
					for name := range names {
						if strings.Contains(x.Text, name) {
							p := fset.PositionFor(x.Pos(), false)
							out = append(out, hit{name, file, "directive", p.Offset, p.Line})
						}
					}
				}
			}
			return true
		})
	}
	if err := json.NewEncoder(os.Stdout).Encode(out); err != nil {
		panic(err)
	}
}
