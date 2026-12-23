package main

import (
	"go/token"
	"strconv"
	"strings"
	"unicode/utf8"

	"sourcedock.dev/petrbalvin/gasm-sdk/arch"
	"sourcedock.dev/petrbalvin/gasm-sdk/ast"
	"sourcedock.dev/petrbalvin/gasm-sdk/parser"
)

type asmSymbol struct {
	Name    string `json:"name"`
	Package string `json:"package,omitempty"`
	Linkage string `json:"linkage,omitempty"`
	ABI     string `json:"abi,omitempty"`
	Pseudo  string `json:"pseudo,omitempty"`
	Static  bool   `json:"static,omitempty"`
	Offset  int64  `json:"offset,omitempty"`
}

// symbolFacts 将 gasm-sdk 的符号 AST 节点转换为可序列化的汇编符号元数据。
func symbolFacts(s *ast.Symbol) asmSymbol {
	symbol := asmSymbol{Name: s.Name, Package: s.Pkg, ABI: s.ABI, Pseudo: s.Pseudo, Static: s.Static, Offset: s.Offset}
	if s.Pseudo == "SB" {
		// SDK 按首个中点拆分。显式包路径内可含中点，最后一个路径分隔符后的
		// 首个中点才分隔成员，后面的接收者与方法名须作为整体保留。
		if sep := strings.LastIndex(s.Name, "∕"); sep >= 0 && s.Pkg != "" && !s.Static {
			if tail, member, ok := strings.Cut(s.Name[sep:], "·"); ok && member != "" {
				symbol.Package = s.Pkg + "·" + s.Name[:sep] + tail
				symbol.Name = member
			}
		}
		// SDK 对裸名和当前包的 ·name 都给出空 Pkg，二者的链接作用域不同。
		symbol.Linkage = "bare"
		if s.Pkg != "" || strings.HasPrefix(s.Raw, "·") {
			symbol.Linkage = "package"
		}
	}
	return symbol
}

type asmOperand struct {
	Indirect bool       `json:"indirect,omitempty"`
	Raw      string     `json:"raw"`
	Kind     string     `json:"kind"`
	Register string     `json:"register,omitempty"`
	Base     string     `json:"base,omitempty"`
	Index    string     `json:"index,omitempty"`
	Scale    int        `json:"scale,omitempty"`
	Offset   int64      `json:"offset,omitempty"`
	Symbol   *asmSymbol `json:"symbol,omitempty"`
	Range    []string   `json:"register_range,omitempty"`
	Float    string     `json:"float,omitempty"`
	Literal  string     `json:"literal,omitempty"`
	Value    *int64     `json:"value,omitempty"`
	Shift    string     `json:"shift,omitempty"`
	Class    string     `json:"register_class,omitempty"`
}

// 由 prepare.py 生成的全宽别名仅用于 AMD64 寄存器位置。原文与符号不改写。
var amd64RegisterAliases = map[string]string{}

func amd64RegisterName(raw string) string {
	if name := amd64RegisterAliases[raw]; name != "" {
		return name
	}
	return raw
}

// goRegister 识别目标架构寄存器及其类别，并补充 Go x86 汇编特有的低字节名与 EVEX X16..31/Y16..31 寄存器。
func goRegister(raw, target string) (name, class string) {
	if target == "amd64" {
		raw = amd64RegisterName(raw)
	}
	if reg, ok := arch.ForArch(arch.Arch(target)).Register(raw); ok {
		return strings.ToUpper(reg.Name), reg.Class.String()
	}
	if target != "amd64" {
		return "", ""
	}
	name = strings.ToUpper(raw)
	switch name {
	case "SIB", "DIB", "BPB", "SPB":
		return name, arch.GPRSub.String()
	}
	if len(name) == 3 && (name[0] == 'X' || name[0] == 'Y') {
		if n, err := strconv.Atoi(name[1:]); err == nil && n >= 16 && n <= 31 {
			return name, arch.Vector.String()
		}
	}
	return "", ""
}

// 由 prepare.py 根据 AMD64 语法资产填充。
var bareTailImmediate = map[string]bool{}

// Go 的旧式 AMD64 寄存器对 left:right 等价于 right, left。
// 只拆分完整的两个寄存器，不能将地址、常量或符号中的冒号当作分隔符。
func registerPair(raw string) (asmOperand, asmOperand, bool) {
	left, right, _ := strings.Cut(raw, ":")
	reg := func(text string) asmOperand {
		text = strings.TrimSpace(text)
		name, class := goRegister(text, "amd64")
		return asmOperand{Raw: text, Kind: "register", Register: name, Class: class}
	}
	a, b := reg(left), reg(right)
	return b, a, a.Register != "" && b.Register != ""
}

