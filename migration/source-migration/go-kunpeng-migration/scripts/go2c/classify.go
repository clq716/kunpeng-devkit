package main

import (
	"fmt"
	"go/ast"
	"go/parser"
	"go/token"
	"go/types"
	"os"
	"path/filepath"
	"regexp"
	"sort"
	"strings"
)

type Disqualifier struct {
	Code    string `json:"code"`
	Action  string `json:"action"` // fallback-to-asm | needs-wrapper
	Line    int    `json:"line,omitempty"`
	File    string `json:"file,omitempty"`
	Message string `json:"message"`
}

type ClassifyResult struct {
	Status            string         `json:"status"`
	FuncRequested     string         `json:"func_requested"`
	FuncMatched       string         `json:"func_matched,omitempty"`
	GoFile            string         `json:"go_file,omitempty"`
	GoLine            int            `json:"go_line,omitempty"`
	GoSignature       string         `json:"go_signature,omitempty"`
	TargetSignature   string         `json:"target_signature,omitempty"`
	CFunction         string         `json:"c_function,omitempty"`
	CSignature        string         `json:"c_signature,omitempty"`
	Verdict           string         `json:"verdict"` // eligible | needs-wrapper | fallback-to-asm
	RecommendedRoute  string         `json:"recommended_route"`
	Disqualifiers     []Disqualifier `json:"disqualifiers"`
	Warnings          []string       `json:"warnings"`
	ReferencedStructs []string       `json:"referenced_structs"`
	InlinedHelpers    []string       `json:"inlined_helpers"`
	WrapperHint       string         `json:"wrapper_hint,omitempty"`
	OutputC           string         `json:"output_c,omitempty"`
	// Internal parsed state retained for emit mode
	parsed *parsedUnit
}

type parsedUnit struct {
	fset         *token.FileSet
	pkgName      string
	pkgDir       string
	targetRel    string
	targetAST    *ast.File
	targetDecl   *ast.FuncDecl
	targetSigObj *types.Signature
	targetProto  *abiProto
	helpers      []*ast.FuncDecl
	helperDecls  map[*types.Func]*ast.FuncDecl
	info         *types.Info
	sizes        types.Sizes
	fileImports  map[string]map[string]string
	importPkgs   map[string]*types.Package
	allFiles     []*ast.File
}

var (
	archSuffixRe   = regexp.MustCompile(`(?i)(?:_?(?:avx512\w*|avx2|avx|bmi2|bmi|sse\d*|amd64|archv\d+|asm|v\d+))+$`)
	semSuffixRe    = regexp.MustCompile(`(?i)(?:_?(?:safe|unsafe|exact|overrun|slack|lte56|56bits|56))$`)
	otherArchFile  = regexp.MustCompile(`_(?:amd64|386|arm|ppc64|ppc64le|riscv64|s390x|mips|mips64|wasm|darwin|windows)\.go$`)
	pureFallbackRe = regexp.MustCompile(`_(?:generic|purego|noasm|other|go|ref)\.go$`)
	avoImportRe    = regexp.MustCompile(`"[^"\s]+/avo(?:/(?:build|gotypes|operand|reg|attr|ir|x86|arm64))?"`)
	nativeLoadRe   = regexp.MustCompile(`\b(?:WrapGoC|loader\.Load|loader\.CFunc)\b`)
)

var allowedBitFuncs = map[string]bool{
	"TrailingZeros": true, "TrailingZeros8": true, "TrailingZeros16": true, "TrailingZeros32": true, "TrailingZeros64": true,
	"LeadingZeros": true, "LeadingZeros8": true, "LeadingZeros16": true, "LeadingZeros32": true, "LeadingZeros64": true,
	"OnesCount": true, "OnesCount8": true, "OnesCount16": true, "OnesCount32": true, "OnesCount64": true,
	"RotateLeft": true, "RotateLeft8": true, "RotateLeft16": true, "RotateLeft32": true, "RotateLeft64": true,
	"ReverseBytes": true, "ReverseBytes16": true, "ReverseBytes32": true, "ReverseBytes64": true,
	"Reverse": true, "Reverse8": true, "Reverse16": true, "Reverse32": true, "Reverse64": true,
	"Add64": true, "Sub64": true, "Mul64": true, "Add": true, "Sub": true, "Mul": true,
}

var allowedBinaryMethods = map[string]bool{
	"Uint16": true, "Uint32": true, "Uint64": true,
	"PutUint16": true, "PutUint32": true, "PutUint64": true,
}

var allowedUnsafeFuncs = map[string]bool{
	"Pointer": true, "Add": true, "SliceData": true, "StringData": true,
}

// syntheticImporter provides exact offline types for unsafe, encoding/binary, and math/bits.
type syntheticImporter struct {
	sizes types.Sizes
	cache map[string]*types.Package
}

func newSyntheticImporter(sizes types.Sizes) *syntheticImporter {
	imp := &syntheticImporter{
		sizes: sizes,
		cache: map[string]*types.Package{
			"unsafe": types.Unsafe,
		},
	}
	imp.cache["encoding/binary"] = buildBinaryPkg()
	imp.cache["math/bits"] = buildBitsPkg()
	return imp
}

func (s *syntheticImporter) Import(path string) (*types.Package, error) {
	if pkg, ok := s.cache[path]; ok {
		return pkg, nil
	}
	return nil, fmt.Errorf("external package %q unavailable in offline go2c importer", path)
}

func buildBinaryPkg() *types.Package {
	pkg := types.NewPackage("encoding/binary", "binary")
	u8Slice := types.NewSlice(types.Typ[types.Uint8])
	u16 := types.Typ[types.Uint16]
	u32 := types.Typ[types.Uint32]
	u64 := types.Typ[types.Uint64]
	pSlice := types.NewTuple(types.NewParam(token.NoPos, pkg, "b", u8Slice))
	methods := []*types.Func{
		types.NewFunc(token.NoPos, pkg, "Uint16", types.NewSignatureType(nil, nil, nil, pSlice, types.NewTuple(types.NewParam(token.NoPos, pkg, "", u16)), false)),
		types.NewFunc(token.NoPos, pkg, "Uint32", types.NewSignatureType(nil, nil, nil, pSlice, types.NewTuple(types.NewParam(token.NoPos, pkg, "", u32)), false)),
		types.NewFunc(token.NoPos, pkg, "Uint64", types.NewSignatureType(nil, nil, nil, pSlice, types.NewTuple(types.NewParam(token.NoPos, pkg, "", u64)), false)),
		types.NewFunc(token.NoPos, pkg, "PutUint16", types.NewSignatureType(nil, nil, nil, types.NewTuple(types.NewParam(token.NoPos, pkg, "b", u8Slice), types.NewParam(token.NoPos, pkg, "v", u16)), nil, false)),
		types.NewFunc(token.NoPos, pkg, "PutUint32", types.NewSignatureType(nil, nil, nil, types.NewTuple(types.NewParam(token.NoPos, pkg, "b", u8Slice), types.NewParam(token.NoPos, pkg, "v", u32)), nil, false)),
		types.NewFunc(token.NoPos, pkg, "PutUint64", types.NewSignatureType(nil, nil, nil, types.NewTuple(types.NewParam(token.NoPos, pkg, "b", u8Slice), types.NewParam(token.NoPos, pkg, "v", u64)), nil, false)),
	}
	boIface := types.NewInterfaceType(methods, nil)
	boIface.Complete()
	boNamed := types.NewNamed(types.NewTypeName(token.NoPos, pkg, "ByteOrder", nil), boIface, nil)
	scope := pkg.Scope()
	scope.Insert(boNamed.Obj())
	scope.Insert(types.NewVar(token.NoPos, pkg, "LittleEndian", boNamed))
	scope.Insert(types.NewVar(token.NoPos, pkg, "BigEndian", boNamed))
	pkg.MarkComplete()
	return pkg
}

