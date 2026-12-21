from __future__ import annotations

import logging

from xdis.cross_dis import instruction_size, xstack_effect

from pylingual.editable_bytecode import EditableBytecode, Inst
from .container_recovery.recovery import recover
from .container_recovery.segment import Segment
from .container_recovery.stack_analysis import analyze_stack, parse_bytecode_recursive, stripped_precall_effect
from .container_recovery.strategies.set import _OrderedSet
from .container_recovery.template import ContainerTemplate, DictItem, DynamicExpr, SeqItem
from .container_recovery.utils import (
    _get_build_list_size,
    _get_build_map_size,
    _get_build_set_size,
    _get_build_tuple_size,
    _has_list_append_pattern,
)

_CONTAINER_TAGS = {"LIST", "SET", "TUPLE", "DICT"}
_DOUBLE_FAST_LOAD_OPNAMES = frozenset({"LOAD_FAST_LOAD_FAST", "LOAD_FAST_BORROW_LOAD_FAST_BORROW"})
_UNRESOLVED = object()
_STRUCTURAL_TUPLE_CONSUMERS = frozenset(
    {
        "BUILD_CONST_KEY_MAP",
        "CALL_FUNCTION_KW",
        "CALL_FUNCTION_EX",
        "DICT_MERGE",
        "DICT_UPDATE",
        "IMPORT_NAME",
        "KW_NAMES",
        "LIST_EXTEND",
        "MAKE_FUNCTION",
        "MATCH_KEYS",
        "MATCH_SEQUENCE",
        "SET_FUNCTION_ATTRIBUTE",
        "SET_UPDATE",
        "UNPACK_EX",
        "UNPACK_SEQUENCE",
    }
)
_STRUCTURAL_DYNAMIC_CONSUMERS = frozenset(
    {
        "CALL_FUNCTION_EX",
        "DICT_MERGE",
        "IMPORT_NAME",
        "KW_NAMES",
        "MAKE_FUNCTION",
        "MATCH_KEYS",
        "MATCH_MAPPING",
        "MATCH_SEQUENCE",
        "SET_FUNCTION_ATTRIBUTE",
        "UNPACK_EX",
        "UNPACK_SEQUENCE",
    }
)

logger = logging.getLogger(__name__)


def _constants_match(left, right) -> bool:
    if type(left) is not type(right):
        return False
    if isinstance(left, ContainerTemplate):
        return left is right
    if type(left) in (list, tuple):
        return len(left) == len(right) and all(_constants_match(a, b) for a, b in zip(left, right))
    if type(left) is dict:
        return len(left) == len(right) and all(
            _constants_match(a_key, b_key) and _constants_match(a_value, b_value)
            for (a_key, a_value), (b_key, b_value) in zip(left.items(), right.items())
        )
    if type(left) in (set, frozenset):
        return len(left) == len(right) and all(any(_constants_match(a, b) for b in right) for a in left)
    if type(left) is _OrderedSet:
        return len(left._ordered) == len(right._ordered) and all(
            _constants_match(a, b) for a, b in zip(left._ordered, right._ordered)
        )
    if type(left) is slice:
        return (
            _constants_match(left.start, right.start)
            and _constants_match(left.stop, right.stop)
            and _constants_match(left.step, right.step)
        )
    return left is right or left == right


def _make_function_stack_effect(arg, version) -> int:
    return -int(arg or 0).bit_count() - (version < (3, 11))


