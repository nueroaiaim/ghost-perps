"""A small, safe Pine-Script-v5 *subset* interpreter for Dry Run.

It is NOT TradingView-complete. It evaluates a useful subset so traders can
overlay their own indicators on the desk and import simple strategies into the
runner, without executing arbitrary code (there is no eval/exec — this is a
hand-written tokeniser + recursive-descent parser over series).

Supported:
  sources   : open high low close hl2 hlc3 ohlc4
  functions : ta.sma ta.ema ta.rsi ta.highest ta.lowest ta.change
              ta.crossover ta.crossunder ta.cross  math.abs math.max math.min nz
  operators : + - * /  > < >= <= == !=  and or not  (parentheses)
  statements: var = expr   |   plot(series, title=.., color=..)
              strategy.entry("id", strategy.long|short, when=cond)
              (or just assign longCondition / shortCondition booleans)
  constants : true false  strategy.long strategy.short  color.<name>
  headers/comments (//, //@version, indicator(...), strategy(...)) are ignored.

Everything is computed as a full series aligned to the candles; na is None.
"""
from __future__ import annotations
from typing import Optional

COLORS = {
    "color.red": "#f26d78", "color.green": "#2fd98f", "color.lime": "#2fd98f",
    "color.blue": "#4aa8ff", "color.orange": "#e3a341", "color.yellow": "#e3b341",
    "color.purple": "#b388f0", "color.white": "#f3f5f7", "color.gray": "#9aa0a8",
    "color.teal": "#2fd0c0", "color.aqua": "#36c7d0", "color.fuchsia": "#e86fd0",
}
DEFAULT_PLOT_COLORS = ["#4aa8ff", "#e3a341", "#b388f0", "#2fd0c0", "#f26d78", "#2fd98f"]


class PineError(Exception):
    pass


# ---------------- tokeniser ----------------
_TWO = {">=", "<=", "==", "!="}
_ONE = set("+-*/><=(),")


def _tokens(line: str) -> list:
    out = []
    i, n = 0, len(line)
    while i < n:
        ch = line[i]
        if ch in " \t":
            i += 1; continue
        if ch == '"' or ch == "'":
            j = i + 1
            while j < n and line[j] != ch:
                j += 1
            out.append(("str", line[i + 1:j])); i = j + 1; continue
        if ch.isdigit() or (ch == "." and i + 1 < n and line[i + 1].isdigit()):
            j = i
            while j < n and (line[j].isdigit() or line[j] == "."):
                j += 1
            out.append(("num", float(line[i:j]))); i = j; continue
        if ch.isalpha() or ch == "_":
            j = i
            while j < n and (line[j].isalnum() or line[j] in "_."):
                j += 1
            out.append(("id", line[i:j])); i = j; continue
        two = line[i:i + 2]
        if two in _TWO:
            out.append(("op", two)); i += 2; continue
        if ch in _ONE:
            out.append(("op", ch)); i += 1; continue
        raise PineError(f"unexpected character {ch!r}")
    return out