func buildBitsPkg() *types.Package {
	pkg := types.NewPackage("math/bits", "bits")
	scope := pkg.Scope()
	add1 := func(name string, inT, outT types.Type) {
		sig := types.NewSignatureType(nil, nil, nil,
			types.NewTuple(types.NewParam(token.NoPos, pkg, "x", inT)),
			types.NewTuple(types.NewParam(token.NoPos, pkg, "", outT)), false)
		scope.Insert(types.NewFunc(token.NoPos, pkg, name, sig))
	}
	addRot := func(name string, inT types.Type) {
		sig := types.NewSignatureType(nil, nil, nil,
			types.NewTuple(types.NewParam(token.NoPos, pkg, "x", inT), types.NewParam(token.NoPos, pkg, "k", types.Typ[types.Int])),
			types.NewTuple(types.NewParam(token.NoPos, pkg, "", inT)), false)
		scope.Insert(types.NewFunc(token.NoPos, pkg, name, sig))
	}
	tInt := types.Typ[types.Int]
	tUint := types.Typ[types.Uint]
	tU8 := types.Typ[types.Uint8]
	tU16 := types.Typ[types.Uint16]
	tU32 := types.Typ[types.Uint32]
	tU64 := types.Typ[types.Uint64]

	for _, base := range []string{"TrailingZeros", "LeadingZeros", "OnesCount"} {
		add1(base, tUint, tInt)
		add1(base+"8", tU8, tInt)
		add1(base+"16", tU16, tInt)
		add1(base+"32", tU32, tInt)
		add1(base+"64", tU64, tInt)
	}
	for _, base := range []string{"Reverse", "ReverseBytes"} {
		add1(base, tUint, tUint)
		if base == "Reverse" {
			add1(base+"8", tU8, tU8)
		}
		add1(base+"16", tU16, tU16)
		add1(base+"32", tU32, tU32)
		add1(base+"64", tU64, tU64)
	}
	addRot("RotateLeft", tUint)
	addRot("RotateLeft8", tU8)
	addRot("RotateLeft16", tU16)
	addRot("RotateLeft32", tU32)
	addRot("RotateLeft64", tU64)

	for _, name := range []string{"Add64", "Sub64"} {
		sig := types.NewSignatureType(nil, nil, nil,
			types.NewTuple(
				types.NewParam(token.NoPos, pkg, "x", tU64),
				types.NewParam(token.NoPos, pkg, "y", tU64),
				types.NewParam(token.NoPos, pkg, "carry", tU64),
			),
			types.NewTuple(
				types.NewParam(token.NoPos, pkg, "sum", tU64),
				types.NewParam(token.NoPos, pkg, "carryOut", tU64),
			), false)
		scope.Insert(types.NewFunc(token.NoPos, pkg, name, sig))
	}
	for _, name := range []string{"Add", "Sub"} {
		sig := types.NewSignatureType(nil, nil, nil,
			types.NewTuple(
				types.NewParam(token.NoPos, pkg, "x", tUint),
				types.NewParam(token.NoPos, pkg, "y", tUint),
				types.NewParam(token.NoPos, pkg, "carry", tUint),
			),
			types.NewTuple(
				types.NewParam(token.NoPos, pkg, "sum", tUint),
				types.NewParam(token.NoPos, pkg, "carryOut", tUint),
			), false)
		scope.Insert(types.NewFunc(token.NoPos, pkg, name, sig))
	}
	scope.Insert(types.NewFunc(token.NoPos, pkg, "Mul64", types.NewSignatureType(nil, nil, nil,
		types.NewTuple(types.NewParam(token.NoPos, pkg, "x", tU64), types.NewParam(token.NoPos, pkg, "y", tU64)),
		types.NewTuple(types.NewParam(token.NoPos, pkg, "hi", tU64), types.NewParam(token.NoPos, pkg, "lo", tU64)),
		false)))
	scope.Insert(types.NewFunc(token.NoPos, pkg, "Mul", types.NewSignatureType(nil, nil, nil,
		types.NewTuple(types.NewParam(token.NoPos, pkg, "x", tUint), types.NewParam(token.NoPos, pkg, "y", tUint)),
		types.NewTuple(types.NewParam(token.NoPos, pkg, "hi", tUint), types.NewParam(token.NoPos, pkg, "lo", tUint)),
		false)))
	pkg.MarkComplete()
	return pkg
}

type parsedGoFile struct {
	name          string
	rel           string
	rawText       string
	astFile       *ast.File
	buildTags     string
	isCgo         bool
	isAvo         bool
	isNative      bool
	isFallbackTag bool
	isOtherArch   bool
}

func extractBuildTags(text string) string {
	var tags []string
	for _, line := range strings.Split(text, "\n") {
		s := strings.TrimSpace(line)
		if strings.HasPrefix(s, "//go:build ") || strings.HasPrefix(s, "// +build ") {
			tags = append(tags, s)
		} else if strings.HasPrefix(s, "package ") {
			break
		}
	}
	return strings.Join(tags, " ")
}

func candidateFuncNames(target string) []string {
	clean := strings.TrimLeft(target, "·")
	base := archSuffixRe.ReplaceAllString(clean, "")
	if base == "" {
		base = clean
	}
	var raw []string
	addVariants := func(stem string) {
		raw = append(raw, stem, stem+"Go", stem+"Generic", stem+"PureGo", stem+"Ref", stem+"Fallback")
	}
	addVariants(clean)
	if base != clean {
		addVariants(base)
	}
	seen := map[string]bool{}
	var out []string
	for _, c := range raw {
		if c != "" && !seen[c] {
			seen[c] = true
			out = append(out, c)
		}
	}
	return out
}

func isThinAsmForwarder(fn *ast.FuncDecl, targetClean string) bool {
	if fn.Body == nil || len(fn.Body.List) == 0 || len(fn.Body.List) > 2 {
		return false
	}
	var call *ast.CallExpr
	for _, st := range fn.Body.List {
		switch s := st.(type) {
		case *ast.ReturnStmt:
			if len(s.Results) == 1 {
				if c, ok := s.Results[0].(*ast.CallExpr); ok {
					call = c
				}
			}
		case *ast.ExprStmt:
			if c, ok := s.X.(*ast.CallExpr); ok {
				call = c
			}
		default:
			return false
		}
	}
	if call == nil {
		return false
	}
	id, ok := call.Fun.(*ast.Ident)
	if !ok {
		return false
	}
	return strings.EqualFold(id.Name, targetClean) && id.Name != fn.Name.Name
}

func semanticTag(name string) string {
	base := archSuffixRe.ReplaceAllString(strings.TrimLeft(name, "·"), "")
	m := semSuffixRe.FindString(base)
	return strings.ToLower(strings.TrimLeft(m, "_"))
}

func isHostArchDispatcher(fn *ast.FuncDecl) bool {
	if fn.Body == nil {
		return false
	}
	hasArchBool := false
	hasAsmCall := false
	ast.Inspect(fn.Body, func(n ast.Node) bool {
		if id, ok := n.(*ast.Ident); ok {
			low := strings.ToLower(id.Name)
			if strings.Contains(low, "avx") || strings.Contains(low, "sse") || strings.Contains(low, "has") && strings.Contains(low, "cpu") {
				hasArchBool = true
			}
			if strings.HasSuffix(low, "avx2") || strings.HasSuffix(low, "avx") || strings.HasSuffix(low, "sse") || strings.HasSuffix(low, "asm") {
				hasAsmCall = true
			}
		}
		return true
	})
	return hasArchBool && hasAsmCall
}

