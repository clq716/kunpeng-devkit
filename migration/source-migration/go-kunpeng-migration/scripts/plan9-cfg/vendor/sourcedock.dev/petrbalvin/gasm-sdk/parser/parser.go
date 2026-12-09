// Copyright (c) 2026 Petr Balvín <opensource@petrbalvin.org> (https://petrbalvin.org)
// SPDX-License-Identifier: BSD-3-Clause

// Package parser turns a GAsm token stream into an abstract syntax tree.  It
// is line-oriented, matching how the Plan 9 assembler itself reads a file,
// and tolerant: a malformed line is reported as an error but never aborts
// the parse of the rest of the file.  ParseWithOptions enables the
// preprocessor the assembly path needs: #define and #include expansion,
// the #ifdef family and constant-expression folding in operands.
package parser

import (
	"errors"
	"fmt"
	"math"
	"strconv"
	"strings"

	"sourcedock.dev/petrbalvin/gasm-sdk/ast"
	"sourcedock.dev/petrbalvin/gasm-sdk/lexer"
	"sourcedock.dev/petrbalvin/gasm-sdk/token"
)

// Error is a single parse diagnostic.
type Error struct {
	Pos token.Position
	Msg string
}

func (e Error) Error() string {
	return e.Pos.String() + ": " + e.Msg
}

// Parse scans and parses src, returning the file and any diagnostics.  The
// returned file is usable even when errors is non-empty.
func Parse(path, src string) (*ast.File, []error) {
	tokens := lexer.Tokenize(src)
	p := &state{path: path}
	p.parse(statementLines(tokens))
	return p.file, p.errs
}

// state carries the mutable context for one parse.
type state struct {
	path string
	file *ast.File
	errs []error

	// expand records the assembly path (ParseWithOptions with Expand): the
	// one view of a file that must reject what the toolchain's assembler
	// rejects.  The tooling view (checker, formatter, language server) stays
	// tolerant and reports through its own diagnostics instead.
	expand bool

	curText *ast.Text // the TEXT body labels/instructions attach to
	pending []string  // comment lines awaiting a TEXT to become its Doc

	// verdictLines are the lines the toolchain's parse answered already,
	// whichever half of the front end answered: the expansion seeds the set
	// before the parse reads a line, and every verdict checks and records
	// its line here.  The toolchain's parse reports one error per line
	// ("Only one error per line", cmd/asm/internal/asm/parse.go), so a line
	// whose two operands both trail their float, or whose expansion dangled
	// beside a direct tail on another line, answers once.
	verdictLines map[int]bool
}

// operandEndVerdict reports the toolchain's verdict for an immediate whose
// floating-point literal is not the operand's end, "expected end of operand,
// found <token>" word for word (measured on go tool asm, arm64 and amd64
// alike, in instruction and DATA position), at the first trailing token.
// A trailing identifier the lexer folded onto a leading period names the
// period the toolchain's own scanner isolates, so it is the period it
// answers for.  One report per line, the toolchain's own error latch shared
// with the expansion's verdicts, and the assembly path alone: the tooling
// view keeps its tolerant tree for its own diagnostics, the float still
// recorded verbatim as it always was.
func (p *state) operandEndVerdict(pos token.Position, found string) {
	if !p.expand || p.verdictLines[pos.Line] {
		return
	}
	p.verdictLines[pos.Line] = true
	p.errorf(pos, "expected end of operand, found %s", found)
}

// symbolTailVerdict reports the toolchain's verdict for the tail a closed
// symbol reference cannot take, "expected '(', found <token>" word for word
// (measured on go tool asm, go1.27.3, arm64 and amd64 alike, at the tail's
// first token, in instruction, immediate, DATA value and directive name
// position): the reference's parse expects the one index group's '(' behind
// it and answers for the token it finds instead, named as the toolchain's
// own scanner spells it.  One report per line, the same latch the float
// tail and the expansion's verdicts share, and the assembly path alone: the
// tooling view keeps its tolerant tree, the tail verbatim in Raw as it
// always kept it.
func (p *state) symbolTailVerdict(pos token.Position, found string) {
	if !p.expand || p.verdictLines[pos.Line] {
		return
	}
	p.verdictLines[pos.Line] = true
	p.errorf(pos, "expected '(', found %s", found)
}

// directiveVerdict reports one of the directive's own toolchain sentences,
// the count complaints, the missing name, the frame checks and the width
// gates: on the assembly path latched to the one report per line the
// toolchain's own error latch gives ("Only one error per line", cmd/asm
// internal/asm/parse.go), so a count the splitter's sentence preceded
// stays unreported beside it; on the tooling path reported
// unconditionally, exactly as these sentences always answered there.
func (p *state) directiveVerdict(pos token.Position, format string, args ...any) {
	if !p.expand {
		p.errorf(pos, format, args...)
		return
	}
	if p.verdictLines[pos.Line] {
		return
	}
	p.verdictLines[pos.Line] = true
	p.errorf(pos, format, args...)
}

// splitVerdict answers the statement splitter's own sentence for a
// directive tail, "missing operand" for the separator an empty operand
// sits beside and "invalid ':' in operand" for the second top-level
// colon: the toolchain's splitter raises the sentence mid-statement and
// its error latch leaves it the line's only answer, measured on go tool
// asm, go1.27.3, amd64 and arm64 alike.  The assembly path alone, like
// the other verdicts: the tooling view keeps its tolerant tree, the empty
// operand visible only in the count the read answers.
func (p *state) splitVerdict(pos token.Position, msg string) {
	if !p.expand || msg == "" || p.verdictLines[pos.Line] {
		return
	}
	p.verdictLines[pos.Line] = true
	p.errorf(pos, "%s", msg)
}

func (p *state) errorf(pos token.Position, format string, args ...any) {
	p.errs = append(p.errs, Error{Pos: pos, Msg: fmt.Sprintf(format, args...)})
}

// splitLines groups the token stream into lines, dropping the Newline tokens.
// A line is a contiguous span of the stream (the Newlines are the only
// dropped tokens, and the EOF ends the walk), so the lines are sliced, never
// copied, exactly like the expansion path's own splitOnSemicolons.
func splitLines(tokens []token.Token) [][]token.Token {
	n := 1
	for _, t := range tokens {
		if t.Kind == token.EOF {
			break
		}
		if t.Kind == token.Newline {
			n++
		}
	}
	lines := make([][]token.Token, 0, n)
	start := 0
	for i, t := range tokens {
		switch t.Kind {
		case token.EOF:
			if i > start {
				lines = append(lines, tokens[start:i])
			}
			return lines
		case token.Newline:
			lines = append(lines, tokens[start:i])
			start = i + 1
		}
	}
	if start < len(tokens) {
		lines = append(lines, tokens[start:])
	}
	return lines
}

// statementLines turns the token stream into the logical lines the parser
// reads: physical lines split at the ';' statement separators, exactly the
// way the expansion path treats the expanded bodies.  The runtime writes
// "ROLQ $3, DI; ROLQ $13, DI" and "REP; MOVSB" in plain files, and the
// separator carries no meaning beyond the break.  Comments are statement
// text, not structure: the lexer delivers a whole comment as one token, so
// a ';' inside a comment is never a separator; a comment after a statement
// stays on that statement's line; and a comment that sits between
// statements (the runtime's "NO_LOCAL_POINTERS; /* … */" style) stands as
// its own logical line, like a whole-line comment.
func statementLines(tokens []token.Token) [][]token.Token {
	// A line is a contiguous span of the stream: only the separators and the
	// terminator sit between two kept tokens, and they delimit the runs rather
	// than join across them.  The trailing EOF is therefore sliced away; an EOF
	// a caller has stitched into the middle of a run is the one shape that
	// leaves a hole, and its line alone pays the filtered copy the builder paid
	// for every line before.  The outer slice is sized from an upper bound on
	// the flushes (a separator, a comment, the final flush), so the lines
	// never travel through append's doubling chain either.
	n := 1
	for _, t := range tokens {
		switch t.Kind {
		case token.Newline, token.Semicolon, token.Comment:
			n++
		}
	}
	out := make([][]token.Token, 0, n)
	start, hole := -1, -1
	flush := func(end int) {
		if start < 0 {
			return
		}
		if hole < 0 {
			out = append(out, tokens[start:end])
		} else {
			line := make([]token.Token, 0, end-start)
			for _, t := range tokens[start:end] {
				if t.Kind != token.EOF {
					line = append(line, t)
				}
			}
			out = append(out, line)
		}
		start, hole = -1, -1
	}
	for i, t := range tokens {
		switch t.Kind {
		case token.EOF:
			// The stream's terminator is not statement content.
			if start >= 0 && hole < 0 {
				hole = i
			}
		case token.Newline, token.Semicolon:
			flush(i)
		case token.Comment:
			if start >= 0 {
				flush(i + 1)
			} else {
				out = append(out, tokens[i:i+1])
			}
		default:
			if start < 0 {
				start = i
			}
		}
	}
	flush(len(tokens))
	return out
}

