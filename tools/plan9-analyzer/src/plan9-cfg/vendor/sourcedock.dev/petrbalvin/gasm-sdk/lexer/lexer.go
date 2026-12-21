// Copyright (c) 2026 Petr Balvín <opensource@petrbalvin.org> (https://petrbalvin.org)
// SPDX-License-Identifier: BSD-3-Clause

// Package lexer implements a hand-written scanner for Go's Plan 9 assembler
// (GAsm).  It turns a source string into a flat token stream that the parser,
// formatter and language server all build on.  The scanner is deliberately
// permissive: it never panics and maps anything it cannot classify to an
// Illegal token so that downstream tools can still operate on malformed input.
package lexer

import (
	"strings"
	"unicode"
	"unicode/utf8"

	"sourcedock.dev/petrbalvin/gasm-sdk/token"
)

const (
	// middleDot is the Plan 9 symbol separator (U+00B7), used in
	// ·funcName(SB): it stands for the period between package path and name.
	middleDot = '·'
	// divisionSlash is the Plan 9 path separator (U+2215), used inside the
	// package path of a symbol: internal∕runtime∕atomic·Xchg.  Like the
	// middle dot it is an identifier character, so a package path containing
	// it lexes as one name; the ordinary slash (U+002F) stays punctuation.
	divisionSlash = '∕'
)

// Lexer scans a source string one token at a time.  It walks the source as
// bytes, decoding each rune once at the moment it is consumed: no rune slice
// and no offset table stand between the source and the token stream.  A
// Position reports the source's own byte offsets, so an invalid byte, one
// that decodes to U+FFFD while occupying a single byte, keeps every later
// offset true against the original source rather than counting the three
// replacement bytes it stands for in the token text.
type Lexer struct {
	src  string // the source, byte index l.i at the current rune
	i    int    // byte offset of the current rune
	r    rune   // the current rune, 0 past the end
	w    int    // byte width of r, 0 past the end
	line int    // one-based line of the current rune
	col  int    // one-based rune column of the current rune
	bad  bool   // an invalid byte was consumed since the current token began
}

// New returns a Lexer over src.
func New(src string) *Lexer {
	l := &Lexer{src: src, line: 1, col: 1}
	l.decode()
	return l
}

// decode fills r and w with the rune at the current byte offset, leaving
// both zero at the end of the input; every advance ends with one, so each
// rune of the source is decoded exactly once on its way through.
func (l *Lexer) decode() {
	if l.i >= len(l.src) {
		l.r, l.w = 0, 0
		return
	}
	l.r, l.w = utf8.DecodeRuneInString(l.src[l.i:])
}

// Tokenize scans src fully and returns every token up to and including the
// trailing EOF token.
func Tokenize(src string) []token.Token {
	l := New(src)
	// Real assembler sources carry a token every five to eight bytes, the
	// comments and the identifier runs alike, so a fifth of the source is
	// enough slots for the whole stream of any kernel and the append lands
	// in one allocation.  A denser input, the punctuation soup and the empty
	// file among them, grows from that base the way append always has: the
	// estimate bounds nothing, it only skips the doubling chain the grows
	// would otherwise copy along the way.
	out := make([]token.Token, 0, len(src)/5+8)
	for {
		tok := l.Next()
		out = append(out, tok)
		if tok.Kind == token.EOF {
			return out
		}
	}
}

// atEnd reports whether the scanner sits past the last rune.  Only the index
// decides: a literal NUL rune in the source is a real character, not the end
// of input, even though cur() returns 0 for both.
func (l *Lexer) atEnd() bool { return l.i >= len(l.src) }

// cur returns the current rune, or 0 at end of input.  A real NUL rune in the
// source is indistinguishable here; callers that must tell them apart use
// atEnd.
func (l *Lexer) cur() rune { return l.r }

// peek returns the rune k positions ahead, or 0 past the end.  The look-aheads
// the scanner runs are the one-rune kind, settled where the current rune
// ends; a deeper k walks the decodes forward, never touching scanner state.
func (l *Lexer) peek(k int) rune {
	if k == 0 {
		return l.r
	}
	off := l.i + l.w
	for step := 1; off < len(l.src); step++ {
		r, size := utf8.DecodeRuneInString(l.src[off:])
		if step == k {
			return r
		}
		off += size
	}
	return 0
}

// pos snapshots the current source position.
func (l *Lexer) pos() token.Position {
	return token.Position{Offset: l.i, Line: l.line, Column: l.col}
}