func typeContainsPointer(t types.Type) bool {
	switch u := types.Unalias(t).Underlying().(type) {
	case *types.Pointer, *types.Slice, *types.Map, *types.Chan, *types.Signature, *types.Interface:
		return true
	case *types.Basic:
		return u.Kind() == types.String || u.Kind() == types.UnsafePointer
	case *types.Array:
		return typeContainsPointer(u.Elem())
	case *types.Struct:
		for i := 0; i < u.NumFields(); i++ {
			if typeContainsPointer(u.Field(i).Type()) {
				return true
			}
		}
	}
	return false
}

func isStringOrByteSlice(t types.Type) bool {
	if b, ok := t.Underlying().(*types.Basic); ok && b.Kind() == types.String {
		return true
	}
	if sl, ok := t.Underlying().(*types.Slice); ok {
		if b, ok := sl.Elem().Underlying().(*types.Basic); ok && b.Kind() == types.Uint8 {
			return true
		}
	}
	return false
}

type abiSlot struct {
	name   string
	goType types.Type
	cType  string
	isPtr  bool
	isFP   bool
	bits   int
}

type abiProto struct {
	cFuncName     string
	params        []abiSlot
	results       []abiSlot
	retCType      string
	retStructName string
	wrapperReason string
	hardReject    string
}

func goTypeToC(t types.Type, sizes types.Sizes, layout *layoutDoc, referencedStructs map[string]bool) (cType string, isPtr bool, isFP bool, bits int, errMsg string, hard bool) {
	u := types.Unalias(t).Underlying()
	switch x := u.(type) {
	case *types.Basic:
		switch x.Kind() {
		case types.Bool:
			return "bool", false, false, 8, "", false
		case types.Int8:
			return "int8_t", false, false, 8, "", false
		case types.Uint8:
			return "uint8_t", false, false, 8, "", false
		case types.Int16:
			return "int16_t", false, false, 16, "", false
		case types.Uint16:
			return "uint16_t", false, false, 16, "", false
		case types.Int32:
			return "int32_t", false, false, 32, "", false
		case types.Uint32:
			return "uint32_t", false, false, 32, "", false
		case types.Int, types.Int64:
			return "int64_t", false, false, 64, "", false
		case types.Uint, types.Uint64, types.Uintptr:
			return "uint64_t", false, false, 64, "", false
		case types.Float32:
			return "float", false, true, 32, "", false
		case types.Float64:
			return "double", false, true, 64, "", false
		case types.UnsafePointer:
			return "void *", true, false, 64, "", false
		case types.String:
			return "const uint8_t *", true, false, 64, "", false
		}
	case *types.Pointer:
		elem := x.Elem()
		if named, ok := types.Unalias(elem).(*types.Named); ok {
			if _, isSt := named.Underlying().(*types.Struct); isSt {
				referencedStructs[named.Obj().Name()] = true
				return "uint8_t *", true, false, 64, "", false
			}
		}
		if _, isSt := elem.Underlying().(*types.Struct); isSt {
			return "uint8_t *", true, false, 64, "", false
		}
		elC, _, _, _, elErr, elHard := goTypeToC(elem, sizes, layout, referencedStructs)
		if elErr != "" {
			return "void *", true, false, 64, "", false
		}
		return elC + " *", true, false, 64, "", elHard
	case *types.Slice:
		elC, _, _, _, elErr, _ := goTypeToC(x.Elem(), sizes, layout, referencedStructs)
		if elErr != "" {
			return "", false, false, 0, fmt.Sprintf("unsupported slice element type %s", x.Elem()), false
		}
		return elC + " *", true, false, 64, "", false
	case *types.Interface, *types.Map, *types.Chan, *types.Signature:
		return "", false, false, 0, fmt.Sprintf("Go runtime type %s cannot cross ABI0 C boundary", t), true
	case *types.Struct:
		return "", false, false, 0, fmt.Sprintf("by-value struct parameter/result %s requires pointer (*Struct) wrapper", t), false
	case *types.Array:
		return "", false, false, 0, fmt.Sprintf("by-value array parameter/result %s requires pointer (*[N]T) or slice wrapper", t), false
	}
	return "", false, false, 0, fmt.Sprintf("unsupported Go ABI0 type %s", t), true
}