# ---------------- parser (recursive descent) ----------------
class _P:
    def __init__(self, toks):
        self.t = toks
        self.i = 0

    def peek(self):
        return self.t[self.i] if self.i < len(self.t) else (None, None)

    def next(self):
        tok = self.peek(); self.i += 1; return tok

    def expect(self, val):
        k, v = self.next()
        if v != val:
            raise PineError(f"expected {val!r}, got {v!r}")

    def parse_expr(self):
        return self._or()

    def _or(self):
        a = self._and()
        while self.peek() == ("id", "or"):
            self.next(); a = ("bin", "or", a, self._and())
        return a

    def _and(self):
        a = self._not()
        while self.peek() == ("id", "and"):
            self.next(); a = ("bin", "and", a, self._not())
        return a

    def _not(self):
        if self.peek() == ("id", "not"):
            self.next(); return ("unary", "not", self._not())
        return self._cmp()

    def _cmp(self):
        a = self._add()
        while self.peek()[0] == "op" and self.peek()[1] in (">", "<", ">=", "<=", "==", "!="):
            op = self.next()[1]; a = ("bin", op, a, self._add())
        return a

    def _add(self):
        a = self._mul()
        while self.peek()[0] == "op" and self.peek()[1] in ("+", "-"):
            op = self.next()[1]; a = ("bin", op, a, self._mul())
        return a

    def _mul(self):
        a = self._unary()
        while self.peek()[0] == "op" and self.peek()[1] in ("*", "/"):
            op = self.next()[1]; a = ("bin", op, a, self._unary())
        return a

    def _unary(self):
        if self.peek() == ("op", "-"):
            self.next(); return ("unary", "-", self._unary())
        return self._primary()

    def _primary(self):
        k, v = self.next()
        if k == "num":
            return ("num", v)
        if k == "str":
            return ("str", v)
        if k == "op" and v == "(":
            e = self.parse_expr(); self.expect(")"); return e
        if k == "id":
            if self.peek() == ("op", "("):
                return self._call(v)
            return ("var", v)
        raise PineError(f"unexpected token {v!r}")

    def _call(self, name):
        self.expect("(")
        pos, named = [], {}
        if self.peek() != ("op", ")"):
            while True:
                # named arg?  IDENT '=' expr   (but not '==')
                if self.peek()[0] == "id" and self.i + 1 < len(self.t) and self.t[self.i + 1] == ("op", "="):
                    key = self.next()[1]; self.next()  # '='
                    named[key] = self.parse_expr()
                else:
                    pos.append(self.parse_expr())
                if self.peek() == ("op", ","):
                    self.next(); continue
                break
        self.expect(")")
        return ("call", name, pos, named)


# ---------------- program ----------------
class Program:
    def __init__(self):
        self.assigns = []      # (name, ast)
        self.plots = []        # (ast, named)
        self.entries = []      # (dir, cond_ast)

    def run(self, candles) -> dict:
        n = len(candles)
        cols = _cols(candles)
        env = dict(cols)
        for name, ast in self.assigns:
            env[name] = _as_series(_eval(ast, env, n), n)
        plots = []
        for idx, (ast, named) in enumerate(self.plots):
            vals = _as_series(_eval(ast, env, n), n)
            title = _lit(named.get("title")) if "title" in named else f"plot {idx + 1}"
            color = _color(named.get("color"), idx)
            plots.append({"title": str(title), "color": color,
                          "values": [None if v is None else round(v, 4) for v in vals]})
        long = [False] * n
        short = [False] * n
        for direction, cond in self.entries:
            series = _as_series(_eval(cond, env, n), n)
            tgt = long if direction == "long" else short
            for i in range(n):
                if series[i]:
                    tgt[i] = True
        for key, tgt in (("longCondition", long), ("shortCondition", short)):
            if key in env:
                s = env[key]
                for i in range(n):
                    if s[i]:
                        tgt[i] = True
        return {"plots": plots, "long": long, "short": short}


def compile_pine(src: str) -> Program:
    prog = Program()
    for raw in (src or "").splitlines():
        line = _strip_comment(raw).strip()
        if not line:
            continue
        low = line.lower()
        if low.startswith("//") or low.startswith("@version") or \
           low.startswith("indicator(") or low.startswith("strategy(") or \
           low.startswith("import "):
            continue
        toks = _tokens(line)
        if not toks:
            continue
        # assignment?  IDENT '=' ...   (= not ==, at top level)
        if len(toks) >= 2 and toks[0][0] == "id" and toks[1] == ("op", "="):
            name = toks[0][1]
            ast = _P(toks[2:]).parse_expr()
            prog.assigns.append((name, ast))
            continue
        # statement expression: plot(...) or strategy.entry(...)
        ast = _P(toks).parse_expr()
        if ast[0] == "call" and ast[1] == "plot":
            prog.plots.append((ast[2][0] if ast[2] else ("num", 0.0), ast[3]))
        elif ast[0] == "call" and ast[1] in ("strategy.entry", "strategy.order"):
            pos, named = ast[2], ast[3]
            direction = "long"
            if len(pos) >= 2 and pos[1][0] == "var":
                direction = "short" if "short" in pos[1][1] else "long"
            cond = named.get("when", ("num", 1.0))
            prog.entries.append((direction, cond))
        elif ast[0] == "call" and ast[1] in ("strategy.close", "strategy.exit", "alert", "bgcolor", "hline", "fill", "plotshape", "plotchar"):
            continue  # recognised but ignored
        else:
            # a bare expression with no effect — ignore quietly
            continue
    return prog