class Tracer:
    """Trace an object placed on the stack before an instruction sequence."""

    def __init__(self, instructions: list[Inst]):
        self.instructions = instructions

    def trace(self) -> tuple[int, int] | None:
        """Return the consuming instruction index and its zero-based TOS argument."""
        depth = 1
        for index, inst in enumerate(self.instructions):
            effect = xstack_effect(inst.opcode, inst.bytecode.opcode, inst.arg or 0)
            if effect is None and inst.opname == "MAKE_FUNCTION":
                effect = _make_function_stack_effect(inst.arg, inst.bytecode.version)
            elif effect is None:
                effect = inst.bytecode.opcode.oppush[inst.opcode] - inst.bytecode.opcode.oppop[inst.opcode]
            effect += stripped_precall_effect(inst)
            if inst.opname.startswith("BUILD_"):
                push = 1
            elif inst.opname in ("CALL", "CALL_KW", "DICT_MERGE"):
                # CALL/CALL_KW/DICT_MERGE each push a single result; oppush[opcode] is
                # unreliable for these dynamic-push instructions (e.g. oppush[CALL] is
                # 0 on 3.12 and 2 on 3.14 while xstack_effect models it as pushing one
                # return value, and oppush[DICT_MERGE] is 0 on 3.14), so use the same
                # push count xstack_effect's net-effect formula implies.
                push = 1
            elif inst.opname == "UNPACK_SEQUENCE":
                push = inst.arg or 0
            elif inst.opname == "UNPACK_EX":
                arg = inst.arg or 0
                push = (arg & 0xFF) + (arg >> 8) + 1
            else:
                push = inst.bytecode.opcode.oppush[inst.opcode]
            pop = push - effect
            if pop >= depth and inst.opname.startswith("BUILD_") and not inst.opname.startswith(("BUILD_MAP", "BUILD_CONST_KEY_MAP")):
                # The tracked value is merged into a new container pushed at TOS
                # (BUILD_TUPLE/BUILD_LIST/BUILD_SET/...). Keep tracing the merged
                # container so the reported consumer is the instruction that finally
                # consumes it — e.g. for the 3.14 inlined-__annotate__ scaffolding, an
                # annotation BUILD_MAP feeds BUILD_TUPLE then MAKE_FUNCTION, and
                # _preserve_container must see MAKE_FUNCTION/SET_FUNCTION_ATTRIBUTE
                # to protect the annotation from folding.
                # BUILD_MAP is excluded: a dict merged into an outer dict stays an
                # addressable value (e.g. foo(value={...}, **kw)), and folding it is
                # safe/desired — DICT_MERGE remains the consumer that _preserve_container
                # already whitelists.
                depth = 1
                continue
            if push >= 0 and pop >= depth:
                return index, depth - 1
            depth += effect
            if depth <= 0:
                break
        return None


def _preserve_container(consumer: Inst, argnum: int) -> bool:
    if consumer.opname in ("MAKE_FUNCTION", "SET_FUNCTION_ATTRIBUTE"):
        return True
    if consumer.opname == "DICT_MERGE" and argnum in (0, 1):
        return True
    if consumer.opname == "CALL_FUNCTION_EX" and argnum == 0:
        return consumer.arg is None or isinstance(consumer.arg, int) and bool(consumer.arg & 1)
    return False


def _is_list_to_tuple(inst) -> bool:
    """True when the instruction converts the container on the TOS to a tuple."""
    if inst.opname == "LIST_TO_TUPLE":
        return True
    if inst.opname == "CALL_INTRINSIC_1":
        # 3.12+ emits CALL_INTRINSIC_1 (INTRINSIC_LIST_TO_TUPLE) after building a
        # *-arg tuple; argrepr names it and arg==6 is the stable 3.12 value.
        argrepr = getattr(inst, "argrepr", "") or ""
        if argrepr == "INTRINSIC_LIST_TO_TUPLE" or getattr(inst, "arg", None) == 6:
            return True
    return False


def _is_function_scaffolding(following: list[Inst]) -> bool:
    """Whether an unconsumed container sits inside 3.14 function-definition scaffolding.

    The spliced __annotate__ body leaves the Tracer's simulated stack unbalanced, so the
    traced consumer is unreliable there. Detect the scaffolding shape instead: a
    MAKE_FUNCTION/SET_FUNCTION_ATTRIBUTE pair appearing before any barrier instruction
    (STORE_*/RETURN_*/jump target) that would end the definition.
    """
    saw_make_function = False
    for inst in following[:300]:
        if saw_make_function and inst.opname.startswith("SET_FUNCTION_ATTRIBUTE"):
            return True
        if inst.opname == "MAKE_FUNCTION":
            saw_make_function = True
        elif inst.opname.startswith(("STORE_", "RETURN")) or inst.is_jump_target:
            return False
    return False