func checkABISignature(fn *ast.FuncDecl, sig *types.Signature, sliceMode string, layout *layoutDoc, referencedStructs map[string]bool) *abiProto {
	proto := &abiProto{cFuncName: cIdentFromGo(fn.Name.Name)}
	gprSlots := 0
	fprSlots := 0
	stackSlots := 0

	addSlot := func(slot abiSlot) {
		proto.params = append(proto.params, slot)
		if slot.isFP {
			if fprSlots < 8 {
				fprSlots++
			} else {
				stackSlots++
			}
		} else {
			if gprSlots < 8 {
				gprSlots++
			} else {
				stackSlots++
			}
		}
	}

	var processVar func(v *types.Var, idx int, isRecv bool)
	processVar = func(v *types.Var, idx int, isRecv bool) {
		name := v.Name()
		if name == "" || name == "_" {
			if isRecv {
				name = "self"
			} else {
				name = fmt.Sprintf("arg%d", idx)
			}
		}
		t := v.Type()
		u := types.Unalias(t).Underlying()
		if sl, ok := u.(*types.Slice); ok {
			cPtr, _, _, _, errMsg, hard := goTypeToC(sl, nil, layout, referencedStructs)
			if errMsg != "" {
				if hard {
					proto.hardReject = errMsg
				} else {
					proto.wrapperReason = errMsg
				}
				return
			}
			addSlot(abiSlot{name: name + "_ptr", goType: t, cType: cPtr, isPtr: true, bits: 64})
			addSlot(abiSlot{name: name + "_len", goType: types.Typ[types.Int64], cType: "int64_t", bits: 64})
			if sliceMode == "ptr-len-cap" {
				addSlot(abiSlot{name: name + "_cap", goType: types.Typ[types.Int64], cType: "int64_t", bits: 64})
			}
			return
		}
		if b, ok := u.(*types.Basic); ok && b.Kind() == types.String {
			addSlot(abiSlot{name: name + "_ptr", goType: t, cType: "const uint8_t *", isPtr: true, bits: 64})
			addSlot(abiSlot{name: name + "_len", goType: types.Typ[types.Int64], cType: "int64_t", bits: 64})
			return
		}
		cT, isPtr, isFP, bits, errMsg, hard := goTypeToC(t, nil, layout, referencedStructs)
		if errMsg != "" {
			if hard {
				proto.hardReject = errMsg
			} else {
				proto.wrapperReason = errMsg
			}
			return
		}
		addSlot(abiSlot{name: name, goType: t, cType: cT, isPtr: isPtr, isFP: isFP, bits: bits})
	}

	if sig.Recv() != nil {
		processVar(sig.Recv(), 0, true)
	}
	for i := 0; i < sig.Params().Len(); i++ {
		processVar(sig.Params().At(i), i, false)
	}
	if stackSlots > 7 && proto.wrapperReason == "" {
		proto.wrapperReason = fmt.Sprintf("ABI0 expands to %d stack slots (>7 limit / >15 total slots); pack parameters into a flat struct pointer in Go", stackSlots)
	}

	res := sig.Results()
	switch res.Len() {
	case 0:
		proto.retCType = "void"
	case 1:
		rv := res.At(0)
		u := types.Unalias(rv.Type()).Underlying()
		if _, isSl := u.(*types.Slice); isSl {
			proto.wrapperReason = "returning a Go slice cannot cross Go ABI0 asm boundary directly; pass output slice or out-pointer"
			break
		}
		if b, isB := u.(*types.Basic); isB && b.Kind() == types.String {
			proto.wrapperReason = "returning a Go string cannot cross Go ABI0 asm boundary directly; pass output buffer"
			break
		}
		cT, isPtr, isFP, bits, errMsg, hard := goTypeToC(rv.Type(), nil, layout, referencedStructs)
		if errMsg != "" {
			if hard {
				proto.hardReject = errMsg
			} else {
				proto.wrapperReason = errMsg
			}
			break
		}
		rname := rv.Name()
		if rname == "" || rname == "_" {
			rname = "ret"
		}
		proto.results = []abiSlot{{name: rname, goType: rv.Type(), cType: cT, isPtr: isPtr, isFP: isFP, bits: bits}}
		proto.retCType = cT
	case 2:
		var slots []abiSlot
		for i := 0; i < 2; i++ {
			rv := res.At(i)
			u := types.Unalias(rv.Type()).Underlying()
			if _, isSl := u.(*types.Slice); isSl {
				proto.wrapperReason = "returning a slice in multi-return requires an out-pointer wrapper in Go"
				break
			}
			if b, isB := u.(*types.Basic); isB && b.Kind() == types.String {
				proto.wrapperReason = "returning a string in multi-return requires an out-pointer wrapper in Go"
				break
			}
			cT, isPtr, isFP, bits, errMsg, hard := goTypeToC(rv.Type(), nil, layout, referencedStructs)
			if errMsg != "" {
				if hard {
					proto.hardReject = errMsg
				} else {
					proto.wrapperReason = errMsg
				}
				break
			}
			rname := rv.Name()
			if rname == "" || rname == "_" {
				rname = fmt.Sprintf("r%d", i)
			}
			slots = append(slots, abiSlot{name: rname, goType: rv.Type(), cType: cT, isPtr: isPtr, isFP: isFP, bits: bits})
		}
		if len(slots) == 2 {
			if slots[0].isFP != slots[1].isFP {
				proto.wrapperReason = "2-return value mixing GPR and FPR breaks AAPCS64 HFA/register return; pass an out-pointer in Go"
			} else if slots[0].isFP && slots[0].bits != slots[1].bits {
				proto.wrapperReason = "2-return value mixing float32 and float64 is not an AAPCS64 HFA; pass an out-pointer in Go"
			} else {
				proto.results = slots
				proto.retStructName = proto.cFuncName + "_ret"
				proto.retCType = "struct " + proto.retStructName
			}
		}
	default:
		proto.wrapperReason = fmt.Sprintf("function returns %d values (>2 limit in ABI0 C bridge); return via out-pointer in Go", res.Len())
	}
	return proto
}

func cIdentFromGo(name string) string {
	var b strings.Builder
	for i, r := range name {
		if i > 0 && r >= 'A' && r <= 'Z' {
			prev := rune(name[i-1])
			if prev >= 'a' && prev <= 'z' {
				b.WriteByte('_')
			}
		}
		if r >= 'A' && r <= 'Z' {
			b.WriteRune(r - 'A' + 'a')
		} else if (r >= 'a' && r <= 'z') || (r >= '0' && r <= '9') || r == '_' {
			b.WriteRune(r)
		} else {
			b.WriteByte('_')
		}
	}
	out := strings.Trim(b.String(), "_")
	if out == "" {
		return "kp_kernel"
	}
	return "kp_" + out
}

func abiGoTypeString(t types.Type) string {
	u := types.Unalias(t).Underlying()
	switch x := u.(type) {
	case *types.Basic, *types.Slice:
		return types.TypeString(x, func(p *types.Package) string { return "" })
	case *types.Pointer:
		return "*" + abiGoTypeString(x.Elem())
	default:
		return types.TypeString(t, func(p *types.Package) string { return "" })
	}
}

func formatNamedGoSig(fnName string, sig *types.Signature) string {
	var params []string
	var addVar = func(v *types.Var, idx int, isRecv bool) {
		nm := v.Name()
		if nm == "" || nm == "_" {
			if isRecv {
				nm = "self"
			} else {
				nm = fmt.Sprintf("arg%d", idx)
			}
		}
		typStr := abiGoTypeString(v.Type())
		params = append(params, nm+" "+typStr)
	}
	if sig.Recv() != nil {
		addVar(sig.Recv(), 0, true)
	}
	for i := 0; i < sig.Params().Len(); i++ {
		addVar(sig.Params().At(i), i, false)
	}
	var results []string
	for i := 0; i < sig.Results().Len(); i++ {
		rv := sig.Results().At(i)
		typStr := abiGoTypeString(rv.Type())
		if rv.Name() != "" && rv.Name() != "_" {
			results = append(results, rv.Name()+" "+typStr)
		} else {
			results = append(results, typStr)
		}
	}
	retPart := ""
	if len(results) == 1 && (sig.Results().At(0).Name() == "" || sig.Results().At(0).Name() == "_") {
		retPart = " " + results[0]
	} else if len(results) >= 1 {
		retPart = " (" + strings.Join(results, ", ") + ")"
	}
	return fmt.Sprintf("func %s(%s)%s", fnName, strings.Join(params, ", "), retPart)
}

func formatCSignature(proto *abiProto) string {
	if proto == nil || proto.retCType == "" {
		return ""
	}
	var params []string
	for _, p := range proto.params {
		params = append(params, strings.TrimSpace(p.cType+" "+p.name))
	}
	if len(params) == 0 {
		params = append(params, "void")
	}
	return fmt.Sprintf("%s %s(%s)", proto.retCType, proto.cFuncName, strings.Join(params, ", "))
}

