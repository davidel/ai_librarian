package main

// Go extractor child: one whole-module semantic pass over a package's
// files, mirroring JavaExtractor.java (javac Compiler Tree API).
//
// Feeds absolute file paths on argv (reads sources from disk itself —
// no texts on the wire), emits NDJSON records on stdout (one JSON
// object per line, "t" discriminator), drains diagnostics to stderr.
// The record vocabulary is the single point of truth shared with
// go_session.py.
//
// Resolution: go/types with the gc export-data importer. Dependency
// package export files come from `go list -e -deps -export -json`
// (exec'd once at startup), so every cross-package call resolves to
// its declaring package — embedded method promotion, dot-imports,
// generics instantiation, and build-tag selection included. Stdlib
// only: `go build GoExtractor.go` needs no go.mod and no network.
//
// Records:
//   package — {t, path, name}      the file's owning package (import path)
//   import  — {t, path, decl}      one raw import path per import spec
//   symbol  — {t, line, end, kind, name, sig, doc, path}
//   edge    — {t, caller, callee, kind, path}
//   file    — {t, path, reason, diags}  exactly one per accepted argv file:
//             "checked" (records above), "build-tag-excluded" (the
//             toolchain itself excludes it), "symbol-free" (checked but
//             declares nothing the symbol vocabulary models), or
//             "selection-unknown" (not in go list's GoFiles; type-checked
//             syntactically as a best effort). Membership is child-stated:
//             a file with no file record was NOT seen by the child.
//   done    — {t, packages, files, diags}
//
// Numbers are passed through num()'s \u0001 marker (see emit), exactly
// like the Java extractor.

import (
	"bufio"
	"encoding/json"
	"fmt"
	"go/ast"
	"go/importer"
	"go/parser"
	"go/token"
	"go/types"
	"io"
	"os"
	"os/exec"
	"path/filepath"
	"strconv"
	"strings"
)

// num marks an integer for JSON-number emission (see emit).
func num(v int) string { return "\u0001" + fmt.Sprint(v) }

var out = bufio.NewWriter(os.Stdout)

// symbolCount tracks emitted symbol records so run() can label files
// that declare nothing the vocabulary models as verified symbol-free
// rather than silently uncovered.
var symbolCount int

// emit one record: {"t":type,"k":v,...}. Values marked by num() are
// JSON numbers; everything else is emitted as a JSON string.
func emit(typ string, kv ...string) {
	var sb strings.Builder
	sb.WriteString(`{"t":`)
	sb.WriteString(jsonString(typ))
	for i := 0; i+1 < len(kv); i += 2 {
		sb.WriteByte(',')
		sb.WriteString(jsonString(kv[i]))
		sb.WriteByte(':')
		v := kv[i+1]
		if strings.HasPrefix(v, "\u0001") {
			sb.WriteString(v[1:])
		} else {
			sb.WriteString(jsonString(v))
		}
	}
	sb.WriteByte('}')
	out.WriteString(sb.String())
	out.WriteByte('\n')
}

func jsonString(s string) string {
	b, _ := json.Marshal(s)
	return string(b)
}

func main() {
	if len(os.Args) < 2 {
		fmt.Fprintln(os.Stderr, "usage: GoExtractor <file.go>...")
		os.Exit(2)
	}
	if err := run(os.Args[1:]); err != nil {
		fmt.Fprintf(os.Stderr, "go-extractor: %v\n", err)
		os.Exit(1)
	}
	out.Flush()
}

// pkgExport is one row of `go list -json` output we care about.
type pkgExport struct {
	ImportPath     string
	Name           string
	Export         string
	Dir            string
	GoFiles        []string
	CgoFiles       []string
	IgnoredGoFiles []string
	Error          *struct{ Err string }
}

