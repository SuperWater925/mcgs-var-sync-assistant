"""Evaluate the small CAniVisible subset used by the offline preview."""

from decimal import Decimal, InvalidOperation
import json
import math
import operator
import re


NUMBER = re.compile(r'[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?')
OPERAND = rf'(?:{NUMBER.pattern}|[^\W\d]\w*)'
CONDITION = re.compile(rf'({OPERAND})(?:\s*(==|!=|<>|<=|>=|=|<|>)\s*({OPERAND}))?')
COMPARE = {
    '=': operator.eq, '==': operator.eq, '<>': operator.ne, '!=': operator.ne,
    '<': operator.lt, '<=': operator.le, '>': operator.gt, '>=': operator.ge,
}


class UnresolvedVisibility(ValueError):
    def __init__(self, reason, variable=None):
        super().__init__(reason)
        self.reason = reason
        self.variable = variable


def unique_values(pairs):
    result = {}
    for name, value in pairs:
        if name in result:
            raise ValueError(f'变量名重复：{name}')
        result[name] = value
    return result


def parse_runtime_values(text):
    try:
        values = json.loads(text, parse_float=Decimal, object_pairs_hook=unique_values)
    except InvalidOperation:
        raise ValueError('数字超出预览器可读取的范围') from None
    if not isinstance(values, dict):
        raise ValueError('指定运行态变量值必须是 JSON 对象')
    return values


def supported_number(number):
    if not number.is_finite():
        return False
    binary = float(number)
    return math.isfinite(binary) and (number.is_zero() or binary != 0)


def operand_value(token, values):
    if NUMBER.fullmatch(token):
        try:
            number = Decimal(token)
        except InvalidOperation:
            raise UnresolvedVisibility('unsupported_number') from None
        if not supported_number(number):
            raise UnresolvedVisibility('unsupported_number')
        return number
    if token not in values:
        raise UnresolvedVisibility('missing_variable', token)
    value = values[token]
    if type(value) in (bool, int):
        value = Decimal(int(value))
    elif type(value) is float:
        value = Decimal(str(value))
    if isinstance(value, Decimal) and supported_number(value):
        return value
    raise UnresolvedVisibility('unsupported_variable_value', token)


def unwrap_outer_parentheses(expression):
    expression = expression.strip()
    if not (expression.startswith('(') and expression.endswith(')')):
        return expression

    opening = []
    matching = {}
    for index, char in enumerate(expression):
        if char == '(':
            opening.append(index)
        elif char == ')':
            if not opening:
                return expression
            matching[opening.pop()] = index
    if opening:
        return expression

    left, right = 0, len(expression)
    while matching.get(left) == right - 1:
        left += 1
        right -= 1
        while left < right and expression[left].isspace():
            left += 1
        while right > left and expression[right - 1].isspace():
            right -= 1
    return expression[left:right]


def expression_truth(expression, values):
    if not isinstance(expression, str):
        raise UnresolvedVisibility('unsupported_expression')
    match = CONDITION.fullmatch(unwrap_outer_parentheses(expression))
    if not match:
        raise UnresolvedVisibility('unsupported_expression')
    left, comparison, right = match.groups()
    first = operand_value(left, values)
    if comparison is None:
        return first != 0
    return COMPARE[comparison](first, operand_value(right, values))


def visibility_result(animations, values):
    rules = [dict(expression=item.get('expression'), mode=item.get('mode'))
             for item in animations if item['class_name'] == 'CAniVisible']
    if not rules:
        return None
    result = dict(rules=rules, result='unresolved')
    if len(rules) != 1:
        return dict(result, reason='multiple_visibility_animations')
    mode = rules[0]['mode']
    if type(mode) is not int or mode not in (0, 1):
        return dict(result, reason='unsupported_visibility_mode')
    try:
        truth = expression_truth(rules[0]['expression'], values)
    except UnresolvedVisibility as error:
        result['reason'] = error.reason
        if error.variable is not None:
            result['variable'] = error.variable
        return result
    return dict(result, result='visible' if truth == (mode == 0) else 'hidden')
