package main

import (
	"encoding/json"
	"flag"
	"fmt"
	"os"
	"path/filepath"
	"strings"
)

type asmHints struct {
	KernelKind      string   `json:"kernel_kind"`
	VariantRole     string   `json:"variant_role"`
	ISATags         []string `json:"isa_tags"`
	GCPointerWrites int      `json:"gc_pointer_writes"`
	InstructionCnt  int      `json:"instruction_count"`
	LoopCount       int      `json:"natural_loop_count"`
}

type layoutField struct {
	Name        string `json:"name"`
	Offset      int64  `json:"offset"`
	Size        int64  `json:"size"`
	Type        string `json:"type"`
	HasPointers bool   `json:"has_pointers"`
}

type layoutStruct struct {
	Name   string        `json:"name"`
	Size   int64         `json:"size"`
	Align  int64         `json:"align"`
	Fields []layoutField `json:"fields"`
}

type layoutDoc struct {
	Package string                  `json:"package"`
	PkgName string                  `json:"pkg_name"`
	Structs map[string]layoutStruct `json:"structs"`
}

func loadAsmHints(raw string) (*asmHints, error) {
	raw = strings.TrimSpace(raw)
	if raw == "" {
		return nil, nil
	}
	var data []byte
	if strings.HasPrefix(raw, "{") {
		data = []byte(raw)
	} else {
		var err error
		data, err = os.ReadFile(raw)
		if err != nil {
			return nil, fmt.Errorf("read -asm-hints %s: %w", raw, err)
		}
	}
	var hints asmHints
	if err := json.Unmarshal(data, &hints); err != nil {
		return nil, fmt.Errorf("parse -asm-hints: %w", err)
	}
	return &hints, nil
}

func loadLayoutDoc(path string) (*layoutDoc, error) {
	path = strings.TrimSpace(path)
	if path == "" {
		return nil, nil
	}
	data, err := os.ReadFile(path)
	if err != nil {
		return nil, fmt.Errorf("read -layout-json %s: %w", path, err)
	}
	var doc layoutDoc
	if err := json.Unmarshal(data, &doc); err != nil {
		return nil, fmt.Errorf("parse -layout-json: %w", err)
	}
	return &doc, nil
}

func failJSON(err error) int {
	out := map[string]any{
		"status": "error",
		"error":  err.Error(),
	}
	enc := json.NewEncoder(os.Stdout)
	enc.SetIndent("", "  ")
	_ = enc.Encode(out)
	fmt.Fprintln(os.Stderr, "go2c: ERROR:", err)
	return 1
}

func run() int {
	fs := flag.NewFlagSet("go2c", flag.ContinueOnError)
	mode := fs.String("mode", "classify", "Operation mode: classify or emit")
	projectRoot := fs.String("project-root", "", "Project root directory (required)")
	pkgRel := fs.String("pkg", ".", "Relative package path inside project-root")
	funcFlag := fs.String("func", "", "Target Go function name (or comma-separated list, required)")
	targetSig := fs.String("target-sig", "", "Optional target Go assembly host signature")
	asmHintsPath := fs.String("asm-hints", "", "Optional JSON file or inline JSON with amd64 asm fingerprints")
	sliceMode := fs.String("slice-mode", "ptr-len", "Slice ABI0 lowering mode: ptr-len or ptr-len-cap")
	layoutPath := fs.String("layout-json", "", "Optional JSON from go_layout_probe.py inspect")
	outC := fs.String("out-c", "", "Output C file path (required in emit mode unless stdout wanted)")
	outJSON := fs.String("out-json", "", "Optional path to write JSON report")

	if err := fs.Parse(os.Args[1:]); err != nil {
		if err == flag.ErrHelp {
			return 0
		}
		return 2
	}

	if *mode != "classify" && *mode != "emit" {
		return failJSON(fmt.Errorf("invalid -mode %q (expected classify or emit)", *mode))
	}
	if *sliceMode != "ptr-len" && *sliceMode != "ptr-len-cap" {
		return failJSON(fmt.Errorf("invalid -slice-mode %q (expected ptr-len or ptr-len-cap)", *sliceMode))
	}
	if strings.TrimSpace(*projectRoot) == "" || strings.TrimSpace(*funcFlag) == "" {
		return failJSON(fmt.Errorf("-project-root and -func are required"))
	}

	absRoot, err := filepath.Abs(*projectRoot)
	if err != nil {
		return failJSON(err)
	}
	pkgDir := absRoot
	if *pkgRel != "" && *pkgRel != "." {
		pkgDir = filepath.Join(absRoot, filepath.FromSlash(*pkgRel))
	}
	info, err := os.Stat(pkgDir)
	if err != nil || !info.IsDir() {
		return failJSON(fmt.Errorf("package directory not found: %s", pkgDir))
	}

	hints, err := loadAsmHints(*asmHintsPath)
	if err != nil {
		return failJSON(err)
	}
	layout, err := loadLayoutDoc(*layoutPath)
	if err != nil {
		return failJSON(err)
	}

	var targets []string
	for _, part := range strings.Split(*funcFlag, ",") {
		p := strings.TrimSpace(part)
		if p != "" {
			targets = append(targets, p)
		}
	}
	if len(targets) == 0 {
		return failJSON(fmt.Errorf("no valid function names in -func"))
	}

	if len(targets) == 1 {
		res, err := analyzeTarget(absRoot, *pkgRel, pkgDir, targets[0], *targetSig, hints, *sliceMode, layout)
		if err != nil {
			return failJSON(err)
		}
		if *mode == "emit" {
			if err := emitForResult(res, layout, *sliceMode, *outC); err != nil {
				return failJSON(err)
			}
		}
		return writeResultJSON(res, *outJSON)
	}

	if *mode == "emit" {
		return failJSON(fmt.Errorf("-mode emit currently supports one target -func at a time"))
	}
	var results []*ClassifyResult
	for _, t := range targets {
		res, err := analyzeTarget(absRoot, *pkgRel, pkgDir, t, "", hints, *sliceMode, layout)
		if err != nil {
			return failJSON(err)
		}
		results = append(results, res)
	}
	batch := map[string]any{
		"status":  "ok",
		"package": *pkgRel,
		"count":   len(results),
		"results": results,
	}
	return writeResultJSON(batch, *outJSON)
}

func writeResultJSON(v any, outPath string) int {
	data, err := json.MarshalIndent(v, "", "  ")
	if err != nil {
		return failJSON(err)
	}
	data = append(data, '\n')
	if outPath != "" {
		if err := os.MkdirAll(filepath.Dir(outPath), 0o755); err != nil {
			return failJSON(err)
		}
		if err := os.WriteFile(outPath, data, 0o644); err != nil {
			return failJSON(err)
		}
	}
	_, _ = os.Stdout.Write(data)
	return 0
}

func main() {
	os.Exit(run())
}
