package main

import (
	"go/ast"
	"go/constant"
	"go/token"
	"go/types"
	"strconv"
	"strings"
)

// 共享切片分派的第三条路径是原函数中直接遍历剩余切片的循环。
// 只记录切片分区和循环写回关系。是否与两个汇编体相符，由源端操作事实独立核对。
type slicePartition struct {
	Whole       string `json:"whole,omitempty"`
	WholeGuard  string `json:"whole_guard,omitempty"`
	WholeLine   int    `json:"whole_line,omitempty"`
	WholeColumn int    `json:"whole_column,omitempty"`
	PrefixBytes int    `json:"prefix_bytes,omitempty"`
	TailBytes   int    `json:"tail_bytes,omitempty"`
	TailMap     string `json:"tail_map,omitempty"`
}

func (p goDispatchSite) references() []string {
	if p.Whole != "" {
		return []string{p.Guard, p.Asm, p.Whole, p.WholeGuard}
	}
	return []string{p.Guard, p.Asm, p.Go}
}

// 仅接受编译期可确证的小整数，并在两端和基线独立复算。
func partitionInt(info *types.Info, expr ast.Expr) int {
	v := info.Types[expr].Value
	if v == nil || v.Kind() != constant.Int {
		return -1
	}
	n, ok := constant.Int64Val(v)
	if !ok || n < 0 || n > 64 {
		return -1
	}
	return int(n)
}

func sliceLength(info *types.Info, x ast.Expr, param types.Object) bool {
	call, ok := x.(*ast.CallExpr)
	if !ok || len(call.Args) != 1 || call.Ellipsis.IsValid() {
		return false
	}
	name, _ := call.Fun.(*ast.Ident)
	arg, _ := call.Args[0].(*ast.Ident)
	return info.Uses[name] == types.Universe.Lookup("len") && info.Uses[arg] == param
}

func singleAssign(stmt ast.Stmt, op token.Token) (*ast.Ident, ast.Expr) {
	a, ok := stmt.(*ast.AssignStmt)
	if !ok || a.Tok != op || len(a.Lhs) != 1 || len(a.Rhs) != 1 {
		return nil, nil
	}
	id, _ := a.Lhs[0].(*ast.Ident)
	return id, a.Rhs[0]
}

// 基线与默认构建都必须逐字节复查同一个循环。仅接受单次并行赋值，右侧不调用函数。
func tailAssignment(info *types.Info, loop *ast.ForStmt, param types.Object, step int) string {
	start, initial := singleAssign(loop.Init, token.DEFINE)
	next, delta := singleAssign(loop.Post, token.ADD_ASSIGN)
	test, ok := loop.Cond.(*ast.BinaryExpr)
	index := info.Defs[start]
	if index == nil || !types.Identical(index.Type(), types.Typ[types.Int]) || info.Uses[next] != index || partitionInt(info, initial) != 0 || partitionInt(info, delta) != step ||
		!ok || test.Op != token.LSS || !sliceLength(info, test.Y, param) || len(loop.Body.List) != 1 {
		return ""
	}
	counter, _ := test.X.(*ast.Ident)
	write, ok := loop.Body.List[0].(*ast.AssignStmt)
	if info.Uses[counter] != index || !ok || write.Tok != token.ASSIGN || len(write.Lhs) != len(write.Rhs) {
		return ""
	}
	offset := func(expr ast.Expr) int {
		access, ok := expr.(*ast.IndexExpr)
		if !ok {
			return -1
		}
		base, _ := access.X.(*ast.Ident)
		if info.Uses[base] != param {
			return -1
		}
		idx, off := access.Index, 0
		if sum, ok := idx.(*ast.BinaryExpr); ok && sum.Op == token.ADD {
			idx, off = sum.X, partitionInt(info, sum.Y)
		}
		id, _ := idx.(*ast.Ident)
		if info.Uses[id] != index || off >= step {
			return -1
		}
		return off
	}
	mapping := make([]string, step)
	for i := range mapping {
		mapping[i] = "-"
	}
	for i, lhs := range write.Lhs {
		to, from := offset(lhs), offset(write.Rhs[i])
		if to < 0 || from < 0 || mapping[to] != "-" {
			return ""
		}
		mapping[to] = strconv.Itoa(from)
	}
	return strings.Join(mapping, ",")
}

