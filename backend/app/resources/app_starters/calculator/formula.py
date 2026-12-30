"""Formulas as people write them, for example: area * price + if(express, 20, 0).

A formula is read by a small parser. It can only calculate with numbers: there is no way to run a program with it.
"""
from __future__ import annotations

import math
import re
from typing import Any, Callable

MAX_LENGTH = 500
_SIGN = re.compile(r"\s*(?:(\d+(?:\.\d+)?|\.\d+)|([^\W\d]\w*)|(<=|>=|<>|!=|==|[-+*/^%(),;<>=]))")


class FormulaError(ValueError):
    pass


def _whole(value: float) -> float:
    return float(math.floor(value + 0.5))


def _round(value: float, places: float = 0) -> float:
    size = 10.0 ** int(max(-9, min(9, places)))
    return math.copysign(_whole(abs(value) * size + 1e-9) / size, value)


FUNCTIONS: dict[str, tuple[int, int, Callable[..., float]]] = {
    "min": (1, 20, min), "max": (1, 20, max), "sum": (1, 20, lambda *values: math.fsum(values)), "abs": (1, 1, abs), "round": (1, 2, _round),
    "floor": (1, 1, lambda value: float(math.floor(value))), "ceil": (1, 1, lambda value: float(math.ceil(value - 1e-9))),
    "sqrt": (1, 1, lambda value: math.sqrt(value)), "if": (3, 3, lambda test, yes, no: yes if test else no),
    "and": (1, 20, lambda *values: float(all(values))), "or": (1, 20, lambda *values: float(any(values))), "not": (1, 1, lambda value: float(not value)),
}


class Formula:
    """A checked formula. ``names`` are the fields it may use."""

    def __init__(self, text: str, names: set[str]) -> None:
        if not text.strip() or len(text) > MAX_LENGTH:
            raise FormulaError(f"A formula has 1 to {MAX_LENGTH} characters.")
        self.words, self.place, self.depth, self.names = [], 0, 0, {name.casefold(): name for name in names}  # type: ignore[var-annotated]
        position = 0
        text = text.replace("×", "*").replace("÷", "/").replace("−", "-").rstrip()
        while position < len(text):
            match = _SIGN.match(text, position)
            if not match:
                raise FormulaError(f"This sign is not understood: {text[position:].strip()[:1]}")
            self.words.append((("number", "name", "sign")[(match.lastindex or 1) - 1], match.group(match.lastindex or 1)))
            position = match.end()
        self.tree = self._compare()
        if self.place < len(self.words):
            raise FormulaError(f"Something is missing before: {self.words[self.place][1]}")

    def _next(self, *signs: str) -> str:
        if self.place < len(self.words) and self.words[self.place][0] == "sign" and self.words[self.place][1] in signs:
            self.place += 1
            return self.words[self.place - 1][1]
        return ""

    def _compare(self) -> Any:
        self.depth += 1
        if self.depth > 40:
            raise FormulaError("The formula has too many brackets inside each other.")
        left = self._add()
        while sign := self._next("<", ">", "<=", ">=", "=", "==", "<>", "!="):
            left = (sign, left, self._add())
        self.depth -= 1
        return left

    def _add(self) -> Any:
        left = self._multiply()
        while sign := self._next("+", "-"):
            left = (sign, left, self._multiply())
        return left

    def _multiply(self) -> Any:
        left = self._sign()
        while sign := self._next("*", "/"):
            left = (sign, left, self._sign())
        return left

    def _sign(self) -> Any:
        minus = False
        while sign := self._next("-", "+"):
            minus ^= sign == "-"
        value = self._power()
        return ("negative", value) if minus else value

    def _power(self) -> Any:
        base = self._value()
        while self._next("%"):
            base = ("/", base, 100.0)
        if self._next("^"):
            self.depth += 1
            if self.depth > 40:
                raise FormulaError("The formula has too many powers inside each other.")
            base = ("^", base, self._sign())
            self.depth -= 1
        return base

    def _value(self) -> Any:
        if self._next("("):
            value = self._compare()
            if not self._next(")"):
                raise FormulaError("A closing bracket is missing.")
            return value
        if self.place >= len(self.words):
            raise FormulaError("The formula ends too early.")
        kind, word = self.words[self.place]
        self.place += 1
        if kind == "number":
            return float(word)
        if kind == "name":
            if self._next("("):
                if word.casefold() not in FUNCTIONS:
                    raise FormulaError(f"There is no function {word}. Known: {', '.join(FUNCTIONS)}.")
                values = [self._compare()]
                while self._next(",", ";"):
                    values.append(self._compare())
                if not self._next(")"):
                    raise FormulaError("A closing bracket is missing.")
                least, most, _function = FUNCTIONS[word.casefold()]
                if not least <= len(values) <= most:
                    raise FormulaError(f"{word} has the wrong number of values.")
                return ("call", word.casefold(), values)
            if word.casefold() not in self.names:
                raise FormulaError(f"There is no field {word}.")
            return ("field", self.names[word.casefold()])
        raise FormulaError(f"A number or a field is missing before: {word}")

    def value(self, fields: dict[str, float]) -> float | None:
        """The result, or None when it cannot be calculated, for example after a division by zero."""
        try:
            found = self._work(self.tree, fields)
            return found if math.isfinite(found) else None
        except (ArithmeticError, ValueError):
            return None

    def _work(self, tree: Any, fields: dict[str, float]) -> float:
        if isinstance(tree, float):
            return tree
        kind = tree[0]
        if kind == "field":
            return float(fields.get(tree[1], 0.0))
        if kind == "negative":
            return -self._work(tree[1], fields)
        if kind == "call":
            if tree[1] == "if":
                return self._work(tree[2][1] if self._work(tree[2][0], fields) else tree[2][2], fields)
            return float(FUNCTIONS[tree[1]][2](*[self._work(item, fields) for item in tree[2]]))
        left, right = self._work(tree[1], fields), self._work(tree[2], fields)
        if kind == "^":
            found = left ** right
            if isinstance(found, complex):
                raise ValueError("no real number")
            return found
        return float({"+": lambda: left + right, "-": lambda: left - right, "*": lambda: left * right, "/": lambda: left / right,
                      "<": lambda: left < right, ">": lambda: left > right, "<=": lambda: left <= right, ">=": lambda: left >= right,
                      "=": lambda: math.isclose(left, right), "==": lambda: math.isclose(left, right),
                      "<>": lambda: not math.isclose(left, right), "!=": lambda: not math.isclose(left, right)}[kind]())
