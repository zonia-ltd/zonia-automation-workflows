#!/usr/bin/env python3
"""Pick the behave scenarios that a framework diff can affect.

Compares two commits of automation-testing-framework and prints which
scenarios need to run, as JSON:

    {"mode": "all" | "subset" | "none",
     "reason": "...",
     "locations": ["features/Supplement_funnel_tests.feature:154", ...]}

- "all": run everything (a shared file changed, or the selector can't be sure).
- "subset": run only `locations`; pass them to behave as arguments next to --tags.
- "none": nothing within the tag filter is affected.

How it decides, without importing the framework (no playwright, faker etc. needed):

1. Each scenario's steps are matched against the patterns in the @step/@given/...
   decorators found in features/steps/*.py, using behave's own matcher.
2. Every function, method, class and module-level constant in the framework's
   .py files becomes a node that references other names. References are
   resolved by name only (a call to .foo() depends on every method called foo),
   so the analysis selects too much rather than too little.
3. `getattr(module, f"{x}_start_url")` depends on every constant of that module
   whose name matches the f-string (here, anything ending in "_start_url"); a
   getattr whose name can't be read from the code depends on all of them.
4. Lines changed on either side of `git diff base head` are mapped to nodes,
   and the change is propagated to everything that references them.
   Code in features/environment.py runs around every scenario, so a change
   that reaches it means "all".

Anything it can't analyse (a module-level import or `if`, an added/removed .py
file, a step that matches no pattern, a parse error, a missing base commit, a
changed file of an unknown kind) also means "all". Comment-only or blank-line
changes are ignored.
"""

import argparse
import ast
import json
import os
import re
import subprocess
import sys
import traceback
from dataclasses import dataclass, field

STEP_DECORATORS = {"step", "given", "when", "then", "Step", "Given", "When", "Then"}
STEP_TYPES = {"given": "given", "when": "when", "then": "then"}

# Paths whose changes can't affect what runs.
IGNORED_PATTERNS = [
    r"^\.github/",
    r"^allure-results/",
    r"\.md$",
    r"^\.gitignore$",
    r"^\.nojekyll$",
]
# Paths that affect every scenario.
RUN_ALL_PATTERNS = [
    r"^features/environment\.py$",
    r"^requirements.*\.txt$",
    r"^behave\.ini$",
    r"^setup\.cfg$",
    r"^tox\.ini$",
    r"^pyproject\.toml$",
    r"^data/",
]

ENVIRONMENT_FILE = "features/environment.py"
WILDCARD = "*"


class RunAll(Exception):
    """The diff can't be narrowed down: run everything."""


# ---------------------------------------------------------------- git helpers

def git(repo, *args):
    return subprocess.run(
        ["git", "-C", repo, *args], check=True, capture_output=True, text=True
    ).stdout


def git_show(repo, sha, path):
    try:
        return git(repo, "show", f"{sha}:{path}")
    except subprocess.CalledProcessError:
        return None


def resolve_commit(repo, ref):
    try:
        return git(repo, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}").strip()
    except subprocess.CalledProcessError:
        return None


@dataclass
class FileChange:
    status: str  # A, M, D, R..., C..., T
    path: str  # path at head (or base, for deletions)
    old_path: str
    old_lines: set = field(default_factory=set)
    new_lines: set = field(default_factory=set)


HUNK_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


def diff_changes(repo, base, head):
    changes = {}
    for line in git(repo, "diff", "--name-status", "-M", base, head).splitlines():
        parts = line.split("\t")
        status = parts[0]
        if status.startswith(("R", "C")):
            changes[parts[2]] = FileChange(status, parts[2], parts[1])
        else:
            changes[parts[1]] = FileChange(status, parts[1], parts[1])

    current = None
    for line in git(repo, "diff", "-U0", "--no-color", "-M", base, head).splitlines():
        if line.startswith("diff --git"):
            m = re.match(r"diff --git a/(.*) b/(.*)$", line)
            current = changes.get(m.group(2)) if m else None
        elif line.startswith("@@") and current is not None:
            m = HUNK_RE.match(line)
            o_start, o_len = int(m.group(1)), int(m.group(2) or 1)
            n_start, n_len = int(m.group(3)), int(m.group(4) or 1)
            current.old_lines.update(range(o_start, o_start + o_len))
            current.new_lines.update(range(n_start, n_start + n_len))
    return list(changes.values())


# ---------------------------------------------------------------- python model