func (p *state) parse(lines [][]token.Token) {
	p.file = &ast.File{Path: p.path, Macros: map[string]bool{}}
	for _, line := range lines {
		if len(line) == 0 {
			// Blank line: a comment block ends here only if it was not
			// directly preceding a declaration; keep pending doc intact
			// across a single blank line is not desired, so reset.
			p.pending = nil
			continue
		}
		p.parseLine(line)
	}
}

func (p *state) parseLine(line []token.Token) {
	first := line[0]

	// A lone comment accumulates as documentation for a following TEXT.
	if len(line) == 1 && first.Kind == token.Comment {
		p.pending = append(p.pending, commentText(first.Text))
		return
	}

	// Preprocessor line.
	if first.Kind == token.Hash {
		p.parsePreproc(line)
		p.pending = nil
		return
	}

	// Directives and instructions are identified by a leading identifier.
	if first.Kind == token.Ident {
		switch first.Text {
		case "TEXT":
			p.parseText(line)
			return
		case "GLOBL":
			p.file.Decls = append(p.file.Decls, p.parseGlobl(line))
			p.curText = nil
			p.pending = nil
			return
		case "DATA":
			p.file.Decls = append(p.file.Decls, p.parseData(line))
			p.curText = nil
			p.pending = nil
			return
		}

		// Label (ident immediately followed by a colon).  Stacked labels
		// share one line ("a: b: MOVQ …"): each peels off as its own Label,
		// the same statement sequence the canonical layout puts on separate
		// lines, so a file and its formatted image parse alike.  A directive
		// never peels: it stays with the instruction parse, as in the
		// formatter's label handling.
		if len(line) >= 2 && line[1].Kind == token.Colon {
			rest := line
			for len(rest) >= 2 && rest[0].Kind == token.Ident && rest[1].Kind == token.Colon &&
				!isDirective(rest[0].Text) {
				p.addStmt(&ast.Label{Name: rest[0], Colon: rest[1]})
				rest = rest[2:]
			}
			if len(rest) > 0 {
				p.parseInstr(rest)
			}
			p.pending = nil
			return
		}

		// Otherwise it is an instruction.
		p.parseInstr(line)
		p.pending = nil
		return
	}

	p.errorf(first.Pos, "unexpected token %s at start of line", first.Kind)
	p.pending = nil
}

// isDirective reports whether the identifier names a top-level declaration
// directive rather than an instruction or a label.
func isDirective(s string) bool {
	return s == "TEXT" || s == "DATA" || s == "GLOBL"
}

func (p *state) addStmt(s ast.Stmt) {
	if p.curText != nil {
		p.curText.Body = append(p.curText.Body, s)
		return
	}
	p.file.Orphans = append(p.file.Orphans, s)
}

func (p *state) parsePreproc(line []token.Token) {
	hash := line[0]
	if len(line) >= 3 && line[1].Kind == token.Ident && line[1].Text == "include" &&
		line[2].Kind == token.String {
		p.file.Decls = append(p.file.Decls, &ast.Include{
			Hash:   hash,
			Name:   line[1],
			Header: line[2],
		})
		return
	}
	// Record macro names so vet can recognise their invocations.
	if len(line) >= 3 && line[1].Kind == token.Ident && line[1].Text == "define" &&
		line[2].Kind == token.Ident {
		p.file.Macros[line[2].Text] = true
	}
	p.file.Decls = append(p.file.Decls, &ast.Preproc{
		Hash: hash,
		Raw:  joinRaw(line[1:]),
	})
}

func (p *state) parseText(line []token.Token) {
	text := &ast.Text{Keyword: line[0]}
	if len(p.pending) > 0 {
		text.Doc = strings.Join(p.pending, "\n")
	}
	p.pending = nil

	rest := line[1:]
	// The tail splits into the toolchain's comma-and-colon operands, the
	// square brackets nesting beside the parentheses: with two or three
	// groups the first is the flags expression and the last the frame; any
	// other count is the toolchain's own complaint, and zero operands is
	// the same count complaint, its asmText demanding two or three operands
	// beside the name.  A wrong count is the one sentence the line gets,
	// the toolchain's early return, and the splitter's own sentence for the
	// tail (the missing operand an empty group sits beside, the second
	// top-level colon) precedes it as the toolchain's error latch leaves
	// it.  One operand is the frame alone, whatever it starts with, so a
	// malformed frame takes the frame diagnostic and never reads as flags.
	// A trailing comment ends the operands and never joins them; a comment
	// mid-header is the statement boundary the statement reader has always
	// made of it.  Beside the offset verdict the leftover operands stay
	// silent: the prefix parse leaves them misaligned, and one sentence
	// answers the line.  The count itself runs on the pre-strip tail, so a
	// symbol prefix the offset's float breaks cannot miscount the operands
	// behind it.
	tailOps, tailVerdict := splitDirectiveOperands(rest)
	p.splitVerdict(line[0].Pos, tailVerdict)
	countOK := len(tailOps) >= 2 && len(tailOps) <= 3
	if !countOK {
		p.directiveVerdict(line[0].Pos, "expect two or three operands for TEXT")
	}
	nameGroup, _ := splitFirstDirectiveComma(rest)
	badOffset := p.reportSymbolOffsetVerdict(nameGroup)
	sym, n := parseSymbolPrefix(rest)
	if sym == nil {
		p.directiveVerdict(line[0].Pos, "TEXT missing a symbol name")
		// Keep the decl in the tree with a placeholder name: vet and
		// LSP dereference Name on every parsed TEXT, so the file must stay
		// usable alongside its errors.
		sym = &ast.Symbol{Pos: line[0].Pos, Raw: "?", Name: "?"}
	}
	text.Name = sym
	// A reference the name closed with a tail behind it answers the
	// toolchain's tail sentence at the tail's first token, and only then:
	// the toolchain splits the operands before it reads any of them, so a
	// wrong count is the one sentence the line gets ("TEXT y(SB).H" answers
	// the count complaint, "TEXT y(SB).H, NOSPLIT, $0" the tail's, measured
	// on go tool asm, go1.27.3, both architectures), and the offset's float
	// choke is the earlier verdict of the reference's own evaluation.  The
	// left-over operands stay silent beside it, the prefix parse having
	// left them misaligned.
	badTail := countOK && !badOffset && n > 0 && p.reportSymbolTailVerdict(rest[n:])
	rest = skipComma(rest[n:])
	// The reads after the name re-split the tail silently: the verdicts
	// belong to the one whole-tail split above, the toolchain's handlers
	// reading the slices its splitter already delivered.
	ops, _ := splitDirectiveOperands(rest)
	var frame []token.Token
	if !badOffset && !badTail {
		switch {
		case len(ops) == 2:
			if countOK {
				text.Flags, text.FlagVal = p.evalFlags(flagsOperand(ops[0]), false, "TEXT")
			}
			frame = expandFlagConstants(ops[1])
		case len(ops) == 1:
			frame = expandFlagConstants(ops[0])
		}
		if countOK && len(frame) > 0 && frame[0].Kind != token.Dollar {
			p.directiveVerdict(line[0].Pos, "TEXT frame size must be an immediate constant")
			frame = nil
		}
	}

	// Frame: $[-]number ; optional args: -number.  The Go runtime writes
	// zero frames with an explicit sign ("$-0-24"), so the number may carry
	// one.  Whatever remains after the header is the body and is parsed by
	// the caller.  A tail behind the frame number must be exactly one
	// minus sign and one number, the toolchain's asmText closing the
	// "$frameSize-argSize" pair; anything else it answers with its own
	// argument-size sentence, and so does this.
	if len(frame) > 0 && frame[0].Kind == token.Dollar {
		rest = frame
		n := 1
		neg := false
		if n < len(rest) && (rest[n].Kind == token.Minus || rest[n].Kind == token.Plus) {
			neg = rest[n].Kind == token.Minus
			n++
		}
		if n < len(rest) && rest[n].Kind == token.Number {
			val := parseInt(rest[n].Text)
			if neg {
				val = -val
			}
			text.Frame = &ast.Operand{
				Kind: ast.OpImmediate,
				Imm:  ast.Immediate{Val: val, HasVal: true},
				Raw:  joinRaw(rest[:n+1]),
				Pos:  rest[0].Pos,
			}
			// The argument area: a minus sign followed by a number.
			switch {
			case n+2 < len(rest) && rest[n+1].Kind == token.Minus && rest[n+2].Kind == token.Number:
				text.Args = &ast.Operand{
					Kind: ast.OpImmediate,
					Imm:  ast.Immediate{Val: parseInt(rest[n+2].Text), HasVal: true},
					Raw:  "-" + rest[n+2].Text,
					Pos:  rest[n+1].Pos,
				}
			case n+1 < len(rest):
				if countOK {
					p.directiveVerdict(rest[n+1].Pos, "argument size must be of form -integer")
				}
			}
		} else {
			p.directiveVerdict(rest[0].Pos, "TEXT frame size must be an immediate constant")
		}
	}

	// The toolchain's own TEXT diagnostics over the evaluated flags
	// (cmd/asm/internal/asm/asm.go asmText, and the frame check its arm64
	// backend raises): an ABIInternal symbol must not grow the stack, and
	// NOFRAME reserves no frame at all, so a declared frame contradicts it.
	// Both belong to the assembly path; the tooling view reports the frame
	// case through vet's own advisory instead.
	if p.expand {
		if text.Name.ABI == "ABIInternal" && text.FlagVal&flagNOSPLIT == 0 {
			p.errorf(line[0].Pos, "TEXT %q: ABIInternal requires NOSPLIT", text.Name.Name)
		}
		if text.FlagVal&flagNOFRAME != 0 && text.Frame != nil &&
			text.Frame.Imm.HasVal && text.Frame.Imm.Val > 0 {
			p.errorf(text.Frame.Pos, "NOFRAME functions must have a frame size of 0, not %d",
				text.Frame.Imm.Val)
		}
	}

	p.file.Decls = append(p.file.Decls, text)
	p.curText = text
}

