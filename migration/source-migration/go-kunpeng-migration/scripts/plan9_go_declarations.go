// Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
// SPDX-License-Identifier: MulanPSL-2.0

// Reads assembly-facing Go declarations without loading or building the project.
package main

import (
	"bytes"
	"encoding/json"
	"fmt"
	"go/ast"
	"go/build"
	"go/format"
	"go/parser"
	"go/token"
	"os"
	"path/filepath"
	"strings"
)

type request struct {
	Root     string
	Dirs     []string
	Selected map[string][]string
}

type declaration struct {
	Name      string `json:"name"`
	Signature string `json:"signature"`
	File      string `json:"file"`
	Line      int    `json:"line"`
}

type response struct {
	Declarations map[string][]declaration `json:"declarations"`
	Diagnostics  map[string]string        `json:"diagnostics"`
}

func readDeclarations(req request) response {
	c := build.Default
	c.GOOS, c.GOARCH = "linux", "amd64"
	c.BuildTags, c.CgoEnabled = nil, false
	result := response{
		Declarations: make(map[string][]declaration),
		Diagnostics:  make(map[string]string),
	}
	for _, dir := range req.Dirs {
		path := filepath.Join(req.Root, dir)
		names := req.Selected[dir]
		if req.Selected == nil {
			files, err := os.ReadDir(path)
			if err != nil {
				result.Diagnostics[dir] = err.Error()
				continue
			}
			for _, file := range files {
				name := file.Name()
				if file.IsDir() || filepath.Ext(name) != ".go" || strings.HasSuffix(name, "_test.go") {
					continue
				}
				ok, err := c.MatchFile(path, name)
				if err != nil {
					result.Diagnostics[filepath.Join(dir, name)] = err.Error()
				} else if ok {
					names = append(names, name)
				}
			}
		}
		for _, name := range names {
			rel := filepath.ToSlash(filepath.Join(dir, name))
			fset := token.NewFileSet()
			f, err := parser.ParseFile(fset, filepath.Join(path, name), nil, 0)
			if err != nil {
				result.Diagnostics[rel] = err.Error()
				continue
			}
			for _, d := range f.Decls {
				fn, ok := d.(*ast.FuncDecl)
				if !ok || fn.Recv != nil || fn.Body != nil {
					continue
				}
				var signature bytes.Buffer
				if err := format.Node(&signature, fset, fn.Type); err != nil {
					result.Diagnostics[rel] = err.Error()
					continue
				}
				result.Declarations[dir] = append(result.Declarations[dir], declaration{
					Name: fn.Name.Name, File: rel, Line: fset.Position(fn.Pos()).Line,
					Signature: "func " + fn.Name.Name + signature.String()[len("func"):],
				})
			}
		}
	}
	return result
}

func main() {
	var req request
	if err := json.NewDecoder(os.Stdin).Decode(&req); err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(1)
	}
	if err := json.NewEncoder(os.Stdout).Encode(readDeclarations(req)); err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(1)
	}
}
