// Resolve a public method to its declaring receiver using the target Go package's export data.
package main

import (
	"encoding/json"
	"fmt"
	"go/importer"
	"go/token"
	"go/types"
	"io"
	"os"
	"strings"
)

func locate() error {
	var r struct {
		Package, Receiver, Method string
		Exports                   map[string]string
	}
	if err := json.NewDecoder(os.Stdin).Decode(&r); err != nil {
		return err
	}
	imp := importer.ForCompiler(token.NewFileSet(), "gc", func(path string) (io.ReadCloser, error) { return os.Open(r.Exports[path]) })
	pkg, err := imp.Import(r.Package)
	if err != nil {
		return err
	}
	receiver := pkg.Scope().Lookup(r.Receiver)
	if receiver == nil {
		return fmt.Errorf("Go package %s has no %s receiver", r.Package, r.Receiver)
	}
	method, _, _ := types.LookupFieldOrMethod(receiver.Type(), true, pkg, r.Method)
	fn, ok := method.(*types.Func)
	if !ok || fn.Pkg() == nil {
		return fmt.Errorf("no declared Go method for %s.%s", r.Receiver, r.Method)
	}
	name := types.TypeString(fn.Type().(*types.Signature).Recv().Type(), func(*types.Package) string { return "" })
	name = strings.SplitN(strings.TrimPrefix(name, "*"), "[", 2)[0]
	return json.NewEncoder(os.Stdout).Encode([]string{fn.Pkg().Path(), name + "." + fn.Name()})
}

func main() {
	if err := locate(); err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(1)
	}
}