@dataclass
class Node:
    path: str
    name: str  # qualified, for messages
    provides: set  # keys this node defines, e.g. {"func:foo"}
    start: int
    end: int
    refs: set = field(default_factory=set)  # keys it uses
    patterns: list = field(default_factory=list)  # (module, regex) from dynamic getattr


def node_start(node):
    decorators = getattr(node, "decorator_list", [])
    return min([node.lineno] + [d.lineno for d in decorators])


def name_regex(node, local_values, depth=0):
    """Regex body for the strings an expression can produce, or None if unknown.

    Handles string literals, f-strings, `+` concatenation, and local variables
    whose every assignment is one of those (e.g. set in an if/else).
    """
    if depth > 5:
        return None
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return re.escape(node.value)
    if isinstance(node, ast.Name) and node.id in local_values:
        options = [name_regex(v, local_values, depth + 1) for v in local_values[node.id]]
        if all(o is not None for o in options):
            return "(?:" + "|".join(sorted(set(options))) + ")"
        return None
    if isinstance(node, ast.JoinedStr):
        parts = []
        for value in node.values:
            if isinstance(value, ast.Constant):
                parts.append(re.escape(str(value.value)))
            else:
                inner = value.value if isinstance(value, ast.FormattedValue) else value
                parts.append(name_regex(inner, local_values, depth + 1) or ".*")
        return "".join(parts)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left = name_regex(node.left, local_values, depth + 1)
        right = name_regex(node.right, local_values, depth + 1)
        if left is None and right is None:
            return None
        return (left or ".*") + (right or ".*")
    return None


def local_assignments(tree_node):
    """Local names mapped to every value assigned to them (None = not a plain value)."""
    values = {}
    for n in ast.walk(tree_node):
        targets = []
        if isinstance(n, ast.Assign):
            targets = [(t, n.value) for t in n.targets]
        elif isinstance(n, (ast.AnnAssign, ast.NamedExpr)):
            targets = [(n.target, n.value)]
        elif isinstance(n, ast.AugAssign):
            targets = [(n.target, None)]
        elif isinstance(n, (ast.For, ast.AsyncFor, ast.comprehension)):
            targets = [(n.target, None)]
        elif isinstance(n, (ast.With, ast.AsyncWith)):
            targets = [(i.optional_vars, None) for i in n.items if i.optional_vars is not None]
        elif isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            for a in n.args.posonlyargs + n.args.args + n.args.kwonlyargs:
                values.setdefault(a.arg, []).append(None)  # parameters: unknown
        for t, value in targets:
            for name in ast.walk(t):
                if isinstance(name, ast.Name):
                    values.setdefault(name.id, []).append(value if name is t else None)
    return {k: v for k, v in values.items() if all(x is not None for x in v)}


class RefCollector(ast.NodeVisitor):
    def __init__(self, module_aliases, locals_=None):
        self.refs = set()
        self.patterns = []
        self.module_aliases = module_aliases  # local name -> module key
        self.locals = locals_ or {}  # name -> [values], for getattr(module, name)

    def visit_Name(self, node):
        self.refs.update({f"const:{node.id}", f"func:{node.id}", f"class:{node.id}"})

    def visit_Attribute(self, node):
        self.refs.update({f"const:{node.attr}", f"func:{node.attr}"})
        self.generic_visit(node)

    def visit_Call(self, node):
        if isinstance(node.func, ast.Name) and node.func.id in ("getattr", "hasattr", "setattr") and len(node.args) >= 2:
            target = node.args[0]
            body = name_regex(node.args[1], self.locals)
            regex = None if body is None else f"^{body}$"
            module = None
            if isinstance(target, ast.Name) and target.id in self.module_aliases:
                module = self.module_aliases[target.id]
            if module is None:
                # getattr on an object (self, page, context): any method or const
                # name matching the pattern.
                self.patterns.append((WILDCARD, regex or ".*"))
            else:
                self.patterns.append((module, regex or ".*"))
        self.generic_visit(node)


@dataclass
class Module:
    path: str
    key: str  # dotted module name, e.g. "pages.base_page_object"
    source: str
    nodes: list
    structural: list  # (start, end) of module-level statements we can't model
    ignorable: list  # (start, end) of docstrings
    defined: set  # keys defined at module level (consts, functions, classes)


def module_key(path):
    key = path[:-3].replace("/", ".")
    return key[:-9] if key.endswith(".__init__") else key