// span returns the token text from the byte offset start (inclusive) to the
// current position (exclusive).  Where no invalid byte was consumed since
// the token began, that is the source's own slice, the decode-then-encode
// round trip leaving valid bytes untouched.  Where one was, the text is the
// rune stream re-encoded, each invalid byte standing as the three-byte
// U+FFFD the scanner's replacement decodes to.
func (l *Lexer) span(start int) string {
	if !l.bad {
		return l.src[start:l.i]
	}
	var b strings.Builder
	b.Grow(l.i - start)
	for p := start; p < l.i; {
		r, size := utf8.DecodeRuneInString(l.src[p:])
		b.WriteRune(r)
		p += size
	}
	return b.String()
}

// advance consumes the current rune, updating line, column and validity
// bookkeeping, and decodes its successor.
func (l *Lexer) advance() {
	if l.i >= len(l.src) {
		return
	}
	if l.r == '\n' {
		l.line++
		l.col = 1
	} else {
		l.col++
	}
	if l.r == utf8.RuneError && l.w == 1 {
		l.bad = true
	}
	l.i += l.w
	l.decode()
}

// make builds a token of the given kind spanning [start, current position).
func (l *Lexer) make(kind token.Kind, start token.Position, text string) token.Token {
	return token.Token{Kind: kind, Text: text, Pos: start, End: l.pos()}
}

// Next returns the next token, skipping spaces and tabs.  Newlines are
// significant and returned as Newline tokens so the parser can treat the
// stream line by line.
func (l *Lexer) Next() token.Token {
	for {
		// Skip horizontal whitespace.  A backslash immediately before a newline
		// is a C-preprocessor line continuation (used by #define macros in the
		// runtime .s files): splice the lines together by consuming both, so
		// the whole macro becomes one logical line that the parser treats as an
		// opaque preprocessor directive.  The backslash may also reach its
		// newline across whitespace and a trailing comment ("…; \ // note\n"),
		// which the toolchain's scanner skips the same way.
		for {
			c := l.cur()
			if c == ' ' || c == '\t' || c == '\r' {
				l.advance()
				continue
			}
			if c == '\\' && (l.peek(1) == '\n' || l.peek(1) == '\r') {
				l.advance() // backslash
				if l.cur() == '\r' {
					l.advance()
				}
				if l.cur() == '\n' {
					l.advance()
				}
				continue
			}
			if c == '\\' && l.continuationAhead() {
				l.advance() // backslash, then the runes the scan saw
				for !l.atEnd() && l.cur() != '\n' {
					l.advance()
				}
				if !l.atEnd() {
					l.advance() // the newline that closes the continuation
				}
				continue
			}
			break
		}

		start := l.pos()
		si := l.i
		l.bad = false
		r := l.cur()

		switch {
		case l.atEnd():
			return l.make(token.EOF, start, "")

		case r == 0:
			// A real NUL rune (atEnd is false): fall through to punct, which
			// emits it as an Illegal token and advances, so nothing after it
			// is silently dropped.
			return l.punct(start, si)

		case r == '\n':
			l.advance()
			return l.make(token.Newline, start, l.span(si))

		case r == '/':
			switch l.peek(1) {
			case '/':
				return l.lineComment(start, si)
			case '*':
				return l.blockComment(start, si)
			default:
				l.advance()
				return l.make(token.Slash, start, l.span(si))
			}

		case r == '"':
			return l.string(start, si)

		case r == '\'':
			return l.runeLit(start, si)

		case isIdentStart(r):
			return l.ident(start, si)

		case isDigit(r):
			return l.number(start, si, false)

		// A '.' followed by a decimal digit begins a float the way the
		// toolchain's scanner begins one (text/scanner's '.' case), so ".5"
		// scans as one number rather than a stray dot beside an integer.  The
		// dot is consumed here, before number takes over: the seenDot path
		// records it and resumes at the fraction's digits, and a dispatch that
		// left it unconsumed would return a token that eats no source, so the
		// Tokenize loop would spin on it without end.
		case r == '.' && isDigit(l.peek(1)):
			l.advance()
			return l.number(start, si, true)

		default:
			return l.punct(start, si)
		}
	}
}

