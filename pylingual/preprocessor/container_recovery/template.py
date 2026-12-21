"""Symbolic container templates for folding containers with dynamic items."""
from __future__ import annotations

import ast
import math
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal

from xdis import iscode
from xdis.cross_types import LongTypeForPython3, UnicodeForPython3

from .strategies.set import _OrderedSet

if TYPE_CHECKING:
    from pylingual.editable_bytecode import EditableBytecode, Inst
    from pylingual.masking.global_masker import Masker
    from pylingual.utils.version import PythonVersion

ContainerKind = Literal["dict", "list", "tuple", "set"]

_FORBIDDEN_HOLE_OPNAMES = frozenset(
    {
        "RETURN_VALUE",
        "RETURN_CONST",
        "RETURN_GENERATOR",
        "RAISE_VARARGS",
        "RERAISE",
        "YIELD_VALUE",
        "YIELD_FROM",
        "SEND",
        "END_SEND",
        "FOR_ITER",
        "GET_ANEXT",
        "END_ASYNC_FOR",
        "IMPORT_STAR",
        "POP_EXCEPT",
        "POP_BLOCK",
        "SETUP_LOOP",
        "SETUP_EXCEPT",
        "SETUP_FINALLY",
        "SETUP_WITH",
        "SETUP_ASYNC_WITH",
        "BEFORE_WITH",
        "BEFORE_ASYNC_WITH",
        "WITH_EXCEPT_START",
        "CLEANUP_THROW",
    }
)

_IGNORABLE_OPNAMES = frozenset({"NOP", "CACHE", "PRECALL", "COPY_FREE_VARS"})
_SIMPLE_LOAD_OPNAMES = frozenset(
    {
        "LOAD_FAST",
        "LOAD_FAST_CHECK",
        "LOAD_FAST_BORROW",
        "LOAD_GLOBAL",
        "LOAD_NAME",
        "LOAD_DEREF",
        "LOAD_CLASSDEREF",
    }
)
_CONST_LOAD_OPNAMES = frozenset({"LOAD_CONST", "LOAD_SMALL_INT"})


class _FrozenInst:
    """Immutable view of an Inst captured before bytecode removal."""

    def __init__(
        self,
        inst: Inst,
        offset: int,
        *,
        is_jump: bool,
        is_jump_target: bool,
        target: Any = None,
        jumped_to_from_insts: list[Any] | None = None,
        next_instructions: list[Any] | None = None,
    ):
        self._inst = inst
        self.offset = offset
        self.is_jump = is_jump
        self.is_jump_target = is_jump_target
        self.target = target
        self.jumped_to_from_insts = jumped_to_from_insts if jumped_to_from_insts is not None else []
        self.next_instructions = next_instructions if next_instructions is not None else []
        self.exception_target = False
        self.exception_end = False
        self.exception_start = None

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inst, name)


class _SyntheticReturnInst:
    """Minimal RETURN_VALUE sentinel used as a jump target for short-circuit holes."""

    opname = "RETURN_VALUE"
    optype = None
    has_arg = False
    is_jump = False
    arg = None
    argval = None
    argrepr = ""
    preprocessed_container = False
    exception_target = False
    exception_end = False
    exception_start = None

    def __init__(self, bc: EditableBytecode, offset: int, jumped_from: list[_FrozenInst]):
        self.bytecode = bc
        self.opcode = bc.opcode.opmap.get("RETURN_VALUE", -1)
        self.offset = offset
        self.is_jump_target = bool(jumped_from)
        self.jumped_to_from_insts = jumped_from
        self.next_instructions: list[Any] = []