def module_aliases(tree):
    """Map local names to imported framework modules (import x / import x as y / from a import b)."""
    aliases = {}
    for stmt in ast.walk(tree):
        if isinstance(stmt, ast.Import):
            for a in stmt.names:
                aliases[a.asname or a.name.split(".")[0]] = a.name if a.asname else a.name.split(".")[0]
        elif isinstance(stmt, ast.ImportFrom) and stmt.module and stmt.level == 0:
            for a in stmt.names:
                if a.name != "*":
                    aliases[a.asname or a.name] = f"{stmt.module}.{a.name}"
    return aliases


def collect(tree_node, aliases):
    c = RefCollector(aliases, local_assignments(tree_node))
    c.visit(tree_node)
    return c.refs, c.patterns


def parse_module(path, source):
    try:
        tree = ast.parse(source, filename=path)
    except SyntaxError as e:
        raise RunAll(f"can't parse {path}: {e}")
    aliases = module_aliases(tree)
    nodes, structural, ignorable, defined = [], [], [], set()

    def add(n, name, provides, start, end, refs=None, patterns=None):
        if refs is None:
            refs, patterns = collect(n, aliases)
        nodes.append(Node(path, name, set(provides), start, end, set(refs), list(patterns or [])))

    for stmt in tree.body:
        start, end = node_start(stmt), stmt.end_lineno
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            add(stmt, stmt.name, {f"func:{stmt.name}"}, start, end)
        elif isinstance(stmt, ast.ClassDef):
            base_refs = set()
            for b in stmt.bases + stmt.keywords + stmt.decorator_list:
                r, _ = collect(b, aliases)
                base_refs |= r
            class_provides = {f"class:{stmt.name}"}
            body_lines = []
            for item in stmt.body:
                i_start, i_end = node_start(item), item.end_lineno
                if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    if item.name == "__init__":
                        # Constructing the class (Foo(...)) depends on it.
                        add(item, f"{stmt.name}.__init__", class_provides, i_start, i_end)
                    else:
                        add(item, f"{stmt.name}.{item.name}", {f"func:{item.name}"}, i_start, i_end)
                else:
                    body_lines.append((item, i_start, i_end))
            # Class header and class-level attributes: changing them changes the
            # class (and its subclasses), plus every attribute name they define.
            attr_names = set()
            for item, _, _ in body_lines:
                for t in getattr(item, "targets", [getattr(item, "target", None)]):
                    if isinstance(t, ast.Name):
                        attr_names.add(f"const:{t.id}")
                        attr_names.add(f"const:_{stmt.name}{t.id}")  # name-mangled __X
            method_keys = {
                f"func:{i.name}" for i in stmt.body
                if isinstance(i, (ast.FunctionDef, ast.AsyncFunctionDef)) and i.name != "__init__"
            }
            header_end = stmt.body[0].lineno - 1 if stmt.body else end
            add(None, f"{stmt.name} (class header)", class_provides | method_keys | attr_names,
                start, header_end, base_refs, [])
            for item, i_start, i_end in body_lines:
                refs, pats = collect(item, aliases)
                add(None, f"{stmt.name} (class body)", class_provides | method_keys | attr_names,
                    i_start, i_end, refs | base_refs, pats)
        elif isinstance(stmt, (ast.Assign, ast.AnnAssign)):
            targets = stmt.targets if isinstance(stmt, ast.Assign) else [stmt.target]
            names = [t.id for t in targets if isinstance(t, ast.Name)]
            if len(names) != len(targets) or stmt.value is None:
                structural.append((start, end))
                continue
            refs, pats = collect(stmt.value, aliases)
            add(None, ",".join(names), {f"const:{n}" for n in names}, start, end, refs, pats)
        elif isinstance(stmt, (ast.Import, ast.ImportFrom)):
            # Changing an import changes what its names refer to.
            provides = set()
            for a in stmt.names:
                if a.name == "*":
                    provides.add(f"star:{stmt.module}")
                else:
                    bound = a.asname or a.name.split(".")[0]
                    provides |= {f"const:{bound}", f"func:{bound}", f"class:{bound}"}
            add(None, f"import (line {start})", provides, start, end, set(), [])
        elif isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Constant) and isinstance(stmt.value.value, str):
            ignorable.append((start, end))  # docstring
        else:
            structural.append((start, end))  # if/for/try/calls at module level
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            defined.add(f"func:{stmt.name}")
        elif isinstance(stmt, ast.ClassDef):
            defined.add(f"class:{stmt.name}")
        elif isinstance(stmt, (ast.Assign, ast.AnnAssign)):
            defined |= {f"const:{t.id}" for t in (stmt.targets if isinstance(stmt, ast.Assign) else [stmt.target])
                        if isinstance(t, ast.Name)}
    return Module(path, module_key(path), source, nodes, structural, ignorable, defined)


