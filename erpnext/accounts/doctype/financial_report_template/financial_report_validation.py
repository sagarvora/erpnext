# Copyright (c) 2025, Frappe Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt

import ast
import json
import math
import re
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any

import frappe
from frappe import _
from frappe.database.operator_map import OPERATOR_MAP
from frappe.utils.safe_exec import WHITELISTED_SAFE_EVAL_GLOBALS

# Math helpers exposed to calculation formulas. Shared with FormulaCalculator in
# financial_report_engine.py so that validation and evaluation never drift apart.
FORMULA_MATH_FUNCTIONS = {
	"abs": abs,
	"round": round,
	"min": min,
	"max": max,
	"sum": sum,
	"sqrt": math.sqrt,
	"pow": math.pow,
	"ceil": math.ceil,
	"floor": math.floor,
}

# frappe.safe_eval injects these into globals, so formulas may legitimately use
# them even though we never define them ourselves. The RestrictedPython hooks
# (_getattr_ etc.) are implementation details and are not user-writable names.
SAFE_EVAL_BUILTIN_NAMES = frozenset(
	name for name in WHITELISTED_SAFE_EVAL_GLOBALS if not name.startswith("_")
)

FORMULA_CALLABLE_NAMES = frozenset(FORMULA_MATH_FUNCTIONS) | SAFE_EVAL_BUILTIN_NAMES

# frappe.safe_eval rejects these outright, but RestrictedPython's compiler does not.
# Kept in sync with _validate_safe_eval_syntax in frappe/utils/safe_exec.py.
SAFE_EVAL_BLOCKED_NODES = (ast.NamedExpr, ast.Lambda)


def get_formula_field_label(data_source: str) -> str:
	# Must mirror the `labels` map in financial_report_template.js (update_formula_label),
	labels = {
		"Account Data": _("Account Filter"),
		"Custom API": _("API Method Path"),
	}
	return labels.get(data_source, _("Calculation Formula"))


@dataclass
class ValidationIssue:
	"""Represents a single validation issue"""

	message: str
	row_idx: int | None = None
	details: dict[str, Any] = None

	def __post_init__(self):
		if self.details is None:
			self.details = {}

	def __str__(self) -> str:
		if self.row_idx:
			return _("Row {0}: {1}", context="Financial Report Template").format(self.row_idx, self.message)
		return self.message


@dataclass
class ValidationResult:
	issues: list[ValidationIssue] = field(default_factory=list)
	warnings: list[ValidationIssue] = field(default_factory=list)

	@property
	def is_valid(self) -> bool:
		return len(self.issues) == 0

	@property
	def has_warnings(self) -> bool:
		return len(self.warnings) > 0

	@property
	def error_count(self) -> int:
		return len(self.issues)

	@property
	def warning_count(self) -> int:
		return len(self.warnings)

	def merge(self, other: "ValidationResult") -> "ValidationResult":
		self.issues.extend(other.issues)
		self.warnings.extend(other.warnings)
		return self

	def add_error(self, issue: ValidationIssue) -> None:
		"""Add a critical error that prevents functionality"""
		self.issues.append(issue)

	def add_warning(self, issue: ValidationIssue) -> None:
		"""Add a warning for recommendatory validation"""
		self.warnings.append(issue)

	def notify_user(self) -> None:
		warnings = "<br><br>".join(str(w) for w in self.warnings if w)
		errors = "<br><br>".join(str(e) for e in self.issues if e)

		if warnings:
			frappe.msgprint(warnings, title=_("Warnings"), indicator="orange")

		if errors:
			frappe.throw(errors, title=_("Errors"))


class TemplateValidator:
	"""Main validator that orchestrates all validations"""

	def __init__(self, template):
		self.template = template
		self.validators = [
			TemplateStructureValidator(),
			DependencyValidator(template),
		]
		self.formula_validator = FormulaValidator(template)

	def validate(self) -> ValidationResult:
		result = ValidationResult([])

		# Run template-level validators
		for validator in self.validators:
			result.merge(validator.validate(self.template))

		# Run row-level validations
		for row in self.template.rows:
			result.merge(self.formula_validator.validate(row))

		return result