func (p *state) parseGlobl(line []token.Token) *ast.Globl {
	g := &ast.Globl{Keyword: line[0]}
	rest := skipComma(line[1:])
	// The tail splits the TEXT one's way, the splitter's own sentence
	// preceding the count complaint as the toolchain's error latch leaves
	// it.
	gOps, gVerdict := splitDirectiveOperands(rest)
	p.splitVerdict(line[0].Pos, gVerdict)
	// The toolchain's asmGlobl demands two or three operands beside the
	// name (the optional flags expression and the size), and answers every
	// other count with its own sentence before it looks at any operand:
	// the missing size of "GLOBL x(SB), RODATA" and the fourth operand of
	// "GLOBL x(SB), $8, $8, $8, $8" are this complaint, not a size one.
	// A wrong count is the one sentence the line gets, the toolchain's
	// early return.
	countOK := len(gOps) >= 2 && len(gOps) <= 3
	if !countOK {
		p.directiveVerdict(line[0].Pos, "expect two or three operands for GLOBL")
	}
	nameGroup, _ := splitFirstDirectiveComma(rest)
	badOffset := p.reportSymbolOffsetVerdict(nameGroup)
	sym, n := parseSymbolPrefix(rest)
	if sym == nil {
		// A usable tree without a name cannot be had, and vet and LSP
		// dereference Name on every parsed GLOBL, so the decl keeps a
		// placeholder beside its error, exactly as TEXT does.
		p.directiveVerdict(line[0].Pos, "GLOBL missing a symbol name")
		sym = &ast.Symbol{Pos: line[0].Pos, Raw: "?", Name: "?"}
	}
	g.Name = sym
	// The name group's tail verdict, the TEXT one's twin: reported only
	// when the count is right, the toolchain splitting the operands before
	// it reads any ("GLOBL y(SB).H" answers the count complaint, "GLOBL
	// y(SB).H, $8" the tail's, measured on go tool asm, go1.27.3, both
	// architectures), and beside the offset's float choke, the reference's
	// own evaluation speaking first.  The flag and size reads keep their
	// silence behind it.
	badTail := countOK && !badOffset && n > 0 && p.reportSymbolTailVerdict(rest[n:])
	rest = skipComma(rest[n:])
	// Flags are identifiers (RODATA, DUPOK) or legacy numeric constants
	// (2, 8, 9, 10) from runtime/textflag.h.  The toolchain evaluates the
	// operand as one constant expression, so every name is validated here
	// and the whole operand folds to g.FlagVal; Flags keeps the atoms as
	// written, the numeric spellings being data-side combinations the
	// link layer reads back.  The size is the last operand, its known
	// flag names expanded to their constants first (the toolchain's lexer
	// expands textflag.h ahead of the parse, so "$NOPTR" sizes a symbol
	// at 16); a third operand's excess is the toolchain's own silence.
	// Beside the offset or tail verdict the leftover operands stay silent:
	// the prefix parse leaves them misaligned, and one sentence answers
	// the line.  The re-split reads the tail silently, the verdicts
	// belonging to the one whole-tail split above.
	ops, _ := splitDirectiveOperands(rest)
	switch {
	case len(ops) >= 2:
		if !badOffset && !badTail && countOK {
			g.Flags, g.FlagVal = p.evalFlags(flagsOperand(ops[0]), true, "GLOBL")
		}
		if !badTail {
			g.Size = p.parseOperand(expandFlagConstants(ops[1]), false)
		}
	case len(ops) == 1:
		if !badTail {
			g.Size = p.parseOperand(expandFlagConstants(ops[0]), false)
		}
	}
	return g
}

func (p *state) parseData(line []token.Token) *ast.Data {
	d := &ast.Data{Keyword: line[0]}
	rest := line[1:]

	// The toolchain's asmData demands exactly two operands, the symbol and
	// its value, and answers every other count with its own sentence
	// before it looks at either: the value-less "DATA x<>+0(SB)/4" and
	// the third operand of "DATA x<>+0(SB)/4, $1, $2" are this complaint,
	// and the one sentence the line gets, the toolchain's early return.
	// The tail splits the TEXT and GLOBL tails' way, the splitter's own
	// sentence preceding the count complaint as the toolchain's error
	// latch leaves it, and the count runs on the groups that survived, an
	// empty group never being one the toolchain appends.
	dOps, dVerdict := splitDirectiveOperands(rest)
	p.splitVerdict(line[0].Pos, dVerdict)
	countOK := len(dOps) == 2
	if !countOK {
		p.directiveVerdict(line[0].Pos, "expect two operands for DATA")
	}

	// The name may carry a /width suffix: ·idx+0(SB)/4.  Split it off the
	// symbol group that precedes the first operand's end, a top-level
	// comma and a top-level colon both ending it, then answer the width
	// gates asmData answers on the raw operand, in its order and ahead of
	// the address parse its gates precede: the /size end check, then the
	// Atoi verdict on the spelling the check accepted, where the same line
	// behind an offset float answers the width sentence and never the
	// offset's (measured on go tool asm, go1.27.3, GOARCH=amd64 and arm64
	// alike).  The width itself is not optional: asmData demands the
	// "/size" suffix and answers its absence with its own sentence before
	// the value is ever read, so it is also the one sentence a name gets
	// without the suffix whatever its middle carries ("DATA y(SB).H, $1"
	// and "DATA y(SB)/4.H, $1" answer the width complaint, "DATA
	// y(SB).H/4, $1" the tail's).  Both sentences share the
	// one-error-per-line latch, and the offset's evaluation follows them
	// latched the same way, so a width sentence is the one sentence the
	// line gets, the toolchain's early return answering the rest.  The
	// assembly view alone: the tooling view reports the width through vet's
	// own data-width advisory, the flags verdicts' split.
	nameGroup, valuePart := splitFirstDirectiveComma(rest)
	nameGroup, width, sz, hasWidth := splitTrailingWidth(nameGroup)
	if p.expand && countOK {
		if !hasWidth {
			p.directiveVerdict(line[0].Pos, "expect /size for DATA argument")
		} else if _, err := strconv.Atoi(sz.Text); err != nil {
			p.directiveVerdict(sz.Pos, "bad size for DATA argument: %q", sz.Text)
		}
	}
	badOffset := countOK && p.reportSymbolOffsetVerdict(nameGroup)
	sym, n := parseSymbolPrefix(nameGroup)
	if sym == nil {
		// Same contract as TEXT and GLOBL: the tree stays usable beside its
		// error, because downstream tools dereference Name unconditionally.
		p.directiveVerdict(line[0].Pos, "DATA missing a symbol name")
		sym = &ast.Symbol{Pos: line[0].Pos, Raw: "?", Name: "?"}
	}
	d.Name = sym
	d.Width = width
	// The name group's tail verdict, the TEXT and GLOBL ones' sibling:
	// reported only when the count is right and the width suffix is
	// present, the toolchain checking the /size on the raw operand before
	// the address parse reads any of it, and beside the offset's float
	// choke, the reference's own evaluation speaking first.  The value read
	// keeps its silence behind it, the one sentence answering the line.
	badTail := countOK && hasWidth && !badOffset && n > 0 && p.reportSymbolTailVerdict(nameGroup[n:])
	if len(valuePart) > 0 && !badTail {
		d.Value = p.parseOperand(expandFlagConstants(stripComment(valuePart)), false)
	}
	return d
}

func (p *state) parseInstr(line []token.Token) {
	body, comment := splitTrailingComment(line)
	if len(body) == 0 {
		return
	}
	instr := &ast.Instr{Mnemonic: body[0], Comment: comment}
	grps, verdict := splitOperands(body[1:])
	p.splitVerdict(instr.Mnemonic.Pos, verdict)
	for i, grp := range grps {
		// Only the final operand slot may carry a bare constant: the
		// toolchain reads the trailing 1 of CMPSD X1, X0, 1 as $1
		// (math/floor_amd64.s), while an earlier bare number names an
		// absolute address, a form this parser keeps out of the tree.
		if op := p.parseOperand(grp, i == len(grps)-1); op != nil {
			instr.Operands = append(instr.Operands, op)
		}
	}
	p.addStmt(instr)
}

// --- symbol parsing ---------------------------------------------------------

var pseudoRegs = map[string]bool{"FP": true, "SP": true, "SB": true, "PC": true}

