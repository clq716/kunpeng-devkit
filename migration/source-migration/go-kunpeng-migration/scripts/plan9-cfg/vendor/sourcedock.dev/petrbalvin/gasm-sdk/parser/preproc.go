// Copyright (c) 2026 Petr Balvín <opensource@petrbalvin.org> (https://petrbalvin.org)
// SPDX-License-Identifier: BSD-3-Clause

// The preprocessor turns #define and #include directives into the token
// stream the parser really sees, the way the Go toolchain's assembler does:
// object and parameterised macros expand at the point of use, and an
// #include splices the named file's lines in place of the directive.  The
// pass runs only on the assembly path (gasm asm, diff, the corpus audit),
// where the result is machine code; parsing for the checker, the formatter
// and the language server keeps the raw file so their view of #define lines,
// and therefore their macro-aware behaviour, is unchanged.
package parser

import (
	"cmp"
	"fmt"
	"os"
	"path/filepath"
	"slices"
	"strconv"
	"strings"
	"unicode/utf8"

	"sourcedock.dev/petrbalvin/gasm-sdk/ast"
	"sourcedock.dev/petrbalvin/gasm-sdk/lexer"
	"sourcedock.dev/petrbalvin/gasm-sdk/token"
)

// Options controls the optional preprocessing applied before a file is
// parsed.  The zero value reproduces Parse exactly.
type Options struct {
	// IncludeDirs lists the -I directories searched for #include files,
	// in order, after the including file's own directory.
	IncludeDirs []string
	// Expand enables macro expansion, include splicing and the
	// statement-separator reading of ';' that the expanded bodies rely on.
	Expand bool
	// Predefines names the macros defined before the file is read.  The
	// go command drives go tool asm with -D GOOS_<goos> -D GOARCH_<arch>,
	// and GOROOT's own headers (go_tls.h, asm_riscv64.h) select their
	// platform blocks with #ifdef on exactly those names, so an assembler
	// without them cannot see the platform definitions at all.
	Predefines map[string]string
}

// ParseWithOptions parses src like Parse, optionally preprocessing it first.
// The returned file is usable even when errors is non-empty.
func ParseWithOptions(path, src string, opts Options) (*ast.File, []error) {
	tokens := lexer.Tokenize(src)
	var lines [][]token.Token
	var errs []error
	// The verdict latch is one set of answered lines shared by both halves
	// of the front end: the toolchain answers a line once, whichever half
	// hits the verdict first.
	verdictLines := map[int]bool{}
	if opts.Expand {
		pp := &preproc{opts: opts, macros: map[string]*macroDef{}, selectorVerdictLines: verdictLines}
		for name, value := range opts.Predefines {
			body := lexer.Tokenize(value)
			if pp.bodyTokens+len(body) > maxMacroTableTokens || pp.bodyText+tokenText(body) > maxMacroTableText {
				pp.errorf(token.Position{}, "macro table exceeds the work budget of %d tokens and %d text bytes",
					maxMacroTableTokens, maxMacroTableText)
				continue
			}
			pp.macros[name] = &macroDef{name: name, body: body}
			pp.bodyTokens += len(body)
			pp.bodyText += tokenText(body)
		}
		lines = pp.fileLines(path, tokens, token.Position{})
		errs = pp.errs
	} else {
		lines = statementLines(tokens)
	}
	p := &state{path: path, expand: opts.Expand, verdictLines: verdictLines}
	p.parse(lines)
	// The two halves append in front-end order, so a verdict the expansion
	// answered on a later line would precede the parse's earlier one; the
	// toolchain reports its errors in source order, and so does the
	// combined list.
	errs = append(errs, p.errs...)
	slices.SortStableFunc(errs, func(a, b error) int {
		ea, okA := a.(Error)
		eb, okB := b.(Error)
		if !okA || !okB {
			return 0
		}
		if c := cmp.Compare(ea.Pos.Line, eb.Pos.Line); c != 0 {
			return c
		}
		return cmp.Compare(ea.Pos.Column, eb.Pos.Column)
	})
	return p.file, errs
}

// maxExpansionDepth bounds recursive macro expansion; the toolchain's
// assembler gives up after 100 nested invocations without producing a token.
const maxExpansionDepth = 100

// expandWorkFactor and expandWorkFloor size the per-line expansion work
// budget: a generous multiple of the line and of everything the macro table
// can inject into it.  No real file approaches the budget, because real
// macros multiply their input by a modest factor, while amplification that
// grows exponentially with nesting pays for every token it produces and
// stops at the budget instead of running the machine for hours.
const (
	expandWorkFactor = 64
	expandWorkFloor  = 4096
	// The absolute ceilings keep the budget from growing with the macro table:
	// a generated #define writes into that table, and without a cap each such
	// line raises the budget of the next one, so amplification could raise its
	// own ceiling.  A per-line cap bounds one expansion; a table cap bounds
	// what the table can add to every line's budget.  Both are far above any
	// real file and far below a memory fence.
	maxMacroTableTokens = 1 << 16 // 65536 tokens across every stored body
	maxMacroTableText   = 1 << 20 // 1 MiB of text across every stored body
	maxExpansionTokens  = 1 << 20 // 1048576 tokens for one line
	maxExpansionText    = 8 << 20 // 8 MiB of text for one line
)