def is_code_line(source, lineno):
    lines = source.splitlines()
    if lineno < 1 or lineno > len(lines):
        return False
    text = lines[lineno - 1].strip()
    return bool(text) and not text.startswith("#")


def changed_keys_for_file(module, lines):
    source = module.source
    keys = set()
    for ln in sorted(lines):
        hit = False
        for node in module.nodes:
            if node.start <= ln <= node.end:
                keys |= node.provides
                hit = True
        if hit:
            continue
        if any(s <= ln <= e for s, e in module.ignorable):
            continue
        for s, e in module.structural:
            if s <= ln <= e:
                raise RunAll(f"module-level code changed in {module.path}:{ln}")
        if is_code_line(source, ln):
            raise RunAll(f"unmodelled change in {module.path}:{ln}")
    return keys


# ---------------------------------------------------------------- impact graph

class Graph:
    def __init__(self, modules):
        self.modules = modules
        self.nodes = [n for m in modules for n in m.nodes]
        self.defined_by_module = {m.key: m.defined for m in modules}
        self.all_keys = set().union(*(n.provides for n in self.nodes)) if self.nodes else set()

    def pattern_keys(self, module, regex):
        rx = re.compile(regex)
        if module == WILDCARD:
            return {k for k in self.all_keys
                    if k.split(":", 1)[0] in ("func", "const") and rx.match(k.split(":", 1)[1])}
        defined = self.defined_by_module.get(module)
        if defined is None:
            # getattr on something imported from a module ("pkg.name"), or on a
            # module we didn't parse: every matching const/func anywhere.
            return self.pattern_keys(WILDCARD, regex)
        return {k for k in defined if rx.match(k.split(":", 1)[1])}

    def node_deps(self, node):
        deps = set(node.refs)
        for module, regex in node.patterns:
            deps |= self.pattern_keys(module, regex)
        return deps

    def propagate(self, changed):
        """Mark everything that depends on a changed key. Returns key -> why."""
        why = {k: "changed in the diff" for k in changed}
        deps = [(n, self.node_deps(n)) for n in self.nodes]
        grew = True
        while grew:
            grew = False
            for node, d in deps:
                hit = d & why.keys()
                if hit and not node.provides <= why.keys():
                    for k in node.provides - why.keys():
                        why[k] = f"{node.path}:{node.name} uses {sorted(hit)[0]}"
                    grew = True
        return why

    def affected_by(self, node, changed):
        """The changed key that affects a node, or None."""
        hit = (self.node_deps(node) | node.provides) & changed.keys()
        return sorted(hit)[0] if hit else None


# ---------------------------------------------------------------- behave model

@dataclass
class StepDef:
    node: Node
    step_type: str  # "step" matches any keyword
    matcher: object


def load_step_defs(modules):
    from behave.matchers import ParseMatcher

    defs = []
    for m in modules:
        if not m.path.startswith("features/steps/"):
            continue
        # Using a non-default matcher or custom types: not supported.
        source = m.source
        if "use_step_matcher" in source or "register_type" in source or "step_matcher(" in source:
            raise RunAll(f"{m.path} changes the step matcher; not supported")
        tree = ast.parse(source)
        for stmt in tree.body:
            if not isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            node = next(n for n in m.nodes if n.start <= stmt.lineno <= n.end and n.name == stmt.name)
            for dec in stmt.decorator_list:
                if not (isinstance(dec, ast.Call) and dec.args):
                    continue
                fn = dec.func
                name = fn.id if isinstance(fn, ast.Name) else fn.attr if isinstance(fn, ast.Attribute) else None
                if name not in STEP_DECORATORS:
                    continue
                arg = dec.args[0]
                if not (isinstance(arg, ast.Constant) and isinstance(arg.value, str)):
                    raise RunAll(f"step pattern in {m.path}:{dec.lineno} isn't a plain string")
                defs.append(StepDef(node, name.lower(), ParseMatcher(lambda *a: None, arg.value)))
    return defs