// symbolOffsetFloatVerdict answers the toolchain's factor rejection for a
// symbol reference's offset expression: the offset must fold over integers
// (parseSymbolPrefix's fold), and a floating-point literal inside it
// (v<>+1.5(SB)) is the token factor stops at, "unexpected 1.5 evaluating
// expression" (cmd/asm parse.go).  It returns the literal only when the fold
// fails on one; an offset whose fold fails with no literal in it is a
// different verdict, outside this predicate.
func symbolOffsetFloatVerdict(g []token.Token) (token.Token, bool) {
	sign := -1
	for i, t := range g {
		switch t.Kind {
		case token.Ident, token.LAngle, token.RAngle:
			continue // the name and its <> / <ABI> group
		case token.Plus, token.Minus:
			sign = i
		}
		break
	}
	if sign < 0 {
		return token.Token{}, false
	}
	if _, _, ok := foldExpr(g[sign:]); ok {
		return token.Token{}, false
	}
	for _, t := range g[sign+1:] {
		if t.Kind == token.Number && isFloatLiteral(t.Text) {
			return t, true
		}
	}
	return token.Token{}, false
}

// reportSymbolOffsetVerdict reports the offset verdict of a directive's
// symbol group on the assembly view alone, at the literal's own position,
// and answers whether it fired: the directive's own operand split then keeps
// its silence beside the one sentence, the toolchain reporting one error per
// line.  A width sentence the line answered ahead of it holds the verdict
// back and false answers, the toolchain's width gate returning before the
// address parse ever runs.  The tooling view stays tolerant, as it does for
// the flags verdicts.
func (p *state) reportSymbolOffsetVerdict(nameGroup []token.Token) bool {
	if !p.expand {
		return false
	}
	tok, ok := symbolOffsetFloatVerdict(nameGroup)
	if !ok || p.verdictLines[tok.Pos.Line] {
		return false
	}
	p.verdictLines[tok.Pos.Line] = true
	p.errorf(tok.Pos, "unexpected %s evaluating expression", tok.Text)
	return true
}

// reportSymbolTailVerdict reports the tail verdict of a directive's closed
// symbol reference and answers whether it fired: the directive's own
// operand reads keep their silence beside the one sentence, the toolchain
// reporting one error per line.  The tooling view stays tolerant, as it
// does for the flags verdicts.
func (p *state) reportSymbolTailVerdict(g []token.Token) bool {
	found, ok := symbolTail(g)
	if !ok {
		return false
	}
	p.symbolTailVerdict(g[0].Pos, found)
	return true
}

// parseSymbolPrefix parses a leading symbol reference from g and returns it
// together with the number of tokens consumed.  It returns (nil, 0) when no
// symbol is present.  Raw is the verbatim spelling, with the bracket group,
// offset and pseudo-register glued to the name the way the assembler writes
// the reference.
func parseSymbolPrefix(g []token.Token) (*ast.Symbol, int) {
	if len(g) == 0 || g[0].Kind != token.Ident {
		return nil, 0
	}
	sym := &ast.Symbol{Pos: g[0].Pos}
	i := 0
	setName(g[0].Text, sym)
	i++

	var raw strings.Builder
	raw.WriteString(g[0].Text)
	// An optional bracket group after the name: <> marks a file-static symbol
	// and <NAME> selects the ABI of the reference.  The ABI form is the
	// standard runtime spelling (TEXT ·foo<ABIInternal>(SB)) and must be
	// consumed here, or it leaks into the directive's flag list.
	if i < len(g) && g[i].Kind == token.LAngle {
		switch {
		case i+1 < len(g) && g[i+1].Kind == token.RAngle:
			sym.Static = true
			raw.WriteString("<>")
			i += 2
		case i+2 < len(g) && g[i+1].Kind == token.Ident && g[i+2].Kind == token.RAngle:
			sym.ABI = g[i+1].Text
			raw.WriteString("<" + sym.ABI + ">")
			i += 3
		}
	}
	if i < len(g) && (g[i].Kind == token.Plus || g[i].Kind == token.Minus) {
		sign := i
		raw.WriteString(g[i].Text)
		i++
		// A single number is the common spelling, but the toolchain's
		// parser evaluates full constant arithmetic here too: GOROOT
		// writes $arg0-(7*8)(SP), and the fold keeps the operand AST the
		// plain literal would have produced.  The sign belongs to the
		// folded expression, so -8-8 folds to -16 rather than -(8-8).
		if v, rest, ok := foldExpr(g[sign:]); ok {
			sym.Offset, sym.HasOff = v, true
			end := len(g) - len(rest)
			for _, t := range g[sign+1 : end] {
				raw.WriteString(t.Text)
			}
			i = end
		}
	}
	if i+2 < len(g) && g[i].Kind == token.LParen && g[i+1].Kind == token.Ident &&
		pseudoRegs[g[i+1].Text] && g[i+2].Kind == token.RParen {
		sym.Pseudo = g[i+1].Text
		raw.WriteString("(" + sym.Pseudo + ")")
		i += 3
	}
	sym.Raw = raw.String()
	return sym, i
}

// setName splits a raw identifier on the middle dot into package and name.
func setName(raw string, sym *ast.Symbol) {
	const dot = "\u00B7"
	switch {
	case strings.HasPrefix(raw, dot):
		sym.Pkg = ""
		sym.Name = strings.TrimPrefix(raw, dot)
	case strings.Contains(raw, dot):
		parts := strings.SplitN(raw, dot, 2)
		sym.Pkg = parts[0]
		sym.Name = parts[1]
	default:
		sym.Name = raw
	}
}

// --- operand parsing --------------------------------------------------------

// parseOperand parses one operand group into an Operand.  allowBare marks
// the final operand slot of an instruction, where the toolchain reads a
// bare constant expression as an immediate.
func (p *state) parseOperand(g []token.Token, allowBare bool) *ast.Operand {
	g = stripComment(g)
	if len(g) == 0 {
		return nil
	}
	op := &ast.Operand{Raw: joinRaw(g), Pos: g[0].Pos}
	if g[0].Kind == token.Dollar {
		op.Kind = ast.OpImmediate
		op.Imm = p.parseImmediate(g[1:])
		return op
	}
	op.Kind = ast.OpAddr
	op.Addr = p.parseAddress(g)
	// A trailing bare constant leaves every address field empty: the
	// grammar sees no register, memory reference or symbol, and the closed
	// constant expression is the whole group.  Read it as the immediate it
	// names, exactly what the $ spelling would produce.
	if allowBare && isEmptyAddress(op.Addr) {
		if v, rest, ok := foldExpr(g); ok && len(rest) == 0 {
			op.Kind = ast.OpImmediate
			op.Imm = ast.Immediate{Val: v, HasVal: true}
		}
	}
	return op
}

// isEmptyAddress reports whether parseAddress populated nothing, its sign
// that the group is no register, memory reference, symbol or register range.
func isEmptyAddress(a ast.Address) bool {
	return a.Sym == nil && a.Base == "" && a.Index == "" && a.Range == nil && a.Shift == ""
}

