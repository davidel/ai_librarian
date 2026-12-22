import com.sun.source.doctree.DocCommentTree;
import com.sun.source.doctree.DocTree;
import com.sun.source.doctree.IdentifierTree;
import com.sun.source.doctree.TextTree;
import com.sun.source.tree.*;
import com.sun.source.util.DocTrees;
import com.sun.source.util.JavacTask;
import com.sun.source.util.TreePath;
import com.sun.source.util.TreeScanner;
import com.sun.source.util.Trees;

import javax.lang.model.element.Element;
import javax.lang.model.element.ExecutableElement;
import javax.lang.model.element.VariableElement;
import javax.tools.JavaCompiler;
import javax.tools.JavaFileObject;
import javax.tools.StandardJavaFileManager;
import javax.tools.ToolProvider;

import java.io.File;
import java.io.PrintStream;
import java.nio.charset.StandardCharsets;
import java.util.ArrayList;
import java.util.List;
import java.util.Locale;

/**
 * Extracts symbols, call edges, imports, and package declarations from
 * Java sources into NDJSON records on stdout.
 *
 * Input: absolute file paths as argv. Output: one JSON object per line.
 * Never crashes on broken input; malformed trees yield fewer records.
 * Child-side only: spawned by parsing/java/java_session.py, never by
 * the parent process (isolation rule).
 */
public class JavaExtractor {
  private static final PrintStream OUT = System.out;

  /** Owners whose edges are toolchain noise (JDK runtime internals). */
  private static final String[] BUILTIN_PREFIXES =
      {"java.", "javax.", "jdk.", "com.sun.", "sun."};

  /** JSON string escaping for the NDJSON writer (no deps). */
  static String jstr(String s) {
    if (s == null) {
      return "null";
    }
    StringBuilder sb = new StringBuilder(s.length() + 2);
    sb.append('"');
    for (int i = 0; i < s.length(); i++) {
      char c = s.charAt(i);
      switch (c) {
        case '"' -> sb.append("\\\"");
        case '\\' -> sb.append("\\\\");
        case '\n' -> sb.append("\\n");
        case '\r' -> sb.append("\\r");
        case '\t' -> sb.append("\\t");
        default -> {
          if (c < 0x20) {
            sb.append(String.format("\\u%04x", (int) c));
          } else {
            sb.append(c);
          }
        }
      }
    }
    sb.append('"');
    return sb.toString();
  }

  /** Emit one record: {t:type, k:v, ...}.
   *  Values that should be JSON numbers are passed with a ``\u0001``
   *  prefix marker; everything else is emitted as a JSON string. */
  static void emit(String type, String... kv) {
    StringBuilder sb = new StringBuilder();
    sb.append("{\"t\":").append(jstr(type));
    for (int i = 0; i + 1 < kv.length; i += 2) {
      sb.append(',').append(jstr(kv[i])).append(':');
      String value = kv[i + 1];
      if (value.startsWith("\u0001")) {
        sb.append(value, 1, value.length());
      } else {
        sb.append(jstr(value));
      }
    }
    sb.append('}');
    OUT.println(sb);
  }

  /** Mark an integer for JSON-number emission (see ``emit``). */
  static String num(int value) {
    return "\u0001" + value;
  }

  /** Builtin owner check: prefix against the JDK runtime roots. */
  static boolean isBuiltinOwner(String ownerFqn) {
    if (ownerFqn.isEmpty()) {
      return false;
    }
    for (String prefix : BUILTIN_PREFIXES) {
      if (ownerFqn.startsWith(prefix)) {
        return true;
      }
    }
    return false;
  }

