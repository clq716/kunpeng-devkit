// Print direct package-initialization writes and single-expression cache readers.
// Operates only on files selected by the caller's source Go build.
package main

import (
	"encoding/json"
	"fmt"
	"go/ast"
	"go/parser"
	"go/token"
	"os"
	"path/filepath"
	"strconv"
)

type query struct {
	Root     string
	Packages []struct {
		Path      string
		Files     []string
		Producers []string
		Entries   map[string][]string
	}
}

type edge struct {
	Producer string `json:"producer"`
	Cache    string `json:"cache"`
	Package  string `json:"package"`
	File     string `json:"file"`
	Line     int    `json:"line"`
}

type reader struct {
	Package   string `json:"package"`
	Qualifier string `json:"qualifier"`
	Cache     string `json:"cache"`
	File      string `json:"file"`
	Symbol    string `json:"symbol"`
	Line      int    `json:"line"`
}

func unparen(e ast.Expr) ast.Expr {
	for {
		p, ok := e.(*ast.ParenExpr)
		if !ok {
			return e
		}
		e = p.X
	}
}

func cacheRead(e ast.Expr, vars map[string]bool, imports map[string]string) (qualifier, name string, ok bool) {
	switch v := unparen(e).(type) {
	case *ast.Ident:
		// A parameter or receiver named like a global shadows that global.
		if vars[v.Name] && (v.Obj == nil || v.Obj.Kind == ast.Var && v.Obj.Decl != nil) {
			if v.Obj != nil {
				if _, local := v.Obj.Decl.(*ast.Field); local {
					return
				}
			}
			return "", v.Name, true
		}
	case *ast.SelectorExpr:
		id, named := unparen(v.X).(*ast.Ident)
		if named && id.Obj == nil && imports[id.Name] != "" {
			return imports[id.Name], v.Sel.Name, true
		}
	case *ast.UnaryExpr:
		if v.Op == token.NOT || v.Op == token.XOR || v.Op == token.SUB || v.Op == token.ADD {
			return cacheRead(v.X, vars, imports)
		}
	case *ast.BinaryExpr:
		switch v.Op {
		case token.EQL, token.NEQ, token.LEQ, token.LSS, token.GEQ, token.GTR, token.AND, token.OR, token.XOR, token.SHL, token.SHR:
			if _, lit := unparen(v.Y).(*ast.BasicLit); lit {
				return cacheRead(v.X, vars, imports)
			}
			if _, lit := unparen(v.X).(*ast.BasicLit); lit {
				return cacheRead(v.Y, vars, imports)
			}
		}
	}
	return
}

func main() {
	var q query
	if err := json.NewDecoder(os.Stdin).Decode(&q); err != nil {
		panic(err)
	}
	var out struct {
		Edges   []edge
		Readers []reader
		Scalars map[string]string
	}
	out.Scalars = map[string]string{}
	names := map[string]string{}
	type unit struct {
		file string
		pkg  *ast.File
	}
	units := make([][]unit, len(q.Packages))
	pos := token.NewFileSet()
	for i, p := range q.Packages {
		for _, f := range p.Files {
			tree, err := parser.ParseFile(pos, filepath.Join(q.Root, f), nil, 0)
			if err != nil {
				panic(err)
			}
			names[p.Path] = tree.Name.Name
			units[i] = append(units[i], unit{f, tree})
		}
	}
	for i, p := range q.Packages {
		vars, producers := map[string]bool{}, map[string]bool{}
		declared := map[string]bool{}
		for _, u := range units[i] {
			for name := range u.pkg.Scope.Objects {
				declared[name] = true
			}
		}
		for _, u := range units[i] {
			for _, d := range u.pkg.Decls {
				if g, ok := d.(*ast.GenDecl); ok && g.Tok == token.VAR {
					for _, s := range g.Specs {
						for _, n := range s.(*ast.ValueSpec).Names {
							vars[n.Name] = true
						}
					}
				}
				if f, ok := d.(*ast.FuncDecl); ok && f.Recv == nil && f.Body == nil {
					for _, n := range p.Producers {
						if f.Name.Name == n {
							producers[n] = true
							if f.Type.Params.NumFields() == 0 && f.Type.Results.NumFields() == 1 {
								if t, ok := f.Type.Results.List[0].Type.(*ast.Ident); ok && t.Obj == nil && !declared[t.Name] {
									out.Scalars[p.Path+"."+n] = t.Name
								}
							}
						}
					}
				}
			}
		}
		for _, u := range units[i] {
			imp := map[string]string{}
			for _, x := range u.pkg.Imports {
				path, err := strconv.Unquote(x.Path.Value)
				if err != nil {
					panic(err)
				}
				local := names[path]
				if x.Name != nil {
					local = x.Name.Name
				}
				if local != "" && local != "." && local != "_" {
					imp[local] = path
				}
			}
			write := func(n *ast.Ident, expr ast.Expr) {
				if n.Name == "_" || !vars[n.Name] {
					return
				}
				call, ok := unparen(expr).(*ast.CallExpr)
				if !ok {
					return
				}
				fn, ok := unparen(call.Fun).(*ast.Ident)
				if !ok || !producers[fn.Name] {
					return
				}
				if fn.Obj != nil && fn.Obj.Kind != ast.Fun {
					return
				}
				out.Edges = append(out.Edges, edge{fn.Name, n.Name, p.Path, u.file, pos.Position(call.Pos()).Line})
			}
			for _, d := range u.pkg.Decls {
				if g, ok := d.(*ast.GenDecl); ok && g.Tok == token.VAR {
					for _, s := range g.Specs {
						v := s.(*ast.ValueSpec)
						if len(v.Values) == len(v.Names) {
							for i, n := range v.Names {
								write(n, v.Values[i])
							}
						}
					}
				}
				f, ok := d.(*ast.FuncDecl)
				if !ok || f.Recv != nil || f.Body == nil {
					continue
				}
				if f.Name.Name == "init" {
					for _, stmt := range f.Body.List {
						a, ok := stmt.(*ast.AssignStmt)
						if !ok || a.Tok != token.ASSIGN || len(a.Lhs) != len(a.Rhs) {
							continue
						}
						for i, k := range a.Lhs {
							n, ok := unparen(k).(*ast.Ident)
							if !ok {
								continue
							}
							if n.Obj != nil {
								// A local declared earlier in this init is not the package cell.
								if n.Obj.Pos() > f.Pos() && n.Obj.Pos() <= f.End() {
									continue
								}
							}
							write(n, a.Rhs[i])
						}
					}
				}
				for _, sym := range p.Entries[u.file] {
					if sym != f.Name.Name || len(f.Body.List) != 1 {
						continue
					}
					r, ok := f.Body.List[0].(*ast.ReturnStmt)
					if !ok || len(r.Results) != 1 {
						continue
					}
					qual, n, ok := cacheRead(r.Results[0], vars, imp)
					if ok {
						out.Readers = append(out.Readers, reader{p.Path, qual, n, u.file, sym, pos.Position(r.Pos()).Line})
					}
				}
			}
		}
	}
	if err := json.NewEncoder(os.Stdout).Encode(out); err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(1)
	}
}