// parseImmediate parses the tokens following a '$'.
func (p *state) parseImmediate(g []token.Token) ast.Immediate {
	var imm ast.Immediate
	if len(g) == 0 {
		return imm
	}
	// $sym(…) form.
	if findPseudoParen(g) >= 0 || (g[0].Kind == token.Ident) {
		if sym, n := parseSymbolPrefix(g); n > 0 && (sym.Pseudo != "" || sym.Static) {
			imm.Sym = sym
			// The one index group behind the pseudo base, $sym+8(FP)(AX*4):
			// the toolchain's register-indirect parse attaches the same
			// trailing group after a pseudo base as after a real one, so it
			// is glued onto the symbol's spelling, the address field the
			// rewriting consumers read.  Anything else behind the group is
			// not a tail the shape closes on and stays out of the tree.
			if name, _ := trailingIndex(g[n:]); name != "" {
				for _, t := range g[n:] {
					sym.Raw += t.Text
				}
			} else if found, ok := symbolTail(g[n:]); ok {
				// A reference closed on its static marker or pseudo group
				// ends the immediate grammar: the toolchain's symbol
				// reference expects the one index group's '(' behind it and
				// answers for the token its own scanner isolates instead
				// ("expected '(', found ." for $y(SB).H, "expected '(', found
				// <<" for $y(SB)<<2, the live assembler's verdict on both
				// architectures, in instruction and DATA value position).
				// The index group above stays the one tail the grammar
				// takes.
				p.symbolTailVerdict(g[n].Pos, found)
			}
			return imm
		} else if sym != nil && n > 0 {
			// A named reference closed by a general-register group,
			// $x+8(BX): the toolchain's symbolReference demands a
			// pseudo-register inside the parentheses and answers every other
			// register with its own diagnostic, so the reference and the
			// group are both recorded for the arch layer to refuse.
			if base, index, scale, ok := suffixGroups(g[n:]); ok {
				imm.Sym = sym
				imm.Base, imm.Index, imm.Scale = base, index, scale
				return imm
			}
		}
	}
	// A constant expression introduced by '(' or '~'.  Textual macro
	// substitution leaves arithmetic such as $(32-shift) and $~63 behind,
	// and the toolchain evaluates it in place; only shapes the ordinary
	// paths below cannot read reach the folder, so every existing form
	// keeps its exact parse.  The expression may close on the one
	// pseudo-register group a constant carries as its suffix, $(8)(SP),
	// which the recording below turns into the same symbol $8(SP) builds.
	if g[0].Kind == token.LParen || g[0].Kind == token.Tilde {
		if v, rest, ok := foldExpr(g); ok && immTail(rest) {
			imm.Val = v
			imm.HasVal = true
			imm.Sym = constantPseudoSuffix(v, rest, g[0].Pos)
			imm.Base, imm.Index, imm.Scale = constantRegSuffix(rest)
			return imm
		}
	}
	// A parenthesised floating-point constant, $(1.0), $-(2.5) or $((0.5)):
	// the toolchain's floatExpr reads signs and parenthesis groups around
	// one float literal and requires the operand to end there, so the same
	// spelling the plain literal path records lands in Float, Neg carrying
	// the folded sign parity.  A tail behind the literal is not a shape the
	// float grammar closes on, exactly the toolchain's "expected end of
	// operand", so it records nothing and keeps the paths below.
	if text, neg, rest, ok := foldFloatExpr(g, 0); ok && len(rest) == 0 {
		imm.Float = text
		imm.Neg = neg
		return imm
	}
	i := 0
	if g[i].Kind == token.Minus {
		imm.Neg = true
		i++
	} else if g[i].Kind == token.Plus {
		i++
	}
	// A constant expression after the sign: $-(R - 8), $+(32-shift).  The
	// toolchain folds the negated value in place (the cgo ABI macros write
	// ADJSP $-(REGS_HOST_TO_ABI0_STACK - 8)), so the sign applies to the
	// folded value exactly as it does to a bare literal.
	if i < len(g) && (g[i].Kind == token.LParen || g[i].Kind == token.Tilde) {
		if v, rest, ok := foldExpr(g[i:]); ok && immTail(rest) {
			imm.Val = v
			imm.HasVal = true
			sv := v
			if imm.Neg {
				sv = -sv
			}
			imm.Sym = constantPseudoSuffix(sv, rest, g[0].Pos)
			imm.Base, imm.Index, imm.Scale = constantRegSuffix(rest)
			return imm
		}
	}
	// A constant expression trailing the leading literal, $1023+53,
	// $1<<3|7 or $-8-16: the toolchain folds the whole constant in place
	// (a $1023+53 immediate encodes as 1076), and dropping the tail would
	// silently truncate the value every encoder reads.  The fold carries
	// the sign itself, so Neg clears, and it commits only on a tail an
	// immediate may close on: nothing, or the pseudo-register suffix, alone
	// or with its index group, whose symbol the fold keeps hydrating
	// exactly as the plain literal path does.  A literal whose only tail is
	// that suffix keeps the plain paths below, preserving the sign split
	// the consumers already read.
	if len(g) > i+1 && !immTail(g[i+1:]) {
		if v, rest, ok := foldExpr(g); ok && immTail(rest) {
			imm.Val = v
			imm.HasVal = true
			imm.Neg = false
			imm.Sym = constantPseudoSuffix(v, rest, g[0].Pos)
			imm.Base, imm.Index, imm.Scale = constantRegSuffix(rest)
			return imm
		}
	}
	if i < len(g) && g[i].Kind == token.Number {
		text := g[i].Text
		if v, ok := tryInt(text); ok {
			imm.Val = v
			imm.HasVal = true
		} else if u, err := strconv.ParseUint(text, 0, 64); err == nil && (!imm.Neg || u == 1<<63) {
			// Unsigned 64-bit literals (DATA mask<>+8(SB)/8, $0x8000…) can
			// overflow int64; keep the bit pattern.  A negated magnitude of
			// exactly 1<<63 is the int64 minimum: ParseInt rejects it, but
			// the value is representable, so Val carries it exactly.
			if imm.Neg {
				imm.Val = math.MinInt64
			} else {
				imm.Val = int64(u)
			}
			imm.HasVal = true
		} else {
			imm.Float = text
			// The float grammar closes on nothing behind the literal, the
			// toolchain's expectOperandEnd, so whatever trails is a verdict
			// rather than a tail to drop: the toolchain reads the constant
			// ($4.H lexes as 4. then H) and answers for the first token it
			// finds behind it.  The tree keeps the float verbatim, exactly
			// as the tolerant paths record it.
			if i+1 < len(g) {
				found := g[i+1].Text
				if g[i+1].Kind == token.Ident && strings.HasPrefix(found, ".") {
					found = "."
				}
				p.operandEndVerdict(g[i+1].Pos, found)
			}
		}
	} else if i < len(g) && (g[i].Kind == token.String || g[i].Kind == token.Rune) {
		imm.Str = g[i].Text
	}
	// A pseudo-register suffix closing the constant: $8(SP), $-8(SP), the
	// bare-number spelling of $sym+8(SP).  The toolchain's grammar hands
	// the trailing parenthesised group of a constant to the same
	// register-indirect parse a symbol's group takes, so the suffix is
	// recorded on a symbol exactly as the named form records it: Offset
	// carries the signed constant, Pseudo the register, and the plain
	// value stays on the immediate for the consumers that read one.
	// Which pseudo registers an architecture admits in the shape is the
	// arch layer's decision, as it is the toolchain's.
	if imm.HasVal {
		sv := imm.Val
		if imm.Neg {
			sv = -sv
		}
		imm.Sym = constantPseudoSuffix(sv, g[i+1:], g[i].Pos)
		imm.Base, imm.Index, imm.Scale = constantRegSuffix(g[i+1:])
	}
	return imm
}

// immTail reports whether the tokens after an immediate's constant are a
// legal tail: nothing, the one register group the constant may carry as its
// suffix, or that group with the one index group behind it, $8(SP)(AX*4) or
// $8(X6)(X7*2), the shapes the toolchain's register-indirect parse attaches
// after the base.  The group's identifier needs no validation here: a
// pseudo-register lands on the suffix symbol, any other name on the
// immediate's base fields, and the arch layer decides which spellings it
// admits, as the toolchain's own register tables do.
func immTail(rest []token.Token) bool {
	if len(rest) == 0 {
		return true
	}
	// (index*scale) alone: the index-only shape, $8(AX*4).
	if len(rest) == 5 && rest[0].Kind == token.LParen && rest[1].Kind == token.Ident &&
		rest[2].Kind == token.Star && rest[3].Kind == token.Number &&
		rest[4].Kind == token.RParen {
		return true
	}
	if len(rest) < 3 || !isRegGroup(rest[:3]) {
		return false
	}
	if len(rest) == 3 {
		return true
	}
	name, _ := trailingIndex(rest[3:])
	return name != ""
}

// isRegGroup reports whether g is exactly one (name) group around a single
// identifier, a pseudo-register or any other name alike.
func isRegGroup(g []token.Token) bool {
	return len(g) == 3 && g[0].Kind == token.LParen && g[1].Kind == token.Ident &&
		g[2].Kind == token.RParen
}

// isPseudoGroup reports whether g is exactly one (PSEUDO) group: FP, SP, SB
// or PC inside one parenthesis pair, nothing beside it.
func isPseudoGroup(g []token.Token) bool {
	return len(g) == 3 && g[0].Kind == token.LParen && g[1].Kind == token.Ident &&
		pseudoRegs[g[1].Text] && g[2].Kind == token.RParen
}

// constantPseudoSuffix records the (PSEUDO) suffix a constant immediate
// carries on a symbol, the way the named form records $sym+off(PSEUDO):
// Offset holds the signed value, Pseudo the register, Raw the tight
// spelling the assembler writes, the trailing index group included where the
// tail carries one.  nil when the tail is not the group.
func constantPseudoSuffix(v int64, tail []token.Token, pos token.Position) *ast.Symbol {
	if len(tail) < 3 || !isPseudoGroup(tail[:3]) {
		return nil
	}
	var raw strings.Builder
	raw.WriteString(strconv.FormatInt(v, 10) + "(" + tail[1].Text + ")")
	for _, t := range tail[3:] {
		raw.WriteString(t.Text)
	}
	return &ast.Symbol{
		Raw:    raw.String(),
		Pseudo: tail[1].Text,
		Offset: v,
		HasOff: true,
		Pos:    pos,
	}
}

// constantRegSuffix records the general-register suffix a constant immediate
// carries, the bare-constant spelling of the toolchain's address constant
// ($8(X2), $-(24+8)(X6)): the group's register becomes the base, a trailing
// group the scaled index, and a scaled group alone the index with no base.
// Nothing is recorded when the tail is not exactly those groups, the same
// closed shape constantPseudoSuffix demands, or when the group names a
// pseudo-register, which the suffix symbol carries instead.
func constantRegSuffix(tail []token.Token) (base, index string, scale int) {
	// (index*scale): the index-only shape, $8(AX*4).
	if len(tail) == 5 && tail[0].Kind == token.LParen && tail[1].Kind == token.Ident &&
		tail[2].Kind == token.Star && tail[3].Kind == token.Number &&
		tail[4].Kind == token.RParen {
		return "", tail[1].Text, int(parseInt(tail[3].Text))
	}
	if len(tail) < 3 || !isRegGroup(tail[:3]) || isPseudoGroup(tail[:3]) {
		return "", "", 0
	}
	base = tail[1].Text
	if name, sc := trailingIndex(tail[3:]); name != "" {
		return base, name, sc
	}
	if len(tail) == 3 {
		return base, "", 0
	}
	return "", "", 0
}