func analyzeTarget(
	projectRoot string,
	pkgRel string,
	pkgDir string,
	targetFunc string,
	targetSig string,
	hints *asmHints,
	sliceMode string,
	layout *layoutDoc,
) (*ClassifyResult, error) {
	res := &ClassifyResult{
		Status:            "ok",
		FuncRequested:     targetFunc,
		TargetSignature:   targetSig,
		Disqualifiers:     []Disqualifier{},
		Warnings:          []string{},
		ReferencedStructs: []string{},
		InlinedHelpers:    []string{},
	}

	entries, err := os.ReadDir(pkgDir)
	if err != nil {
		return nil, err
	}
	fset := token.NewFileSet()
	var parsedFiles []*parsedGoFile
	pkgHasAvo := false
	pkgHasNative := false

	for _, ent := range entries {
		if ent.IsDir() || !strings.HasSuffix(ent.Name(), ".go") || strings.HasSuffix(ent.Name(), "_test.go") {
			continue
		}
		fpath := filepath.Join(pkgDir, ent.Name())
		rawBytes, err := os.ReadFile(fpath)
		if err != nil {
			continue
		}
		rawText := string(rawBytes)
		af, err := parser.ParseFile(fset, fpath, rawBytes, parser.ParseComments)
		if err != nil {
			continue
		}
		tags := extractBuildTags(rawText)
		isCgo := false
		isAvo := avoImportRe.MatchString(rawText)
		for _, imp := range af.Imports {
			p := strings.Trim(imp.Path.Value, `"`)
			if p == "C" {
				isCgo = true
			}
			if strings.HasSuffix(p, "/avo") || strings.Contains(p, "/avo/") {
				isAvo = true
			}
		}
		isNative := nativeLoadRe.MatchString(rawText)
		if isAvo {
			pkgHasAvo = true
		}
		if isNative {
			pkgHasNative = true
		}
		isFallbackTag := pureFallbackRe.MatchString(ent.Name()) ||
			strings.Contains(tags, "purego") ||
			strings.Contains(tags, "noasm") ||
			strings.Contains(tags, "!amd64")
		isOtherArch := otherArchFile.MatchString(ent.Name()) ||
			(strings.Contains(tags, "amd64") && !strings.Contains(tags, "!amd64"))

		rel, _ := filepath.Rel(projectRoot, fpath)
		parsedFiles = append(parsedFiles, &parsedGoFile{
			name:          ent.Name(),
			rel:           filepath.ToSlash(rel),
			rawText:       rawText,
			astFile:       af,
			buildTags:     tags,
			isCgo:         isCgo,
			isAvo:         isAvo,
			isNative:      isNative,
			isFallbackTag: isFallbackTag,
			isOtherArch:   isOtherArch,
		})
	}

	if len(parsedFiles) == 0 {
		res.Verdict = "fallback-to-asm"
		res.RecommendedRoute = "ghidra-decompile"
		res.Disqualifiers = append(res.Disqualifiers, Disqualifier{
			Code:    "NO_EQUIVALENT_GO_FALLBACK",
			Action:  "fallback-to-asm",
			Message: "No parseable Go files found in target package",
		})
		return res, nil
	}

	if hints != nil {
		if hints.KernelKind == "hw-probe" {
			res.Verdict = "fallback-to-asm"
			res.RecommendedRoute = "short-scalar-plan9"
			res.Disqualifiers = append(res.Disqualifiers, Disqualifier{
				Code:    "RUNTIME_OR_LOWLEVEL_STUB",
				Action:  "fallback-to-asm",
				Message: "Target asm is classified as hw-probe; write tiny ARM64 stub directly or skip",
			})
			return res, nil
		}
		isScalarShort := hints.InstructionCnt > 0 && hints.InstructionCnt <= 45 && hints.LoopCount == 0
		hasVecOrHW := false
		for _, t := range hints.ISATags {
			if t == "SSE" || t == "AVX2" || t == "AVX512" || t == "CRC32" || t == "AES_CRYPTO" {
				hasVecOrHW = true
			}
		}
		if isScalarShort && !hasVecOrHW {
			res.Verdict = "fallback-to-asm"
			res.RecommendedRoute = "short-scalar-plan9"
			res.Disqualifiers = append(res.Disqualifiers, Disqualifier{
				Code:    "RUNTIME_OR_LOWLEVEL_STUB",
				Action:  "fallback-to-asm",
				Message: fmt.Sprintf("Short scalar asm (%d insns, 0 loops) fits short-scalar-plan9 directly", hints.InstructionCnt),
			})
			return res, nil
		}
	}

	// Check if requested target resides in avo / native loader file
	cleanReq := strings.TrimLeft(targetFunc, "·")
	for _, pf := range parsedFiles {
		if !pf.isAvo && !pf.isNative {
			continue
		}
		for _, decl := range pf.astFile.Decls {
			if fn, ok := decl.(*ast.FuncDecl); ok && fn.Name.Name == cleanReq {
				res.GoFile = pf.rel
				res.GoLine = fset.Position(fn.Pos()).Line
				res.FuncMatched = fn.Name.Name
				res.Verdict = "fallback-to-asm"
				res.RecommendedRoute = "generator"
				res.Disqualifiers = append(res.Disqualifiers, Disqualifier{
					Code:    "GENERATOR_OR_JIT_SOURCE",
					Action:  "fallback-to-asm",
					File:    pf.rel,
					Line:    res.GoLine,
					Message: "Function is defined inside an avo or Native Loader generator file, not pure Go logic",
				})
				return res, nil
			}
		}
	}

	// Find candidate pure-Go fallback function body
	cands := candidateFuncNames(targetFunc)
	type matchCand struct {
		pf    *parsedGoFile
		fn    *ast.FuncDecl
		score int
	}
	var best *matchCand
	for _, pf := range parsedFiles {
		if pf.isCgo || pf.isAvo || pf.isNative {
			continue
		}
		for _, decl := range pf.astFile.Decls {
			fn, ok := decl.(*ast.FuncDecl)
			if !ok || fn.Body == nil {
				continue
			}
			for idx, cname := range cands {
				match := fn.Name.Name == cname
				ciMatch := !match && strings.EqualFold(fn.Name.Name, cname)
				if !match && !ciMatch {
					continue
				}
				if isThinAsmForwarder(fn, cleanReq) || (fn.Name.Name == cleanReq && isHostArchDispatcher(fn)) {
					continue
				}
				score := 1000 - idx*20
				if ciMatch {
					score -= 10
				}
				if pf.isFallbackTag {
					score += 200
				} else if !pf.isOtherArch {
					score += 100
				} else {
					score -= 150
				}
				if best == nil || score > best.score {
					best = &matchCand{pf: pf, fn: fn, score: score}
				}
			}
		}
	}

	if best == nil {
		msg := fmt.Sprintf("No pure-Go fallback implementation found for %q in %s", targetFunc, pkgRel)
		code := "NO_EQUIVALENT_GO_FALLBACK"
		route := "ghidra-decompile"
		if pkgHasAvo || pkgHasNative {
			msg += " (generator files skipped)"
		}
		res.Verdict = "fallback-to-asm"
		res.RecommendedRoute = route
		res.Disqualifiers = append(res.Disqualifiers, Disqualifier{
			Code:    code,
			Action:  "fallback-to-asm",
			Message: msg,
		})
		return res, nil
	}

	targetPF := best.pf
	targetDecl := best.fn
	res.FuncMatched = targetDecl.Name.Name
	res.GoFile = targetPF.rel
	res.GoLine = fset.Position(targetDecl.Pos()).Line

	// Check semantic mode divergence (e.g. safe vs unsafe/slack)
	reqSem := semanticTag(targetFunc)
	gotSem := semanticTag(targetDecl.Name.Name)
	if (hints != nil && hints.VariantRole == "distinct-semantic-mode" && reqSem != "" && reqSem != gotSem) ||
		(reqSem != "" && gotSem == "" && !strings.Contains(strings.ToLower(targetPF.name), reqSem)) {
		res.Verdict = "fallback-to-asm"
		res.RecommendedRoute = "ghidra-decompile"
		res.Disqualifiers = append(res.Disqualifiers, Disqualifier{
			Code:    "SEMANTIC_CONTRACT_DIVERGENCE",
			Action:  "fallback-to-asm",
			File:    targetPF.rel,
			Line:    res.GoLine,
			Message: fmt.Sprintf("Target %q carries distinct semantic mode (%q) that pure-Go fallback %q does not preserve", targetFunc, reqSem, targetDecl.Name.Name),
		})
		return res, nil
	}

	if hints != nil {
		for _, tag := range hints.ISATags {
			if tag == "CRC32" || tag == "AES_CRYPTO" {
				res.Warnings = append(res.Warnings, fmt.Sprintf("ISA_ALGORITHM_DIVERGENCE: amd64 uses %s hardware instructions; go2c baseline may use scalar math and should be upgraded via building-blocks", tag))
				break
			}
		}
		if hints.GCPointerWrites > 0 {
			res.Disqualifiers = append(res.Disqualifiers, Disqualifier{
				Code:    "GC_ALLOC_OR_RUNTIME_EFFECT",
				Action:  "fallback-to-asm",
				File:    targetPF.rel,
				Line:    res.GoLine,
				Message: fmt.Sprintf("amd64 assembly performs %d direct Go GC pointer write(s); move pointer writeback to Go host first", hints.GCPointerWrites),
			})
		}
	}

	// Build conflict-free file list for go/types check
	typePkgFiles, fileImports := selectFilesForTypeCheck(fset, parsedFiles, targetPF)
	sizes := types.SizesFor("gc", "arm64")
	imp := newSyntheticImporter(sizes)
	info := &types.Info{
		Types:      map[ast.Expr]types.TypeAndValue{},
		Defs:       map[*ast.Ident]types.Object{},
		Uses:       map[*ast.Ident]types.Object{},
		Selections: map[*ast.SelectorExpr]*types.Selection{},
	}
	cfg := types.Config{
		Sizes:    sizes,
		Importer: imp,
		Error:    func(error) {},
	}
	pkgName := targetPF.astFile.Name.Name
	_, _ = cfg.Check(pkgName, fset, typePkgFiles, info)

	fnObj, ok := info.Defs[targetDecl.Name].(*types.Func)
	if !ok || fnObj == nil {
		res.Verdict = "fallback-to-asm"
		res.RecommendedRoute = "ghidra-decompile"
		res.Disqualifiers = append(res.Disqualifiers, Disqualifier{
			Code:    "UNSUPPORTED_EXTERNAL_CALL",
			Action:  "fallback-to-asm",
			File:    targetPF.rel,
			Line:    res.GoLine,
			Message: "Failed to resolve Go function type signature via go/types",
		})
		return res, nil
	}
	sigObj := fnObj.Type().(*types.Signature)
	res.GoSignature = formatNamedGoSig(targetDecl.Name.Name, sigObj)

	// Collect package func decl lookup for same-package pure helpers
	helperDecls := map[*types.Func]*ast.FuncDecl{}
	for _, f := range typePkgFiles {
		for _, decl := range f.Decls {
			if fd, ok := decl.(*ast.FuncDecl); ok && fd.Body != nil {
				if fo, ok := info.Defs[fd.Name].(*types.Func); ok {
					helperDecls[fo] = fd
				}
			}
		}
	}

	referencedStructs := map[string]bool{}
	abi := checkABISignature(targetDecl, sigObj, sliceMode, layout, referencedStructs)
	res.CFunction = abi.cFuncName
	res.CSignature = formatCSignature(abi)
	if abi.hardReject != "" {
		res.Disqualifiers = append(res.Disqualifiers, Disqualifier{
			Code:    "UNSUPPORTED_ABI_SIGNATURE",
			Action:  "fallback-to-asm",
			File:    targetPF.rel,
			Line:    res.GoLine,
			Message: abi.hardReject,
		})
	} else if abi.wrapperReason != "" {
		res.WrapperHint = abi.wrapperReason
		res.Disqualifiers = append(res.Disqualifiers, Disqualifier{
			Code:    "UNSUPPORTED_ABI_SIGNATURE",
			Action:  "needs-wrapper",
			File:    targetPF.rel,
			Line:    res.GoLine,
			Message: abi.wrapperReason,
		})
	}

	// Check //go:linkname directives in target file
	for _, cg := range targetPF.astFile.Comments {
		for _, c := range cg.List {
			if strings.HasPrefix(c.Text, "//go:linkname ") && strings.Contains(c.Text, targetDecl.Name.Name) {
				res.Disqualifiers = append(res.Disqualifiers, Disqualifier{
					Code:    "RUNTIME_OR_LOWLEVEL_STUB",
					Action:  "fallback-to-asm",
					File:    targetPF.rel,
					Line:    fset.Position(c.Pos()).Line,
					Message: "Function uses //go:linkname runtime binding",
				})
			}
		}
	}

	checker := &bodyChecker{
		fset:              fset,
		relFile:           targetPF.rel,
		info:              info,
		sizes:             sizes,
		fileImports:       fileImports,
		helperDecls:       helperDecls,
		referencedStructs: referencedStructs,
		disqualifiers:     &res.Disqualifiers,
		inlinedHelpers:    []*ast.FuncDecl{},
		seenHelpers:       map[*types.Func]bool{},
		activeStack:       map[*types.Func]bool{},
		localArrayBytes:   0,
	}
	checker.inspectFunc(fnObj, targetDecl, 0)

	if checker.localArrayBytes > 256 {
		res.Disqualifiers = append(res.Disqualifiers, Disqualifier{
			Code:    "RECURSION_OR_DYNAMIC_STACK",
			Action:  "fallback-to-asm",
			File:    targetPF.rel,
			Line:    res.GoLine,
			Message: fmt.Sprintf("Local fixed array stack usage (%dB) exceeds 256B safe NOSPLIT budget", checker.localArrayBytes),
		})
	}

	for st := range referencedStructs {
		res.ReferencedStructs = append(res.ReferencedStructs, st)
	}
	sort.Strings(res.ReferencedStructs)
	for _, hd := range checker.inlinedHelpers {
		res.InlinedHelpers = append(res.InlinedHelpers, hd.Name.Name)
	}

	hasFallback := false
	hasWrapper := false
	hasStub := false
	for _, d := range res.Disqualifiers {
		if d.Action == "fallback-to-asm" {
			hasFallback = true
			if d.Code == "RUNTIME_OR_LOWLEVEL_STUB" {
				hasStub = true
			}
		} else if d.Action == "needs-wrapper" {
			hasWrapper = true
		}
	}

	switch {
	case hasFallback:
		res.Verdict = "fallback-to-asm"
		if hasStub {
			res.RecommendedRoute = "short-scalar-plan9"
		} else {
			res.RecommendedRoute = "ghidra-decompile"
		}
	case hasWrapper:
		res.Verdict = "needs-wrapper"
		res.RecommendedRoute = "go-host-wrapper+go2c"
	default:
		res.Verdict = "eligible"
		res.RecommendedRoute = "asm2arm-from-go2c"
		res.parsed = &parsedUnit{
			fset:         fset,
			pkgName:      pkgName,
			pkgDir:       pkgDir,
			targetRel:    targetPF.rel,
			targetAST:    targetPF.astFile,
			targetDecl:   targetDecl,
			targetSigObj: sigObj,
			targetProto:  abi,
			helpers:      checker.inlinedHelpers,
			helperDecls:  helperDecls,
			info:         info,
			sizes:        sizes,
			fileImports:  fileImports,
			importPkgs:   imp.cache,
			allFiles:     typePkgFiles,
		}
	}

	return res, nil
}