// textflagHeader names the one header gasm does not splice: its flag macros
// (NOSPLIT, RODATA, …) are consumed by name throughout gasm's parser,
// encoders and checker, and expanding them to their numeric constants would
// leave every consumer blind to them.
const textflagHeader = "textflag.h"

// macroDef is one #define.  A nil args slice is an object macro; a non-nil
// (possibly empty) one is parameterised, the C distinction between
// "#define A(x)" and "#define A (x)".
type macroDef struct {
	name string
	args []string
	body []token.Token
}

// preproc carries the state of one expansion pass: the live macro table, the
// chain of files currently being read, for cycle detection, and the
// conditional-inclusion stack of #ifdef regions.
type preproc struct {
	opts       Options
	macros     map[string]*macroDef
	errs       []error
	stack      []string // absolute paths of files being read, innermost last
	ifdefStack []bool   // one entry per open #ifdef/#ifndef, its truth
	bodyTokens int      // total length of every defined macro body
	bodyText   int      // total text length of every defined macro body

	// selectorVerdictLines are the lines the toolchain's parse answered
	// already, whichever half of the front end answered.  The toolchain's
	// parse reports one error per line ("Only one error per line",
	// cmd/asm/internal/asm/parse.go), so the same sentence family answers a
	// line once, however many of its expansions dangle, from however deep a
	// nesting they come; the set travels to the parse state, whose own
	// verdicts share it, so a verdict the expansion answered on a later
	// line survives the parse answering an earlier one.
	selectorVerdictLines map[int]bool
}

// enabled reports whether the position being read is inside a live
// conditional branch.  Directives inside a disabled branch contribute
// nothing, and its content lines are dropped, exactly as the toolchain's
// input stack does.
func (pp *preproc) enabled() bool {
	return len(pp.ifdefStack) == 0 || pp.ifdefStack[len(pp.ifdefStack)-1]
}

func (pp *preproc) errorf(pos token.Position, format string, args ...any) {
	pp.errs = append(pp.errs, Error{Pos: pos, Msg: fmt.Sprintf(format, args...)})
}

// selectorRefusal reports the toolchain's verdict for a selector suffix an
// expansion cannot take, word for word as the live assembler answers the
// shape (measured on go tool asm, arm64 and amd64 alike), at the
// invocation.  One report per line, the toolchain's own error latch, whose
// answered lines the parse below inherits: the toolchain reports one error
// per line for the whole statement, expansion and operand read alike.
func (pp *preproc) selectorRefusal(pos token.Position, msg string) {
	if pp.selectorVerdictLines[pos.Line] {
		return
	}
	pp.selectorVerdictLines[pos.Line] = true
	pp.errorf(pos, "%s", msg)
}

// fileLines tokenizes and preprocesses one file into logical lines.
// Directive lines are kept (the parser records them for the tooling);
// #include lines are replaced by the included file's lines.  includePos is
// the position of the #include that pulled this file in, zero for the
// top-level file, and only serves cycle diagnostics.
func (pp *preproc) fileLines(path string, tokens []token.Token, includePos token.Position) [][]token.Token {
	abs, err := filepath.Abs(path)
	if err != nil {
		// Abs fails only through os.Getwd: an absolute path is cleaned
		// without a syscall and a relative one asks for the working
		// directory (go1.27.3, path/filepath), so no value of path and
		// nothing the file carries can land here, only a working
		// directory deleted under the process.  The cleaned spelling
		// keeps cycle detection alive in that state all the same.
		abs = filepath.Clean(path)
	}
	if slices.Contains(pp.stack, abs) {
		if includePos.IsValid() {
			pp.errorf(includePos, "#include %q: include cycle (%s is already being read)", path, filepath.Base(path))
		}
		return nil
	}
	pp.stack = append(pp.stack, abs)

	var out [][]token.Token
	for _, line := range splitLines(tokens) {
		if len(line) == 0 {
			out = append(out, line)
			continue
		}
		if line[0].Kind == token.Hash {
			out = append(out, pp.directive(line, filepath.Dir(path))...)
			continue
		}
		if !pp.enabled() {
			continue
		}
		// What the expansion produced goes back through the directive
		// processing: the toolchain reads a macro's body tokens through the
		// same input stream as the file itself, so an #ifdef inside a
		// #define body (the runtime's BREAK macro, whose BRK carries the
		// GOOS_windows immediate) is evaluated at every expansion against
		// the macro table of the moment, not stored as text.
		for _, expanded := range splitOnSemicolons(pp.expandTokens(line)) {
			if len(expanded) > 0 && expanded[0].Kind == token.Hash {
				out = append(out, pp.directive(expanded, filepath.Dir(path))...)
				continue
			}
			if !pp.enabled() {
				continue
			}
			out = append(out, expanded)
		}
	}
	pp.stack = pp.stack[:len(pp.stack)-1]
	if len(pp.stack) == 0 && len(pp.ifdefStack) > 0 {
		// The stack is per-input, shared across includes, so only the
		// top-level file's end can decide the input was left unclosed.
		pp.errorf(token.Position{Line: 1, Column: 1}, "unclosed #ifdef or #ifndef")
	}
	return out
}