class Validator(ABC):
	@abstractmethod
	def validate(self, context: Any) -> ValidationResult:
		pass


class TemplateStructureValidator(Validator):
	def validate(self, template) -> ValidationResult:
		result = ValidationResult()

		result.merge(self._validate_reference_codes(template))
		result.merge(self._validate_required_fields(template))

		return result

	def _validate_reference_codes(self, template) -> ValidationResult:
		result = ValidationResult()
		used_codes = set()

		for row in template.rows:
			if not row.reference_code:
				continue

			ref_code = row.reference_code.strip()

			# Check format
			if not re.match(r"^[A-Za-z][A-Za-z0-9_-]*$", ref_code):
				result.add_error(
					ValidationIssue(
						message=_(
							"Invalid line reference format: '{0}'. Must start with letter and contain only letters, numbers, underscores, and hyphens"
						).format(ref_code),
						row_idx=row.idx,
					)
				)

			# Check uniqueness
			if ref_code in used_codes:
				result.add_error(
					ValidationIssue(
						message=_("Duplicate line reference: '{0}'").format(ref_code),
						row_idx=row.idx,
					)
				)
			used_codes.add(ref_code)

		return result

	def _validate_required_fields(self, template) -> ValidationResult:
		result = ValidationResult()

		for row in template.rows:
			# Balance type required
			if row.data_source == "Account Data" and not row.balance_type:
				result.add_error(
					ValidationIssue(
						message=_("Balance Type is required for Account Data"),
						row_idx=row.idx,
					)
				)

			# Calculation formula required
			if row.data_source in ["Account Data", "Calculated Amount", "Custom API"]:
				if not row.calculation_formula:
					result.add_error(
						ValidationIssue(
							message=_("{0} is required for {1}").format(
								get_formula_field_label(row.data_source), row.data_source
							),
							row_idx=row.idx,
						)
					)

		return result


class DependencyValidator(Validator):
	def __init__(self, template):
		self.template = template
		self.dependencies = self._build_dependency_graph()

	def validate(self, context=None) -> ValidationResult:
		result = ValidationResult()

		result.merge(self._validate_circular_dependencies())
		result.merge(self._validate_missing_dependencies())

		return result

	def _build_dependency_graph(self) -> dict[str, list[str]]:
		graph = {}
		available_codes = {row.reference_code for row in self.template.rows if row.reference_code}

		for row in self.template.rows:
			if row.reference_code and row.data_source == "Calculated Amount" and row.calculation_formula:
				deps = extract_reference_codes_from_formula(row.calculation_formula, list(available_codes))
				if deps:
					graph[row.reference_code] = deps

		return graph

	def _validate_circular_dependencies(self) -> ValidationResult:
		"""
		Efficient cycle detection using DFS (Depth-First Search) with three-color algorithm:
		- WHITE (0): unvisited node
		- GRAY (1): currently being processed (on recursion stack)
		- BLACK (2): fully processed

		Example cycle detection:
		A → B → C → A (cycle detected when A is GRAY and visited again)
		"""
		result = ValidationResult()
		WHITE, GRAY, BLACK = 0, 1, 2
		colors = {node: WHITE for node in self.dependencies}

		def dfs(node, path):
			if node not in colors:
				return  # External dependency

			if colors[node] == GRAY:
				# Found cycle
				cycle_start = path.index(node)
				cycle = [*path[cycle_start:], node]
				result.add_error(
					ValidationIssue(
						message=_("Circular dependency detected: {0}").format(" → ".join(cycle)),
					)
				)
				return

			if colors[node] == BLACK:
				return  # Already processed

			colors[node] = GRAY
			path.append(node)

			for neighbor in self.dependencies.get(node, []):
				dfs(neighbor, path.copy())

			colors[node] = BLACK

		for node in self.dependencies:
			if colors[node] == WHITE:
				dfs(node, [])

		return result

	def _validate_missing_dependencies(self) -> ValidationResult:
		available = {row.reference_code for row in self.template.rows if row.reference_code}
		result = ValidationResult()

		for ref_code, deps in self.dependencies.items():
			undefined = [d for d in deps if d not in available]
			if undefined:
				row_idx = self._get_row_idx(ref_code)
				result.add_error(
					ValidationIssue(
						message=_("Line References undefined in Formula: {0}").format(", ".join(undefined)),
						row_idx=row_idx,
					)
				)

		return result

	def _get_row_idx(self, reference_code: str) -> int | None:
		for row in self.template.rows:
			if row.reference_code == reference_code:
				return row.idx
		return None