// SDK 不将 * 视作符号的一部分。仅去掉 CALL 的前导星号重读符号，
// 再按 SDK 的记号间空格核对完整原文，排除偏移、ABI 和尾随变址。
func indirectPackageCall(raw string) (asmOperand, bool) {
	if !strings.HasPrefix(raw, "* ·") {
		return asmOperand{}, false
	}
	tree, errs := parser.Parse("", "CALL"+raw[1:])
	if len(errs) != 0 || len(tree.Orphans) != 1 || len(tree.Decls) != 0 {
		return asmOperand{}, false
	}
	call, ok := tree.Orphans[0].(*ast.Instr)
	if !ok || len(call.Operands) != 1 {
		return asmOperand{}, false
	}
	sym := call.Operands[0].Addr.Sym
	if sym == nil || sym.Pseudo != "SB" || !token.IsIdentifier(sym.Name) ||
		len(sym.Name) != utf8.RuneCountInString(sym.Name) || raw != "* ·"+sym.Name+" ( SB )" {
		return asmOperand{}, false
	}
	s := symbolFacts(sym)
	return asmOperand{Raw: raw, Kind: "memory", Symbol: &s, Indirect: true}, true
}

// operandFacts 将 gasm-sdk 操作数节点分类为立即数、寄存器、内存、符号、寄存器区间或不透明项。
func operandFacts(o *ast.Operand, target, op string) asmOperand {
	a := o.Addr
	v := asmOperand{Raw: o.Raw, Base: a.Base, Index: a.Index, Scale: a.Scale, Offset: a.Offset, Shift: a.Shift}
	// x86 的 CALL *reg 与 CALL reg 都读取寄存器。星号不代表读内存，
	// 不改变 resolveTarget 的间接目标判定，也不适用于符号或带括号的地址。
	if rest, ok := strings.CutPrefix(o.Raw, "*"); ok && target == "amd64" && (op == "CALL" || op == "JMP") {
		reg := amd64RegisterName(strings.TrimSpace(rest))
		if name, class := goRegister(reg, target); name == reg && class == arch.GPR.String() {
			return asmOperand{Raw: o.Raw, Kind: "register", Register: name, Class: class}
		}
	}
	sym := a.Sym
	// SDK 的整数折叠只覆盖一部分位移表达式。裸寄存器、符号和普通位移继续使用原 AST。
	if target == "amd64" && o.Kind == ast.OpAddr && sym == nil {
		if prefix, _, ok := strings.Cut(o.Raw, "("); ok {
			plain := !a.HasOff && (a.Base != "" || a.Index != "")
			if a.HasOff {
				_, err := strconv.ParseUint(strings.Trim(prefix, " +-"), 0, 64)
				plain = err == nil && int64(int32(a.Offset)) == a.Offset
			}
			if !plain || a.Shift != "" {
				return amd64Displacement(o.Raw, op)
			}
		}
	}
	if o.Kind == ast.OpImmediate {
		v.Kind = "immediate"
		v.Float, v.Literal = o.Imm.Float, o.Imm.Str
		if o.Imm.Neg && v.Float != "" {
			v.Float = "-" + v.Float
		}
		v.Base, v.Index, v.Scale = o.Imm.Base, o.Imm.Index, o.Imm.Scale
		if o.Imm.HasVal {
			val := o.Imm.Val
			if o.Imm.Neg {
				val = -val
			}
			v.Value = &val
		}
		sym = o.Imm.Sym
	} else if a.Range != nil {
		v.Kind = "register_range"
		v.Range = []string{a.Range.Lo, a.Range.Hi}
	} else if name, class := goRegister(o.Raw, target); name != "" {
		v.Kind, v.Register, v.Class = "register", name, class
		return v
	} else if a.Base != "" || a.Index != "" || a.HasOff || (sym != nil && sym.Pseudo != "") {
		v.Kind = "memory"
	} else if sym != nil && a.Shift != "" && arch.ForArch(arch.Arch(target)).IsRegister(sym.Name) {
		v.Kind, v.Register = "register", strings.ToUpper(sym.Name)
		return v
	} else if sym != nil {
		v.Kind = "symbol"
	} else {
		v.Kind = "opaque"
	}
	if sym != nil {
		s := symbolFacts(sym)
		v.Symbol = &s
		if sym.HasOff {
			v.Offset = sym.Offset
		}
	}
	if target == "amd64" && (v.Kind == "immediate" || v.Symbol != nil) {
		v = amd64Scalar(v, op)
		// SDK 将末位裸整数一概折叠为立即数。除特定指令的控制字外，
		// Go 汇编器把无 $ 的数值操作数编码为绝对访存，零地址也不例外。
		if v.Kind == "immediate" && !strings.HasPrefix(v.Raw, "$") && !bareTailImmediate[op] {
			if v.Value == nil || v.Symbol != nil || v.Base != "" || v.Index != "" {
				return asmOperand{Raw: v.Raw, Kind: "opaque"}
			}
			off, ok := encodedOffset(uint64(*v.Value), op)
			if !ok {
				return asmOperand{Raw: v.Raw, Kind: "opaque"}
			}
			return asmOperand{Raw: v.Raw, Kind: "memory", Offset: off}
		}
	}
	if target == "amd64" {
		v.Base, v.Index = amd64RegisterName(v.Base), amd64RegisterName(v.Index)
	}
	return v
}