def match_step(step, defs):
    hits = [d for d in defs if (d.step_type == "step" or d.step_type == step.step_type) and d.matcher.match(step.name)]
    if not hits:
        raise RunAll(f'no step definition matches "{step.keyword} {step.name}" ({step.filename}:{step.line})')
    return hits[0]  # behave uses the first registered match


@dataclass
class ScenarioInfo:
    path: str
    name: str
    line: int  # Scenario / Scenario Outline line
    run_lines: list  # lines to pass to behave: the scenario, or each example row in the filter
    start: int  # first line of the block (its tags)
    end: int
    steps: list  # resolved StepDef, background included


def block_start(item):
    lines = [item.line] + [getattr(t, "line", item.line) for t in getattr(item, "tags", [])]
    return min(lines)


def parse_feature_text(path, text):
    from behave.parser import parse_feature

    try:
        return parse_feature(text, filename=path)
    except Exception as e:  # behave raises ParserError, sometimes others
        raise RunAll(f"can't parse {path}: {e}")


def scenarios_of(path, feature, n_lines, defs, tag_expr):
    """Scenarios of a feature that pass the tag filter, with their steps resolved."""
    if feature is None:
        return [], (1, n_lines)
    blocks = list(feature.scenarios)
    starts = [block_start(b) for b in blocks]
    infos = []
    for i, sc in enumerate(blocks):
        end = starts[i + 1] - 1 if i + 1 < len(blocks) else n_lines
        generated = sc.scenarios if hasattr(sc, "scenarios") else [sc]
        runnable = [g for g in generated if tag_expr is None or tag_expr.check(g.effective_tags)]
        if not runnable:
            continue
        step_defs = []
        if defs is not None:
            for g in runnable:
                for st in g.all_steps:
                    step_defs.append(match_step(st, defs))
        # behave 1.2.6 runs a single example row when given an outline's line,
        # so select every row that passes the tag filter by its own line.
        infos.append(ScenarioInfo(path, sc.name, sc.line, [g.line for g in runnable], starts[i], end, step_defs))
    header_end = (starts[0] - 1) if starts else n_lines
    return infos, (1, header_end)


# ---------------------------------------------------------------- selection

def classify(path, patterns):
    return any(re.search(p, path) for p in patterns)


def load_modules(repo, sha, paths):
    modules = []
    for path in paths:
        source = git_show(repo, sha, path)
        if source is None:
            continue
        modules.append(parse_module(path, source))
    return modules


def list_files(repo, sha):
    return git(repo, "ls-tree", "-r", "--name-only", sha).splitlines()