class CalculationFormulaValidator(Validator):
	"""Validates calculation formulas used in Calculated Amount rows"""

	def __init__(self, reference_codes: set[str]):
		self.reference_codes = reference_codes

	def validate(self, row) -> ValidationResult:
		"""Validate calculation formula for a single row"""
		result = ValidationResult()

		if row.data_source != "Calculated Amount":
			return result

		if not row.calculation_formula:
			result.add_error(
				ValidationIssue(
					message=_("{0} is required for Calculated Amount").format(
						get_formula_field_label(row.data_source)
					),
					row_idx=row.idx,
				)
			)
			return result

		formula = self._preprocess_formula(row.calculation_formula)
		row.calculation_formula = formula

		# Parse once. A syntax error makes every later check meaningless, so bail out.
		try:
			tree = ast.parse(formula, mode="eval")
		except SyntaxError as e:
			result.add_error(
				ValidationIssue(
					message=_("Formula has invalid syntax: {0}").format(e.msg),
					row_idx=row.idx,
				)
			)
			return result

		# Compile under the same restricted policy frappe.safe_eval applies at runtime,
		# so a formula that would be rejected there is caught while it is being edited.
		compile_error = self._check_restricted_compilation(formula, tree)
		if compile_error:
			result.add_error(
				ValidationIssue(
					message=_("Formula is not allowed: {0}").format(compile_error),
					row_idx=row.idx,
				)
			)
			return result

		# RestrictedPython cannot tell a known reference code from a typo, so check the
		# names ourselves. Anything subtler is left to the engine, which falls back to
		# zero and logs when a formula misbehaves at runtime.
		result.merge(self._validate_formula_structure(tree, row))

		return result

	def _validate_formula_structure(self, tree: ast.Expression, row) -> "ValidationResult":
		"""Check every name in the formula against the known codes and functions.

		Unknown names are reported as warnings; only a self-reference is an error.
		"""
		result = ValidationResult()

		available_codes = set(self.reference_codes)
		called_names = {
			node.func.id
			for node in ast.walk(tree)
			if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
		}

		unknown_functions = set()
		undefined_codes = set()
		referenced_codes = set()

		# Names the formula binds for itself, rather than reads from the context. Every
		# binding form in an expression (walrus, and the loop variables of list, set,
		# dict and generator comprehensions, including nesting and unpacking) parses as
		# a Name in Store context, so checking the context covers them all without
		# tracking individual syntax. Lambda parameters are the one exception, and
		# safe_eval rejects lambda outright.
		bound_names = {
			node.id for node in ast.walk(tree) if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store)
		}

		for node in ast.walk(tree):
			if isinstance(node, ast.Name) and node.id not in bound_names:
				if node.id in called_names:
					if node.id not in FORMULA_CALLABLE_NAMES:
						unknown_functions.add(node.id)
				elif node.id in available_codes:
					referenced_codes.add(node.id)
				elif node.id not in FORMULA_CALLABLE_NAMES:
					undefined_codes.add(node.id)

		# Unknown names are warnings, not errors: safe_eval raises NameError at runtime,
		# which the engine logs and turns into a zero row. Flagging them on save just
		# saves the user a trip through the error log to find a typo.
		if unknown_functions:
			result.add_warning(
				ValidationIssue(
					message=_("Formula uses unknown functions: {0}. Available functions: {1}").format(
						", ".join(sorted(unknown_functions)),
						", ".join(sorted(FORMULA_CALLABLE_NAMES)),
					),
					row_idx=row.idx,
				)
			)

		if undefined_codes:
			result.add_warning(
				ValidationIssue(
					message=_("Formula references undefined codes: {0}").format(
						", ".join(sorted(undefined_codes))
					),
					row_idx=row.idx,
				)
			)

		# This one stays an error. Unlike an unknown name it evaluates cleanly, reading
		# the row's previous value and producing a plausible but wrong number.
		if row.reference_code and row.reference_code in referenced_codes:
			result.add_error(
				ValidationIssue(
					message=_("Formula references itself ('{0}')").format(row.reference_code),
					row_idx=row.idx,
				)
			)

		return result

	def _preprocess_formula(self, formula: str) -> str:
		if not formula or not isinstance(formula, str):
			return ""

		return formula.strip()

	@staticmethod
	def _check_restricted_compilation(formula: str, tree: ast.Expression) -> str | None:
		"""Run the same checks frappe.safe_eval will run at runtime.

		Return a readable reason when the formula is rejected, otherwise None.
		"""
		from RestrictedPython import compile_restricted

		from frappe.utils.safe_exec import FrappeTransformer

		# compile_restricted accepts a couple of constructs safe_eval rejects outright,
		# so check for those first. Mirrors _validate_safe_eval_syntax in frappe.
		if any(isinstance(node, SAFE_EVAL_BLOCKED_NODES) for node in ast.walk(tree)):
			return _("assignment expressions and lambdas are not supported")

		try:
			compile_restricted(formula, filename="<formula>", policy=FrappeTransformer, mode="eval")
			return None
		except SyntaxError as e:
			# compile_restricted raises SyntaxError(tuple_of_messages) for policy
			# violations, so str(e) would render a tuple repr.
			reasons = e.args[0] if e.args else None
			if isinstance(reasons, (list, tuple)):  # noqa: UP038
				return "; ".join(str(r) for r in reasons)
			return str(reasons or e)
		except Exception as e:
			return str(e)


