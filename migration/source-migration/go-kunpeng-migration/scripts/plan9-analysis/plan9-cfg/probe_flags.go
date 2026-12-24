package main

import (
	"go/ast"
	"go/token"
	"go/types"
	"sort"
)

// goProbeFlag 记录接收无参汇编查询结果的包级变量：赋值写在声明处（`var V = F()`）或 init 函数的顶层（`V = F()`）。
// References 列出全包对查询与变量的每个引用，供调用方核对结果有没有流到别处。
type goProbeFlag struct {
	Function   string       `json:"function"`
	Variable   string       `json:"variable"`
	Type       string       `json:"type"`
	Exported   bool         `json:"exported"`
	File       string       `json:"file"`
	Line       int          `json:"line"`
	References []goProbeUse `json:"references"`
}

// goProbeUse 是一个引用点。Kind 为 query（赋值语句里的调用）、set（该赋值的左侧）、read、write 或 value
// （查询的其他用法）。Owner 是所在的函数名，方法带接收者类型；Targets 是该函数体内出现的汇编声明名。
type goProbeUse struct {
	Name    string   `json:"name"`
	File    string   `json:"file"`
	Line    int      `json:"line"`
	Column  int      `json:"column"`
	Kind    string   `json:"kind"`
	Owner   string   `json:"owner,omitempty"`
	Method  bool     `json:"method,omitempty"`
	Targets []string `json:"targets,omitempty"`
}

// probeCall 返回 `F()` 形式的无参调用里的 F，F 须是包内唯一的无体汇编声明。
func probeCall(x ast.Expr, declared map[string][]string, packageText map[string]bool) *ast.Ident {
	call, ok := x.(*ast.CallExpr)
	if !ok || len(call.Args) != 0 || call.Ellipsis.IsValid() {
		return nil
	}
	id, ok := call.Fun.(*ast.Ident)
	if !ok || len(declared[id.Name]) != 1 || !packageText[declared[id.Name][0]] {
		return nil
	}
	return id
}

// probeFlags 收集上述变量及其引用。局部同名对象不计，跨文件未绑定的标识符按包级引用保守处理。
func probeFlags(set *token.FileSet, files []parsedGoFile, info *types.Info, declared map[string][]string, packageText map[string]bool) []goProbeFlag {
	if len(declared) == 0 {
		return nil
	}
	type assignment struct{ variable, query, left *ast.Ident }
	var found []assignment
	for _, p := range files {
		for _, decl := range p.ast.Decls {
			switch d := decl.(type) {
			case *ast.GenDecl:
				if d.Tok != token.VAR {
					continue
				}
				for _, spec := range d.Specs {
					v := spec.(*ast.ValueSpec)
					if len(v.Names) != 1 || len(v.Values) != 1 {
						continue
					}
					if id := probeCall(v.Values[0], declared, packageText); id != nil {
						found = append(found, assignment{v.Names[0], id, nil})
					}
				}
			case *ast.FuncDecl:
				if d.Recv != nil || d.Name.Name != "init" || d.Body == nil {
					continue
				}
				for _, statement := range d.Body.List {
					a, ok := statement.(*ast.AssignStmt)
					if !ok || a.Tok != token.ASSIGN || len(a.Lhs) != 1 || len(a.Rhs) != 1 {
						continue
					}
					left, ok := a.Lhs[0].(*ast.Ident)
					if !ok || left.Name == "_" {
						continue
					}
					if id := probeCall(a.Rhs[0], declared, packageText); id != nil {
						found = append(found, assignment{left, id, left})
					}
				}
			}
		}
	}
	if len(found) == 0 {
		return nil
	}
	names := uniquePackageNames(files)
	owners, written := identifierRoles(files)
	bodies := map[*ast.FuncDecl][]string{}
	var flags []goProbeFlag
	for _, item := range found {
		variable, function := names[item.variable.Name], names[item.query.Name]
		if variable == nil || function == nil || variable.Obj == nil || variable.Obj.Kind != ast.Var {
			continue
		}
		position := set.PositionFor(variable.Pos(), false)
		flag := goProbeFlag{Function: function.Name, Variable: variable.Name, Exported: variable.IsExported(), Line: position.Line}
		for _, p := range files {
			if p.ast.Pos() <= variable.Pos() && variable.Pos() <= p.ast.End() {
				flag.File = p.file
			}
		}
		if obj, ok := info.Defs[variable].(*types.Var); ok {
			flag.Type = obj.Type().String()
		}
		watched := map[string]*ast.Ident{variable.Name: variable, function.Name: function}
		visitPackageReferences(files, info, watched, func(file string, id *ast.Ident) {
			pos := set.PositionFor(id.Pos(), false)
			use := goProbeUse{Name: id.Name, File: file, Line: pos.Line, Column: pos.Column, Kind: "read"}
			switch {
			case id == item.query:
				use.Kind = "query"
			case id == item.left:
				use.Kind = "set"
			case id.Name == function.Name:
				use.Kind = "value"
			case written[id]:
				use.Kind = "write"
			}
			if owner := owners[id]; owner != nil {
				use.Owner, use.Method = owner.Name.Name, owner.Recv != nil
				if _, ok := bodies[owner]; !ok {
					bodies[owner] = assemblyNamesIn(owner, declared)
				}
				use.Targets = bodies[owner]
			}
			flag.References = append(flag.References, use)
		})
		flags = append(flags, flag)
	}
	return flags
}

// identifierRoles 给出每个标识符所在的函数声明，以及它是不是被赋值、自增或取地址。
func identifierRoles(files []parsedGoFile) (map[*ast.Ident]*ast.FuncDecl, map[*ast.Ident]bool) {
	owners, written := map[*ast.Ident]*ast.FuncDecl{}, map[*ast.Ident]bool{}
	mark := func(x ast.Expr) {
		for {
			paren, ok := x.(*ast.ParenExpr)
			if !ok {
				break
			}
			x = paren.X
		}
		if id, ok := x.(*ast.Ident); ok {
			written[id] = true
		}
	}
	for _, p := range files {
		for _, decl := range p.ast.Decls {
			owner, _ := decl.(*ast.FuncDecl)
			ast.Inspect(decl, func(n ast.Node) bool {
				switch node := n.(type) {
				case *ast.Ident:
					if owner != nil {
						owners[node] = owner
					}
				case *ast.AssignStmt:
					for _, left := range node.Lhs {
						mark(left)
					}
				case *ast.IncDecStmt:
					mark(node.X)
				case *ast.RangeStmt:
					mark(node.Key)
					mark(node.Value)
				case *ast.UnaryExpr:
					if node.Op == token.AND {
						mark(node.X)
					}
				}
				return true
			})
		}
	}
	return owners, written
}

// assemblyNamesIn 返回函数体内出现的无体汇编声明名，按名字排序。
func assemblyNamesIn(owner *ast.FuncDecl, declared map[string][]string) []string {
	if owner.Body == nil {
		return nil
	}
	seen := map[string]bool{}
	ast.Inspect(owner.Body, func(n ast.Node) bool {
		if id, ok := n.(*ast.Ident); ok && len(declared[id.Name]) > 0 {
			seen[id.Name] = true
		}
		return true
	})
	var found []string
	for name := range seen {
		found = append(found, name)
	}
	sort.Strings(found)
	return found
}