def _crosses_spliced_annotate(following: list[Inst], consumer_idx: int) -> bool:
    """Whether the trace to the consumer passes a spliced class __annotate__ closure.

    In class bodies the __classdict__ closure load of an inlined __annotate__ is left
    dangling, so the Tracer overshoots the function definition and reports a later
    consumer (e.g. a decorator CALL) instead of SET_FUNCTION_ATTRIBUTE.
    """
    window = following[:consumer_idx]
    return any(inst.opname.startswith("LOAD_FAST") and inst.argval == "__classdict__" for inst in window) and any(
        inst.opname == "SET_FUNCTION_ATTRIBUTE" for inst in window
    )


def _collect_segment_insts(seg: Segment) -> list[Inst]:
    insts: list[Inst] = []
    for child in seg.ordered_children:
        if isinstance(child, Segment):
            insts.extend(_collect_segment_insts(child))
        else:
            insts.append(child[1])
    return insts


def _unwrap_direct_container(seg: Segment) -> Segment | None:
    cur = seg
    while isinstance(cur, Segment):
        if cur.tag in _CONTAINER_TAGS:
            return cur
        non_empty = [c for c in cur.ordered_children if not (isinstance(c, Segment) and c.tag == "UNKNOWN" and not c.ordered_children)]
        if len(non_empty) == 1 and isinstance(non_empty[0], Segment):
            cur = non_empty[0]
            continue
        return None
    return None


def _has_nested_container(seg: Segment) -> bool:
    for child in seg.ordered_children:
        if isinstance(child, Segment):
            if child.tag in _CONTAINER_TAGS or _has_nested_container(child):
                return True
    return False


def _is_safe_outer_span(bc: EditableBytecode, start_idx: int, end_idx: int) -> bool:
    span = bc.instructions[start_idx : end_idx + 1]
    if not span:
        return False
    span_set = set(span)
    first_inst = span[0]
    for inst in span:
        if getattr(inst, "exception_target", False) or getattr(inst, "exception_end", False) or getattr(inst, "exception_start", None):
            return False
        if inst.is_jump and inst.target not in span_set:
            return False
        if inst.is_jump_target and inst is not first_inst:
            if any(src not in span_set for src in inst.jumped_to_from_insts):
                return False
    return True


def _is_foldable_native_const_container(val) -> bool:
    if type(val) not in (tuple, frozenset):
        return False
    for elem in val:
        if elem is ... or isinstance(elem, slice):
            return False
        if hasattr(elem, "codeobj") or type(elem).__name__ in ("Code3", "Code38", "Code311", "code"):
            return False
        if type(elem) in (tuple, frozenset) and not _is_foldable_native_const_container(elem):
            return False
    return True