// continuationAhead reports, without consuming anything, whether the
// backslash at the current position closes onto a newline through nothing
// but horizontal whitespace and one line comment.  Positions after the
// backslash are inspected directly on the source, decoded rune by rune, so a
// non-match leaves the scanner state untouched.
func (l *Lexer) continuationAhead() bool {
	off := l.i + 1 // past the backslash, its own width being one byte
	for off < len(l.src) {
		r, size := utf8.DecodeRuneInString(l.src[off:])
		switch {
		case r == ' ' || r == '\t' || r == '\r':
			off += size
		case r == '/' && off+1 < len(l.src) && l.src[off+1] == '/':
			for off < len(l.src) {
				r2, size2 := utf8.DecodeRuneInString(l.src[off:])
				if r2 == '\n' {
					break
				}
				off += size2
			}
		default:
			return r == '\n'
		}
	}
	return false
}

// lineComment consumes a // comment up to, but not including, the newline.  A
// trailing run of \r, spaces and tabs is line-ending whitespace rather than
// comment content, so it never enters the token text.  Trimming only a \r
// directly before the token's end would make the text depend on what follows
// the comment (a newline or the end of the input): "//x\r " would carry the
// "\r " while "//x\r\n" would not, and a formatter that terminates the line
// with \n would then re-lex its own output to a shorter comment.
func (l *Lexer) lineComment(start token.Position, si int) token.Token {
	for !l.atEnd() && l.cur() != '\n' {
		l.advance()
	}
	return l.make(token.Comment, start, strings.TrimRight(l.span(si), " \t\r"))
}

// blockComment consumes a /* ... */ comment, tolerating an unterminated one.
func (l *Lexer) blockComment(start token.Position, si int) token.Token {
	l.advance() // '/'
	l.advance() // '*'
	for !l.atEnd() {
		if l.cur() == '*' && l.peek(1) == '/' {
			l.advance()
			l.advance()
			break
		}
		l.advance()
	}
	return l.make(token.Comment, start, l.span(si))
}

// string consumes a double-quoted string literal, honouring backslash escapes.
func (l *Lexer) string(start token.Position, si int) token.Token {
	l.advance() // opening quote
	for !l.atEnd() && l.cur() != '\n' {
		r := l.cur()
		l.advance()
		if r == '\\' {
			if !l.atEnd() && l.cur() != '\n' {
				l.advance()
			}
			continue
		}
		if r == '"' {
			return l.make(token.String, start, l.span(si))
		}
	}
	// Unterminated string: return what we have rather than failing.
	return l.make(token.String, start, l.span(si))
}

// runeLit consumes a single-quoted rune literal such as 'a' or '\n'.
func (l *Lexer) runeLit(start token.Position, si int) token.Token {
	l.advance() // opening quote
	for !l.atEnd() && l.cur() != '\n' {
		r := l.cur()
		l.advance()
		if r == '\\' {
			if !l.atEnd() && l.cur() != '\n' {
				l.advance()
			}
			continue
		}
		if r == '\'' {
			return l.make(token.Rune, start, l.span(si))
		}
	}
	return l.make(token.Rune, start, l.span(si))
}

// ident consumes an identifier: letters, digits, '_', '.', and the middle dot.
func (l *Lexer) ident(start token.Position, si int) token.Token {
	for isIdentChar(l.cur()) {
		l.advance()
	}
	return l.make(token.Ident, start, l.span(si))
}

// number consumes an integer or floating-point literal.  The sign is never
// part of the literal; it is scanned separately as a Minus or Plus token.
//
// The shape mirrors the toolchain's scanner, text/scanner in ScanFloats mode
// as cmd/asm/internal/lex/tokenizer.go configures it: a base prefix (0x, 0b,
// 0o, any case), digit runs with '_' separators, an optional fractional part
// and a decimal ('e') or binary ('p') exponent with its optional sign.  The
// fraction's dot is taken unconditionally after a digit run ("1." is a float
// the toolchain accepts), and an exponent letter is taken whether or not the
// mantissa's base admits it ("0b1p3" and "0x1.8e3" stay one token), because
// the toolchain's scanner consumes them the same way and leaves the verdict
// to strconv.  Digit validity is therefore not judged here at all: a digit
// above the base or a misplaced '_' stays in the token, and every spelling
// that is neither int64 nor uint64 classifies as a float literal downstream,
// where the toolchain's own atof and atoi rule on it.
func (l *Lexer) number(start token.Position, si int, seenDot bool) token.Token {
	base := 10
	if !seenDot && l.cur() == '0' {
		switch lowerRune(l.peek(1)) {
		case 'x':
			base = 16
		case 'o':
			base = 8
		case 'b':
			base = 2
		}
		if base != 10 {
			l.advance()
			l.advance()
		}
	}
	// Integer part, then fraction behind an unconditional dot: both digit
	// runs share the base, the fraction's the toolchain's own rule.
	l.digits(base)
	if !seenDot && l.cur() == '.' {
		l.advance()
		l.digits(base)
	}
	// Exponent: 'e' for a decimal mantissa, 'p' for a hex one, consumed
	// whatever the pairing, with an optional sign and decimal digits.
	if e := lowerRune(l.cur()); e == 'e' || e == 'p' {
		l.advance()
		if l.cur() == '+' || l.cur() == '-' {
			l.advance()
		}
		l.digits(10)
	}
	return l.make(token.Number, start, l.span(si))
}