func selectFilesForTypeCheck(fset *token.FileSet, parsedFiles []*parsedGoFile, targetPF *parsedGoFile) ([]*ast.File, map[string]map[string]string) {
	declaredInTarget := map[string]bool{}
	for _, decl := range targetPF.astFile.Decls {
		if fn, ok := decl.(*ast.FuncDecl); ok && fn.Recv == nil {
			declaredInTarget[fn.Name.Name] = true
		}
	}

	var selected []*ast.File
	selected = append(selected, targetPF.astFile)
	seenFuncs := map[string]bool{}
	for k := range declaredInTarget {
		seenFuncs[k] = true
	}
	seenTypes := map[string]bool{}
	for _, decl := range targetPF.astFile.Decls {
		if gd, ok := decl.(*ast.GenDecl); ok && gd.Tok == token.TYPE {
			for _, sp := range gd.Specs {
				if ts, ok := sp.(*ast.TypeSpec); ok {
					seenTypes[ts.Name.Name] = true
				}
			}
		}
	}

	for _, pf := range parsedFiles {
		if pf == targetPF || pf.isCgo || pf.isAvo || pf.isNative || pf.isOtherArch || pf.isFallbackTag {
			continue
		}
		cloned := *pf.astFile
		var kept []ast.Decl
		for _, decl := range pf.astFile.Decls {
			if fn, ok := decl.(*ast.FuncDecl); ok {
				if fn.Recv == nil {
					if fn.Body == nil || seenFuncs[fn.Name.Name] {
						continue
					}
					seenFuncs[fn.Name.Name] = true
				}
			}
			if gd, ok := decl.(*ast.GenDecl); ok && gd.Tok == token.TYPE {
				skip := false
				for _, sp := range gd.Specs {
					if ts, ok := sp.(*ast.TypeSpec); ok && seenTypes[ts.Name.Name] {
						skip = true
					}
				}
				if skip {
					continue
				}
			}
			kept = append(kept, decl)
		}
		cloned.Decls = kept
		selected = append(selected, &cloned)
	}

	imports := map[string]map[string]string{}
	for _, f := range selected {
		m := map[string]string{}
		for _, imp := range f.Imports {
			p := strings.Trim(imp.Path.Value, `"`)
			alias := filepath.Base(p)
			if imp.Name != nil && imp.Name.Name != "" {
				alias = imp.Name.Name
			}
			m[alias] = p
		}
		imports[fset.Position(f.Pos()).Filename] = m
	}
	return selected, imports
}