class AccountFilterValidator(Validator):
	"""Validates account filter expressions used in Account Data rows"""

	def __init__(self, account_fields: set | None = None):
		self.account_meta = frappe.get_meta("Account")
		self.account_fields = account_fields or set(self.account_meta._valid_columns)

	def validate(self, row) -> ValidationResult:
		result = ValidationResult()

		if row.data_source != "Account Data":
			return result

		if not row.calculation_formula:
			result.add_error(
				ValidationIssue(
					message=_("{0} is required for Account Data").format(
						get_formula_field_label(row.data_source)
					),
					row_idx=row.idx,
				)
			)
			return result

		try:
			filter_config = json.loads(row.calculation_formula)
			error = self._validate_filter_structure(
				filter_config,
				self.account_fields,
				row.advanced_filtering,
			)

			if error:
				result.add_error(
					ValidationIssue(
						message=_("{0}: {1}").format(get_formula_field_label(row.data_source), error),
						row_idx=row.idx,
					)
				)

		except json.JSONDecodeError as e:
			result.add_error(
				ValidationIssue(
					message=_("{0}: Invalid JSON format: {1}").format(
						get_formula_field_label(row.data_source), str(e)
					),
					row_idx=row.idx,
				)
			)

		return result

	def _validate_filter_structure(
		self,
		filter_config,
		account_fields: set,
		advanced_filtering: bool = False,
	) -> str | None:
		# simple condition: [field, operator, value]
		if isinstance(filter_config, list):
			if len(filter_config) != 3:
				return _("Filter must be [field, operator, value]")

			field, operator, value = filter_config

			if not isinstance(field, str) or not isinstance(operator, str):
				return _("Field and operator must be strings")

			display = (
				field if advanced_filtering else self.account_meta.get_translated_label(field)
			) or field

			if field not in account_fields:
				return _("Field '{0}' is not a valid Account field").format(display)

			if operator.casefold() not in OPERATOR_MAP:
				return _("Invalid operator '{0}'").format(operator)

			if operator in ["in", "not in"] and not isinstance(value, list):
				return _("Operator '{0}' requires a list value").format(operator)

		# logical condition: {"and": [condition1, condition2]}
		elif isinstance(filter_config, dict):
			if len(filter_config) != 1:
				return _("Logical condition must have exactly one operator")

			op = next(iter(filter_config.keys())).lower()
			if op not in ["and", "or"]:
				return _("Logical operators must be 'and' or 'or'")

			conditions = filter_config[next(iter(filter_config.keys()))]
			if not isinstance(conditions, list) or len(conditions) < 1:
				return _("Logical conditions need at least 1 sub-condition")

			# recursive
			for condition in conditions:
				error = self._validate_filter_structure(condition, account_fields, advanced_filtering)
				if error:
					return error
		else:
			return _("Filter must be a list or dict")

		return None


