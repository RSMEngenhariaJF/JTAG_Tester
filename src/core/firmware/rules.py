"""Regras (invariantes) entre variáveis do firmware, avaliadas com segurança.

Sintaxe de Python restrita a contas e comparações: ``+ - * / // % & | ^ << >>``,
``== != < <= > >=``, ``and or not``, ``in (1, 2)``, ``abs() min() max()``.
Os nomes são expressões do firmware (``g_ticks``, ``g_sensor.raw[2]``,
``g_sensor.cal.ganho``). Nada mais é executado.

Exemplo: ``g_chamadas + 1000 * g_ticks - g_corrida < 1000; g_modo in (1, 2)``
"""

from __future__ import annotations

import ast
from dataclasses import dataclass
from typing import Any

_FUNCS = {"abs": abs, "min": min, "max": max}
_ALLOWED = (ast.Expression, ast.BoolOp, ast.BinOp, ast.UnaryOp, ast.Compare, ast.Name,
            ast.Load, ast.Constant, ast.Call, ast.Tuple, ast.List, ast.And, ast.Or, ast.Not,
            ast.USub, ast.UAdd, ast.Invert, ast.Add, ast.Sub, ast.Mult, ast.Div, ast.FloorDiv,
            ast.Mod, ast.BitAnd, ast.BitOr, ast.BitXor, ast.LShift, ast.RShift, ast.Eq,
            ast.NotEq, ast.Lt, ast.LtE, ast.Gt, ast.GtE, ast.In, ast.NotIn)


class RuleError(ValueError):
    pass


@dataclass
class Rule:
    text:  str
    terms: list[str]            # expressões do firmware, na ordem de _v0, _v1…
    code:  Any

    def evaluate(self, values: dict[str, Any]) -> bool:
        env = {f"_v{i}": values[t] for i, t in enumerate(self.terms)}
        return bool(eval(self.code, {"__builtins__": {}, **_FUNCS}, env))


class _Terms(ast.NodeTransformer):
    def __init__(self, src: str) -> None:
        self.src = src
        self.terms: list[str] = []

    def _term(self, node: ast.AST) -> ast.AST:
        text = ast.get_source_segment(self.src, node) or ""
        text = text.replace(" ", "")
        if text not in self.terms:
            self.terms.append(text)
        return ast.copy_location(ast.Name(id=f"_v{self.terms.index(text)}", ctx=ast.Load()), node)

    def visit_Name(self, node: ast.Name) -> ast.AST:
        return node if node.id in _FUNCS else self._term(node)

    def visit_Attribute(self, node: ast.Attribute) -> ast.AST:
        return self._term(node)

    def visit_Subscript(self, node: ast.Subscript) -> ast.AST:
        return self._term(node)

    def visit_Call(self, node: ast.Call) -> ast.AST:
        if not isinstance(node.func, ast.Name) or node.func.id not in _FUNCS or node.keywords:
            raise RuleError("só abs(), min() e max() são permitidas")
        node.args = [self.visit(a) for a in node.args]
        return node


def parse_rules(text: str) -> list[Rule]:
    rules = []
    for part in (s.strip() for s in text.split(";")):
        if not part:
            continue
        try:
            tree = ast.parse(part, mode="eval")
        except SyntaxError as exc:
            raise RuleError(f"regra inválida '{part}': {exc.msg}") from exc
        tr = _Terms(part)
        tree = tr.visit(tree)
        ast.fix_missing_locations(tree)
        for node in ast.walk(tree):
            if not isinstance(node, _ALLOWED):
                raise RuleError(f"regra '{part}': '{type(node).__name__}' não é permitido")
        if not tr.terms:
            raise RuleError(f"regra '{part}' não usa nenhuma variável")
        rules.append(Rule(part, tr.terms, compile(tree, "<regra>", "eval")))
    return rules
