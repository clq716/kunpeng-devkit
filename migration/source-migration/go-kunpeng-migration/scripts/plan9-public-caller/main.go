// Validate a small ordinary client before compiling it against both public APIs.
package main

import (
	"fmt"
	"go/ast"
	"go/parser"
	"go/token"
	"os"
	"strconv"
	"strings"
)

func reject(reason string) { fmt.Fprintln(os.Stderr, reason); os.Exit(1) }

func main() {
	f, err := parser.ParseFile(token.NewFileSet(), os.Args[len(os.Args)-1], nil, parser.ParseComments)
	if err != nil || f.Name.Name != "main" {
		reject("expected an ordinary single-file Go main")
	}
	hasMain := false
	for _, comment := range f.Comments {
		for _, line := range comment.List {
			if strings.HasPrefix(line.Text, "//go:") {
				reject("compiler directives cannot select a production implementation")
			}
		}
	}
	for _, imp := range f.Imports {
		name, err := strconv.Unquote(imp.Path.Value)
		if err != nil || (imp.Name != nil && (imp.Name.Name == "." || imp.Name.Name == "_")) {
			reject("use named imports in the public driver")
		}
		switch name {
		case "C", "unsafe", "reflect", "plugin", "syscall", "os/exec", "testing", "runtime/debug":
			reject("the production caller must exercise the ordinary API directly")
		}
	}
	ast.Inspect(f, func(n ast.Node) bool {
		switch node := n.(type) {
		case *ast.FuncDecl:
			if node.Recv == nil && node.Name.Name == "main" {
				hasMain = true
			}
		case *ast.InterfaceType:
			if len(node.Methods.List) > 0 {
				reject("caller-defined optional hook interfaces are not a production API")
			}
		case *ast.TypeAssertExpr:
			reject("exercise the concrete public API directly instead of discovering optional hooks")
		case *ast.SelectorExpr:
			if node.Sel.Name == "Setenv" || node.Sel.Name == "Clearenv" || node.Sel.Name == "Unsetenv" {
				reject("declare production switches outside the caller")
			}
		}
		return true
	})
	if !hasMain {
		reject("expected main.main")
	}
}