class FormulaValidator(Validator):
	def __init__(self, template):
		self.template = template
		reference_codes = {row.reference_code for row in template.rows if row.reference_code}
		self.calculation_validator = CalculationFormulaValidator(reference_codes)
		self.account_filter_validator = AccountFilterValidator()

	def validate(self, row) -> ValidationResult:
		result = ValidationResult()

		if not row.calculation_formula:
			return result

		if row.data_source == "Calculated Amount":
			return self.calculation_validator.validate(row)

		elif row.data_source == "Account Data":
			return self.account_filter_validator.validate(row)

		elif row.data_source == "Custom API":
			result.merge(self._validate_custom_api(row))

		return result

	def _validate_custom_api(self, row) -> ValidationResult:
		result = ValidationResult()
		api_path = row.calculation_formula

		if "." not in api_path:
			result.add_error(
				ValidationIssue(
					message=_("{0} should be in format: app.module.method").format(
						get_formula_field_label(row.data_source)
					),
					row_idx=row.idx,
				)
			)
			return result

		# Method exists?
		try:
			module_path, method_name = api_path.rsplit(".", 1)
			module = frappe.get_module(module_path)

			if not hasattr(module, method_name):
				result.add_error(
					ValidationIssue(
						message=_(
							"{0}: Method '{1}' not found in module '{2}' (might be environment-specific)"
						).format(get_formula_field_label(row.data_source), method_name, module_path),
						row_idx=row.idx,
					)
				)
		except Exception as e:
			result.add_error(
				ValidationIssue(
					message=_("Could not validate {0}: {1}").format(
						get_formula_field_label(row.data_source), str(e)
					),
					row_idx=row.idx,
				)
			)

		return result


def extract_reference_codes_from_formula(formula: str, available_codes: list[str]) -> list[str]:
	"""Return the reference codes a formula depends on, preserving `available_codes` order."""
	if not formula:
		return []

	available = set(available_codes)

	try:
		tree = ast.parse(formula, mode="eval")
	except SyntaxError:
		# An unparseable formula is reported by CalculationFormulaValidator. Fall back to a
		# word match so dependency ordering still sees the codes it can recognise.
		found = {code for code in available if re.search(r"\b" + re.escape(code) + r"\b", formula)}
	else:
		called_names = {
			node.func.id
			for node in ast.walk(tree)
			if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
		}
		# Skip names the formula binds itself (comprehension loop variables, walrus
		# targets); a code shadowed that way is not a real dependency.
		bound = {
			node.id
			for node in ast.walk(tree)
			if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store)
		}
		found = {
			node.id
			for node in ast.walk(tree)
			if isinstance(node, ast.Name)
			and node.id in available
			and node.id not in called_names
			and node.id not in bound
		}

	return [code for code in available_codes if code in found]
