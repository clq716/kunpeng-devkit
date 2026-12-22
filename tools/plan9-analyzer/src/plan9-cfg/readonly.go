package main

import (
	"encoding/binary"
	"encoding/hex"
	"strconv"
	"strings"

	"sourcedock.dev/petrbalvin/gasm-sdk/ast"
)

// 只收完整的无符号整数字面量，拒绝符号重定位、截断和多 token 拼接。
func staticImmediateUint(part *ast.Operand, bits int) (uint64, bool) {
	if part == nil || part.Kind != ast.OpImmediate || !part.Imm.HasVal || part.Imm.Neg || part.Imm.Sym != nil {
		return 0, false
	}
	raw, ok := strings.CutPrefix(part.Raw, "$")
	n, err := strconv.ParseUint(strings.TrimSpace(raw), 0, bits)
	return n, ok && err == nil && uint64(part.Imm.Val) == n
}

// 每个预处理单元独立求值。任一重复声明、可写表、空洞或覆盖都使该表失去资格。
func fileStaticTables(tree *ast.File) map[string]string {
	const rodata, noptr = 8, 16 // textflag.h
	type table struct {
		size    uint64
		data    []byte
		invalid bool
	}
	candidates := map[string]*table{}
	for _, decl := range tree.Decls {
		var sym *ast.Symbol
		switch d := decl.(type) {
		case *ast.Data:
			sym = d.Name
		case *ast.Globl:
			sym = d.Name
		case *ast.Text:
			sym = d.Name
		}
		if sym == nil || !sym.Static || sym.Name == "" {
			continue
		}
		name := sym.Name
		t := candidates[name]
		if t == nil {
			t = &table{}
			candidates[name] = t
		}
		if t.invalid {
			continue
		}
		s := symbolFacts(sym)
		// `name<>` 与当前包的 `·name<>` 都是文件局部符号，只是链接名不同；带显式包路径或 ABI 选择器的不收。
		if (s.Linkage != "bare" && s.Linkage != "package") || s.Package != "" || s.ABI != "" {
			t.invalid = true
			continue
		}
		switch d := decl.(type) {
		case *ast.Globl:
			n, ok := staticImmediateUint(d.Size, 64)
			// 只接受省略偏移或显式 +0，不能把表达式求值后的零当作同一声明。SDK 已剥掉当前包的前导中点，比对原文时补回。
			raw := strings.TrimPrefix(sym.Raw, "·")
			base := !sym.HasOff || (sym.Offset == 0 && raw == name+"<>+0(SB)")
			t.invalid = t.size != 0 || !base || !ok || n == 0 || n > 64 ||
				(d.FlagVal != rodata && d.FlagVal != rodata|noptr)
			t.size = n
		case *ast.Data:
			w := d.Width
			if (w != 1 && w != 2 && w != 4 && w != 8) || !sym.HasOff || sym.Offset != int64(len(t.data)) || len(t.data)+w > 64 {
				t.invalid = true
				continue
			}
			value, ok := staticImmediateUint(d.Value, w*8)
			if !ok {
				t.invalid = true
				continue
			}
			var encoded [8]byte
			binary.LittleEndian.PutUint64(encoded[:], value)
			t.data = append(t.data, encoded[:w]...)
		case *ast.Text:
			t.invalid = true
		}
	}
	tables := map[string]string{}
	for k, t := range candidates {
		if !t.invalid && t.size > 0 && t.size == uint64(len(t.data)) {
			tables[k] = hex.EncodeToString(t.data)
		}
	}
	return tables
}

// 复用已提取的访存符号。没有引用只读表的函数不扩大其导出记录。
func attachStaticTables(funcs []function, tree *ast.File) {
	tables := fileStaticTables(tree)
	if len(tables) == 0 {
		return
	}
	for i := range funcs {
		f := &funcs[i]
		for _, b := range f.Blocks {
			for _, ins := range b.Instructions {
				for _, a := range ins.Operands {
					s := a.Symbol
					if a.Kind != "memory" || s == nil || !s.Static || (s.Linkage != "bare" && s.Linkage != "package") ||
						s.Package != "" || s.ABI != "" || tables[s.Name] == "" {
						continue
					}
					if f.StaticBytes == nil {
						f.StaticBytes = map[string]string{}
					}
					f.StaticBytes[s.Name] = tables[s.Name]
				}
			}
		}
	}
}