type bodyChecker struct {
	fset              *token.FileSet
	relFile           string
	info              *types.Info
	sizes             types.Sizes
	fileImports       map[string]map[string]string
	helperDecls       map[*types.Func]*ast.FuncDecl
	referencedStructs map[string]bool
	disqualifiers     *[]Disqualifier
	inlinedHelpers    []*ast.FuncDecl
	seenHelpers       map[*types.Func]bool
	activeStack       map[*types.Func]bool
	localArrayBytes   int64
}

func (bc *bodyChecker) addDisq(code, action string, pos token.Pos, msg string) {
	line := 0
	if pos.IsValid() {
		line = bc.fset.Position(pos).Line
	}
	for _, existing := range *bc.disqualifiers {
		if existing.Code == code && existing.Line == line && existing.Message == msg {
			return
		}
	}
	*bc.disqualifiers = append(*bc.disqualifiers, Disqualifier{
		Code:    code,
		Action:  action,
		File:    bc.relFile,
		Line:    line,
		Message: msg,
	})
}

func (bc *bodyChecker) inspectFunc(fnObj *types.Func, decl *ast.FuncDecl, depth int) {
	if bc.activeStack[fnObj] {
		bc.addDisq("RECURSION_OR_DYNAMIC_STACK", "fallback-to-asm", decl.Pos(), fmt.Sprintf("Recursive call involving %s", fnObj.Name()))
		return
	}
	bc.activeStack[fnObj] = true
	defer delete(bc.activeStack, fnObj)

	if decl.Body == nil {
		return
	}

	ast.Inspect(decl.Body, func(n ast.Node) bool {
		if n == nil {
			return false
		}
		switch node := n.(type) {
		case *ast.ValueSpec:
			for _, nm := range node.Names {
				if obj := bc.info.Defs[nm]; obj != nil {
					if arr, ok := obj.Type().Underlying().(*types.Array); ok {
						sz := bc.sizes.Sizeof(arr)
						if sz > 0 {
							bc.localArrayBytes += sz
						}
					}
				}
			}
		case *ast.CompositeLit:
			if tv, ok := bc.info.Types[node]; ok && tv.Type != nil {
				switch tv.Type.Underlying().(type) {
				case *types.Map, *types.Struct:
					bc.addDisq("GC_ALLOC_OR_RUNTIME_EFFECT", "fallback-to-asm", node.Pos(), "Composite map/struct literal requires heap/complex aggregate lowering")
				}
			}
		case *ast.FuncLit:
			bc.addDisq("GC_ALLOC_OR_RUNTIME_EFFECT", "fallback-to-asm", node.Pos(), "Closure literal cannot run inside freestanding C")
			return false
		case *ast.GoStmt, *ast.DeferStmt, *ast.SelectStmt:
			bc.addDisq("GC_ALLOC_OR_RUNTIME_EFFECT", "fallback-to-asm", node.Pos(), "Concurrency/defer statement requires Go runtime")
		case *ast.SendStmt:
			bc.addDisq("GC_ALLOC_OR_RUNTIME_EFFECT", "fallback-to-asm", node.Pos(), "Channel send requires Go runtime")
		case *ast.TypeAssertExpr, *ast.TypeSwitchStmt:
			bc.addDisq("GC_ALLOC_OR_RUNTIME_EFFECT", "fallback-to-asm", node.Pos(), "Interface type assertion requires Go runtime")
		case *ast.MapType, *ast.ChanType, *ast.InterfaceType, *ast.FuncType:
			bc.addDisq("GC_ALLOC_OR_RUNTIME_EFFECT", "fallback-to-asm", node.Pos(), "Map/chan/interface/func type requires Go runtime")
		case *ast.RangeStmt:
			if node.X != nil {
				if tv, ok := bc.info.Types[node.X]; ok && tv.Type != nil {
					switch tv.Type.Underlying().(type) {
					case *types.Map, *types.Chan, *types.Signature:
						bc.addDisq("GC_ALLOC_OR_RUNTIME_EFFECT", "fallback-to-asm", node.Pos(), "Range over map/chan/func requires Go runtime")
					}
				}
			}
		case *ast.AssignStmt:
			for _, lhs := range node.Lhs {
				if sel, ok := lhs.(*ast.SelectorExpr); ok {
					if sInfo, ok := bc.info.Selections[sel]; ok {
						if typeContainsPointer(sInfo.Type()) {
							bc.addDisq("GC_ALLOC_OR_RUNTIME_EFFECT", "fallback-to-asm", lhs.Pos(), fmt.Sprintf("GC_POINTER_WRITE: writing pointer field %q must stay in Go host", sel.Sel.Name))
						}
					}
				} else if id := bc.rootIdent(lhs); id != nil {
					if obj := bc.info.Uses[id]; obj != nil {
						if v, ok := obj.(*types.Var); ok && v.Parent() == v.Pkg().Scope() {
							bc.addDisq("GC_ALLOC_OR_RUNTIME_EFFECT", "fallback-to-asm", lhs.Pos(), fmt.Sprintf("Writing package-level global %q is forbidden in freestanding C", v.Name()))
						}
					}
				}
			}
		case *ast.SelectorExpr:
			if sInfo, ok := bc.info.Selections[node]; ok {
				recvT := sInfo.Recv()
				if ptr, ok := recvT.Underlying().(*types.Pointer); ok {
					recvT = ptr.Elem()
				}
				if named, ok := types.Unalias(recvT).(*types.Named); ok {
					if _, isSt := named.Underlying().(*types.Struct); isSt {
						bc.referencedStructs[named.Obj().Name()] = true
					}
				}
			}
		case *ast.BinaryExpr:
			if node.Op == token.ADD {
				if tv, ok := bc.info.Types[node]; ok && tv.Type != nil && isStringOrByteSlice(tv.Type) {
					if b, ok := tv.Type.Underlying().(*types.Basic); ok && b.Kind() == types.String {
						bc.addDisq("GC_ALLOC_OR_RUNTIME_EFFECT", "fallback-to-asm", node.Pos(), "String concatenation allocates on Go heap")
					}
				}
			}
		case *ast.UnaryExpr:
			if node.Op == token.ARROW {
				bc.addDisq("GC_ALLOC_OR_RUNTIME_EFFECT", "fallback-to-asm", node.Pos(), "Channel receive requires Go runtime")
			}
		case *ast.CallExpr:
			bc.checkCall(node, depth)
		}
		return true
	})
}