// suffixGroups reads the parenthesised groups that may close a named
// reference, the same shapes a constant's tail admits: one register group,
// that group with the one index group behind it, or a scaled group alone.
// ok is false for every other tail, which is not a shape the reference
// closes on.
func suffixGroups(tail []token.Token) (base, index string, scale int, ok bool) {
	base, index, scale = constantRegSuffix(tail)
	return base, index, scale, base != "" || index != ""
}

// parseAddress parses a non-immediate operand.
func (p *state) parseAddress(g []token.Token) ast.Address {
	var addr ast.Address
	if len(g) == 0 {
		return addr
	}
	// A bracketed register range, [Z0-Z3]: the amd64 4FMAPS/4VNNIW
	// multi-source operand.  The bracket runes arrive as Illegal tokens
	// (the lexer has no bracket kind), so the shape matches on their text.
	if isBracket(g[0], "[") && len(g) == 5 && g[1].Kind == token.Ident &&
		g[2].Kind == token.Minus && g[3].Kind == token.Ident && isBracket(g[4], "]") {
		addr.Range = &ast.RegRange{Lo: g[1].Text, Hi: g[3].Text, Pos: g[0].Pos}
		return addr
	}
	// Symbol-with-pseudo form: name[<>][+off](PSEUDO).
	// When the prefix is not a valid symbol name (e.g. a bare number like
	// 0(SP) in RISC-V), sym is nil, and we fall through to regular memory
	// operand parsing instead of returning an empty address.  The pseudo
	// group may carry an index group behind it, sym(SP)(R9*2), the shape
	// the toolchain's register-indirect parse attaches after the pseudo, so
	// the index is read here rather than left in the raw spelling alone.
	if idx := findPseudoParen(g); idx >= 0 {
		sym, n := parseSymbolPrefix(g[:idx+3])
		if sym != nil {
			addr.Sym = sym
			addr.Index, addr.Scale = trailingIndex(g[idx+3:])
			// A reference closed on its pseudo group ends the address
			// grammar: the toolchain's symbolReference expects the one
			// index group's '(' behind it and nothing else, so a tail that
			// follows cannot continue a legal operand, and the toolchain
			// answers for the token instead of dropping it ("expected '(',
			// found .", "expected '(', found <<", the live assembler's
			// verdict on both architectures, at the tail's first token).
			// The check is narrow by construction.  It fires only when the
			// reference really closed (n == idx+3; an offset whose fold
			// failed leaves the prefix short of the group, that line's
			// verdict the offset's own), and only on the two continuations
			// no grammar takes from there, the period-led selector and the
			// shift token: the '(' the trailingIndex read is the index
			// group, and the shifts a register operand legally carries
			// travel the bare-name path with no pseudo group, so both stay
			// outside.
			if n == idx+3 {
				if found, ok := symbolTail(g[idx+3:]); ok {
					p.symbolTailVerdict(g[idx+3].Pos, found)
				}
			}
			return addr
		}
	}

	i := 0
	// A parenthesised constant expression as the displacement: substituted
	// macro bodies carry ((index*4)+0)(base) shapes.  As with the signed
	// number path below, the value is committed only when a base group
	// follows.
	if i < len(g) && g[i].Kind == token.LParen {
		if v, rest, ok := foldExpr(g[i:]); ok && len(rest) > 0 && rest[0].Kind == token.LParen {
			addr.Offset = v
			addr.HasOff = true
			i = len(g) - len(rest)
		}
	}
	// The same expression under a leading sign: -(24+8)(X6) puts the sign
	// outside the fold.  The base group must follow for the value to
	// commit, exactly as in the unsigned branch above.
	if i < len(g) && (g[i].Kind == token.Minus || g[i].Kind == token.Plus) &&
		i+1 < len(g) && g[i+1].Kind == token.LParen {
		if v, rest, ok := foldExpr(g[i+1:]); ok && len(rest) > 0 && rest[0].Kind == token.LParen {
			if g[i].Kind == token.Minus {
				v = -v
			}
			addr.Offset = v
			addr.HasOff = true
			i = len(g) - len(rest)
		}
	}
	// Optional leading displacement before a '(' base group.  A sign pushes
	// the parenthesis one token further out: -4(DX) has it at i+2.  Only an
	// integer literal displaces: a float spelling in operand position names
	// no address at all, the toolchain rejecting a float token without the
	// '$' prefix outright ("floating-point constant must be an immediate"),
	// so folding it to parseInt's zero would encode 0(base) where the
	// toolchain refuses the line.
	if isSignedNumber(g, i) {
		j := i
		neg := false
		if g[j].Kind == token.Minus {
			neg = true
			j++
		} else if g[j].Kind == token.Plus {
			j++
		}
		if j < len(g) && g[j].Kind == token.Number {
			v, ok := tryInt(g[j].Text)
			if ok {
				j++
				// A term may carry a *number factor: 0*8(base).  A
				// non-integer factor ends the run, the leftover tokens
				// sinking the commit below.
				for j+1 < len(g) && g[j].Kind == token.Star && g[j+1].Kind == token.Number {
					f, ok := tryInt(g[j+1].Text)
					if !ok {
						break
					}
					v *= f
					j += 2
				}
				if neg {
					v = -v
				}
				// Further +/- terms, each with its optional factor:
				// 3*8+8(base), 8-4*2(base).
				for {
					termNeg := false
					if j < len(g) && g[j].Kind == token.Minus {
						termNeg = true
					} else if j < len(g) && g[j].Kind == token.Plus {
					} else {
						break
					}
					if j+1 < len(g) && g[j+1].Kind == token.Number {
						tv, ok := tryInt(g[j+1].Text)
						if !ok {
							break
						}
						j += 2
						for j+1 < len(g) && g[j].Kind == token.Star && g[j+1].Kind == token.Number {
							f, ok := tryInt(g[j+1].Text)
							if !ok {
								break
							}
							tv *= f
							j += 2
						}
						if termNeg {
							tv = -tv
						}
						v += tv
						continue
					}
					break
				}
				// Commit only when the expression is followed by the base
				// group; a bare number stays untouched for the caller.
				if j < len(g) && g[j].Kind == token.LParen {
					addr.Offset = v
					addr.HasOff = true
					i = j
				}
			}
		}
	}
	// A lone (index*scale) group is the VSIB index-only form: the
	// gather/scatter families address memory through a scaled vector index
	// with no base register, 8(X4*1).  The two-group grammar below reads
	// (base)(index*scale), so a first group whose member carries a scale
	// factor can only be an index.
	if isIndexGroup(g[i:]) {
		addr.Index = g[i+1].Text
		addr.Scale = int(parseInt(g[i+3].Text))
		i += 5
	}
	// First parenthesised group: the base register.
	if i < len(g) && g[i].Kind == token.LParen {
		i++
		if i < len(g) && g[i].Kind == token.Ident {
			addr.Base = g[i].Text
			i++
		}
		if i < len(g) && g[i].Kind == token.RParen {
			i++
		}
	}
	// Optional second group: (index*scale) or (index).
	if i < len(g) && g[i].Kind == token.LParen {
		i++
		if i < len(g) && g[i].Kind == token.Ident {
			addr.Index = g[i].Text
			i++
		}
		if i < len(g) && g[i].Kind == token.Star {
			i++
			if i < len(g) && g[i].Kind == token.Number {
				addr.Scale = int(parseInt(g[i].Text))
				i++
			}
		}
		if i < len(g) && g[i].Kind == token.RParen {
			i++
		}
	}
	// Segment-absolute in the rendering spelling: FS:0 and GS:0.  The
	// colon-offset form is what the toolchain's disassembler prints for the
	// segment-prefixed disp32 absolute, so the rendered text must re-encode;
	// without it the segment register alone parsed and the offset vanished.
	// The base field naming the segment lowers to the same operand the
	// 0(FS) spelling takes.
	if len(g) >= 3 && g[0].Kind == token.Ident && g[1].Kind == token.Colon &&
		(g[0].Text == "FS" || g[0].Text == "GS") {
		if v, rest, ok := foldExpr(g[2:]); ok && len(rest) == 0 {
			addr.Base = g[0].Text
			addr.Offset = v
			addr.HasOff = true
			return addr
		}
	}
	// Bare name (register, label or symbol) possibly with an arm64 shift.
	if addr.Base == "" && addr.Sym == nil && g[0].Kind == token.Ident {
		sym := &ast.Symbol{Pos: g[0].Pos}
		setName(g[0].Text, sym)
		sym.Raw = g[0].Text
		addr.Sym = sym
		i = 1
	}
	// Any remaining tokens form a verbatim shift/extension suffix (arm64).
	if i > 0 && i < len(g) {
		addr.Shift = joinRaw(g[i:])
	}
	// A lone (possibly signed) integer is an absolute address: MOVL $0xf1,
	// 0xf1 stores through the bare displacement with no base at all.  In
	// operand position a number without $ is an address, never a value, and
	// a float spelling is no address either: the toolchain rejects the
	// operand outright, so the tree records nothing rather than a folded
	// zero, and the arch layer refuses the shape.
	if addr.Sym == nil && addr.Base == "" && addr.Index == "" && !addr.HasOff {
		neg := false
		j := 0
		if j < len(g) && (g[j].Kind == token.Minus || g[j].Kind == token.Plus) {
			neg = g[j].Kind == token.Minus
			j++
		}
		if j == len(g)-1 && g[j].Kind == token.Number {
			if v, ok := tryInt(g[j].Text); ok {
				if neg {
					v = -v
				}
				addr.Offset = v
				addr.HasOff = true
			}
		}
	}
	return addr
}