// directive processes one '#' line and returns the lines to keep in the
// stream: every directive line is kept as-is for the parser (which records
// it), except #include, which is replaced by the spliced content.
// Conditionals are tracked on every line; every other directive is inert
// inside a disabled branch.
func (pp *preproc) directive(line []token.Token, dir string) [][]token.Token {
	if len(line) < 2 || line[1].Kind != token.Ident {
		return [][]token.Token{line}
	}
	switch line[1].Text {
	case "ifdef", "ifndef":
		pp.ifdef(line, line[1].Text == "ifndef")
	case "else":
		pp.elseBranch(line)
	case "endif":
		pp.endif(line)
	case "define":
		if pp.enabled() {
			pp.define(line)
		}
	case "undef":
		if pp.enabled() {
			pp.undef(line)
		}
	case "include":
		if pp.enabled() {
			return pp.include(line, dir)
		}
	default:
		// #line and unknown directives are recorded but not interpreted:
		// conservative support keeps the parser's view intact and files
		// using them fail on their content, not silently.
	}
	return [][]token.Token{line}
}

// ifdef handles "#ifdef NAME" and "#ifndef NAME", pushing the branch's truth
// onto the conditional stack.  A branch opened inside a disabled region is
// itself disabled, however the name resolves.
func (pp *preproc) ifdef(line []token.Token, inverted bool) {
	truth := false
	if len(line) >= 3 && line[2].Kind == token.Ident {
		_, defined := pp.macros[line[2].Text]
		truth = defined != inverted
	} else {
		pp.errorf(line[0].Pos, "expected identifier after #%s", line[1].Text)
	}
	if !pp.enabled() {
		truth = false
	}
	pp.ifdefStack = append(pp.ifdefStack, truth)
}

// elseBranch flips the innermost conditional's truth, but only when the
// region enclosing it is itself live: the toolchain keeps outer overrides.
func (pp *preproc) elseBranch(line []token.Token) {
	if len(pp.ifdefStack) == 0 {
		pp.errorf(line[0].Pos, "unmatched #else")
		return
	}
	if len(pp.ifdefStack) == 1 || pp.ifdefStack[len(pp.ifdefStack)-2] {
		pp.ifdefStack[len(pp.ifdefStack)-1] = !pp.ifdefStack[len(pp.ifdefStack)-1]
	}
}

// endif closes the innermost conditional.
func (pp *preproc) endif(line []token.Token) {
	if len(pp.ifdefStack) == 0 {
		pp.errorf(line[0].Pos, "unmatched #endif")
		return
	}
	pp.ifdefStack = pp.ifdefStack[:len(pp.ifdefStack)-1]
}

// define parses "#define NAME[(formals)] body" into the macro table.  The
// body runs to the end of the logical line (the lexer has already spliced
// backslash continuations) and stops at a comment, which never expands.
// A parameter list the toolchain would not accept is a bad definition: the
// whole #define is rejected, and the name stays unbound.
func (pp *preproc) define(line []token.Token) {
	if len(line) < 3 || line[2].Kind != token.Ident {
		return
	}
	name := line[2]
	args := []string(nil)
	body := line[3:]
	// The definition is parameterised only when '(' follows the name
	// directly; the toolchain separates "#define A(x)" from "#define A (x)"
	// by adjacency, and so does the column check here.  The check needs the
	// name's own layout, and a name stamped by an expansion (restamp sets
	// Pos == End, which no file Ident has) carries none: its
	// column is the invocation token's, not the name's, so comparing it
	// against a file token's column reads a layout that formatting may
	// legitimately change.  The toolchain's own pushed-slice column is
	// equally blind here (cmd/asm/internal/lex/slice.go: "we cannot tell the
	// difference ... and not worth it"), so a stamped name never reads the
	// '(' as a parameter list and the definition stays an object macro.
	if len(body) > 0 && body[0].Kind == token.LParen && name.End != name.Pos &&
		body[0].Pos.Column == name.Pos.Column+utf8.RuneCountInString(name.Text) {
		var ok bool
		args, body, ok = formalList(body)
		if !ok {
			pp.errorf(name.Pos, "bad definition for macro %s", name.Text)
			return
		}
	}
	// The toolchain's tokenizer drops comments before the body is stored: a
	// block comment inside the body (the runtime's CALLFN carries /* ... */
	// between its statements) disappears and the body continues past it,
	// while a line comment ends the definition, because it swallows the rest
	// of the physical line, a trailing continuation included.  The body is a
	// span of the shared token stream, so DeleteFunc runs on a copy: shifting
	// in place would move tokens inside the stream itself, and a later reader
	// of the same span would see the directive already edited.
	body = slices.DeleteFunc(slices.Clone(body), func(t token.Token) bool {
		return t.Kind == token.Comment && strings.HasPrefix(t.Text, "/*")
	})
	if i := slices.IndexFunc(body, func(t token.Token) bool { return t.Kind == token.Comment }); i >= 0 {
		body = body[:i]
	}
	oldTokens, oldText := 0, 0
	if old, exists := pp.macros[name.Text]; exists {
		// The toolchain refuses redefinition, so a file the oracle accepts
		// never redefines; failing here keeps that contract visible.  The old
		// body stays counted until the new one fits the table ceiling, so a
		// rejected definition leaves the table exactly as it was.
		pp.errorf(name.Pos, "redefinition of macro %s", name.Text)
		oldTokens, oldText = len(old.body), tokenText(old.body)
	}
	stored := pp.bodyWithBreaks(body)
	if pp.bodyTokens-oldTokens+len(stored) > maxMacroTableTokens ||
		pp.bodyText-oldText+tokenText(stored) > maxMacroTableText {
		pp.errorf(name.Pos, "macro table exceeds the work budget of %d tokens and %d text bytes",
			maxMacroTableTokens, maxMacroTableText)
		return
	}
	pp.bodyTokens += len(stored) - oldTokens
	pp.bodyText += tokenText(stored) - oldText
	pp.macros[name.Text] = &macroDef{name: name.Text, args: args, body: stored}
}