// run orchestrates: group files into packages, load dependency export
// data, type-check each package, walk the ASTs, emit records + done.
func run(absFiles []string) error {
	fset := token.NewFileSet()

	// Absolute paths: record "path" fields are workspace-relative, and
	// relative argv would make filepath.Rel a no-op vs the child's cwd.
	for i, f := range absFiles {
		if !filepath.IsAbs(f) {
			absFiles[i], _ = filepath.Abs(f)
		}
	}

	// Group the requested files by directory: one Go package per dir.
	dirs := map[string][]string{}
	var dirOrder []string
	for _, f := range absFiles {
		d := filepath.Dir(f)
		if _, seen := dirs[d]; !seen {
			dirOrder = append(dirOrder, d)
		}
		dirs[d] = append(dirs[d], f)
	}

	// Toolchain-sourced file selection + dependency export data:
	// `go list -e -deps -export -json` over the package dirs. -e keeps
	// going on broken deps; -export hands back the compiled export file
	// per package for the gc importer; GoFiles/IgnoredGoFiles carry the
	// toolchain's own build-constraint verdict per directory (//go:build,
	// GOOS/GOARCH suffixes, cgo) — the authority the extractor must
	// mirror, not re-approximate with a hand-rolled filter.
	listArgs := append([]string{"list", "-e", "-deps", "-export", "-json"},
		dirOrder...)
	cmd := exec.Command("go", listArgs...)
	cmd.Env = append(os.Environ(), "PWD="+mustWd())
	listOut, listErr := cmd.Output()
	exports := map[string]string{}  // import path -> export data file
	selected := map[string]string{} // abs file -> dir of its package
	ignored := map[string]string{}  // abs file -> toolchain-excluded
	seenDirs := map[string]bool{}   // dirs that go list reported on
	if listErr == nil {
		dec := json.NewDecoder(strings.NewReader(string(listOut)))
		for {
			var p pkgExport
			if err := dec.Decode(&p); err != nil {
				break
			}
			if p.Export != "" {
				exports[p.ImportPath] = p.Export
			}
			if p.Dir == "" {
				continue
			}
			seenDirs[p.Dir] = true
			for _, gf := range p.GoFiles {
				selected[filepath.Join(p.Dir, gf)] = p.Dir
			}
			for _, igf := range p.IgnoredGoFiles {
				ignored[filepath.Join(p.Dir, igf)] = p.Dir
			}
		}
	} else {
		fmt.Fprintf(os.Stderr, "go-extractor: go list failed: %v\n", listErr)
	}

	// The gc export-data importer, fed by the export map. Missing deps
	// resolve to a soft error via types.Config.Error (recovery parity
	// with javac): the package still yields syntax-level evidence.
	importer := newExportImporter(fset, exports)

	diags := 0
	pkgs := 0
	for _, d := range dirOrder {
		files := dirs[d]
		importPath := packageImportPath(d)

		// Toolchain-sourced selection: a file the toolchain itself
		// excludes gets exactly one file record with the excluded
		// reason and nothing else. Unknown files (go list data
		// unavailable for the dir) are parsed as a best effort and
		// marked selection-unknown so the parent can distinguish
		// best-effort coverage from authoritative selection.
		var checked []*ast.File
		perFileDiags := map[*ast.File]int{}
		var unknown []*ast.File
		for _, f := range files {
			src, err := os.ReadFile(f)
			if err != nil {
				return fmt.Errorf("read %s: %w", f, err)
			}
			af, err := parser.ParseFile(fset, f, src, parser.ParseComments)
			if af == nil {
				return fmt.Errorf("parse %s: %w", f, err)
			}
			if err != nil {
				diags++
				perFileDiags[af] = 1
				fmt.Fprintf(os.Stderr, "go-extractor: %v\n", err)
			}
			if _, listed := selected[f]; listed {
				checked = append(checked, af)
			} else if _, excl := ignored[f]; excl {
				emit("file", "path", f, "reason", "build-tag-excluded",
					"diags", num(0))
				continue
			} else {
				unknown = append(unknown, af)
				checked = append(checked, af)
			}
		}
		if len(checked) == 0 {
			continue
		}

		parsed := checked
		if len(parsed) == 0 {
			continue
		}
		pkgs++

		info := &types.Info{
			Defs:       map[*ast.Ident]types.Object{},
			Uses:       map[*ast.Ident]types.Object{},
			Selections: map[*ast.SelectorExpr]*types.Selection{},
		}
		conf := types.Config{
			Importer:                 importer,
			Error:                    func(error) { diags++ },
			IgnoreFuncBodies:         false,
			DisableUnusedImportCheck: true,
		}
		pkg, _ := conf.Check(importPath, fset, parsed, info)

		for _, af := range checked {
			// Absolute path; the session relativizes against the
			// package root (the child's cwd is not the workspace).
			relPath := fset.Position(af.Pos()).Filename
			emit("package", "path", relPath, "name", importPath)
			for _, imp := range af.Imports {
				ipath, _ := strconv.Unquote(imp.Path.Value)
				emit("import", "path", relPath, "decl", ipath)
			}
			before := symbolCount
			walkDecls(af, info, pkg, fset, relPath, importPath)
			perFileDiags[af] += 0 // parsed-diags already counted above
			if symbolCount == before {
				// Checked but declares nothing the vocabulary
				// models (e.g. a package-level var only): a
				// verified-empty verdict, not a parse failure.
				reason := "symbol-free"
				if _, isUnknown := fileIsUnknown(unknown, af); isUnknown {
					reason = "selection-unknown"
				}
				emit("file", "path", relPath, "reason", reason,
					"diags", num(perFileDiags[af]))
			}
		}
	}
	emit("done", "packages", num(pkgs), "files", num(len(absFiles)),
		"diags", num(diags))
	return nil
}

