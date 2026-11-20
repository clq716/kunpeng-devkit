package main

import (
	"strings"

	"sourcedock.dev/petrbalvin/gasm-sdk/arch"
	"sourcedock.dev/petrbalvin/gasm-sdk/ast"
)

type asmSymbol struct {
	Name    string `json:"name"`
	Package string `json:"package,omitempty"`
	ABI     string `json:"abi,omitempty"`
	Pseudo  string `json:"pseudo,omitempty"`
	Static  bool   `json:"static,omitempty"`
	Offset  int64  `json:"offset,omitempty"`
}

func symbolFacts(s *ast.Symbol) asmSymbol {
	return asmSymbol{Name: s.Name, Package: s.Pkg, ABI: s.ABI, Pseudo: s.Pseudo, Static: s.Static, Offset: s.Offset}
}

type asmOperand struct {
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

func operandFacts(o *ast.Operand, target string) asmOperand {
	a := o.Addr
	v := asmOperand{Raw: o.Raw, Base: a.Base, Index: a.Index, Scale: a.Scale, Offset: a.Offset, Shift: a.Shift}
	sym := a.Sym
	if o.Kind == ast.OpImmediate {
		v.Kind = "immediate"
		v.Float, v.Literal = o.Imm.Float, o.Imm.Str
		v.Base, v.Index, v.Scale = o.Imm.Base, o.Imm.Index, o.Imm.Scale
		if o.Imm.HasVal {
			val := o.Imm.Val
			v.Value = &val
		}
		sym = o.Imm.Sym
	} else if a.Range != nil {
		v.Kind = "register_range"
		v.Range = []string{a.Range.Lo, a.Range.Hi}
	} else if reg, ok := arch.ForArch(arch.Arch(target)).Register(o.Raw); ok {
		v.Kind, v.Register, v.Class = "register", strings.ToUpper(reg.Name), reg.Class.String()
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
	return v
}