// formalList reads the parameter list at the head of a macro definition, the
// tokens after the '(' that follows the name.  The list the toolchain
// accepts is identifiers separated by single commas and closed by ')': the C
// variadic spellings ("..." and the GNU "name...", a single token here
// because the lexer reads dots as identifier characters), an empty or
// trailing parameter, a missing comma, a stray token and an unterminated
// list are all rejected at the definition, so a use never silently binds to
// a parameter list the writer did not write.
func formalList(body []token.Token) (args []string, rest []token.Token, ok bool) {
	i := 1
	expectName := true
	for {
		if i >= len(body) {
			return nil, nil, false
		}
		switch body[i].Kind {
		case token.RParen:
			if expectName && len(args) > 0 {
				return nil, nil, false // a trailing comma
			}
			if args == nil {
				args = []string{} // zero parameters, still parameterised
			}
			return args, body[i+1:], true
		case token.Ident:
			if !expectName || strings.ContainsRune(body[i].Text, '.') {
				return nil, nil, false
			}
			args = append(args, body[i].Text)
			expectName = false
		case token.Comma:
			if expectName {
				return nil, nil, false // an empty parameter
			}
			expectName = true
		default:
			return nil, nil, false
		}
		i++
	}
}

// bodyWithBreaks records the statement boundaries the continuations carry.
// The lexer splices backslash-continued lines into one logical line, but the
// toolchain keeps the newline as a token in the stored body, which is how a
// multi-instruction body without semicolons (the arm64 style) still splits
// into statements on expansion.  A line change inside the logical line is
// exactly a continuation, so the boundary is restored from the positions.
func (pp *preproc) bodyWithBreaks(body []token.Token) []token.Token {
	out := make([]token.Token, 0, len(body))
	for i, t := range body {
		if i > 0 && t.Pos.Line != body[i-1].Pos.Line {
			out = append(out, token.Token{Kind: token.Newline, Text: "\n", Pos: t.Pos, End: t.Pos})
		}
		out = append(out, t)
	}
	return out
}

// undef handles "#undef NAME", which the toolchain honours and requires to
// name a defined macro.
func (pp *preproc) undef(line []token.Token) {
	if len(line) < 3 || line[2].Kind != token.Ident {
		return
	}
	def, ok := pp.macros[line[2].Text]
	if !ok {
		pp.errorf(line[2].Pos, "#undef for undefined macro %s", line[2].Text)
		return
	}
	pp.bodyTokens -= len(def.body)
	pp.bodyText -= tokenText(def.body)
	delete(pp.macros, line[2].Text)
}

// include resolves and splices "#include \"file\"".  A header that cannot be
// read keeps the directive line in the stream, with a diagnostic.
func (pp *preproc) include(line []token.Token, dir string) [][]token.Token {
	if len(line) < 3 || line[2].Kind != token.String {
		return [][]token.Token{line}
	}
	header := line[2]
	name, err := strconv.Unquote(header.Text)
	if err != nil {
		pp.errorf(header.Pos, "unquoting include file name: %v", err)
		return [][]token.Token{line}
	}
	if filepath.Base(name) == textflagHeader {
		// Flag macros are handled natively (see textflagHeader); the
		// directive stays so tools still see the include.
		return [][]token.Token{line}
	}
	resolved, ok := pp.resolve(name, dir)
	if !ok {
		searched := append([]string{dir}, pp.opts.IncludeDirs...)
		pp.errorf(header.Pos, "#include %q: file not found (searched %s)", name, strings.Join(searched, ", "))
		return [][]token.Token{line}
	}
	src, err := os.ReadFile(resolved)
	if err != nil {
		pp.errorf(header.Pos, "#include %q: %v", name, err)
		return [][]token.Token{line}
	}
	return pp.fileLines(resolved, lexer.Tokenize(string(src)), header.Pos)
}