# ---------------- evaluation helpers ----------------
def _strip_comment(line: str) -> str:
    out = []
    q = None
    i = 0
    while i < len(line):
        c = line[i]
        if q:
            out.append(c)
            if c == q:
                q = None
        elif c in "\"'":
            q = c; out.append(c)
        elif c == "/" and i + 1 < len(line) and line[i + 1] == "/":
            break
        else:
            out.append(c)
        i += 1
    return "".join(out)


def _cols(candles) -> dict:
    def col(key):
        return [_get(c, key) for c in candles]
    o, h, l, c = col("o"), col("h"), col("l"), col("c")
    n = len(candles)
    return {
        "open": o, "high": h, "low": l, "close": c,
        "hl2": [(h[i] + l[i]) / 2 for i in range(n)],
        "hlc3": [(h[i] + l[i] + c[i]) / 3 for i in range(n)],
        "ohlc4": [(o[i] + h[i] + l[i] + c[i]) / 4 for i in range(n)],
        "volume": [0.0] * n,
    }


def _get(c, key):
    if isinstance(c, dict):
        return float(c[key])
    return float(getattr(c, key))


def _as_series(v, n):
    if isinstance(v, list):
        return v
    return [v] * n


def _lit(ast):
    if ast is None:
        return None
    if ast[0] in ("str", "num"):
        return ast[1]
    return None


def _color(ast, idx):
    if ast is None:
        return DEFAULT_PLOT_COLORS[idx % len(DEFAULT_PLOT_COLORS)]
    if ast[0] == "str":
        return ast[1]
    if ast[0] == "var":
        return COLORS.get(ast[1], DEFAULT_PLOT_COLORS[idx % len(DEFAULT_PLOT_COLORS)])
    return DEFAULT_PLOT_COLORS[idx % len(DEFAULT_PLOT_COLORS)]


CONSTS = {"true": 1.0, "false": 0.0, "na": None,
          "strategy.long": "long", "strategy.short": "short"}


def _eval(ast, env, n):
    k = ast[0]
    if k == "num":
        return ast[1]
    if k == "str":
        return ast[1]
    if k == "var":
        name = ast[1]
        if name in env:
            return env[name]
        if name in CONSTS:
            return CONSTS[name]
        if name in COLORS:
            return name
        raise PineError(f"unknown identifier {name!r}")
    if k == "unary":
        a = _eval(ast[2], env, n)
        if ast[1] == "-":
            return _map1(a, lambda x: -x, n)
        return _map1(a, lambda x: 0.0 if x else 1.0, n)
    if k == "bin":
        return _binop(ast[1], _eval(ast[2], env, n), _eval(ast[3], env, n), n)
    if k == "call":
        return _call(ast[1], ast[2], ast[3], env, n)
    raise PineError("bad node")


def _map1(a, f, n):
    a = _as_series(a, n)
    return [None if x is None else f(x) for x in a]


def _binop(op, a, b, n):
    a, b = _as_series(a, n), _as_series(b, n)
    out = []
    for i in range(n):
        x, y = a[i], b[i]
        if op in ("and", "or"):
            xb, yb = bool(x), bool(y)
            out.append(1.0 if (xb and yb if op == "and" else xb or yb) else 0.0)
            continue
        if x is None or y is None:
            out.append(None); continue
        if op == "+": out.append(x + y)
        elif op == "-": out.append(x - y)
        elif op == "*": out.append(x * y)
        elif op == "/": out.append(x / y if y != 0 else None)
        elif op == ">": out.append(1.0 if x > y else 0.0)
        elif op == "<": out.append(1.0 if x < y else 0.0)
        elif op == ">=": out.append(1.0 if x >= y else 0.0)
        elif op == "<=": out.append(1.0 if x <= y else 0.0)
        elif op == "==": out.append(1.0 if x == y else 0.0)
        elif op == "!=": out.append(1.0 if x != y else 0.0)
        else: raise PineError(f"bad op {op}")
    return out