func (bc *bodyChecker) rootIdent(expr ast.Expr) *ast.Ident {
	for {
		switch e := expr.(type) {
		case *ast.Ident:
			return e
		case *ast.IndexExpr:
			expr = e.X
		case *ast.ParenExpr:
			expr = e.X
		case *ast.SelectorExpr:
			expr = e.X
		default:
			return nil
		}
	}
}

func (bc *bodyChecker) checkCall(call *ast.CallExpr, depth int) {
	// Type conversion (e.g. uint32(x), []byte(s), string(b))
	if tv, ok := bc.info.Types[call.Fun]; ok && tv.IsType() {
		dstT := tv.Type
		if b, ok := dstT.Underlying().(*types.Basic); ok && b.Kind() == types.String {
			bc.addDisq("GC_ALLOC_OR_RUNTIME_EFFECT", "fallback-to-asm", call.Pos(), "Conversion to string allocates on Go heap")
		} else if sl, ok := dstT.Underlying().(*types.Slice); ok {
			if el, ok := sl.Elem().Underlying().(*types.Basic); ok && (el.Kind() == types.Uint8 || el.Kind() == types.Int32) && len(call.Args) == 1 {
				if argTV, ok := bc.info.Types[call.Args[0]]; ok && argTV.Type != nil {
					if ab, ok := argTV.Type.Underlying().(*types.Basic); ok && ab.Kind() == types.String {
						bc.addDisq("GC_ALLOC_OR_RUNTIME_EFFECT", "fallback-to-asm", call.Pos(), "Conversion []byte(string) allocates on Go heap")
					}
				}
			}
		}
		return
	}

	switch fun := call.Fun.(type) {
	case *ast.Ident:
		obj := bc.info.Uses[fun]
		if b, ok := obj.(*types.Builtin); ok {
			switch b.Name() {
			case "len", "cap", "copy", "min", "max":
				return
			case "make", "new", "append", "delete", "close", "clear", "panic", "recover":
				bc.addDisq("GC_ALLOC_OR_RUNTIME_EFFECT", "fallback-to-asm", call.Pos(), fmt.Sprintf("Go builtin %s() invokes allocator or runtime", b.Name()))
				return
			default:
				bc.addDisq("UNSUPPORTED_EXTERNAL_CALL", "fallback-to-asm", call.Pos(), fmt.Sprintf("Unsupported Go builtin %s()", b.Name()))
				return
			}
		}
		if fnObj, ok := obj.(*types.Func); ok {
			if helperDecl, ok := bc.helperDecls[fnObj]; ok {
				if bc.activeStack[fnObj] {
					bc.addDisq("RECURSION_OR_DYNAMIC_STACK", "fallback-to-asm", call.Pos(), fmt.Sprintf("Recursive call involving %s", fnObj.Name()))
					return
				}
				if depth >= 2 {
					bc.addDisq("UNSUPPORTED_EXTERNAL_CALL", "fallback-to-asm", call.Pos(), fmt.Sprintf("Same-package helper call %s exceeds inline depth limit (2)", fnObj.Name()))
					return
				}
				if !bc.seenHelpers[fnObj] {
					bc.seenHelpers[fnObj] = true
					bc.inlinedHelpers = append(bc.inlinedHelpers, helperDecl)
					bc.inspectFunc(fnObj, helperDecl, depth+1)
				}
				return
			}
			bc.addDisq("UNSUPPORTED_EXTERNAL_CALL", "fallback-to-asm", call.Pos(), fmt.Sprintf("Call to %s without pure-Go body in package", fnObj.Name()))
			return
		}
		bc.addDisq("UNSUPPORTED_EXTERNAL_CALL", "fallback-to-asm", call.Pos(), fmt.Sprintf("Indirect or unresolved call %s", fun.Name))

	case *ast.SelectorExpr:
		// Package-qualified call (e.g. bits.TrailingZeros64, unsafe.Add)
		if id, ok := fun.X.(*ast.Ident); ok {
			pkgPath := ""
			if pkgName, ok := bc.info.Uses[id].(*types.PkgName); ok {
				pkgPath = pkgName.Imported().Path()
			} else if impMap := bc.fileImports[bc.fset.Position(call.Pos()).Filename]; impMap != nil {
				pkgPath = impMap[id.Name]
			}
			if pkgPath != "" {
				selName := fun.Sel.Name
				switch pkgPath {
				case "math/bits":
					if allowedBitFuncs[selName] {
						return
					}
				case "unsafe":
					if allowedUnsafeFuncs[selName] {
						return
					}
				case "syscall", "runtime", "internal/cpu", "reflect":
					bc.addDisq("RUNTIME_OR_LOWLEVEL_STUB", "fallback-to-asm", call.Pos(), fmt.Sprintf("Low-level runtime/syscall call %s.%s", pkgPath, selName))
					return
				}
				bc.addDisq("UNSUPPORTED_EXTERNAL_CALL", "fallback-to-asm", call.Pos(), fmt.Sprintf("External package call %s.%s outside freestanding whitelist", pkgPath, selName))
				return
			}
		}
		// binary.LittleEndian.Uint32(...) etc.
		if xSel, ok := fun.X.(*ast.SelectorExpr); ok {
			if xID, ok := xSel.X.(*ast.Ident); ok {
				if pkgName, ok := bc.info.Uses[xID].(*types.PkgName); ok && pkgName.Imported().Path() == "encoding/binary" {
					if (xSel.Sel.Name == "LittleEndian" || xSel.Sel.Name == "BigEndian") && allowedBinaryMethods[fun.Sel.Name] {
						return
					}
				}
			}
		}
		// Same-package method helper
		if sInfo, ok := bc.info.Selections[fun]; ok {
			if fnObj, ok := sInfo.Obj().(*types.Func); ok {
				if helperDecl, ok := bc.helperDecls[fnObj]; ok {
					if bc.activeStack[fnObj] {
						bc.addDisq("RECURSION_OR_DYNAMIC_STACK", "fallback-to-asm", call.Pos(), fmt.Sprintf("Recursive method call involving %s", fnObj.Name()))
						return
					}
					if depth >= 2 {
						bc.addDisq("UNSUPPORTED_EXTERNAL_CALL", "fallback-to-asm", call.Pos(), fmt.Sprintf("Helper method %s exceeds inline depth limit (2)", fnObj.Name()))
						return
					}
					if !bc.seenHelpers[fnObj] {
						bc.seenHelpers[fnObj] = true
						bc.inlinedHelpers = append(bc.inlinedHelpers, helperDecl)
						bc.inspectFunc(fnObj, helperDecl, depth+1)
					}
					return
				}
			}
		}
		bc.addDisq("UNSUPPORTED_EXTERNAL_CALL", "fallback-to-asm", call.Pos(), fmt.Sprintf("Unsupported selector call .%s", fun.Sel.Name))

	default:
		bc.addDisq("UNSUPPORTED_EXTERNAL_CALL", "fallback-to-asm", call.Pos(), "Unsupported dynamic or function-expression call")
	}
}