// findPseudoParen returns the index of the '(' that begins a (PSEUDO) group,
// or -1 when none is present.
func findPseudoParen(g []token.Token) int {
	for i := 0; i+2 < len(g); i++ {
		if g[i].Kind == token.LParen && g[i+1].Kind == token.Ident &&
			pseudoRegs[g[i+1].Text] && g[i+2].Kind == token.RParen {
			return i
		}
	}
	return -1
}

// symbolTail answers the first token of the tail behind a closed symbol
// reference when that token cannot continue a legal operand.  The class is
// the printable-single sweep's answer (go tool asm go1.27.3, GOARCH=amd64
// and arm64 alike, behind y(SB) in instruction, immediate, DATA value and
// directive name position): every printable single the oracle reaches
// behind the closed group answers "expected '(', found X" with its own
// scanner's spelling, the punctuation runes included, so the class claims
// the bare '>' beside the multi-char shifts, the glued identifiers and
// numbers the scanners fold onto the tail ("A2", "_2", "02", "4.5", each
// named whole by the oracle's scanner as by ours) and the punctuation
// tokens the toolchain isolates.  An identifier our lexer folds a period
// into is named by its prefix, the word the toolchain's scanner stops at
// the ASCII period it keeps out of its identifiers.  Four boundary groups
// stay outside.  The '(' that opens the one legal continuation, the index
// group, whose contents the toolchain judges against its register table.
// The nesting-zero separators ',' ';' and ':' the toolchain's operand
// splitter consumes before any operand is read, so the oracle answers
// their shapes with the count sentence, never a tail one.  The scanner's
// own sentences, the '#' ("must be first item on line") and the
// unterminated string and rune literals ("literal not terminated").  And
// the square brackets: on the directive surface they nest inside
// splitDirectiveOperands, so an unbalanced one swallows the separators
// behind it and the count complaint answers the line before any tail is
// read; on the instruction surface the split keeps the parenthesis-only
// counter the accepted bracketed lists are read with, and the oracle's
// answer for a bracket tail there ("expected '(', found ]", measured on
// go tool asm, go1.27.3, amd64) stays the documented divergence, the
// token unclaimed.  The comment token is the fifth boundary,
// and twice removed from the probe: the statement splitter ends a logical
// line at every mid-statement comment, so a tail that follows one arrives
// as a phantom statement the start-of-line gate answers and never as this
// probe's group, and the probe itself can meet a comment only as the whole
// tail, the comment-only tail it leaves unclaimed.  The oracle, whose
// lexer strips comments before any operand is read, answers the stripped
// tail's sentence there ("expected '(', found ." behind y(SB) /* c */ .H,
// at every site the class serves, measured on go tool asm go1.27.3, both
// architectures); reaching it from this front end would move the statement
// stream the accepted trees ride on.  The register shift tails travel the
// bare-name path with no pseudo group and never reach the question.
func symbolTail(g []token.Token) (found string, ok bool) {
	if len(g) == 0 {
		return "", false
	}
	switch g[0].Kind {
	case token.Illegal:
		// The period the scanner isolates behind a closed group, and the
		// printable singles the sweep measured to the same sentence; the
		// square brackets stay out, the directive surface's nesting
		// answering them with the count and the instruction surface's
		// divergence documented above.
		switch g[0].Text {
		case ".", "!", "%", "?", "\\", "^", "`", "{", "}", "=":
			return g[0].Text, true
		}
	case token.Ident:
		if strings.HasPrefix(g[0].Text, ".") {
			return ".", true
		}
		// The identifier the tail opens with, cut where the toolchain's
		// scanner cuts it: at the ASCII period ours folds into the word.
		if j := strings.IndexByte(g[0].Text, '.'); j >= 0 {
			return g[0].Text[:j], true
		}
		return g[0].Text, true
	case token.LShift:
		return "<<", true
	case token.RShift:
		return ">>", true
	case token.Arrow:
		return "->", true
	case token.LAngle:
		return "<", true
	case token.RAngle:
		return ">", true
	case token.Number:
		// The scanner folds a fraction dot onto the digits that follow it,
		// so y(SB).0 arrives as one Number token whose text opens with the
		// period: the toolchain's "expected '(', found .0".  Every other
		// number the tail opens with is named whole, the glued spelling the
		// oracle's scanner folds the same way ("02", "4.5").
		return g[0].Text, true
	case token.RParen:
		return ")", true
	case token.Dollar:
		return "$", true
	case token.Star:
		return "*", true
	case token.Plus:
		return "+", true
	case token.Minus:
		return "-", true
	case token.Slash:
		return "/", true
	case token.At:
		return "@", true
	case token.Pipe:
		return "|", true
	case token.Ampersand:
		return "&", true
	case token.Tilde:
		return "~", true
	}
	return "", false
}

// isBracket reports whether t is a square bracket.  The lexer has no bracket
// kind, so '[' and ']' arrive as Illegal tokens.
func isBracket(t token.Token, text string) bool {
	return t.Kind == token.Illegal && t.Text == text
}

// isIndexGroup reports whether g begins with a complete (index*scale) group:
// one identifier followed by a scale factor, all inside a single parenthesis.
func isIndexGroup(g []token.Token) bool {
	return len(g) >= 5 && g[0].Kind == token.LParen && g[1].Kind == token.Ident &&
		g[2].Kind == token.Star && g[3].Kind == token.Number && g[4].Kind == token.RParen
}

// trailingIndex parses one index group that closes the operand, the
// (index*scale) or (index) behind a symbol's pseudo group in
// sym(PSEUDO)(R9*2).  The scale is 0 when the group spells no factor, the
// two-group grammar's convention; anything but exactly one well-formed
// group leaves both results zero, the shape staying in the raw spelling
// for the arch layer to judge.
func trailingIndex(g []token.Token) (string, int) {
	if len(g) == 0 || g[0].Kind != token.LParen {
		return "", 0
	}
	i := 1
	name := ""
	if i < len(g) && g[i].Kind == token.Ident {
		name = g[i].Text
		i++
	}
	scale := 0
	if i < len(g) && g[i].Kind == token.Star {
		i++
		if i < len(g) && g[i].Kind == token.Number {
			scale = int(parseInt(g[i].Text))
			i++
		}
	}
	if i == len(g)-1 && g[i].Kind == token.RParen {
		return name, scale
	}
	return "", 0
}

// --- token helpers ----------------------------------------------------------

// splitOperands splits a token slice on top-level commas (commas outside any
// parenthesis group).  The groups are contiguous spans of the input: only the
// separating commas are dropped, and they delimit the groups rather than join
// across them, so the slice is cut, never copied.  A comma-delimited group
// with nothing in it is the collection loop's own "missing operand"
// (cmd/asm/internal/asm/parse.go: the separator reached with no operand
// collected answers the sentence, the empty head beside a leading comma
// among them, and one sentence answers the line), so the verdict rides the
// split for the caller to report on the assembly path; the surviving groups
// stay in the tree the way the directive split's do.
func splitOperands(g []token.Token) (ops [][]token.Token, verdict string) {
	n := 1
	depth := 0
	for _, t := range g {
		switch t.Kind {
		case token.LParen:
			depth++
		case token.RParen:
			depth--
		case token.Comma:
			if depth == 0 {
				n++
			}
		}
	}
	ops = make([][]token.Token, 0, n)
	start := 0
	depth = 0
	for i, t := range g {
		switch t.Kind {
		case token.LParen:
			depth++
		case token.RParen:
			depth--
		case token.Comma:
			if depth == 0 {
				if i > start {
					ops = append(ops, g[start:i])
				} else {
					verdict = "missing operand"
				}
				start = i + 1
			}
		case token.Comment:
			// A comment terminates the operand list.
			if i > start {
				ops = append(ops, g[start:i])
			}
			return ops, verdict
		}
	}
	if len(g) > start {
		ops = append(ops, g[start:])
	} else if start > 0 {
		verdict = "missing operand"
	}
	return ops, verdict
}