  public static void main(String[] args) throws Exception {
    JavaCompiler compiler = ToolProvider.getSystemJavaCompiler();
    StandardJavaFileManager fm = compiler.getStandardFileManager(null, Locale.ROOT,
        StandardCharsets.UTF_8);
    List<File> asFiles = new ArrayList<>();
    for (String arg : args) {
      asFiles.add(new File(arg));
    }
    Iterable<? extends JavaFileObject> units = fm.getJavaFileObjects(
        asFiles.toArray(new File[0]));

    JavacTask task = (JavacTask) compiler.getTask(null, fm, null, List.of("-proc:none"),
        null, units);
    DocTrees docTrees = DocTrees.instance(task);
    Trees trees = Trees.instance(task);

    Iterable<? extends CompilationUnitTree> parsed = task.parse();
    // Semantic pass: resolves JDK-only + intra-batch types. Errors inside
    // come back as diagnostics and do not abort the run.
    try {
      task.analyze();
    } catch (Throwable t) {
      emit("diag", "sev", "error", "msg", "analyze failed: " + t);
    }

    for (CompilationUnitTree unit : parsed) {
      emitUnit(unit, trees, docTrees);
    }
    emit("done");
    OUT.flush();
    fm.close();
  }

  static void emitUnit(CompilationUnitTree unit, Trees trees, DocTrees docTrees) {
    String path = unit.getSourceFile().getName();
    String packageName = unit.getPackageName() == null ? ""
        : unit.getPackageName().toString();
    emit("package", "name", packageName, "path", path);
    for (ImportTree imp : unit.getImports()) {
      emit("import", "raw", imp.getQualifiedIdentifier().toString(),
          "is_static", String.valueOf(imp.isStatic()),
          "path", path);
    }
    for (Tree decl : unit.getTypeDecls()) {
      if (decl instanceof ClassTree cls) {
        emitClass(unit, cls, packageName, path, trees, docTrees, null);
      }
    }
  }

  static void emitClass(CompilationUnitTree unit, ClassTree cls,
      String packageName, String path, Trees trees, DocTrees docTrees,
      String parentQn) {
    String simple = cls.getSimpleName().toString();
    if (simple.isEmpty()) {
      return;  // anonymous class: no symbol of its own
    }
    boolean isRecord = cls.getKind() == Tree.Kind.RECORD;
    String qn = (parentQn == null || parentQn.isEmpty())
        ? simple : parentQn + "." + simple;
    String kind = switch (cls.getKind()) {
      case RECORD -> "struct";
      case INTERFACE, ANNOTATION_TYPE -> "interface";
      case ENUM -> "class";
      default -> "class";
    };
    String doc = docText(docTrees, unit, cls);
    emit("symbol", "line", num(lineOf(trees, unit, cls)),
        "end", num(endLineOf(trees, unit, cls)),
        "kind", kind, "name", qn, "doc", doc, "path", path);

    for (Tree member : cls.getMembers()) {
      if (member instanceof MethodTree mt) {
        emitMethod(unit, mt, qn, path, trees, docTrees);
      } else if (member instanceof VariableTree vt) {
        // Record components are data, not searchable surface — the
        // record's own symbol names them; skip to keep the index clean.
        if (isRecord) {
          continue;
        }
        String vdoc = docText(docTrees, unit, vt);
        String vqn = qn + "." + vt.getName().toString();
        emit("symbol", "line", num(lineOf(trees, unit, vt)),
            "end", num(endLineOf(trees, unit, vt)), "kind", "global",
            "name", vqn, "doc", vdoc, "path", path);
      } else if (member instanceof ClassTree nested) {
        emitClass(unit, nested, packageName, path, trees, docTrees, qn);
      }
    }
  }

