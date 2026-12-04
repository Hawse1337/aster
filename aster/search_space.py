"""A case's pre-solve design space, expressed in physical parameter units.

The declaration is JSON: parameters can have an active_if predicate, an inactive
value and low/high expressions. Derived values and named Boolean constraints use
the same small expression language. Features declare an expression with either a
numeric range (and optional bin upper edges) or an unordered list of choices.
Anchors are explicit physical designs, optionally completed from case defaults.
Only registered parameters are sent to a builder. Derived quantities and
descriptors describe the design declaration, not measured solver performance.
"""
from __future__ import annotations

import ast
from bisect import bisect_left
from collections import Counter
from graphlib import CycleError, TopologicalSorter
from itertools import product
import json
import math
import operator

from .core import ParamSpace


class CandidateRejected(ValueError):
    """Stable reasons allow a preflight report to count failing rules."""

    def __init__(self, *reasons):
        self.reasons = reasons
        super().__init__(", ".join(reasons))


def _number(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("a finite number is required")
    try:
        result = float(value)
    except OverflowError as exc:
        raise ValueError("a finite number is required") from exc
    if not math.isfinite(result):
        raise ValueError("a finite number is required")
    return result


def _boolean(value):
    if type(value) is not bool:
        raise ValueError("a Boolean predicate is required")
    return value


def _fields(value, allowed, label):
    if not isinstance(value, dict) or set(value) - set(allowed):
        raise ValueError(f"invalid {label} declaration (allowed: {', '.join(allowed)})")
    return value


def _mapping(value, label):
    if not isinstance(value, dict) or any(not isinstance(key, str) or not key for key in value):
        raise ValueError(f"{label} must be an object with named entries")
    return value


_ARITHMETIC = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul,
               ast.Div: operator.truediv}
_COMPARE = {ast.Eq: operator.eq, ast.NotEq: operator.ne, ast.Lt: operator.lt,
            ast.LtE: operator.le, ast.Gt: operator.gt, ast.GtE: operator.ge}
_FUNCTIONS = {"min": min, "max": max, "abs": abs}


class _Expression:
    """Compile arithmetic, comparisons and predicates to safe value functions."""

    def __init__(self, source):
        if not isinstance(source, (str, float, int)):
            raise ValueError("expression must be a number, a Boolean or a string expression")
        if not isinstance(source, str):
            source = repr(source)
        if len(source) > 1024:
            raise ValueError("design expression exceeds 1024 characters")
        try:
            tree = ast.parse(source, mode="eval")
        except (SyntaxError, RecursionError) as exc:
            raise ValueError(f"invalid design expression {source!r}") from exc
        if len(list(ast.walk(tree))) > 128:
            raise ValueError("design expression exceeds 128 nodes")
        self.names = set()
        self.function = self._compile(tree.body)

    @classmethod
    def reference(cls, name):
        # An existing parameter name may contain punctuation accepted by AEDT.
        expr = cls.__new__(cls)
        expr.names = {name}
        expr.function = lambda env: env[name]
        return expr

    def _compile(self, node):
        if isinstance(node, ast.Name):
            self.names.add(node.id)
            return lambda env: env[node.id]
        if isinstance(node, ast.Constant) and type(node.value) in (int, float, str, bool):
            if type(node.value) in (float, int):
                _number(node.value)
            return lambda env: node.value
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Pow):
            exponent = node.right
            if not (isinstance(exponent, ast.Constant) and type(exponent.value) is int
                    and 0 <= exponent.value <= 8):
                raise ValueError("design powers require a literal integer exponent from 0 to 8")
            base = self._compile(node.left)
            return lambda env: _number(_number(base(env)) ** exponent.value)
        if isinstance(node, ast.BinOp) and type(node.op) in _ARITHMETIC:
            op = _ARITHMETIC[type(node.op)]
            left, right = self._compile(node.left), self._compile(node.right)
            return lambda env: _number(op(_number(left(env)), _number(right(env))))
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.Not, ast.UAdd, ast.USub)):
            arg = self._compile(node.operand)
            if isinstance(node.op, ast.Not):
                return lambda env: not _boolean(arg(env))
            sign = -1 if isinstance(node.op, ast.USub) else 1
            return lambda env: sign * _number(arg(env))
        if isinstance(node, ast.BoolOp):
            args = [self._compile(value) for value in node.values]
            combine = all if isinstance(node.op, ast.And) else any
            return lambda env: combine(_boolean(arg(env)) for arg in args)
        if isinstance(node, ast.Compare) and all(type(op) in _COMPARE for op in node.ops):
            args = [self._compile(n) for n in [node.left, *node.comparators]]
            comparisons = [_COMPARE[type(op)] for op in node.ops]
            def compare(env):
                left = args[0](env)
                for op, arg in zip(comparisons, args[1:]):
                    right = arg(env)
                    if not op(left, right):
                        return False
                    left = right
                return True
            return compare
        if isinstance(node, ast.IfExp):
            test = self._compile(node.test)
            yes, no = self._compile(node.body), self._compile(node.orelse)
            return lambda env: yes(env) if _boolean(test(env)) else no(env)
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                and node.func.id in _FUNCTIONS and not node.keywords):
            name = node.func.id
            if not node.args or (name == "abs" and len(node.args) != 1):
                raise ValueError(f"invalid {name} argument count")
            args = [self._compile(arg) for arg in node.args]
            if name == "abs":
                return lambda env: abs(_number(args[0](env)))
            return lambda env: _FUNCTIONS[name](_number(arg(env)) for arg in args)
        raise ValueError(f"unsupported design expression element: {type(node).__name__}")

    def read(self, env, label, convert=lambda value: value):
        try:
            return convert(self.function(env))
        except (ArithmeticError, TypeError, ValueError) as exc:
            raise CandidateRejected(f"expression:{label}") from exc