// fileIsUnknown reports whether af arrived via the best-effort
// (selection-unknown) path.
func fileIsUnknown(unknown []*ast.File, af *ast.File) (int, bool) {
	for i, u := range unknown {
		if u == af {
			return i, true
		}
	}
	return -1, false
}

func mustWd() string {
	wd, err := os.Getwd()
	if err != nil {
		return "."
	}
	return wd
}

// packageImportPath: the module-rooted import path for a directory.
// `go list` of the dir gives the authoritative answer; fall back to
// the last two path elements (module leaf + dir) when list data is
// unavailable (rootless snapshots).
func packageImportPath(dir string) string {
	cmd := exec.Command("go", "list", "-e", "-f", "{{.ImportPath}}", ".")
	cmd.Dir = dir
	if b, err := cmd.Output(); err == nil {
		if p := strings.TrimSpace(string(b)); p != "" && !strings.Contains(p, "cannot") {
			return p
		}
	}
	base := filepath.Base(dir)
	parent := filepath.Base(filepath.Dir(dir))
	if parent == "." || parent == string(filepath.Separator) {
		return base
	}
	return parent + "/" + base
}

// walkDecls emits package/import/symbol/edge records for one file.
func walkDecls(f *ast.File, info *types.Info, pkg *types.Package,
	fset *token.FileSet, relPath, importPath string) {
	for _, decl := range f.Decls {
		switch d := decl.(type) {
		case *ast.FuncDecl:
			name := d.Name.Name
			kind := "function"
			if d.Recv != nil && len(d.Recv.List) > 0 {
				kind = "method"
				if rt := recvTypeName(d.Recv); rt != "" {
					name = rt + "." + name
				}
			}
			symbolCount++
			emit("symbol", "line", num(fset.Position(d.Pos()).Line),
				"end", num(fset.Position(d.End()).Line),
				"kind", kind, "name", name,
				"sig", signatureOf(d, pkg, info),
				"doc", docFirstSentence(d.Doc),
				"path", relPath)
			if d.Body != nil {
				walkCalls(d.Body, name, info, importPath, relPath)
			}
		case *ast.GenDecl:
			for _, spec := range d.Specs {
				switch s := spec.(type) {
				case *ast.TypeSpec:
					kind := typeKind(s, info)
					symbolCount++
					emit("symbol", "line", num(fset.Position(s.Pos()).Line),
						"end", num(fset.Position(s.End()).Line),
						"kind", kind, "name", s.Name.Name, "sig", "",
						"doc", docFirstSentence(d.Doc),
						"path", relPath)
					// Interface methods are symbols in their own right.
					if it, ok := s.Type.(*ast.InterfaceType); ok {
						for _, m := range it.Methods.List {
							if len(m.Names) == 0 {
								continue
							}
							mn := s.Name.Name + "." + m.Names[0].Name
							symbolCount++
							emit("symbol", "line", num(fset.Position(m.Pos()).Line),
								"end", num(fset.Position(m.End()).Line),
								"kind", "method", "name", mn, "sig", "",
								"doc", docFirstSentence(m.Doc),
								"path", relPath)
						}
					}
				}
			}
		}
	}
}

// walkCalls emits resolved call edges from one function body.
func walkCalls(body ast.Node, caller string, info *types.Info,
	importPath, relPath string) {
	ast.Inspect(body, func(n ast.Node) bool {
		call, ok := n.(*ast.CallExpr)
		if !ok {
			return true
		}
		callee := calleeName(call.Fun, info, importPath)
		if callee == "" {
			return true
		}
		emit("edge", "caller", caller, "callee", callee,
			"kind", "plain", "path", relPath)
		return true
	})
}