def _call(name, pos, named, env, n):
    args = [_eval(a, env, n) for a in pos]

    def ser(i):
        return _as_series(args[i], n)

    def ln(i):
        return int(_scalar(args[i]))

    if name == "ta.sma":
        return _sma(ser(0), ln(1))
    if name == "ta.ema":
        return _ema(ser(0), ln(1))
    if name == "ta.rsi":
        return _rsi(ser(0), ln(1))
    if name == "ta.highest":
        return _roll(ser(0), ln(1), max)
    if name == "ta.lowest":
        return _roll(ser(0), ln(1), min)
    if name == "ta.change":
        return _change(ser(0))
    if name in ("ta.crossover", "ta.crossunder", "ta.cross"):
        return _cross(ser(0), ser(1), name)
    if name == "nz":
        return [0.0 if x is None else x for x in ser(0)]
    if name == "math.abs":
        return _map1(ser(0), abs, n)
    if name in ("math.max", "max"):
        return _binop_fn(ser(0), ser(1), max, n)
    if name in ("math.min", "min"):
        return _binop_fn(ser(0), ser(1), min, n)
    raise PineError(f"unsupported function {name}()")


def _scalar(v):
    if isinstance(v, list):
        for x in reversed(v):
            if x is not None:
                return x
        return 0.0
    return v


def _binop_fn(a, b, f, n):
    return [None if (a[i] is None or b[i] is None) else f(a[i], b[i]) for i in range(n)]


def _sma(src, length):
    out, n = [], len(src)
    for i in range(n):
        if i + 1 < length or None in src[i + 1 - length:i + 1]:
            out.append(None)
        else:
            out.append(sum(src[i + 1 - length:i + 1]) / length)
    return out


def _ema(src, length):
    out, n = [None] * len(src), len(src)
    alpha = 2.0 / (length + 1)
    prev = None
    for i in range(n):
        x = src[i]
        if x is None:
            out[i] = prev; continue
        if prev is None:
            if i + 1 >= length and None not in src[i + 1 - length:i + 1]:
                prev = sum(src[i + 1 - length:i + 1]) / length
                out[i] = prev
        else:
            prev = x * alpha + prev * (1 - alpha)
            out[i] = prev
    return out


def _rsi(src, length):
    n = len(src)
    out = [None] * n
    gains, losses = [], []
    avg_g = avg_l = None
    for i in range(n):
        if i == 0 or src[i] is None or src[i - 1] is None:
            gains.append(0.0); losses.append(0.0); continue
        ch = src[i] - src[i - 1]
        gains.append(max(ch, 0.0)); losses.append(max(-ch, 0.0))
        if i == length:
            avg_g = sum(gains[1:length + 1]) / length
            avg_l = sum(losses[1:length + 1]) / length
        elif i > length and avg_g is not None:
            avg_g = (avg_g * (length - 1) + gains[i]) / length
            avg_l = (avg_l * (length - 1) + losses[i]) / length
        if avg_g is not None:
            rs = avg_g / avg_l if avg_l and avg_l != 0 else float("inf")
            out[i] = 100.0 - 100.0 / (1.0 + rs)
    return out


def _roll(src, length, f):
    out, n = [], len(src)
    for i in range(n):
        if i + 1 < length or None in src[i + 1 - length:i + 1]:
            out.append(None)
        else:
            out.append(f(src[i + 1 - length:i + 1]))
    return out


def _change(src):
    return [None if (i == 0 or src[i] is None or src[i - 1] is None) else src[i] - src[i - 1]
            for i in range(len(src))]


def _cross(a, b, which):
    n = len(a)
    out = [False] * n
    for i in range(1, n):
        if None in (a[i], b[i], a[i - 1], b[i - 1]):
            continue
        up = a[i - 1] <= b[i - 1] and a[i] > b[i]
        dn = a[i - 1] >= b[i - 1] and a[i] < b[i]
        out[i] = up if which == "ta.crossover" else dn if which == "ta.crossunder" else (up or dn)
    return [1.0 if x else 0.0 for x in out]