def select(repo, base, head, tags):
    from behave.tag_expression import TagExpression

    tag_expr = TagExpression([tags]) if tags else None

    head_files = list_files(repo, head)
    py_head = [p for p in head_files if p.endswith(".py") and not classify(p, IGNORED_PATTERNS)]
    modules = load_modules(repo, head, py_head)
    graph = Graph(modules)
    defs = load_step_defs(modules)

    # All scenarios at head within the tag filter.
    features_head = {}
    for p in head_files:
        if p.startswith("features/") and p.endswith(".feature"):
            text = git_show(repo, head, p)
            feature = parse_feature_text(p, text)
            features_head[p] = (feature, text)
    all_scenarios = []
    for p, (feature, text) in features_head.items():
        infos, _ = scenarios_of(p, feature, len(text.splitlines()), defs, tag_expr)
        all_scenarios.extend(infos)
    if not all_scenarios:
        return "none", f"no scenarios match tags {tags!r}", [], {}

    changes = diff_changes(repo, base, head)
    if not changes:
        return "none", "no changes", [], {}

    changed_keys = set()
    selected = {}  # (path, line) -> why
    by_path = {}
    for s in all_scenarios:
        by_path.setdefault(s.path, []).append(s)

    for ch in changes:
        path, old = ch.path, ch.old_path
        if classify(path, IGNORED_PATTERNS) and classify(old, IGNORED_PATTERNS):
            continue
        if classify(path, RUN_ALL_PATTERNS) or classify(old, RUN_ALL_PATTERNS):
            raise RunAll(f"{path} changed")
        if path.endswith(".py") or old.endswith(".py"):
            if ch.status[0] != "M":
                raise RunAll(f"{path} was added, removed or renamed ({ch.status})")
            head_mod = next(m for m in modules if m.path == path)
            changed_keys |= changed_keys_for_file(head_mod, ch.new_lines)
            base_mod = parse_module(old, git_show(repo, base, old))
            changed_keys |= changed_keys_for_file(base_mod, ch.old_lines)
        elif path.endswith(".feature"):
            if not path.startswith("features/"):
                continue
            if ch.status[0] == "D":
                continue  # the scenarios are gone; nothing to run
            in_file = by_path.get(path, [])
            if ch.status[0] != "M":
                for s in in_file:
                    selected[(s.path, s.line)] = f"{path} is new"
                continue
            head_text = features_head[path][1]
            head_header = scenarios_of(path, features_head[path][0], len(head_text.splitlines()), None, None)[1]
            base_text = git_show(repo, base, old)
            base_feature = parse_feature_text(old, base_text)
            base_infos, base_header = scenarios_of(old, base_feature, len(base_text.splitlines()), None, None)
            whole_file = any(head_header[0] <= ln <= head_header[1] for ln in ch.new_lines) or \
                any(base_header[0] <= ln <= base_header[1] for ln in ch.old_lines)
            names = {b.name for b in base_infos if any(b.start <= ln <= b.end for ln in ch.old_lines)}
            for s in in_file:
                if whole_file or s.name in names or any(s.start <= ln <= s.end for ln in ch.new_lines):
                    selected[(s.path, s.line)] = f"scenario text changed in {path}"
        else:
            raise RunAll(f"don't know how {path} affects the tests")

    for key in [k for k in changed_keys if k.startswith("star:")]:
        changed_keys.discard(key)
        defined = graph.defined_by_module.get(key[5:])
        if defined is None:
            raise RunAll(f"a 'from {key[5:]} import *' line changed")
        changed_keys |= defined

    if changed_keys:
        why = graph.propagate(changed_keys)

        def chain(key):
            out = [key]
            while why[out[-1]] != "changed in the diff" and len(out) < 8:
                out.append(why[out[-1]].rsplit(" uses ", 1)[1])
            return " <- ".join(out)

        env_mod = next((m for m in modules if m.path == ENVIRONMENT_FILE), None)
        if env_mod:
            for node in env_mod.nodes:
                key = graph.affected_by(node, why)
                if key:
                    raise RunAll(f"{ENVIRONMENT_FILE}:{node.name} depends on changed code ({chain(key)})")
        for s in all_scenarios:
            for d in s.steps:
                key = graph.affected_by(d.node, why)
                if key:
                    selected.setdefault((s.path, s.line), f"step {d.node.name} uses {chain(key)}")
                    break

    if not selected:
        return "none", "no scenario within the tag filter is affected", [], {}
    run_lines = {(s.path, s.line): s.run_lines for s in all_scenarios}
    locations = [f"{p}:{row}" for (p, ln) in sorted(selected) for row in run_lines[(p, ln)]]
    explain = {f"{p}:{ln}": w for (p, ln), w in sorted(selected.items())}
    if len(selected) == len(all_scenarios):
        return "all", "every scenario within the tag filter is affected", [], explain
    return "subset", f"{len(selected)} of {len(all_scenarios)} scenarios affected", locations, explain


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--framework", required=True, help="path to the framework git checkout")
    ap.add_argument("--base", default="", help="commit the last successful run tested")
    ap.add_argument("--head", default="HEAD", help="commit about to be tested")
    ap.add_argument("--tags", default="", help="behave tag expression, e.g. @restore_detox")
    ap.add_argument("--output", help="also write the JSON here")
    ap.add_argument("--explain", action="store_true", help="include why each scenario was selected")
    args = ap.parse_args(argv)

    try:
        if not args.base:
            raise RunAll("no previous run to compare with")
        base = resolve_commit(args.framework, args.base)
        if not base:
            raise RunAll("base commit isn't in the framework history")
        head = resolve_commit(args.framework, args.head)
        if not head:
            raise RunAll("head commit not found")
        mode, reason, locations, explain = select(args.framework, base, head, args.tags)
    except RunAll as e:
        mode, reason, locations, explain = "all", str(e), [], {}
    except Exception as e:  # never skip tests because the selector broke
        traceback.print_exc(file=sys.stderr)
        mode, reason, locations, explain = "all", f"selector error: {type(e).__name__}: {e}", [], {}

    result = {"mode": mode, "reason": reason, "locations": locations}
    if args.explain:
        result["explain"] = explain
    text = json.dumps(result, indent=2)
    print(text)
    if args.output:
        with open(args.output, "w") as f:
            f.write(text + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