class DynamicExpr:
    """Captures a non-constant bytecode sub-expression inside a ContainerTemplate."""

    def __init__(
        self,
        bc: EditableBytecode,
        frozen_insts: tuple[_FrozenInst, ...],
        *,
        exit_jump_indices: tuple[int, ...] = (),
        resolved_source: str | None = None,
    ):
        self.bc = bc
        self.frozen_insts = frozen_insts
        self.exit_jump_indices = exit_jump_indices
        self.resolved_source = resolved_source

    @classmethod
    def from_slice(cls, bc: EditableBytecode, insts: list[Inst], exit_inst: Inst | None = None) -> DynamicExpr | None:
        """Validate and snapshot a contiguous instruction slice producing one stack value."""
        if not insts:
            return None

        inst_to_idx = {inst: idx for idx, inst in enumerate(insts)}
        for inst in insts:
            if inst.opname in _FORBIDDEN_HOLE_OPNAMES:
                return None
            if inst.opname in ("LOAD_CONST", "RETURN_CONST") and iscode(getattr(inst.argval, "codeobj", inst.argval)):
                return None
            if getattr(inst, "exception_target", False) or getattr(inst, "exception_end", False) or getattr(inst, "exception_start", None):
                return None

        exit_jump_indices: list[int] = []
        internal_jump_pairs: list[tuple[int, int]] = []

        for idx, inst in enumerate(insts):
            if inst.is_jump:
                target = inst.target
                if target in inst_to_idx:
                    internal_jump_pairs.append((idx, inst_to_idx[target]))
                elif exit_inst is not None and target is exit_inst:
                    exit_jump_indices.append(idx)
                else:
                    return None
            if inst.is_jump_target:
                for src in inst.jumped_to_from_insts:
                    if src not in inst_to_idx:
                        return None

        frozen: list[_FrozenInst] = []
        for inst in insts:
            frozen.append(
                _FrozenInst(
                    inst,
                    inst.offset,
                    is_jump=inst.is_jump,
                    is_jump_target=False,
                )
            )

        for idx in range(len(frozen) - 1):
            frozen[idx].next_instructions = [frozen[idx + 1]]

        for src_idx, dst_idx in internal_jump_pairs:
            frozen[src_idx].target = frozen[dst_idx]
            frozen[dst_idx].is_jump_target = True
            frozen[dst_idx].jumped_to_from_insts.append(frozen[src_idx])

        return cls(bc, tuple(frozen), exit_jump_indices=tuple(exit_jump_indices))

    def __deepcopy__(self, memo: dict) -> DynamicExpr:
        memo[id(self)] = self
        return self

    def model_view_request(self, masker: Masker, separator: str = " <SEP> ") -> str:
        """Render the hole as a synthetic `return <expr>` statement for the translator."""
        last_offset = self.frozen_insts[-1].offset if self.frozen_insts else 0
        ret_offset = last_offset + 2
        exit_sources = [self.frozen_insts[i] for i in self.exit_jump_indices]
        ret_inst = _SyntheticReturnInst(self.bc, ret_offset, exit_sources)

        views: list[str] = []
        exit_set = set(self.exit_jump_indices)
        for idx, inst in enumerate(self.frozen_insts):
            if idx in exit_set:
                orig_target = inst.target
                inst.target = ret_inst
                try:
                    views.append(masker.get_model_view(inst))
                finally:
                    inst.target = orig_target
            else:
                views.append(masker.get_model_view(inst))
        views.append(masker.get_model_view(ret_inst))
        return separator.join(views)

    def render_as_item(self) -> str:
        if self.resolved_source is None:
            raise RuntimeError("DynamicExpr has not been resolved before unfolding")
        return _parenthesize_if_needed(self.resolved_source)


@dataclass(frozen=True)
class DictItem:
    key: Any
    value: Any


@dataclass(frozen=True)
class SeqItem:
    value: Any


ContainerEntry = DictItem | SeqItem


