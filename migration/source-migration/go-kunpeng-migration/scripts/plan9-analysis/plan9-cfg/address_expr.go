package main

import (
	"strconv"
	"strings"
	"unicode/utf8"

	"sourcedock.dev/petrbalvin/gasm-sdk/arch"
	"sourcedock.dev/petrbalvin/gasm-sdk/lexer"
	"sourcedock.dev/petrbalvin/gasm-sdk/token"
)

// 仅解析已展开的整数位移。cmd/asm 使用 uint64 运算，左右移的右操作数分别为 factor 和 term。
type displacement struct{ rest []token.Token }

func (p *displacement) take() string {
	if len(p.rest) == 0 {
		return ""
	}
	t := p.rest[0].Text
	p.rest = p.rest[1:]
	return t
}

func (p *displacement) factor(depth int) (uint64, bool) {
	if depth > 64 || len(p.rest) == 0 {
		return 0, false
	}
	kind := p.rest[0].Kind
	t := p.take()
	switch t {
	case "(":
		v, ok := p.expr(depth + 1)
		return v, ok && p.take() == ")"
	case "+", "-", "~":
		v, ok := p.factor(depth + 1)
		if t == "-" {
			v = -v
		}
		if t == "~" {
			v = ^v
		}
		return v, ok
	}
	switch kind {
	case token.Number:
		v, err := strconv.ParseUint(t, 0, 64)
		return v, err == nil
	case token.Rune:
		str, err := strconv.Unquote(t)
		r, n := utf8.DecodeRuneInString(str)
		return uint64(r), err == nil && n == len(str) && !(n == 1 && r == utf8.RuneError)
	}
	return 0, false
}

func (p *displacement) term(depth int) (uint64, bool) {
	v, ok := p.factor(depth)
	for ok && len(p.rest) > 0 {
		op := p.rest[0].Text
		switch op {
		case "*", "/", "%", "&", "<<", ">>":
			p.take()
		default:
			return v, true
		}
		var w uint64
		if op == ">>" {
			w, ok = p.term(depth + 1)
		} else {
			w, ok = p.factor(depth)
		}
		if !ok {
			return 0, false
		}
		switch op {
		case "*":
			v *= w
		case "&":
			v &= w
		case "/", "%":
			if int64(v) < 0 || w == 0 {
				return 0, false
			}
			if op == "/" {
				v /= w
			} else {
				v %= w
			}
		case "<<":
			return v << w, int64(w) >= 0
		case ">>":
			if int64(v) < 0 || int64(w) < 0 {
				return 0, false
			}
			v >>= w
		}
	}
	return v, ok
}

func (p *displacement) expr(depth int) (uint64, bool) {
	v, ok := p.term(depth)
	for ok && len(p.rest) > 0 {
		op := p.rest[0].Text
		if op != "+" && op != "-" && op != "|" && op != "^" {
			break
		}
		p.take()
		var w uint64
		w, ok = p.term(depth)
		switch op {
		case "+":
			v += w
		case "-":
			v -= w
		case "|":
			v |= w
		case "^":
			v ^= w
		}
	}
	return v, ok
}

// SDK 可能只折叠原始写法的一部分。用同一个有界语法核验完整表达式和后缀。
func parseDisplacement(raw string) displacement {
	if len(raw) > 4096 {
		return displacement{}
	}
	tokens := lexer.Tokenize(raw)
	if len(tokens) > 513 {
		return displacement{}
	}
	return displacement{tokens[:len(tokens)-1]}
}

// AMD64 编码需要有符号 32 位位移，cmd/internal/obj/x86 仅允许 LEAL 截断高位。
func encodedOffset(v uint64, op string) (int64, bool) {
	off := int64(int32(v))
	return off, op == "LEAL" || off == int64(v)
}