// calleeName: the resolved, package-qualified callee spelling —
// "<import-path>::<Name>" for cross-package callees (including the
// file's own package for same-package calls, so every edge carries a
// definitive prefix), via types.Info (embedded promotion, dot-imports
// and generic instantiation resolved by the checker). Builtin universe
// identifiers (len, append, conversions) yield "" and are dropped.
func calleeName(fun ast.Expr, info *types.Info, importPath string) string {
	switch f := fun.(type) {
	case *ast.Ident:
		obj := info.Uses[f]
		if obj == nil {
			return ""
		}
		if _, isBuiltin := obj.(*types.Builtin); isBuiltin {
			return ""
		}
		if tn, ok := obj.(*types.TypeName); ok {
			_ = tn // type conversion T(..): the call targets a type
			return ""
		}
		if fn, ok := obj.(*types.Func); ok {
			return qualify(fn, importPath)
		}
		return ""
	case *ast.SelectorExpr:
		sel := info.Selections[f]
		if sel != nil {
			if fn, ok := sel.Obj().(*types.Func); ok {
				return qualify(fn, importPath)
			}
			return ""
		}
		// Qualified identifier pkg.Name (no field/method selection).
		obj := info.Uses[f.Sel]
		if obj == nil {
			return ""
		}
		if _, isBuiltin := obj.(*types.Builtin); isBuiltin {
			return ""
		}
		if _, isType := obj.(*types.TypeName); isType {
			return ""
		}
		if fn, ok := obj.(*types.Func); ok {
			return qualify(fn, importPath)
		}
	}
	return ""
}

// qualify: "<pkg import path>::<Name>", the canonical Go qualified
// name this pipeline uses everywhere. Methods carry their declaring
// receiver type: "path::Recv.Method".
func qualify(fn *types.Func, callerPath string) string {
	pkg := fn.Pkg()
	path := callerPath
	if pkg != nil && pkg.Path() != "" {
		path = pkg.Path()
	}
	name := fn.Name()
	if sig, ok := fn.Type().(*types.Signature); ok && sig.Recv() != nil {
		if named, ok := sig.Recv().Type().(*types.Named); ok {
			name = named.Obj().Name() + "." + name
		}
	}
	return path + "::" + name
}

// recvTypeName: "(t *T)" / "(t T)" / "(*T)" -> "T".
func recvTypeName(fl *ast.FieldList) string {
	if fl == nil || len(fl.List) == 0 {
		return ""
	}
	expr := fl.List[0].Type
	if st, ok := expr.(*ast.StarExpr); ok {
		expr = st.X
	}
	for {
		if idx, ok := expr.(*ast.IndexExpr); ok {
			expr = idx.X
			continue
		}
		if idx, ok := expr.(*ast.IndexListExpr); ok {
			expr = idx.X
			continue
		}
		break
	}
	if id, ok := expr.(*ast.Ident); ok {
		return id.Name
	}
	return ""
}

// typeKind: struct / interface / alias / type.
func typeKind(s *ast.TypeSpec, info *types.Info) string {
	switch s.Type.(type) {
	case *ast.StructType:
		return "struct"
	case *ast.InterfaceType:
		return "interface"
	}
	if obj := info.Defs[s.Name]; obj != nil {
		if tn, ok := obj.(*types.TypeName); ok && tn.IsAlias() {
			return "alias"
		}
	}
	return "type"
}

// signatureOf: a compact signature string "name(params) results".
// Methods resolve through info.Defs (package scope only holds funcs).
func signatureOf(d *ast.FuncDecl, pkg *types.Package,
	info *types.Info) string {
	name := d.Name.Name
	var sig string
	if obj := info.Defs[d.Name]; obj != nil {
		sig = types.TypeString(obj.Type(), nil)
	}
	if d.Recv != nil {
		if rt := recvTypeName(d.Recv); rt != "" {
			name = rt + "." + name
		}
	}
	if sig == "" {
		return name
	}
	return name + strings.TrimPrefix(sig, "func")
}

// docFirstSentence: the doc comment's first sentence, joined lines.
func docFirstSentence(cg *ast.CommentGroup) string {
	if cg == nil {
		return ""
	}
	text := cg.Text()
	text = strings.Join(strings.Fields(text), " ")
	for _, sep := range []string{". ", "。"} {
		if i := strings.Index(text, sep); i >= 0 {
			return strings.TrimSpace(text[:i+len(sep)-1])
		}
	}
	return text
}

// newExportImporter: a gc importer resolving through the export map.
// Paths outside the map (broken deps) become soft type errors.
func newExportImporter(fset *token.FileSet, exports map[string]string) types.ImporterFrom {
	lookup := func(path string) (io.ReadCloser, error) {
		exp, ok := exports[path]
		if !ok {
			return nil, fmt.Errorf("no export data for %s", path)
		}
		return os.Open(exp)
	}
	imp := importer.ForCompiler(fset, "gc", lookup)
	if ifc, ok := imp.(types.ImporterFrom); ok {
		return ifc
	}
	return softImporter{imp}
}

// softImporter wraps a plain Importer as ImporterFrom when the gc
// importer's interface assertion ever fails.
type softImporter struct{ inner types.Importer }

func (s softImporter) Import(path string) (*types.Package, error) {
	return s.inner.Import(path)
}

func (s softImporter) ImportFrom(path, _ string,
	_ types.ImportMode) (*types.Package, error) {
	return s.inner.Import(path)
}