class ContainerTemplate:
    """Folded container literal that may contain static constants, nested templates, and DynamicExpr holes."""

    def __init__(self, kind: ContainerKind, entries: tuple[ContainerEntry, ...]):
        self.kind: ContainerKind = kind
        self.entries: tuple[ContainerEntry, ...] = entries
        self.rendered_source: str | None = None

    def __len__(self) -> int:
        return len(self.entries)

    def __deepcopy__(self, memo: dict) -> ContainerTemplate:
        memo[id(self)] = self
        return self

    def iter_dynamic_exprs(self) -> list[DynamicExpr]:
        """Collect all DynamicExpr holes reachable directly or via nested ContainerTemplates."""
        holes: list[DynamicExpr] = []
        seen_templates: set[int] = set()
        seen_holes: set[int] = set()

        def walk_val(val: Any) -> None:
            if isinstance(val, DynamicExpr):
                if id(val) not in seen_holes:
                    seen_holes.add(id(val))
                    holes.append(val)
                    for inst in val.frozen_insts:
                        if getattr(inst, "preprocessed_container", False) and isinstance(inst.argval, ContainerTemplate):
                            walk_val(inst.argval)
            elif isinstance(val, ContainerTemplate):
                if id(val) in seen_templates:
                    return
                seen_templates.add(id(val))
                for entry in val.entries:
                    if isinstance(entry, DictItem):
                        walk_val(entry.key)
                        walk_val(entry.value)
                    elif isinstance(entry, SeqItem):
                        walk_val(entry.value)

        walk_val(self)
        return holes

    def iter_nested_templates_postorder(self) -> list[ContainerTemplate]:
        """Return all reachable ContainerTemplates with innermost dependencies first."""
        order: list[ContainerTemplate] = []
        visited: set[int] = set()

        def walk(val: Any) -> None:
            if isinstance(val, DynamicExpr):
                for inst in val.frozen_insts:
                    if getattr(inst, "preprocessed_container", False) and isinstance(inst.argval, ContainerTemplate):
                        walk(inst.argval)
            elif isinstance(val, ContainerTemplate):
                if id(val) in visited:
                    return
                visited.add(id(val))
                for entry in val.entries:
                    if isinstance(entry, DictItem):
                        walk(entry.key)
                        walk(entry.value)
                    elif isinstance(entry, SeqItem):
                        walk(entry.value)
                order.append(val)

        walk(self)
        return order

    def render(self) -> str:
        """Render the container template into Python source."""
        if self.rendered_source is not None:
            return self.rendered_source
        if self.kind == "dict":
            parts = [
                f"{format_template_value(entry.key)}: {format_template_value(entry.value)}"
                for entry in self.entries
                if isinstance(entry, DictItem)
            ]
            return "{" + ", ".join(parts) + "}"

        parts = [format_template_value(entry.value) for entry in self.entries if isinstance(entry, SeqItem)]
        if self.kind == "list":
            return "[" + ", ".join(parts) + "]"
        if self.kind == "tuple":
            if not parts:
                return "()"
            if len(parts) == 1:
                return f"({parts[0]},)"
            return "(" + ", ".join(parts) + ")"
        if self.kind == "set":
            if not parts:
                return "set()"
            return "{" + ", ".join(parts) + "}"
        raise ValueError(f"Unknown container kind: {self.kind!r}")


def _parenthesize_if_needed(expr_src: str) -> str:
    stripped = expr_src.strip()
    if not stripped:
        return stripped
    try:
        node = ast.parse(stripped, mode="eval").body
    except SyntaxError:
        try:
            node = ast.parse(f"({stripped})", mode="eval").body
        except SyntaxError:
            return stripped
        if isinstance(node, (ast.Yield, ast.YieldFrom, ast.NamedExpr)):
            return f"({stripped})"
        return stripped
    if isinstance(node, (ast.Yield, ast.YieldFrom, ast.NamedExpr)):
        return f"({stripped})"
    if isinstance(node, ast.Tuple) and not (stripped.startswith("(") and stripped.endswith(")")):
        return f"({stripped})"
    return stripped


def format_template_value(value: Any) -> str:
    """Format any static constant, nested ContainerTemplate, or resolved DynamicExpr inside a container."""
    if isinstance(value, ContainerTemplate):
        return value.render()
    if isinstance(value, DynamicExpr):
        return value.render_as_item()
    if isinstance(value, UnicodeForPython3):
        return repr(value.value.decode("utf-8"))
    if isinstance(value, LongTypeForPython3):
        return repr(value.value)
    if value is ...:
        return "..."
    if isinstance(value, float):
        if math.isinf(value):
            return "(-9e999)" if value < 0 else "9e999"
        return repr(value)
    if isinstance(value, slice):
        args = [format_template_value(value.start), format_template_value(value.stop)]
        if value.step is not None:
            args.append(format_template_value(value.step))
        return f"slice({', '.join(args)})"
    if isinstance(value, _OrderedSet):
        return "{" + ", ".join(format_template_value(x) for x in value._ordered) + "}"
    if type(value) is dict:
        return "{" + ", ".join(f"{format_template_value(k)}: {format_template_value(v)}" for k, v in value.items()) + "}"
    if type(value) is list:
        return "[" + ", ".join(format_template_value(x) for x in value) + "]"
    if type(value) is tuple:
        if not value:
            return "()"
        if len(value) == 1:
            return f"({format_template_value(value[0])},)"
        return "(" + ", ".join(format_template_value(x) for x in value) + ")"
    if type(value) is set:
        if not value:
            return "set()"
        return "{" + ", ".join(format_template_value(x) for x in value) + "}"
    if type(value) is frozenset:
        if not value:
            return "frozenset()"
        return "frozenset({" + ", ".join(format_template_value(x) for x in value) + "})"
    return repr(value)