// resolve looks an include name up the way the toolchain does: as written
// (relative to the working directory), then relative to the including
// file's directory, then in each -I directory in order.
func (pp *preproc) resolve(name, dir string) (string, bool) {
	candidates := []string{name}
	if !filepath.IsAbs(name) {
		candidates = append(candidates, filepath.Join(dir, name))
		for _, d := range pp.opts.IncludeDirs {
			candidates = append(candidates, filepath.Join(d, name))
		}
	}
	for _, c := range candidates {
		if st, err := os.Stat(c); err == nil && !st.IsDir() {
			return c, true
		}
	}
	return "", false
}

// tokenFrame is one layer of the pending token stream during expansion: a
// slice of tokens plus how far it has been read.
type tokenFrame struct {
	toks []token.Token
	i    int
}

// expandTokens expands every macro invocation in a token sequence,
// recursively, with a depth guard, the way the toolchain's input stack
// re-reads pushed tokens: an object macro may name a parameterised one, and
// the argument list of the expansion may then come from the tokens that
// follow.  The pending stream is a stack of frames, so an expansion pushes
// its body as the next thing to read instead of splicing it into one flat
// slice: a long run of invocations costs work proportional to what it
// produces, never the square of the line.  Work is billed against two
// budgets, token count and text length, because a body that repeats its
// argument multiplies every nesting level, and a compound body token can
// grow one token's text while the token count stays flat; amplification that
// outgrows either budget is an error, not an hours-long machine commitment.
func (pp *preproc) expandTokens(in []token.Token) []token.Token {
	stack := []tokenFrame{{toks: in}}
	out := make([]token.Token, 0, len(in))
	consecutive := 0
	budget := min(expandWorkFactor*(len(in)+pp.bodyTokens)+expandWorkFloor, maxExpansionTokens)
	textBudget := min(expandWorkFactor*(tokenText(in)+pp.bodyText)+expandWorkFloor, maxExpansionText)
	tokenLimit, textLimit := budget, textBudget
	spent := func(n int) bool {
		budget -= n
		return budget < 0
	}
	spentText := func(n int) bool {
		textBudget -= n
		return textBudget < 0
	}

	// nextAfter returns the first unread token behind the invocation at the
	// top of the stack, together with the frame and offset it sits at.
	nextAfter := func() (fi, off int, tok token.Token, ok bool) {
		for j, s := range slices.Backward(stack) {
			start := s.i
			if j == len(stack)-1 {
				start++
			}
			if start < len(s.toks) {
				return j, start, s.toks[start], true
			}
		}
		return 0, 0, token.Token{}, false
	}

	for len(stack) > 0 {
		top := &stack[len(stack)-1]
		if top.i >= len(top.toks) {
			stack = stack[:len(stack)-1]
			continue
		}
		t := top.toks[top.i]
		if t.Kind != token.Ident {
			out = append(out, t)
			top.i++
			consecutive = 0
			if spent(1) {
				break
			}
			continue
		}
		def, suffix := pp.macroFor(t.Text)
		if def == nil {
			out = append(out, t)
			top.i++
			consecutive = 0
			if spent(1) {
				break
			}
			continue
		}
		// The guard mirrors the toolchain's: 100 nested invocations in a
		// row without a plain token between them means recursion.
		consecutive++
		if consecutive > maxExpansionDepth {
			pp.errorf(t.Pos, "recursive macro invocation (deeper than %d levels)", maxExpansionDepth)
			return nil
		}
		if def.args == nil {
			top.i++
			body := restamp(def.body, t.Pos)
			if suffix != "" {
				// The macro was reached only through a compound spelling
				// (ACC0.B16 over "#define ACC0 V8"), so the selector has
				// to travel with the expansion.  An expansion ending in no
				// identifier cannot take it: over an immediate the
				// toolchain reads the constant and refuses the selector
				// outright, so the refusal is reported at the use instead
				// of leaving the parser to drop the suffix silently, the
				// sentence the body's own shape answers.
				var bound bool
				if body, bound = appendSelector(body, suffix, t.Pos); !bound {
					if msg, ok := danglingSelectorVerdict(def.body); ok {
						pp.selectorRefusal(t.Pos, msg)
					}
				} else if name, ok := dollarNamed(def.body); ok {
					// The suffix bound onto the one name behind the $
					// ($V0.H): the toolchain reads the whole spelling as
					// the prefix over a register and refuses it there.
					pp.selectorRefusal(t.Pos, "prefix $ not allowed for shifted register: $"+name)
				}
			}
			stack = append(stack, tokenFrame{toks: body})
			if spent(len(body)) || spentText(tokenText(body)) {
				break
			}
			continue
		}
		// A parameterised macro invoked without its parentheses stands
		// unexpanded, naming itself, as in the toolchain.  The parenthesis
		// may sit past the end of this body, in the pending frames behind
		// it, exactly where the toolchain's input stack would find it.
		if _, _, nxt, ok := nextAfter(); !ok || nxt.Kind != token.LParen {
			out = append(out, t)
			top.i++
			consecutive = 0
			if spent(1) {
				break
			}
			continue
		}
		args, fi, off, ok := pp.collectArgs(stack, t)
		if !ok {
			return nil
		}
		if spent(collectedTokens(args)) {
			break
		}
		// A zero-argument macro may be invoked as NAME().
		if len(def.args) == 0 && len(args) == 1 && len(args[0]) == 0 {
			args = nil
		}
		if len(args) != len(def.args) {
			pp.errorf(t.Pos, "wrong arg count for macro %s: got %d, want %d", t.Text, len(args), len(def.args))
			// Skip the invocation: drop the frames it consumed and resume
			// right after its closing parenthesis.
			stack = stack[:fi+1]
			stack[fi].i = off
			consecutive = 0
			continue
		}
		sub := make([]token.Token, 0, len(def.body))
		for _, bt := range def.body {
			if bt.Kind == token.Ident {
				if k := slices.Index(def.args, bt.Text); k >= 0 {
					sub = append(sub, restamp(args[k], t.Pos)...)
					continue
				}
				// A parameter inside a compound spelling: the lexer folds
				// A.S4 and FCVTLD.MODE into one identifier each, so the
				// whole-token match above cannot see the parameter.  The
				// toolchain lexes the period separately and substitutes
				// whichever side names a parameter.
				if toks, ok, dangled := substituteCompound(bt.Text, def.args, args); ok {
					sub = append(sub, restamp(toks, t.Pos)...)
					// A value no identifier closes on leaves the suffix
					// standing alone, and the toolchain refuses it at the
					// use; report that verdict rather than let the parser
					// drop the suffix silently, the sentence the value's
					// own shape answers, one per line however many body
					// operands dangle.  A suffix that bound onto the one
					// name behind the $ ($V0.H over x.H with $V0) is the
					// same refusal on the bind path.
					if dangled != nil {
						if msg, ok := danglingSelectorVerdict(dangled); ok {
							pp.selectorRefusal(t.Pos, msg)
						}
					} else if name, ok := dollarNamed(toks); ok {
						pp.selectorRefusal(t.Pos, "prefix $ not allowed for shifted register: $"+name)
					}
					continue
				}
			}
			sub = append(sub, bt)
		}
		// The invocation consumed every frame down to its closing
		// parenthesis; resume there, with the substitution read first.
		// The whole expansion carries the invocation's position, body and
		// arguments alike: the toolchain's cpp reports the invocation line
		// for every statement a parameterised macro expands to (measured
		// on go tool asm: a CALLFN body is one flat line in the object's
		// pcline table), never the definition's lines.
		stack = stack[:fi+1]
		stack[fi].i = off
		stack = append(stack, tokenFrame{toks: restamp(sub, t.Pos)})
		if spent(len(sub)) || spentText(tokenText(sub)) {
			break
		}
	}
	if budget < 0 || textBudget < 0 {
		pp.errorf(in[0].Pos, "macro expansion exceeds the work budget of %d tokens and %d text bytes",
			tokenLimit, textLimit)
		return nil
	}
	return out
}