// splitDirectiveOperands splits a directive tail into the operand groups
// the toolchain's statement splitter hands asmText, asmData and asmGlobl
// (cmd/asm/internal/asm/parse.go, the one splitter every statement goes
// through): a comma and a colon at nesting zero both separate, the square
// brackets nest beside the parentheses, and the counter runs free, so an
// unbalanced bracket swallows every separator behind it and the line
// answers the count complaint the oracle answers.  The colon bookkeeping
// is the toolchain's own: the first top-level colon arms the old x86
// register-pair form, the second answers for itself and ends the list,
// and the arm clears once the pair's second operand has landed; the
// reorder itself stays the encode layer's, the directive verdicts reading
// the count alone.  A comment ends the list.  An empty group is never
// appended, exactly as the toolchain appends none, and the verdict names
// the sentence its splitter answers for one: "missing operand" for the
// separator an empty operand sits beside, but never for a leading colon,
// whose empty left side is the label branch's shape (the toolchain's line
// reader takes the word before it for a label and restarts the read, a
// dispatch this parser keeps in parseLine).  The instruction operands
// keep splitOperands: the colon split and the bracket nesting move the
// accepted trees there (the loong64 register pair R4:R5 and the arm64
// bracketed lists are read by the encode layers in exactly the shapes
// splitpins_test.go pins), so that divergence stays on that surface,
// documented in the splitter table; the comma's own empty group answers
// the same "missing operand" there, the split the colon bookkeeping sits
// beside.
func splitDirectiveOperands(g []token.Token) (ops [][]token.Token, verdict string) {
	// The groups are contiguous spans of the tail: the top-level separators
	// delimit them and nothing else is dropped, so they are cut, never built.
	// The outer slice is sized from a count of the separators plus one.
	n := 1
	depth := 0
	for _, t := range g {
		switch {
		case t.Kind == token.LParen || isBracket(t, "["):
			depth++
		case t.Kind == token.RParen || isBracket(t, "]"):
			depth--
		case t.Kind == token.Comma || t.Kind == token.Colon:
			if depth == 0 {
				n++
			}
		}
	}
	ops = make([][]token.Token, 0, n)
	start := 0
	depth = 0
	colon := -1
	for i, t := range g {
		switch {
		case t.Kind == token.LParen || isBracket(t, "["):
			depth++
		case t.Kind == token.RParen || isBracket(t, "]"):
			depth--
		case t.Kind == token.Comma || t.Kind == token.Colon:
			if depth != 0 {
				break
			}
			if t.Kind == token.Colon {
				if colon >= 0 {
					return ops, "invalid ':' in operand"
				}
				colon = len(ops)
			}
			if i > start {
				ops = append(ops, g[start:i])
				if colon >= 0 && len(ops) == colon+2 {
					colon = -1
				}
			} else if len(ops) > 0 || t.Kind == token.Comma {
				// Had a separator with nothing before it; the tail's end is
				// the same complaint when operands already stand.
				verdict = firstVerdict(verdict, "missing operand")
			}
			start = i + 1
		case t.Kind == token.Comment:
			// A comment terminates the operand list.
			if i > start {
				ops = append(ops, g[start:i])
			}
			return ops, verdict
		}
	}
	if len(g) > start {
		ops = append(ops, g[start:])
	} else if len(ops) > 0 {
		verdict = firstVerdict(verdict, "missing operand")
	}
	return ops, verdict
}

// firstVerdict keeps the first splitter sentence, the one the toolchain's
// error latch would leave as the line's answer.
func firstVerdict(verdict, msg string) string {
	if verdict != "" {
		return verdict
	}
	return msg
}

// splitFirstDirectiveComma splits g at the first separator the toolchain's
// statement splitter would end an operand on: a comma or a colon at
// nesting zero, the square brackets nesting beside the parentheses.  The
// directive name groups split on it, so a colon-carrying name keeps its
// tail out of the reference and beside the count complaint the splitter
// answers for the line.
func splitFirstDirectiveComma(g []token.Token) (before, after []token.Token) {
	depth := 0
	for i, t := range g {
		switch {
		case t.Kind == token.LParen || isBracket(t, "["):
			depth++
		case t.Kind == token.RParen || isBracket(t, "]"):
			depth--
		case t.Kind == token.Comma || t.Kind == token.Colon:
			if depth == 0 {
				return g[:i], g[i+1:]
			}
		}
	}
	return g, nil
}

// splitTrailingComment separates a trailing comment from the line body.
func splitTrailingComment(g []token.Token) (body []token.Token, comment string) {
	for i, t := range g {
		if t.Kind == token.Comment {
			return g[:i], commentText(t.Text)
		}
	}
	return g, ""
}

// stripComment removes a trailing comment token from a group.
func stripComment(g []token.Token) []token.Token {
	for i, t := range g {
		if t.Kind == token.Comment {
			return g[:i]
		}
	}
	return g
}

// splitTrailingWidth removes the "/width" suffix a DATA name group carries
// and reports whether one was present, the toolchain's asmData demanding the
// suffix whatever the width it spells (a "/0" is a width of zero, not a
// missing suffix).  The toolchain's grammar reads the size off the raw
// operand's end: the last two tokens must be the slash and an integer
// spelling (text/scanner's Int, so the fraction token "4." is not a size and
// the line answers the missing-suffix complaint), with a comment riding the
// group's end skipped, the toolchain's lexer dropping comments before any
// operand is read; and whatever precedes the pair is the operand the address
// parse then reads whole, its tail verdict answering any junk there.  "DATA
// y(SB)/4/8, $1" takes /8 as the size and answers the /4 left behind with
// "expected '(', found /", an overlap probe fixing the width at 8; "DATA
// y/4(SB), $1" and "DATA /4, $1" answer the missing-suffix complaint, the
// toolchain's own n < 3 guard refusing a pair with no name before it
// (measured on go tool asm, go1.27.3, GOARCH=amd64 and arm64 alike).  The
// first slash-number pair this scan used to take instead stripped
// mid-operand with no diagnostic, dropping both the tail and the
// toolchain's width.
//
// The width itself is the spelling asmData's Atoi accepts, the second gate
// riding the end check: a decimal spelling is the width, and a spelling the
// literal grammar accepts that Atoi refuses ("0x10", "0b101", "0o17",
// "1_0") leaves the size at Atoi's zero behind the "bad size for DATA
// argument" sentence naming it (measured on go tool asm go1.27.3, both
// architectures).  The spellings outside the literal grammar stay outside
// the pair: a fraction or exponent spelling ("4.", "4e2", "0x1p0") is the
// scanner's Float, where both sides answer the missing-suffix complaint,
// while the out-of-range decimal and the misplaced digit ("08", "0o8") are
// the scanner's own refusals (the digit sentence "invalid digit '8' in
// octal literal", the out-of-range decimal the Atoi sentence), and this
// scan answers each with the missing-suffix complaint instead, its words
// where the oracle's belong to its lexer, both sides refusing the line.
func splitTrailingWidth(g []token.Token) (rest []token.Token, width int, sz token.Token, ok bool) {
	n := len(g)
	for n > 0 && g[n-1].Kind == token.Comment {
		n--
	}
	if n >= 3 && g[n-2].Kind == token.Slash && g[n-1].Kind == token.Number {
		// An out-of-range decimal (ten nines) still names the width: the
		// scanner emits the Int token fine and the toolchain's own Atoi
		// answers bad size with the spelling quoted, so the pair is taken
		// whenever the spelling is in the literal grammar at all and the
		// Atoi gate behind the scan speaks for it.
		if _, isLit := tryInt(g[n-1].Text); isLit || intOutOfRange(g[n-1].Text) {
			return g[:n-2], atoiWidth(g[n-1].Text), g[n-1], true
		}
	}
	return g, 0, token.Token{}, false
}

// intOutOfRange reports whether a decimal spelling is a well-formed
// integer the machine's int cannot hold: strconv's ErrRange, the case
// the toolchain's Atoi answers with the spelling quoted rather than a
// missing-suffix complaint.
func intOutOfRange(text string) bool {
	_, err := strconv.Atoi(text)
	return errors.Is(err, strconv.ErrRange)
}

// atoiWidth applies the Atoi the toolchain's asmData runs behind its end
// check: a decimal spelling is the width, every other spelling the literal
// grammar accepted leaves Atoi's zero, the bad-size sentence the DATA
// statement's parse answers for it.
func atoiWidth(text string) int {
	w, err := strconv.Atoi(text)
	if err != nil {
		return 0
	}
	return w
}

func skipComma(g []token.Token) []token.Token {
	if len(g) > 0 && g[0].Kind == token.Comma {
		return g[1:]
	}
	return g
}

func isSignedNumber(g []token.Token, i int) bool {
	if i >= len(g) {
		return false
	}
	if g[i].Kind == token.Number {
		return true
	}
	if (g[i].Kind == token.Minus || g[i].Kind == token.Plus) &&
		i+1 < len(g) && g[i+1].Kind == token.Number {
		return true
	}
	return false
}

func joinRaw(g []token.Token) string {
	parts := make([]string, len(g))
	for i, t := range g {
		parts[i] = t.Text
	}
	return strings.Join(parts, " ")
}

// commentText removes a leading // or /* marker from a comment token's text.
func commentText(s string) string {
	if body, ok := strings.CutPrefix(s, "//"); ok {
		return strings.TrimSpace(body)
	}
	if body, ok := strings.CutPrefix(s, "/*"); ok {
		body = strings.TrimSuffix(body, "*/")
		return strings.TrimSpace(body)
	}
	return s
}

func parseInt(text string) int64 {
	v, _ := tryInt(text)
	return v
}

func tryInt(text string) (int64, bool) {
	v, err := strconv.ParseInt(text, 0, 64)
	if err != nil {
		return 0, false
	}
	return v, true
}