func amd64Scalar(old asmOperand, op string) asmOperand {
	raw := old.Raw
	runeLiteral := old.Kind == "immediate" && len(old.Literal) >= 2 &&
		strings.HasPrefix(old.Literal, "'") && strings.HasSuffix(old.Literal, "'")
	if !strings.ContainsAny(raw, "+-*/%<>|^~&'(") || old.Float != "" || (old.Literal != "" && !runeLiteral) {
		return old
	}
	unknown := asmOperand{Raw: raw, Kind: "opaque"}
	p := parseDisplacement(raw)
	if len(p.rest) == 0 {
		return unknown
	}
	if p.rest[0].Text == "$" {
		p.take()
	}
	if len(p.rest) == 0 {
		return unknown
	}
	named := p.rest[0].Kind == token.Ident
	if named {
		if old.Symbol == nil {
			return unknown
		}
		p.take()
		if len(p.rest) > 0 && p.rest[0].Text == "<" {
			p.take()
			if old.Symbol.ABI != "" && p.take() != old.Symbol.ABI {
				return unknown
			}
			if p.take() != ">" {
				return unknown
			}
		}
		if len(p.rest) == 0 || (p.rest[0].Text != "+" && p.rest[0].Text != "-") {
			return old
		}
	}
	v, ok := p.expr(0)
	if !ok {
		return unknown
	}
	if !named && len(p.rest) == 0 {
		value := int64(v)
		return asmOperand{Raw: raw, Kind: "immediate", Value: &value}
	}
	if !named && old.Symbol == nil {
		addr := amd64Displacement(strings.TrimSpace(strings.TrimPrefix(raw, "$")), op)
		if addr.Kind != "memory" {
			return unknown
		}
		addr.Raw, addr.Kind = raw, "immediate"
		addr.Value = &addr.Offset
		return addr
	}
	if old.Symbol == nil || p.take() != "(" {
		return unknown
	}
	pseudo := p.take()
	if (pseudo != "SB" && pseudo != "SP" && pseudo != "FP" && pseudo != "PC") || p.take() != ")" {
		return unknown
	}
	offset, ok := encodedOffset(v, op)
	if !ok {
		return unknown
	}
	if len(p.rest) > 0 {
		if p.take() != "(" || !p.index(&old, p.take()) {
			return unknown
		}
	}
	old.Symbol.Offset, old.Symbol.Pseudo, old.Offset = offset, pseudo, offset
	if old.Kind == "symbol" {
		old.Kind = "memory"
	}
	if !named {
		old.Value = &offset
	}
	return old
}

func isAMD64GPR(name string) bool {
	r, ok := arch.ForArch(arch.AMD64).Register(name)
	return ok && r.Name == name && r.Class == arch.GPR
}

func (p *displacement) index(result *asmOperand, reg string) bool {
	reg = amd64RegisterName(reg)
	if p.take() != "*" || !isAMD64GPR(reg) || reg == "SP" {
		return false
	}
	scale := p.take()
	if len(scale) != 1 || !strings.Contains("1248", scale) || p.take() != ")" || len(p.rest) != 0 {
		return false
	}
	result.Index, result.Scale = reg, int(scale[0]-'0')
	return true
}

// amd64 仅接受闭合的常量表达式加通用寄存器基址或缩放索引。
func amd64Displacement(raw, op string) asmOperand {
	unknown := asmOperand{Raw: raw, Kind: "opaque"}
	p := parseDisplacement(raw)
	v, ok := p.expr(0)
	off, fits := encodedOffset(v, op)
	if !ok || !fits || p.take() != "(" {
		return unknown
	}
	result := asmOperand{Raw: raw, Kind: "memory", Offset: off}
	reg := amd64RegisterName(p.take())
	if !isAMD64GPR(reg) {
		return unknown
	}
	if len(p.rest) > 0 && p.rest[0].Text == ")" {
		p.take()
		result.Base = reg
		if len(p.rest) == 0 {
			return result
		}
		if p.take() != "(" {
			return unknown
		}
		reg = p.take()
	}
	if !p.index(&result, reg) {
		return unknown
	}
	return result
}