// tokenText is the total text length of a token run, the measure the text
// budget bills beside the token count: a compound body token substituted
// into both halves keeps its token count while its text doubles, so the
// count alone cannot stop the growth.
func tokenText(ts []token.Token) int {
	n := 0
	for _, t := range ts {
		n += len(t.Text)
	}
	return n
}

// collectedTokens counts the tokens an argument list carried off the pending
// stream, so the expansion's work budget pays for reading them.
func collectedTokens(args [][]token.Token) int {
	n := 0
	for _, a := range args {
		n += len(a)
	}
	return n
}

// macroFor finds the macro a use names.  The lexer folds NAME.selector into
// one identifier token, so a macro written behind a selector suffix
// (ACC0.B16 over "#define ACC0 V8") never matches a whole-token table
// lookup; the toolchain splits on the period and reads the two halves, so
// the prefix before the FIRST period is tried here as well and the caller
// re-attaches the suffix to whatever the macro expands to.  Only a whole
// name counts: AB.S4 does not reach a macro named A, and a parameterised
// macro is not hidden behind a selector, because its invocation would need
// the parentheses to follow the bare name.
func (pp *preproc) macroFor(text string) (*macroDef, string) {
	if def := pp.macros[text]; def != nil {
		return def, ""
	}
	if j := strings.IndexByte(text, '.'); j > 0 {
		if def := pp.macros[text[:j]]; def != nil && def.args == nil {
			return def, text[j:]
		}
	}
	return nil, ""
}

// appendSelector glues a selector suffix onto an object macro's expansion:
// the selector binds to the identifier the expansion ends with, the way the
// toolchain's operand parser reads V0 and .B16 back as one register
// spelling.  An expansion that does not end in an identifier cannot take
// the selector; bound reports whether it did, and the suffix then travels
// as its own token so the operand keeps its verbatim spelling while the
// caller answers for the shapes the toolchain refuses.
func appendSelector(body []token.Token, suffix string, pos token.Position) (out []token.Token, bound bool) {
	if n := len(body); n > 0 && body[n-1].Kind == token.Ident {
		body[n-1].Text += suffix
		return body, true
	}
	return append(body, token.Token{Kind: token.Ident, Text: suffix, Pos: pos, End: pos}), false
}