def _format_const_leaf(inst: _FrozenInst, masker: Masker) -> str | None:
    val = inst.argval
    if val is None or type(val) is bool:
        return repr(val)
    if getattr(inst, "preprocessed_container", False):
        return str(masker.mask(val))
    if isinstance(val, (list, tuple, set, frozenset, dict, slice)) or iscode(getattr(val, "codeobj", val)):
        return None
    if isinstance(val, str):
        masked = masker.mask(inst.bytecode.resolve_namespace(val))
        if isinstance(masked, str) and masked.startswith("<mask_"):
            return repr(masked)
        return repr(val)
    return str(masker.mask(val))


def _format_load_name(inst: _FrozenInst, masker: Masker, version: tuple[int, int]) -> str | None:
    if inst.opname == "LOAD_GLOBAL" and version >= (3, 11) and ((inst.arg or 0) & 1):
        return None
    name = inst.bytecode.resolve_namespace(inst.argval)
    if not isinstance(name, str):
        return None
    return str(masker.mask(name))


def try_fast_masked_expr(expr: DynamicExpr, masker: Masker, version: tuple[int, int]) -> str | None:
    """Deterministically translate trivial variable/attribute/subscript expressions without GPU calls."""
    if expr.exit_jump_indices:
        return None
    insts = [i for i in expr.frozen_insts if i.opname not in _IGNORABLE_OPNAMES]
    if not insts or any(i.is_jump or i.is_jump_target for i in insts):
        return None

    # 1. Single constant load
    if len(insts) == 1 and insts[0].opname in _CONST_LOAD_OPNAMES:
        return _format_const_leaf(insts[0], masker)

    # 2. Variable load + optional LOAD_ATTR chain
    if insts[0].opname in _SIMPLE_LOAD_OPNAMES:
        base = _format_load_name(insts[0], masker, version)
        if base is None:
            return None
        if len(insts) == 1:
            return base

        # Check pure LOAD_ATTR chain (without push-NULL bit on 3.12+)
        if all(
            i.opname == "LOAD_ATTR" and not (version >= (3, 12) and ((i.arg or 0) & 1))
            for i in insts[1:]
        ):
            parts = [base]
            for attr_inst in insts[1:]:
                attr_name = attr_inst.bytecode.resolve_namespace(attr_inst.argval)
                if not isinstance(attr_name, str):
                    return None
                parts.append(str(masker.mask(attr_name)))
            return ".".join(parts)

        # Check (name | attr chain) + simple index + BINARY_SUBSCR (or 3.14+ BINARY_OP '[]')
        is_subscr = insts[-1].opname == "BINARY_SUBSCR" or (insts[-1].opname == "BINARY_OP" and insts[-1].argrepr == "[]")
        if len(insts) >= 3 and is_subscr:
            idx_inst = insts[-2]
            prefix = insts[:-2]
            if all(
                i.opname == "LOAD_ATTR" and not (version >= (3, 12) and ((i.arg or 0) & 1))
                for i in prefix[1:]
            ):
                parts = [base]
                for attr_inst in prefix[1:]:
                    attr_name = attr_inst.bytecode.resolve_namespace(attr_inst.argval)
                    if not isinstance(attr_name, str):
                        return None
                    parts.append(str(masker.mask(attr_name)))
                if idx_inst.opname in _CONST_LOAD_OPNAMES:
                    idx_src = _format_const_leaf(idx_inst, masker)
                elif idx_inst.opname in _SIMPLE_LOAD_OPNAMES:
                    idx_src = _format_load_name(idx_inst, masker, version)
                else:
                    idx_src = None
                if idx_src is not None:
                    return f"{'.'.join(parts)}[{idx_src}]"

    return None


def _strip_return_prefix(text: str) -> str:
    stripped = text.strip()
    if stripped.startswith("return "):
        return stripped[7:].strip()
    if stripped == "return":
        return "None"
    return stripped


def _is_valid_expr(expr_src: str, feature_version: tuple[int, int]) -> bool:
    from pylingual.masking.model_disasm import has_oob_masks

    stripped = expr_src.strip()
    if not stripped or has_oob_masks(stripped):
        return False
    try:
        ast.parse(stripped, mode="eval", feature_version=feature_version)
        return True
    except ValueError:
        try:
            ast.parse(stripped, mode="eval")
            return True
        except SyntaxError:
            return False
    except SyntaxError:
        return False


def collect_pyc_templates(pyc: EditableBytecode) -> list[ContainerTemplate]:
    """Collect all ContainerTemplates across a PYCFile/EditableBytecode in bottom-up dependency order."""
    ordered: list[ContainerTemplate] = []
    seen: set[int] = set()
    for bc in pyc.iter_bytecodes():
        for const in bc.co_consts:
            if isinstance(const, ContainerTemplate):
                for tmpl in const.iter_nested_templates_postorder():
                    if id(tmpl) not in seen:
                        seen.add(id(tmpl))
                        ordered.append(tmpl)
    return ordered