def _key(params):
    return json.dumps(params, ensure_ascii=False, sort_keys=True, allow_nan=False)


def _checked_param(spec, value):
    if spec.kind == "int" and _number(value) != round(value):
        raise ValueError("integer parameter requires an integer")
    return spec.validate(value)


class _Feature:
    def __init__(self, name, item, symbols):
        _fields(item, ("expr", "range", "bins", "choices"), f"feature {name}")
        self.name = name
        self.expression = (_Expression.reference(name) if "expr" not in item and name in symbols
                           else _Expression(item.get("expr", name)))
        if self.expression.names - symbols:
            raise ValueError(f"unknown name in feature {name}")
        self.choices = item.get("choices")
        self.bounds = None
        self.bins = ()
        if "choices" in item:
            if ("range" in item or "bins" in item or not isinstance(self.choices, list)
                    or not self.choices or any(v in self.choices[:i] for i, v in enumerate(self.choices))):
                raise ValueError(f"invalid feature {name} choices")
        else:
            bounds = item.get("range")
            if not isinstance(bounds, list) or len(bounds) != 2:
                raise ValueError(f"feature {name} needs a numeric range or choices")
            lo, hi = map(_number, bounds)
            if lo >= hi:
                raise ValueError(f"feature {name} must have increasing bounds")
            raw_bins = item.get("bins", [])
            if not isinstance(raw_bins, list):
                raise ValueError(f"feature {name} bins must be a list of upper edges")
            self.bins = tuple(map(_number, raw_bins))
            if any(t < lo or t >= hi for t in self.bins) or tuple(sorted(set(self.bins))) != self.bins:
                raise ValueError(f"invalid upper bin edges in feature {name}")
            self.bounds = (lo, hi)

    def read(self, env):
        if self.bounds:
            return self.expression.read(env, self.name, _number)
        value = self.expression.read(env, self.name)
        if value not in self.choices:
            raise CandidateRejected(f"feature:{self.name}")
        return value

    def bin(self, value):
        if self.bounds:
            return bisect_left(self.bins, value)
        return self.choices.index(value)

    def separation(self, a, b):
        if self.bounds:
            return min(1., abs(a-b)/(self.bounds[1]-self.bounds[0]))
        return float(a != b)