// closedImmediate reports whether ts is one closed immediate constant, the
// value a selector suffix can only dangle after: the toolchain's operand
// parse reads the whole run as a constant, the $ prefix or not ($4, 4, -8,
// ~0, $(1+2), $-4, (8), $"…", $'a' and $1.5 all measured on go tool asm,
// arm64 and amd64 alike), and then expects the operand to end, answering
// "expected end of operand, found ." for whatever follows.  A rune constant
// is an immediate the toolchain closes on the same way, $ or not ('a'.H
// answers the closed sentence), while a bare string is not, its own
// sentence the toolchain answers first.  Symbol-shaped runs ($y(SB),
// y+8(FP), $V0) and constants with a register group behind them ($4(SP),
// (8)(SP)) carry other verdicts and stay outside the predicate.
func closedImmediate(ts []token.Token) bool {
	dollar := len(ts) > 0 && ts[0].Kind == token.Dollar
	if dollar {
		ts = ts[1:]
	}
	if len(ts) == 0 || ts[0].Kind == token.Ident {
		return false
	}
	if ts[0].Kind == token.Rune {
		return true
	}
	if dollar && ts[0].Kind == token.String {
		return true
	}
	if _, rest, ok := foldExpr(ts); ok && len(rest) == 0 {
		return true
	}
	_, _, rest, ok := foldFloatExpr(ts, 0)
	return ok && len(rest) == 0
}

// danglingSelectorVerdict answers the toolchain's verdict for a selector
// suffix an expansion cannot bind, the value it dangled after classified
// shape by shape, each sentence the live assembler's own word for the
// spelling (measured on go tool asm; arm64 answers every shape, amd64 the
// symbol and string ones, the register-suffix constants diverging there to
// "expected end of operand, found .", the arm64 sentences the ones pinned):
//
//	a closed immediate ($4, $1.5, (8), $"…", 'a')
//	    "expected end of operand, found ."
//	a bare string constant ("ab")
//	    "string constant must be an immediate"
//	a closed constant with one pseudo-register group, alone or with its
//	index group ($4(SP), (8)(SP), $4(SP)(R9*2), $4(FP), $4(SB), $4(PC))
//	    "cannot reference SP without a symbol" and its FP and SB kin,
//	    PC its own "illegal addressing mode for PC"
//	a symbol reference with its group (y(SB), $y(SB), y+8(FP))
//	    "expected '(', found ."
//
// One identifier behind the $ ($V0) never dangles: the selector binds onto
// the name and its refusal travels the bind path instead, dollarNamed
// below.  Every other shape stays unclassified and silent, its verdict the
// arch layer's.  The one measured shape no syntax class can answer here is
// the closed constant with a general-register group behind it ($4(AX)):
// the toolchain reads "expected register; found AX" on arm64, where AX
// names no register, and "expected end of operand, found ." on amd64,
// where the group parses and the suffix dangles behind it; which sentence
// holds turns on the architecture's register table, and this parser
// carries no GOARCH and no table, so the shape stays with the arch layer
// on both.
func danglingSelectorVerdict(ts []token.Token) (string, bool) {
	if closedImmediate(ts) {
		return "expected end of operand, found .", true
	}
	dollar := len(ts) > 0 && ts[0].Kind == token.Dollar
	if dollar {
		ts = ts[1:]
	}
	if len(ts) == 0 {
		return "", false
	}
	// An identifier-led run that closes as a symbol reference: the
	// toolchain reads the reference and expects the index group's '('
	// behind it, finding the selector's period.
	if ts[0].Kind == token.Ident {
		if sym, n := parseSymbolPrefix(ts); sym != nil && n == len(ts) && sym.Pseudo != "" {
			return "expected '(', found .", true
		}
		return "", false
	}
	if !dollar && len(ts) == 1 && ts[0].Kind == token.String {
		return "string constant must be an immediate", true
	}
	// A closed constant with one pseudo-register group behind it, alone or
	// with the one index group behind that ($4(SP), (8)(SP),
	// $4(SP)(R9*2)): the toolchain's addressing check fires before the
	// selector is read, with the register named.
	if _, rest, ok := foldExpr(ts); ok && len(rest) >= 3 && isPseudoGroup(rest[:3]) && immTail(rest) {
		if rest[1].Text == "PC" {
			return "illegal addressing mode for PC", true
		}
		return "cannot reference " + rest[1].Text + " without a symbol", true
	}
	return "", false
}

// dollarNamed answers the name of the one $-prefixed identifier run a
// selector travels with: the object body's [Dollar, Ident] ($V0), which the
// suffix binds onto, or the substituted [Dollar, Ident("name.sel")] a
// compound body leaves.  The toolchain reads the whole spelling as the
// prefix over a register and refuses it with "prefix $ not allowed for
// shifted register: $name" (measured on go tool asm, arm64; amd64 answers
// "expected '(', found ." there, and a name an architecture holds as a
// symbol rather than a register answers the symbol sentence on both, a
// distinction the parser cannot make without a register table, so the
// register sentence answers every $-prefixed name).
func dollarNamed(ts []token.Token) (string, bool) {
	if len(ts) != 2 || ts[0].Kind != token.Dollar || ts[1].Kind != token.Ident {
		return "", false
	}
	name := ts[1].Text
	if j := strings.IndexByte(name, '.'); j > 0 {
		name = name[:j]
	}
	return name, true
}