// 只认检查长度、前缀或整段二选一、遍历余段三个语句。两次切片必须使用同一个局部边界。
func sliceSite(set *token.FileSet, host *goHost, info *types.Info, names map[string]*ast.Ident, baseline bool) (goDispatchSite, string, bool) {
	var none goDispatchSite
	list := host.node.Body.List
	sig, _ := info.TypeOf(host.node.Name).(*types.Signature)
	if len(list) != 3 || sig == nil || sig.Params().Len() != 1 || sig.Results().Len() != 0 || sig.Variadic() {
		return none, "", false
	}
	param := sig.Params().At(0)
	if !types.Identical(param.Type(), types.NewSlice(types.Typ[types.Byte])) {
		return none, "", false
	}
	pre, a := list[0].(*ast.IfStmt)
	branch, b := list[1].(*ast.IfStmt)
	loop, c := list[2].(*ast.ForStmt)
	if !a || !b || !c || pre.Init != nil || pre.Else != nil || branch.Init != nil || len(branch.Body.List) != 3 {
		return none, "", false
	}
	fail, panicCall := soleCall(pre.Body)
	cond, ok := pre.Cond.(*ast.BinaryExpr)
	if !ok || cond.Op != token.NEQ || partitionInt(info, cond.Y) != 0 ||
		info.Uses[fail] != types.Universe.Lookup("panic") || len(panicCall.Args) != 1 {
		return none, "", false
	}
	message, ok := panicCall.Args[0].(*ast.BasicLit)
	if !ok || message.Kind != token.STRING {
		return none, "", false
	}
	mod, ok := cond.X.(*ast.BinaryExpr)
	if !ok || mod.Op != token.REM || !sliceLength(info, mod.X, param) {
		return none, "", false
	}
	step := partitionInt(info, mod.Y)
	if step <= 0 {
		return none, "", false
	}
	other, ok := branch.Else.(*ast.IfStmt)
	if !ok || other.Init != nil || other.Else != nil || len(other.Body.List) != 2 {
		return none, "", false
	}
	ret, ok := other.Body.List[1].(*ast.ReturnStmt)
	if !ok || len(ret.Results) != 0 {
		return none, "", false
	}
	guard, _ := branch.Cond.(*ast.Ident)
	second, _ := other.Cond.(*ast.Ident)
	first, prefix := soleCall(&ast.BlockStmt{List: branch.Body.List[1:2]})
	whole, all := soleCall(&ast.BlockStmt{List: other.Body.List[:1]})
	for _, id := range []*ast.Ident{guard, second, first, whole} {
		if id == nil || id.IsExported() || names[id.Name] == nil || info.Defs[names[id.Name]] == nil || info.Uses[id] != info.Defs[names[id.Name]] {
			return none, "", false
		}
	}
	flag, ok := info.Uses[second].(*types.Const)
	if !ok || flag.Val().Kind() != constant.Bool || constant.BoolVal(flag.Val()) == baseline ||
		guard.Name == second.Name || first.Name == whole.Name || len(all.Args) != 1 || len(prefix.Args) != 1 ||
		!types.Identical(info.TypeOf(first), sig) || !types.Identical(info.TypeOf(whole), sig) {
		return none, "", false
	}
	n, rhs := singleAssign(branch.Body.List[0], token.DEFINE)
	span, ok := rhs.(*ast.BinaryExpr)
	if !ok || span.Op != token.AND_NOT || !sliceLength(info, span.X, param) || info.Defs[n] == nil {
		return none, "", false
	}
	size := partitionInt(info, span.Y) + 1
	if size <= step || size > 64 || size%step != 0 || size&(size-1) != 0 || !types.Identical(info.Defs[n].Type(), types.Typ[types.Int]) {
		return none, "", false
	}
	out, rest := singleAssign(branch.Body.List[2], token.ASSIGN)
	head, a := prefix.Args[0].(*ast.SliceExpr)
	tail, b := rest.(*ast.SliceExpr)
	if !a || !b || head.Slice3 || head.Low != nil || tail.Slice3 || tail.High != nil || info.Uses[out] != param {
		return none, "", false
	}
	for _, expr := range []ast.Expr{all.Args[0], head.X, tail.X, head.High, tail.Low} {
		id, _ := expr.(*ast.Ident)
		wanted := types.Object(param)
		if expr == head.High || expr == tail.Low {
			wanted = info.Defs[n]
		}
		if info.Uses[id] != wanted {
			return none, "", false
		}
	}
	mapping := tailAssignment(info, loop, param, step)
	if mapping == "" {
		return none, "", false
	}
	at := func(n ast.Node) token.Position { return set.PositionFor(n.Pos(), false) }
	return goDispatchSite{
		File: host.File, Guard: guard.Name, Line: at(guard).Line, Column: at(guard).Column,
		Asm: first.Name, AsmLine: at(first).Line, AsmColumn: at(first).Column,
		Go: host.Name, GoLine: at(loop).Line, GoColumn: at(loop).Column, GoFile: host.File, GoDeclLine: at(host.node).Line,
		slicePartition: slicePartition{Whole: whole.Name, WholeGuard: second.Name, WholeLine: at(whole).Line,
			WholeColumn: at(whole).Column, PrefixBytes: size, TailBytes: step, TailMap: mapping},
	}, param.Name(), true
}