class SearchSpace:
    """Build and inspect feasible designs; vectors use the registered parameter order."""

    def __init__(self, param_space: ParamSpace, declaration=None, *, validator=None):
        spec = _fields({} if declaration is None else declaration,
                       ("parameters", "derived", "features", "constraints", "anchors"), "design_space")
        self.param_space = param_space
        self.names = tuple(p.name for p in param_space)
        self._params = {p.name: p for p in param_space}
        if validator is not None and not callable(validator):
            raise ValueError("validator must be callable")
        self._validator = validator
        self._rules = {}
        self._inactive = {}
        dependencies = {name: set() for name in self.names}
        for name, item in _mapping(spec.get("parameters", {}), "parameters").items():
            if name not in self._params:
                raise ValueError(f"unknown parameter {name}")
            param = self._params[name]
            _fields(item, ("active_if", "inactive", "low", "high"), f"parameter {name}")
            if "inactive" in item and "active_if" not in item:
                raise ValueError(f"inactive value for {name} needs active_if")
            if param.kind == "choice" and {"low", "high"} & set(item):
                raise ValueError(f"choice parameter {name} cannot have numeric bounds")
            self._inactive[name] = _checked_param(param, item.get("inactive", param.default))
            rules = {k: _Expression(v) for k, v in item.items() if k != "inactive"}
            self._rules[name] = rules
            for expr in rules.values():
                dependencies[name].update(expr.names)
        self._derived = {}
        for name, source in _mapping(spec.get("derived", {}), "derived").items():
            if name in dependencies or not name.isidentifier():
                raise ValueError(f"invalid or duplicate derived name {name!r}")
            expr = _Expression(source)
            self._derived[name] = expr
            dependencies[name] = expr.names
        symbols = set(dependencies)
        for name, refs in dependencies.items():
            if refs - symbols:
                raise ValueError(f"unknown names in {name}: {sorted(refs-symbols)}")
        try:
            self._order = tuple(TopologicalSorter(dependencies).static_order())
        except CycleError as exc:
            raise ValueError(f"cyclic design-space dependencies: {exc.args[-1]}") from exc
        self._constraints = {}
        for name, source in _mapping(spec.get("constraints", {}), "constraints").items():
            expr = _Expression(source)
            if expr.names - symbols:
                raise ValueError(f"unknown names in constraint {name}")
            self._constraints[name] = expr
        features = _mapping(spec.get("features", {}), "features")
        if not features:
            features = {p.name: ({"choices": list(p.choices)} if p.kind == "choice"
                                 else {"range": [p.low, p.high]}) for p in param_space}
        self._features = [_Feature(n, item, symbols) for n, item in sorted(features.items())]
        raw_anchors = spec.get("anchors", [])
        if not isinstance(raw_anchors, list):
            raise ValueError("anchors must be a list")
        self.anchors = []
        anchor_keys = set()
        for index, anchor in enumerate(raw_anchors):
            try:
                anchor = _mapping(anchor, "anchor")
                point = self.canonical({**param_space.default(), **anchor})
            except ValueError as exc:
                raise ValueError(f"invalid design anchor {index}: {exc}") from exc
            if _key(point) not in anchor_keys:
                self.anchors.append(point)
                anchor_keys.add(_key(point))

    def _domain(self, param, rules, env):
        name = param.name
        if param.kind == "choice":
            return 0, len(param.choices)-1
        lo, hi = param.low, param.high
        if "low" in rules:
            lo = max(lo, rules["low"].read(env, f"{name}.low", _number))
        if "high" in rules:
            hi = min(hi, rules["high"].read(env, f"{name}.high", _number))
        if hi < lo:
            raise CandidateRejected(f"empty_bounds:{name}")
        return lo, hi

    @staticmethod
    def _numeric_coordinate(param, value, lo, hi, unit):
        """Map the sampling grid without rounding previously accepted physical inputs."""
        step = getattr(param, "plan_step", None)
        origin = param.low if step is not None else 0
        strict_grid = step is not None or param.kind == "int"
        if step is None:
            step = 1 if param.kind == "int" else param.integer_step
        tolerance = step * 1e-8 if step > 0 else 0
        if strict_grid or (unit and step > 0):
            first = math.ceil((lo-origin)/step - 1e-10)
            last = math.floor((hi-origin)/step + 1e-10)
            # Keep decimal steps stable while respecting the physical bounds.
            def grid_value(index):
                return round(origin+index*step, 12)
            if grid_value(first) < lo and not math.isclose(grid_value(first), lo, rel_tol=0, abs_tol=tolerance):
                first += 1
            if grid_value(last) > hi and not math.isclose(grid_value(last), hi, rel_tol=0, abs_tol=tolerance):
                last -= 1
            if first > last:
                raise CandidateRejected(f"empty_grid:{param.name}")
        if strict_grid:
            if unit:
                index = min(last, first+math.floor(value*(last-first+1)))
                value = grid_value(index)
            value = _number(value)
            if value < lo and math.isclose(value, lo, rel_tol=0, abs_tol=tolerance):
                value = lo
            elif value > hi and math.isclose(value, hi, rel_tol=0, abs_tol=tolerance):
                value = hi
            index = round((_number(value)-origin)/step)
            if not first <= index <= last or not math.isclose(value, grid_value(index),
                                                              rel_tol=0, abs_tol=tolerance):
                raise CandidateRejected(f"grid:{param.name}")
            coord = (index-first+0.5)/(last-first+1)
        else:
            # A registered float step controls proposal generation only.
            # Its unit coordinate remains physical and continuous so that an
            # off-grid measured design can be encoded without changing identity.
            if unit:
                value = lo if value == 0 else hi if value == 1 else lo+(hi-lo)*value
                if step > 0:
                    nearest = min(last, max(first, round((value-origin)/step)))
                    value = grid_value(nearest)
            value = _number(value)
            if value < lo and math.isclose(value, lo, rel_tol=0, abs_tol=tolerance):
                value = lo
            elif value > hi and math.isclose(value, hi, rel_tol=0, abs_tol=tolerance):
                value = hi
            if not lo <= value <= hi:
                raise CandidateRejected(f"bounds:{param.name}")
            coord = (value-lo)/(hi-lo) if hi != lo else 0.5
        value = _checked_param(param, value)
        return (0.0 if param.kind == "float" and value == 0 else value), coord

    def _resolve(self, values, *, unit=False):
        if not isinstance(values, dict) or set(values)-set(self.names):
            raise CandidateRejected("unknown_or_invalid_parameters")
        env, coords = {}, {}
        for name in self._order:
            if name in self._derived:
                env[name] = self._derived[name].read(env, name)
                continue
            param = self._params[name]
            rules = self._rules.get(name, {})
            if "active_if" in rules and not rules["active_if"].read(env, name+".active_if", _boolean):
                env[name], coords[name] = self._inactive[name], 0.5
                continue
            if name not in values:
                raise CandidateRejected(f"missing:{name}")
            lo, hi = self._domain(param, rules, env)
            val = values[name]
            try:
                if param.kind == "choice":
                    if unit:
                        val = param.choices[min(len(param.choices)-1, int(val*len(param.choices)))]
                    val = param.choices[param.choices.index(_checked_param(param, val))]
                    coords[name] = (param.choices.index(val)+0.5)/len(param.choices)
                else:
                    val, coords[name] = self._numeric_coordinate(param, val, lo, hi, unit)
            except CandidateRejected:
                raise
            except (ArithmeticError, ValueError, TypeError) as exc:
                raise CandidateRejected(f"value:{name}") from exc
            env[name] = val
        failed = []
        for name, expr in self._constraints.items():
            try:
                if not expr.read(env, name, _boolean):
                    failed.append(f"constraint:{name}")
            except CandidateRejected as exc:
                failed.extend(exc.reasons)
        if failed:
            raise CandidateRejected(*failed)
        point = {name: env[name] for name in self.names}
        if self._validator is not None:
            try:
                self._validator(point.copy())
            except CandidateRejected:
                raise
            except ValueError as exc:
                raise CandidateRejected(f"model:{exc}") from exc
        descriptors = {f.name: f.read(env) for f in self._features}
        return point, descriptors, [coords[n] for n in self.names], {n: env[n] for n in self._derived}

    def canonical(self, params):
        """Return builder inputs after checking bounds, named rules and descriptors."""
        return self._resolve(params)[0]

    def sample(self, unit_vector):
        vector = [_number(v) for v in unit_vector]
        if len(vector) != len(self.names) or any(not 0 <= v <= 1 for v in vector):
            raise ValueError("unit vector length or coordinate outside valid range")
        return self._resolve(dict(zip(self.names, vector)), unit=True)[0]

    def to_unit(self, params):
        """Physical coordinates. Decoding an off-grid historical float snaps it to the sampling grid."""
        return self._resolve(params)[2]

    def features(self, params):
        return self._resolve(params)[1]

    def derived(self, params):
        """Quantities computed from a feasible design (never passed as independent inputs)."""
        return self._resolve(params)[3]

    def exhausted(self, points, max_combinations=4096):
        """Prove that measured designs cover a small, explicitly finite space."""
        if type(max_combinations) is not int or max_combinations < 1:
            raise ValueError("max_combinations must be a positive integer")
        domains = []
        combinations = 1
        for param in self.param_space:
            if param.kind == "choice":
                values = param.choices
            elif param.kind == "int" and getattr(param, "plan_step", None) is None:
                values = range(math.ceil(param.low), math.floor(param.high) + 1)
            elif getattr(param, "plan_step", None) is not None:
                step = param.plan_step
                count = math.floor((param.high-param.low)/step + 1e-10) + 1
                if combinations * count > max_combinations:
                    return False
                values = [round(param.low + index*step, 12) for index in range(count)]
            else:
                return False
            combinations *= len(values)
            if combinations > max_combinations:
                return False
            domains.append(values)

        occupied = set()
        for point in points:
            try:
                occupied.add(_key(self.canonical(point)))
            except (TypeError, ValueError):
                continue
        feasible = False
        for values in product(*domains):
            try:
                point = self.canonical(dict(zip(self.names, values)))
            except CandidateRejected:
                continue
            feasible = True
            if _key(point) not in occupied:
                return False
        return feasible

    def distance(self, a, b):
        return self.feature_distance(self.features(a), self.features(b))

    def feature_distance(self, a, b):
        """Root-mean-square of range-scaled numeric and equality-based choice distances."""
        return math.sqrt(sum(f.separation(a[f.name], b[f.name])**2 for f in self._features)
                         / len(self._features))

    def stratum(self, params):
        return self.feature_stratum(self.features(params))

    def feature_stratum(self, descriptors):
        return tuple(f.bin(descriptors[f.name]) for f in self._features if f.bins or f.choices)

    def audit(self, points):
        """Return unique feasible inputs and a JSON report accounting for every proposal."""
        unique, rows, reasons, seen = [], [], Counter(), set()
        duplicates = rejected = total = 0
        for raw in points:
            total += 1
            try:
                point, descriptors, _, _ = self._resolve(raw)
            except CandidateRejected as exc:
                rejected += 1
                reasons.update(exc.reasons)
                continue
            key = _key(point)
            if key in seen:
                duplicates += 1
                continue
            seen.add(key)
            unique.append(point)
            rows.append(descriptors)
        summary = {}
        for f in self._features:
            vals = [row[f.name] for row in rows]
            bins = sorted({f.bin(value) for value in vals})
            item = {"constant": bool(vals) and all(v == vals[0] for v in vals), "bins_occupied": bins}
            if f.bounds:
                lo, hi = f.bounds
                item.update(min=min(vals, default=None), max=max(vals, default=None),
                            missing_boundaries=[name for name, edge in (("low", lo), ("high", hi))
                                                if not any(math.isclose(v, edge, rel_tol=1e-10, abs_tol=1e-10)
                                                           for v in vals)],
                            outside_range=sum(not lo <= v <= hi for v in vals))
            else:
                item.update(observed=[f.choices[i] for i in bins],
                            missing_choices=[v for v in f.choices if v not in vals])
            summary[f.name] = item
        strata = Counter(self.feature_stratum(row) for row in rows)
        return unique, {
            "source": "declared_pre_solve_features", "total": total, "valid": total-rejected,
            "unique": len(unique), "rejected": rejected, "duplicates": duplicates,
            "rejection_reasons": dict(sorted(reasons.items())), "features": summary,
            "strata": [{"bin": list(k), "count": n} for k, n in sorted(strata.items())],
            "missing_anchors": [p for p in self.anchors if _key(p) not in seen],
        }