class Preprocessor:
    """Rewrites container construction bytecode into single LOAD_CONST instructions.

    For each code object, analyzes the stack to identify container construction
    patterns (lists, dicts, sets, tuples, frozensets), recovers their values via
    strategy-based recovery, and replaces the bytecode span with a single
    LOAD_CONST referencing the materialized value in co_consts.

    When ``fold_dynamic`` is enabled, large containers with dynamic elements are
    folded into :class:`ContainerTemplate` objects whose dynamic sub-expressions
    are translated independently and unfolded during unmasking.
    """

    def __init__(
        self,
        *,
        fold_dynamic: bool = False,
        min_dynamic_insts: int = 12,
        min_dynamic_items: int = 5,
        min_const_tuple_items: int = 6,
    ):
        self.fold_dynamic = fold_dynamic
        self.min_dynamic_insts = min_dynamic_insts
        self.min_dynamic_items = min_dynamic_items
        self.min_const_tuple_items = min_const_tuple_items

    def preprocess(self, bc: EditableBytecode) -> None:
        """Process all code objects (top-level + nested)."""
        for code_obj in bc.iter_bytecodes():
            self._process_code_object(code_obj)

    def _process_code_object(self, bc: EditableBytecode) -> None:
        depths = analyze_stack(bc)
        segments = parse_bytecode_recursive(depths)
        for seg in reversed(segments):
            self._process_segment(bc, seg)
        if self.fold_dynamic:
            for _ in range(6):
                depths = analyze_stack(bc)
                segments = parse_bytecode_recursive(depths)
                changed = False
                for seg in reversed(segments):
                    if self._process_dynamic_segment(bc, seg):
                        changed = True
                if not changed:
                    break
            self._tag_large_const_containers(bc)
        bc._bake_jumps()

    def _process_segment(self, bc: EditableBytecode, seg: Segment) -> None:
        if seg.tag in _CONTAINER_TAGS:
            seg.compute_offsets()
            if seg.start_offset is not None and seg.end_offset is not None:
                recovery = recover(seg)
                if recovery.complete:
                    end_index = bc.instructions.index(bc.get_by_offset(seg.end_offset))
                    following = bc.instructions[end_index + 1:]
                    consumption = Tracer(following).trace()
                    crosses_merge = consumption is not None and any(
                        inst.opname.endswith("_MERGE") for inst in following[:consumption[0] + 1]
                    )
                    in_function_scaffolding = consumption is None and _is_function_scaffolding(following)
                    if consumption is not None and _crosses_spliced_annotate(following, consumption[0]):
                        logger.debug("Tracer crossed a spliced __annotate__ closure; skipping container folding")
                        consumption, crosses_merge, in_function_scaffolding = None, False, True
                    if consumption is None:
                        if in_function_scaffolding:
                            logger.debug(
                                "Tracer found no consumer for container in function-definition "
                                "scaffolding (spliced __annotate__ imbalance); skipping folding"
                            )
                        else:
                            # No traced consumer and no function scaffolding nearby: the
                            # container is a free-standing value (previously these folded;
                            # keep folding so the model sees the compact form).
                            self._collapse_segment(bc, seg, recovery.value)
                            return
                    elif crosses_merge:
                        logger.debug(
                            "Tracer does not support tracing consumers through *_MERGE instructions; "
                            "skipping container folding"
                        )
                    elif not _preserve_container(following[consumption[0]], consumption[1]):
                        value = recovery.value
                        fold_through = None
                        if consumption[0] == 0 and _is_list_to_tuple(following[0]):
                            # A list directly followed by a list->tuple conversion is
                            # actually a tuple (e.g. a *-arg target); fold both into a single
                            # tuple constant rather than leaving a dangling LIST_TO_TUPLE.
                            value = tuple(value)
                            fold_through = following[0]
                        self._collapse_segment(bc, seg, value, fold_through)
                        return
                    else:
                        logger.debug("Container consumer is preserved; not folding")
        for child in reversed(seg.ordered_children):
            if isinstance(child, Segment):
                self._process_segment(bc, child)

    def _collapse_segment(self, bc: EditableBytecode, seg: Segment, value, fold_through: Inst | None = None) -> None:
        if len(value) == 0:
            return

        const_index = None
        for i, existing in enumerate(bc.co_consts):
            if _constants_match(value, existing):
                const_index = i
                break
        if const_index is None:
            bc.co_consts.append(value)
            const_index = len(bc.co_consts) - 1

        start_inst = bc.get_by_offset(seg.start_offset)
        end_inst = fold_through if fold_through is not None else bc.get_by_offset(seg.end_offset)
        start_idx = bc.instructions.index(start_inst)
        end_idx = bc.instructions.index(end_inst)

        opcode = bc.opcode.opmap["LOAD_CONST"]
        new_inst = bc.new_instruction(
            "LOAD_CONST",
            opcode,
            "const",
            instruction_size(opcode, bc.opcode),
            const_index,
            value,
            repr(value),
            True,
            -1,
            None,
            False,
            False,
        )
        new_inst.preprocessed_container = True

        bc.remove_instructions(bc.instructions[start_idx : end_idx + 1])
        bc.insert_instruction(start_idx, new_inst)
        new_inst.arg = const_index

    def _can_fold_dynamic_consumer(self, bc: EditableBytecode, end_index: int) -> tuple[bool, Inst | None]:
        following = bc.instructions[end_index + 1 :]
        consumption = Tracer(following).trace()
        crosses_merge = consumption is not None and any(
            inst.opname.endswith("_MERGE") for inst in following[: consumption[0] + 1]
        )
        in_function_scaffolding = consumption is None and _is_function_scaffolding(following)
        if consumption is not None and _crosses_spliced_annotate(following, consumption[0]):
            return False, None
        if consumption is None:
            return (not in_function_scaffolding), None
        if crosses_merge:
            return False, None
        consumer = following[consumption[0]]
        if _preserve_container(consumer, consumption[1]) or consumer.opname in _STRUCTURAL_DYNAMIC_CONSUMERS:
            return False, None
        fold_through = following[0] if consumption[0] == 0 and _is_list_to_tuple(following[0]) else None
        return True, fold_through

    def _fold_indirect_containers(self, bc: EditableBytecode, seg: Segment) -> bool:
        """Fold large containers nested inside non-container dynamic expressions (e.g. calls) first."""
        changed = False
        for child in reversed(seg.ordered_children):
            if not isinstance(child, Segment) or child.tag in ("BUILD", "ADD", "UPDATE", "KEY_TUPLE"):
                continue
            direct = _unwrap_direct_container(child)
            if direct is not None:
                if self._fold_indirect_containers(bc, direct):
                    changed = True
            elif _has_nested_container(child):
                if self._process_dynamic_segment(bc, child):
                    changed = True
        return changed

    def _process_dynamic_segment(self, bc: EditableBytecode, seg: Segment) -> bool:
        if seg.tag not in _CONTAINER_TAGS:
            changed = False
            for child in reversed(seg.ordered_children):
                if isinstance(child, Segment) and self._process_dynamic_segment(bc, child):
                    changed = True
            return changed

        if self._fold_indirect_containers(bc, seg):
            return True

        inst_to_idx = {inst: idx for idx, inst in enumerate(bc.instructions)}
        span = self._segment_index_span(bc, seg, inst_to_idx)
        if span is not None:
            start_idx, end_idx = span
            span_len = end_idx - start_idx + 1
            if _is_safe_outer_span(bc, start_idx, end_idx):
                ok, fold_through = self._can_fold_dynamic_consumer(bc, end_idx)
                if ok:
                    tmpl = self._build_template(bc, seg, inst_to_idx, require_threshold=True, outer_span_len=span_len)
                    if tmpl is not None:
                        if fold_through is not None and tmpl.kind == "list":
                            tmpl = ContainerTemplate("tuple", tmpl.entries)
                        seg.start_offset = bc.instructions[start_idx].offset
                        seg.end_offset = bc.instructions[end_idx].offset
                        self._collapse_segment(bc, seg, tmpl, fold_through)
                        return True

        changed = False
        for child in reversed(seg.ordered_children):
            if isinstance(child, Segment) and self._process_dynamic_segment(bc, child):
                changed = True
        return changed

    def _segment_index_span(self, bc: EditableBytecode, seg: Segment, inst_to_idx: dict[Inst, int]) -> tuple[int, int] | None:
        raw_insts = _collect_segment_insts(seg)
        if not raw_insts:
            return None
        present = [inst_to_idx[i] for i in raw_insts if i in inst_to_idx]
        if len(present) != len(raw_insts):
            return None
        start_idx = min(present)
        end_idx = max(present)
        if end_idx - start_idx + 1 != len(raw_insts):
            return None
        return start_idx, end_idx

    def _resolve_template_child(self, bc: EditableBytecode, child_seg: Segment, inst_to_idx: dict[Inst, int]):
        direct_container = _unwrap_direct_container(child_seg)
        if direct_container is not None:
            rec = recover(direct_container)
            if rec.complete:
                return rec.value
            nested = self._build_template(bc, direct_container, inst_to_idx, require_threshold=False)
            if nested is not None:
                return nested

        rec = recover(child_seg)
        if rec.complete:
            return rec.value

        span = self._segment_index_span(bc, child_seg, inst_to_idx)
        if span is None:
            return _UNRESOLVED
        start_idx, end_idx = span
        slice_insts = bc.instructions[start_idx : end_idx + 1]
        exit_inst = bc.instructions[end_idx + 1] if end_idx + 1 < len(bc.instructions) else None
        hole = DynamicExpr.from_slice(bc, slice_insts, exit_inst=exit_inst)
        return _UNRESOLVED if hole is None else hole

    def _resolve_template_children(self, bc: EditableBytecode, segs: list[Segment], inst_to_idx: dict[Inst, int]) -> list | None:
        resolved = []
        for child_seg in segs:
            raw_insts = _collect_segment_insts(child_seg)
            if (
                len(raw_insts) == 1
                and raw_insts[0].opname in _DOUBLE_FAST_LOAD_OPNAMES
                and isinstance(raw_insts[0].argval, tuple)
                and len(raw_insts[0].argval) == 2
            ):
                first, second = raw_insts[0].argval
                resolved.append(DynamicExpr(bc, (), resolved_source=bc.resolve_namespace(first)))
                resolved.append(DynamicExpr(bc, (), resolved_source=bc.resolve_namespace(second)))
                continue
            val = self._resolve_template_child(bc, child_seg, inst_to_idx)
            if val is _UNRESOLVED:
                return None
            resolved.append(val)
        return resolved

    def _build_template(
        self,
        bc: EditableBytecode,
        seg: Segment,
        inst_to_idx: dict[Inst, int],
        *,
        require_threshold: bool,
        outer_span_len: int = 0,
    ) -> ContainerTemplate | None:
        if seg.tag == "DICT":
            entries = self._extract_dict_entries(bc, seg, inst_to_idx)
            if entries is None or not entries:
                return None
            if require_threshold and outer_span_len < self.min_dynamic_insts and len(entries) < self.min_dynamic_items:
                return None
            return ContainerTemplate("dict", tuple(entries))

        if seg.tag == "LIST":
            size = _get_build_list_size(seg)
            if size is None or size == 0 or _has_list_append_pattern(seg):
                return None
            elems = [c for c in seg.ordered_children if isinstance(c, Segment) and c.tag != "BUILD"]
            if require_threshold and outer_span_len < self.min_dynamic_insts and size < self.min_dynamic_items:
                return None
            vals = self._resolve_template_children(bc, elems, inst_to_idx)
            if vals is None or len(vals) != size:
                return None
            return ContainerTemplate("list", tuple(SeqItem(v) for v in vals))

        if seg.tag == "TUPLE":
            size = _get_build_tuple_size(seg)
            if size is None or size == 0:
                return None
            elems = [c for c in seg.ordered_children if isinstance(c, Segment) and c.tag != "BUILD"]
            if require_threshold and outer_span_len < self.min_dynamic_insts and size < self.min_dynamic_items:
                return None
            vals = self._resolve_template_children(bc, elems, inst_to_idx)
            if vals is None or len(vals) != size:
                return None
            return ContainerTemplate("tuple", tuple(SeqItem(v) for v in vals))

        if seg.tag == "SET":
            size = _get_build_set_size(seg)
            if size is None or size == 0:
                return None
            elems = [c for c in seg.ordered_children if isinstance(c, Segment) and c.tag != "BUILD"]
            if require_threshold and outer_span_len < self.min_dynamic_insts and size < self.min_dynamic_items:
                return None
            vals = self._resolve_template_children(bc, elems, inst_to_idx)
            if vals is None or len(vals) != size:
                return None
            return ContainerTemplate("set", tuple(SeqItem(v) for v in vals))

        return None

    def _extract_dict_entries(self, bc: EditableBytecode, seg: Segment, inst_to_idx: dict[Inst, int]) -> list[DictItem] | None:
        if any(isinstance(c, Segment) and c.tag in ("ADD", "UPDATE") for c in seg.ordered_children):
            entries: list[DictItem] = []
            pending: list[Segment] = []
            for child in seg.ordered_children:
                if not isinstance(child, Segment) or child.tag == "BUILD":
                    continue
                if child.tag == "ADD":
                    if len(pending) != 2:
                        return None
                    key_val = self._resolve_template_child(bc, pending[0], inst_to_idx)
                    val_val = self._resolve_template_child(bc, pending[1], inst_to_idx)
                    if key_val is _UNRESOLVED or val_val is _UNRESOLVED:
                        return None
                    entries.append(DictItem(key_val, val_val))
                    pending = []
                elif child.tag == "UPDATE":
                    if len(pending) != 1:
                        return None
                    sub_seg = pending[0]
                    rec = recover(sub_seg)
                    if rec.complete and isinstance(rec.value, dict):
                        for k, v in rec.value.items():
                            entries.append(DictItem(k, v))
                    else:
                        sub_entries = self._extract_dict_entries(bc, sub_seg, inst_to_idx)
                        if sub_entries is None:
                            return None
                        entries.extend(sub_entries)
                    pending = []
                else:
                    pending.append(child)
            if pending:
                return None
            return entries

        build_inst = None
        for child in reversed(seg.ordered_children):
            if isinstance(child, Segment) and child.tag == "BUILD" and len(child.ordered_children) == 1 and isinstance(child.ordered_children[0], tuple):
                build_inst = child.ordered_children[0][1]
                break
        if build_inst is not None and build_inst.opname == "BUILD_CONST_KEY_MAP":
            key_tuple_seg = None
            values: list[Segment] = []
            for child in seg.ordered_children:
                if isinstance(child, Segment):
                    if child.tag == "KEY_TUPLE":
                        key_tuple_seg = child
                    elif child.tag.startswith("VALUE"):
                        values.append(child)
            if key_tuple_seg is None or not key_tuple_seg.ordered_children or not isinstance(key_tuple_seg.ordered_children[0], tuple):
                return None
            keys = key_tuple_seg.ordered_children[0][1].argval
            if not isinstance(keys, tuple) or len(keys) != (build_inst.arg or 0):
                return None
            vals = self._resolve_template_children(bc, values, inst_to_idx)
            if vals is None or len(vals) != len(keys):
                return None
            return [DictItem(key, val) for key, val in zip(keys, vals)]

        size = _get_build_map_size(seg)
        if size is None or size == 0:
            return None
        keys_values = [c for c in seg.ordered_children if isinstance(c, Segment) and c.tag != "BUILD"]
        vals = self._resolve_template_children(bc, keys_values, inst_to_idx)
        if vals is None or len(vals) != 2 * size:
            return None
        return [DictItem(vals[i], vals[i + 1]) for i in range(0, len(vals), 2)]

    def _tag_large_const_containers(self, bc: EditableBytecode) -> None:
        """Mark large native CPython constant tuples/frozensets atomic when not structurally consumed."""
        for idx, inst in enumerate(bc.instructions):
            if getattr(inst, "preprocessed_container", False):
                continue
            if inst.opname not in ("LOAD_CONST", "RETURN_CONST"):
                continue
            val = inst.argval
            if not _is_foldable_native_const_container(val) or len(val) < self.min_const_tuple_items:
                continue
            if inst.opname == "RETURN_CONST":
                inst.preprocessed_container = True
                continue
            following = bc.instructions[idx + 1 :]
            consumption = Tracer(following).trace()
            if consumption is not None and _crosses_spliced_annotate(following, consumption[0]):
                continue
            if consumption is None:
                if _is_function_scaffolding(following):
                    continue
                inst.preprocessed_container = True
                continue
            if any(f.opname.endswith("_MERGE") for f in following[: consumption[0] + 1]):
                continue
            consumer = following[consumption[0]]
            if _preserve_container(consumer, consumption[1]) or consumer.opname in _STRUCTURAL_TUPLE_CONSUMERS:
                continue
            inst.preprocessed_container = True