// substituteCompound splits a compound body token at its periods and
// substitutes every part that names a parameter: the lexer folds A.S4 and
// FCVTLD.MODE into one identifier each, while the toolchain lexes the period
// separately and substitutes whichever side names a parameter, before the
// selector (A.S4) or behind a fixed prefix (FCVTLD.MODE over the formal
// MODE).  Parts naming no parameter keep their text, and a compound with no
// parameter part is left alone, so AB.S4 is untouched even though a
// parameter A is bound.  The substituted halves are pasted back into one
// identifier where the pieces allow it: a literally spelled FCVTLD.RDN
// arrives as a single folded token, and the parser reads operands expecting
// that spelling.  Where a substituted value ends in no identifier, the
// suffix after it cannot bind and stands as its own token; dangled returns
// that value, nil when every suffix bound or the run it dangled after is
// empty, the caller's signal that the toolchain refuses the spelling over
// an immediate.
func substituteCompound(text string, args []string, vals [][]token.Token) (out []token.Token, hit bool, dangled []token.Token) {
	parts := strings.Split(text, ".")
	if len(parts) < 2 {
		return nil, false, nil
	}
	for _, p := range parts {
		if slices.Contains(args, p) {
			hit = true
			break
		}
	}
	if !hit {
		return nil, false, nil
	}
	// lastVal is the value the next suffix glues onto, kept so a suffix it
	// cannot bind can say what it dangled after.
	var lastVal []token.Token
	glue := func(s string) {
		if n := len(out); n > 0 && out[n-1].Kind == token.Ident {
			out[n-1].Text += s
			return
		}
		if dangled == nil {
			dangled = lastVal
		}
		out = append(out, token.Token{Kind: token.Ident, Text: s})
	}
	for i, p := range parts {
		k := slices.Index(args, p)
		if i > 0 {
			switch {
			case k < 0:
				glue("." + p)
				continue
			case len(vals[k]) > 0 && vals[k][0].Kind == token.Ident:
				glue("." + vals[k][0].Text)
				out = append(out, vals[k][1:]...)
				continue
			default:
				glue(".")
			}
		}
		if k >= 0 {
			out = append(out, vals[k]...)
			lastVal = vals[k]
		} else {
			out = append(out, token.Token{Kind: token.Ident, Text: p})
		}
	}
	return out, true, dangled
}

// collectArgs reads the actual argument tokens of an invocation at the top
// of the stack, whose opening parenthesis is the first unread token behind
// the invocation.  Commas separate arguments except inside nested
// parentheses, and the list may run on into the pending frames below, the
// way the toolchain's input stack keeps reading pushed-back tokens.  It
// returns the arguments together with the frame and offset of the first
// token after the closing parenthesis; ok is false when the list never
// closes, which is a diagnostic.
func (pp *preproc) collectArgs(stack []tokenFrame, name token.Token) (args [][]token.Token, fi, off int, ok bool) {
	var cur []token.Token
	nesting := 0
	started := false
	for j, s := range slices.Backward(stack) {
		start := s.i
		if j == len(stack)-1 {
			start++ // past the invocation's name
		}
		for k := start; k < len(s.toks); k++ {
			t := s.toks[k]
			if !started {
				// The opening parenthesis itself.
				started = true
				continue
			}
			switch t.Kind {
			case token.LParen:
				nesting++
				cur = append(cur, t)
			case token.RParen:
				if nesting == 0 {
					return append(args, cur), j, k + 1, true
				}
				nesting--
				cur = append(cur, t)
			case token.Comma:
				if nesting == 0 {
					args = append(args, cur)
					cur = nil
					continue
				}
				cur = append(cur, t)
			case token.Comment:
				pp.errorf(name.Pos, "unterminated arg list invoking macro %s", name.Text)
				return nil, 0, 0, false
			default:
				cur = append(cur, t)
			}
		}
	}
	pp.errorf(name.Pos, "unterminated arg list invoking macro %s", name.Text)
	return nil, 0, 0, false
}

// restamp copies body tokens to the invocation's position, so diagnostics
// and the line table point where the macro was used, as the toolchain's
// input stack does.
func restamp(body []token.Token, pos token.Position) []token.Token {
	out := make([]token.Token, len(body))
	for i, t := range body {
		t.Pos, t.End = pos, pos
		out[i] = t
	}
	return out
}

// splitOnSemicolons breaks a token sequence at ';' statement separators and
// at the Newline markers that record continuation boundaries inside macro
// bodies, producing the logical lines the parser expects.  The separators
// carry no meaning beyond the break, so the pieces are exactly what the same
// statements on separate lines would produce.
func splitOnSemicolons(ts []token.Token) [][]token.Token {
	var out [][]token.Token
	start := 0
	for i, t := range ts {
		if t.Kind == token.Semicolon || t.Kind == token.Newline {
			if i > start {
				out = append(out, ts[start:i])
			}
			start = i + 1
		}
	}
	if start < len(ts) {
		out = append(out, ts[start:])
	}
	return out
}