// digits consumes the run of digits of the given base, '_' separators
// included, the permissive shape the toolchain's scanner uses: a decimal
// digit above a base of ten or less, or a misplaced '_', stays part of the
// token for strconv to reject, exactly as text/scanner's digits records it
// without ending the token.
func (l *Lexer) digits(base int) {
	for {
		r := l.cur()
		if r == '_' || isDigit(r) || (base == 16 && isHexDigit(r)) {
			l.advance()
			continue
		}
		return
	}
}

// punct consumes a single punctuation or operator token, handling the
// multi-character operators <<, >> and ->.  Each token's text is the span of
// the runes it consumed, the operators included; the unknown rune closes with
// an Illegal token whose text is the rune's own bytes in the token text, the
// U+FFFD re-encoding beside an invalid source byte.
func (l *Lexer) punct(start token.Position, si int) token.Token {
	r := l.cur()
	switch r {
	case '(':
		l.advance()
		return l.make(token.LParen, start, l.span(si))
	case ')':
		l.advance()
		return l.make(token.RParen, start, l.span(si))
	case ',':
		l.advance()
		return l.make(token.Comma, start, l.span(si))
	case '+':
		l.advance()
		return l.make(token.Plus, start, l.span(si))
	case '-':
		if l.peek(1) == '>' {
			l.advance()
			l.advance()
			return l.make(token.Arrow, start, l.span(si))
		}
		l.advance()
		return l.make(token.Minus, start, l.span(si))
	case '*':
		l.advance()
		return l.make(token.Star, start, l.span(si))
	case ':':
		l.advance()
		return l.make(token.Colon, start, l.span(si))
	case '$':
		l.advance()
		return l.make(token.Dollar, start, l.span(si))
	case '<':
		if l.peek(1) == '<' {
			l.advance()
			l.advance()
			return l.make(token.LShift, start, l.span(si))
		}
		l.advance()
		return l.make(token.LAngle, start, l.span(si))
	case '>':
		if l.peek(1) == '>' {
			l.advance()
			l.advance()
			return l.make(token.RShift, start, l.span(si))
		}
		l.advance()
		return l.make(token.RAngle, start, l.span(si))
	case '@':
		l.advance()
		return l.make(token.At, start, l.span(si))
	case '#':
		l.advance()
		return l.make(token.Hash, start, l.span(si))
	case '|':
		l.advance()
		return l.make(token.Pipe, start, l.span(si))
	case ';':
		l.advance()
		return l.make(token.Semicolon, start, l.span(si))
	case '&':
		l.advance()
		return l.make(token.Ampersand, start, l.span(si))
	case '~':
		l.advance()
		return l.make(token.Tilde, start, l.span(si))
	default:
		// Unknown rune: emit it as Illegal and move on.
		l.advance()
		return l.make(token.Illegal, start, l.span(si))
	}
}

func isDigit(r rune) bool { return r >= '0' && r <= '9' }

// lowerRune returns the lower-case form of an ASCII letter, any other rune
// unchanged, the toolchain scanner's own lower.
func lowerRune(r rune) rune { return ('a' - 'A') | r }

func isHexDigit(r rune) bool {
	return isDigit(r) || (r >= 'a' && r <= 'f') || (r >= 'A' && r <= 'F')
}

func isIdentStart(r rune) bool {
	return r == '_' || r == middleDot || r == divisionSlash || unicode.IsLetter(r)
}

func isIdentChar(r rune) bool {
	return isIdentStart(r) || isDigit(r) || r == '.'
}