  static void emitMethod(CompilationUnitTree unit, MethodTree mt,
      String ownerQn, String path, Trees trees, DocTrees docTrees) {
    String name = mt.getName().toString();
    // Constructors are kind "method" named Owner.ownerShort (javac's
    // <init> renamed); kind "ctor" is reserved for the edge type.
    String shortName = name.equals("<init>")
        ? ownerQn.substring(ownerQn.lastIndexOf('.') + 1) : name;
    String qn = ownerQn + "." + shortName;
    String doc = docText(docTrees, unit, mt);
    String sig = signatureOf(trees, unit, mt);
    emit("symbol", "line", num(lineOf(trees, unit, mt)),
        "end", num(endLineOf(trees, unit, mt)),
        "kind", "method", "name", qn, "doc", doc, "sig", sig, "path", path);

    if (mt.getBody() == null) {
      return;
    }
    new TreeScanner<Void, Void>() {
      @Override
      public Void visitMethodInvocation(MethodInvocationTree mi, Void ignored) {
        emitEdge(unit, mi.getMethodSelect(), mi, qn, path, trees, "call");
        return super.visitMethodInvocation(mi, ignored);
      }

      @Override
      public Void visitNewClass(NewClassTree nc, Void ignored) {
        // Resolve the whole NewClassTree: its identifier names the
        // class element, not the executable constructor.
        Element ctorEl = trees.getElement(TreePath.getPath(unit, nc));
        if (ctorEl instanceof ExecutableElement ex) {
          String owner = ownerOf(ex);
          String calleeName = (owner.isEmpty() ? "" : owner + ".")
              + ex.getSimpleName();
          emit("edge", "line", num(lineOf(trees, unit, nc)),
              "caller", qn, "callee", calleeName, "kind", "ctor", "path", path);
        }
        return super.visitNewClass(nc, ignored);
      }
    }.scan(mt.getBody(), null);
  }

  static void emitEdge(CompilationUnitTree unit, Tree sel, Tree at,
      String callerQn, String path, Trees trees, String edgeKind) {
    Element callee = trees.getElement(TreePath.getPath(unit, sel));
    if (callee instanceof ExecutableElement ex) {
      String owner = ownerOf(ex);
      String calleeName = (owner.isEmpty() ? "" : owner + ".") + ex.getSimpleName();
      if (isBuiltinOwner(owner)) {
        return;  // JDK runtime noise: implicit super(), Object methods
      }
      emit("edge", "line", num(lineOf(trees, unit, at)),
          "caller", callerQn, "callee", calleeName, "kind", edgeKind, "path", path);
    }
  }

  /** Owner FQN of an ExecutableElement, "" when none. */
  static String ownerOf(ExecutableElement ex) {
    Element enclosing = ex.getEnclosingElement();
    return enclosing == null ? "" : enclosing.toString();
  }

  /** One-line signature: params + return type, or "" when unresolved. */
  static String signatureOf(Trees trees, CompilationUnitTree unit, MethodTree mt) {
    Element el = trees.getElement(TreePath.getPath(unit, mt));
    if (!(el instanceof ExecutableElement ex)) {
      return "";
    }
    StringBuilder sb = new StringBuilder();
    sb.append(ex.getSimpleName()).append('(');
    boolean first = true;
    for (VariableElement p : ex.getParameters()) {
      if (!first) {
        sb.append(", ");
      }
      sb.append(p.asType()).append(' ').append(p.getSimpleName());
      first = false;
    }
    sb.append(") -> ").append(ex.getReturnType());
    return sb.toString();
  }

  static int lineOf(Trees trees, CompilationUnitTree unit, Tree tree) {
    long start = trees.getSourcePositions().getStartPosition(unit, tree);
    return (int) unit.getLineMap().getLineNumber(start);
  }

  static int endLineOf(Trees trees, CompilationUnitTree unit, Tree tree) {
    long end = trees.getSourcePositions().getEndPosition(unit, tree);
    if (end < 0) {
      // Synthesized members (implicit default constructors) have no
      // source span; report the start line as the span.
      return lineOf(trees, unit, tree);
    }
    return (int) unit.getLineMap().getLineNumber(end);
  }

  /** Flattened javadoc first sentence, or "" when absent. */
  static String docText(DocTrees docTrees, CompilationUnitTree unit, Tree tree) {
    DocCommentTree doc = docTrees.getDocCommentTree(TreePath.getPath(unit, tree));
    if (doc == null) {
      return "";
    }
    StringBuilder sb = new StringBuilder();
    for (DocTree d : doc.getFirstSentence()) {
      render(d, sb);
    }
    return sb.toString().strip();
  }

  /** Render one inline doc node: text/identifier verbatim, other tags
   *  as {tag body} (the adapter flattens further if needed). */
  static void render(DocTree d, StringBuilder sb) {
    if (d instanceof TextTree t) {
      sb.append(t.getBody());
    } else if (d instanceof IdentifierTree id) {
      sb.append(id.getName());
    } else {
      sb.append(d.toString());
    }
  }
}