def resolve_container_templates(
    pyc: EditableBytecode,
    masker: Masker,
    translator: Any,
    version: PythonVersion,
    *,
    check_timeout: Any = None,
    beam_width: int = 4,
) -> int:
    """Translate all DynamicExpr holes in folded ContainerTemplates and populate rendered_source bottom-up.

    Returns the number of ContainerTemplates resolved.
    """
    from pylingual.masking.model_disasm import restore_masked_source_text

    templates = collect_pyc_templates(pyc)
    if not templates:
        return 0

    ver_tuple = version.as_tuple() if hasattr(version, "as_tuple") else tuple(version[:2])

    # Collect unique unresolved holes across all templates.
    all_holes: list[DynamicExpr] = []
    seen_holes: set[int] = set()
    for tmpl in templates:
        for hole in tmpl.iter_dynamic_exprs():
            if id(hole) not in seen_holes:
                seen_holes.add(id(hole))
                all_holes.append(hole)

    # Tier 1: deterministic fast path for trivial loads/attrs/subscripts.
    masked_by_hole: dict[int, str] = {}
    t5_holes: list[DynamicExpr] = []
    t5_requests: list[str] = []

    for hole in all_holes:
        if hole.resolved_source is not None:
            continue
        fast = try_fast_masked_expr(hole, masker, ver_tuple)
        if fast is not None:
            masked_by_hole[id(hole)] = fast
        else:
            t5_holes.append(hole)
            t5_requests.append(hole.model_view_request(masker))

    # Tier 2: batched T5 translation for all non-trivial holes at once.
    req_by_hole: dict[int, str] = {}
    if t5_requests:
        raw_translations = translator(t5_requests, check_timeout=check_timeout, version=version)
        for hole, req, translated in zip(t5_holes, t5_requests, raw_translations):
            masked_by_hole[id(hole)] = _strip_return_prefix(translated)
            req_by_hole[id(hole)] = req

    # Unmask and validate bottom-up so inner ContainerTemplates are already rendered
    # before outer DynamicExpr holes referencing them are unmasked.
    for tmpl in templates:
        direct_holes = _direct_holes_of(tmpl)
        if direct_holes:
            hole_masked_list = [masked_by_hole[id(h)] for h in direct_holes if h.resolved_source is None]
            unresolved_holes = [h for h in direct_holes if h.resolved_source is None]
            if unresolved_holes:
                unmasked_list = restore_masked_source_text(hole_masked_list, masker)
                retry_holes: list[DynamicExpr] = []
                retry_reqs: list[str] = []
                for hole, unmasked in zip(unresolved_holes, unmasked_list):
                    if _is_valid_expr(unmasked, ver_tuple):
                        hole.resolved_source = unmasked
                    elif id(hole) in req_by_hole and hasattr(translator, "translate_beam"):
                        retry_holes.append(hole)
                        retry_reqs.append(req_by_hole[id(hole)])
                    else:
                        hole.resolved_source = unmasked

                if retry_reqs:
                    beam_batches = translator.translate_beam(
                        retry_reqs,
                        num_beams=beam_width,
                        check_timeout=check_timeout,
                        version=version,
                    )
                    for hole, cands in zip(retry_holes, beam_batches):
                        chosen = None
                        if cands:
                            cand_exprs = [_strip_return_prefix(c) for c in cands]
                            cand_unmasked = restore_masked_source_text(cand_exprs, masker)
                            for expr_str in cand_unmasked:
                                if _is_valid_expr(expr_str, ver_tuple):
                                    chosen = expr_str
                                    break
                        if chosen is None:
                            # Fall back to the initial unmasked text so rendering never crashes.
                            chosen = restore_masked_source_text([masked_by_hole[id(hole)]], masker)[0]
                        hole.resolved_source = chosen

        tmpl.rendered_source = tmpl.render()

    return len(templates)


def _direct_holes_of(tmpl: ContainerTemplate) -> list[DynamicExpr]:
    holes: list[DynamicExpr] = []
    seen: set[int] = set()
    for entry in tmpl.entries:
        vals = (entry.key, entry.value) if isinstance(entry, DictItem) else (entry.value,)
        for v in vals:
            if isinstance(v, DynamicExpr) and id(v) not in seen:
                seen.add(id(v))
                holes.append(v)
    return holes
