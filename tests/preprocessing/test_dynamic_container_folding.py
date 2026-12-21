from __future__ import annotations

import ast
import sys

from xdis import get_opcode

from pylingual.editable_bytecode import EditableBytecode
from pylingual.masking.model_disasm import create_global_masker, restore_masked_source_text
from pylingual.preprocessor import DynamicExpr, Preprocessor, resolve_container_templates
from pylingual.preprocessor.container_recovery.template import collect_pyc_templates
from pylingual.utils.version import PythonVersion


def _compile_bc(source: str) -> EditableBytecode:
    code = compile(source, "<test>", "exec")
    opc = get_opcode(sys.version_info[:2], False)
    return EditableBytecode(code, opc, sys.version_info[:3])


class _FakeTranslator:
    """Minimal translator double that maps model-view requests to canned masked statements."""

    def __init__(self, responses: dict[str, str], beam_responses: dict[str, list[str]] | None = None):
        self.responses = responses
        self.beam_responses = beam_responses or {}
        self.calls: list[list[str]] = []
        self.beam_calls: list[list[str]] = []

    def __call__(self, args: list[str], check_timeout=None, *, version=None, **_):
        self.calls.append(list(args))
        out = []
        for req in args:
            for needle, reply in self.responses.items():
                if needle in req:
                    out.append(reply)
                    break
            else:
                raise AssertionError(f"Unexpected translator request: {req}")
        return out

    def translate_beam(self, args: list[str], *, num_beams=4, check_timeout=None, version=None, **_):
        self.beam_calls.append(list(args))
        out = []
        for req in args:
            for needle, replies in self.beam_responses.items():
                if needle in req:
                    out.append(list(replies))
                    break
            else:
                out.append([])
        return out


def test_dynamic_dict_folds_fast_path_and_t5_holes_end_to_end():
    source = (
        "def f(self, market, timestamp, status):\n"
        "    return {\n"
        "        'id': status,\n"
        "        'symbol': market['symbol'],\n"
        "        'attr': self.foo.bar,\n"
        "        'empty': None,\n"
        "        'flag': False,\n"
        "        'num': 0,\n"
        "        'quoted': \"it's\",\n"
        "        'dt': self.iso8601(timestamp),\n"
        "    }\n"
    )
    bc = _compile_bc(source)
    fn_before = len(bc.bytecode_lookup["f"].instructions)

    Preprocessor(fold_dynamic=True).preprocess(bc)
    fn_bc = bc.bytecode_lookup["f"]
    assert len(fn_bc.instructions) < fn_before

    templates = collect_pyc_templates(bc)
    assert len(templates) == 1
    assert templates[0].kind == "dict"

    masker = create_global_masker(bc)
    ver = PythonVersion(sys.version_info[:2])
    # Only self.iso8601(timestamp) should go to T5; the other 3 dynamic items hit the fast path.
    m_self = masker.mask("self")
    m_iso = masker.mask("iso8601")
    m_ts = masker.mask("timestamp")
    translator = _FakeTranslator({m_iso: f"return {m_self}.{m_iso}({m_ts})"})

    resolved = resolve_container_templates(bc, masker, translator, ver)
    assert resolved == 1
    assert len(translator.calls) == 1
    assert len(translator.calls[0]) == 1

    tmpl_mask = masker.mask(templates[0])
    # Verify wrapper quotes around container mask are stripped and unfolded source parses cleanly.
    unmasked_plain, unmasked_quoted = restore_masked_source_text(
        [f"return {tmpl_mask}", f"return '{tmpl_mask}'"], masker
    )
    assert unmasked_plain == unmasked_quoted
    assert ast.dump(ast.parse(unmasked_plain)) == ast.dump(
        ast.parse(
            "return {'id': status, 'symbol': market['symbol'], 'attr': self.foo.bar, "
            "'empty': None, 'flag': False, 'num': 0, 'quoted': \"it's\", 'dt': self.iso8601(timestamp)}"
        )
    )


def test_large_map_add_dynamic_dict_with_25_entries_folds():
    pairs = [f"'k{i}': {i}" for i in range(20)] + [f"'v{i}': x{i}" for i in range(5)]
    params = ", ".join(f"x{i}" for i in range(5))
    source = f"def f({params}):\n    return {{{', '.join(pairs)}}}\n"
    bc = _compile_bc(source)

    Preprocessor(fold_dynamic=True).preprocess(bc)
    fn_bc = bc.bytecode_lookup["f"]
    # Collapsed to single LOAD_CONST + RETURN_VALUE (plus optional RESUME).
    opnames = [i.opname for i in fn_bc.instructions if i.opname != "RESUME"]
    assert opnames == ["LOAD_CONST", "RETURN_VALUE"]

    masker = create_global_masker(bc)
    translator = _FakeTranslator({})
    assert resolve_container_templates(bc, masker, translator, PythonVersion(sys.version_info[:2])) == 1
    assert translator.calls == []  # All 5 dynamic variables resolved on deterministic fast path.

    tmpl = collect_pyc_templates(bc)[0]
    rendered = restore_masked_source_text([f"return {masker.mask(tmpl)}"], masker)[0]
    assert ast.dump(ast.parse(rendered)) == ast.dump(ast.parse(f"return {{{', '.join(pairs)}}}"))


def test_nested_list_of_mixed_dicts_and_indirect_call_nesting():
    source = (
        "def f(a, b, c, d, e, g):\n"
        "    return [\n"
        "        {'k1': 1, 'k2': 2, 'k3': 3, 'dyn': a},\n"
        "        {'k1': 4, 'k2': 5, 'k3': 6, 'dyn': b},\n"
        "        {'k1': 7, 'k2': 8, 'k3': 9, 'dyn': g({'p1': c, 'p2': d, 'p3': e, 'p4': 10, 'p5': 11, 'p6': 12})},\n"
        "    ]\n"
    )
    bc = _compile_bc(source)
    Preprocessor(fold_dynamic=True).preprocess(bc)
    masker = create_global_masker(bc)
    templates = collect_pyc_templates(bc)
    assert len(templates) >= 2

    # Innermost dict inside g(...) should be folded into its own ContainerTemplate so g(<mask>) is tiny.
    inner_tmpl = next(t for t in templates if t.kind == "dict" and len(t.entries) == 6)
    m_g = masker.mask("g")
    m_inner = masker.mask(inner_tmpl)
    translator = _FakeTranslator({m_g: f"return {m_g}({m_inner})"})

    resolve_container_templates(bc, masker, translator, PythonVersion(sys.version_info[:2]))
    outer_tmpl = templates[-1]
    assert outer_tmpl.kind == "list"

    rendered = restore_masked_source_text([f"return {masker.mask(outer_tmpl)}"], masker)[0]
    expected = (
        "return ["
        "{'k1': 1, 'k2': 2, 'k3': 3, 'dyn': a}, "
        "{'k1': 4, 'k2': 5, 'k3': 6, 'dyn': b}, "
        "{'k1': 7, 'k2': 8, 'k3': 9, 'dyn': g({'p1': c, 'p2': d, 'p3': e, 'p4': 10, 'p5': 11, 'p6': 12})}"
        "]"
    )
    assert ast.dump(ast.parse(rendered)) == ast.dump(ast.parse(expected))


def test_beam_retry_repairs_invalid_hole_translation():
    source = (
        "def f(a, b, c, d, fn):\n"
        "    return [a, b, c, d, fn(a, b)]\n"
    )
    bc = _compile_bc(source)
    Preprocessor(fold_dynamic=True).preprocess(bc)
    masker = create_global_masker(bc)
    m_fn = masker.mask("fn")
    m_a = masker.mask("a")
    m_b = masker.mask("b")

    translator = _FakeTranslator(
        responses={m_fn: f"return {m_fn}({m_a}, "},
        beam_responses={m_fn: [f"return {m_fn}({m_a},", f"return {m_fn}({m_a}, {m_b})"]},
    )
    resolve_container_templates(bc, masker, translator, PythonVersion(sys.version_info[:2]))
    assert len(translator.beam_calls) == 1

    tmpl = collect_pyc_templates(bc)[0]
    rendered = restore_masked_source_text([f"return {masker.mask(tmpl)}"], masker)[0]
    assert ast.dump(ast.parse(rendered)) == ast.dump(ast.parse("return [a, b, c, d, fn(a, b)]"))


def test_native_large_const_tuple_tagged_only_when_non_structural():
    source = (
        "from os.path import join, exists, dirname, basename, abspath, normpath, realpath\n"
        "def f():\n"
        "    return ('af', 'am', 'ar', 'az', 'bg', 'bn', 'bs', 'ca')\n"
        "def g(a=1, b=2, c=3, d=4, e=5, f=6, g=7):\n"
        "    return a\n"
    )
    bc = _compile_bc(source)
    Preprocessor(fold_dynamic=True).preprocess(bc)
    masker = create_global_masker(bc)

    # Return tuple in f() must be masked atomically as a single <mask_N>.
    f_bc = bc.bytecode_lookup["f"]
    ret_inst = next(i for i in f_bc.instructions if i.opname in ("RETURN_CONST", "LOAD_CONST") and isinstance(i.argval, tuple))
    assert getattr(ret_inst, "preprocessed_container", False) is True
    assert masker.get_model_view(ret_inst).startswith(f"{ret_inst.opname} , <mask_")

    # IMPORT_NAME fromlist tuple and MAKE_FUNCTION defaults tuple must remain unrolled.
    mod_tuples = [i for i in bc.instructions if i.opname == "LOAD_CONST" and isinstance(i.argval, tuple)]
    assert mod_tuples
    for inst in mod_tuples:
        assert getattr(inst, "preprocessed_container", False) is False
        assert masker.get_model_view(inst).startswith("LOAD_CONST , (")


def test_structural_and_unsafe_dynamic_containers_are_not_folded():
    # 1. Unpack target should not be folded.
    bc_unpack = _compile_bc("def f(a, b, c, d, e, g):\n    u, v, w, x, y, z = [a, b, c, d, e, g]\n")
    Preprocessor(fold_dynamic=True).preprocess(bc_unpack)
    assert collect_pyc_templates(bc_unpack) == []

    # 2. Container containing a nested code object (lambda) must not be folded.
    bc_lambda = _compile_bc("def f(a, b, c, d, e):\n    return [a, b, c, d, e, lambda x: x + 1]\n")
    Preprocessor(fold_dynamic=True).preprocess(bc_lambda)
    assert collect_pyc_templates(bc_lambda) == []

    # 3. Small dynamic container below threshold stays unfolded.
    bc_small = _compile_bc("def f(a, b):\n    return {'x': a, 'y': b}\n")
    Preprocessor(fold_dynamic=True).preprocess(bc_small)
    assert collect_pyc_templates(bc_small) == []


def test_parenthesization_of_namedexpr_and_tuple_holes():
    bc = _compile_bc("def f(a, b, c, d, e):\n    return [a, b, c, d, e]\n")
    hole_walrus = DynamicExpr(bc, (), resolved_source="x := 1")
    hole_tuple = DynamicExpr(bc, (), resolved_source="1, 2")
    hole_normal = DynamicExpr(bc, (), resolved_source="foo(1, 2)")
    assert hole_walrus.render_as_item() == "(x := 1)"
    assert hole_tuple.render_as_item() == "(1, 2)"
    assert hole_normal.render_as_item() == "foo(1, 2)"


def test_same_tuple_used_both_structurally_and_as_value_masks_cleanly():
    source = (
        "def f(a, b, c, d, e, g):\n"
        "    t = ('k0', 'k1', 'k2', 'k3', 'k4', 'k5')\n"
        "    m = {'k0': a, 'k1': b, 'k2': c, 'k3': d, 'k4': e, 'k5': g}\n"
        "    return t, m\n"
    )
    bc = _compile_bc(source)
    Preprocessor(fold_dynamic=True).preprocess(bc)
    masker = create_global_masker(bc)
    # Rendering every instruction view must succeed with zero KeyErrors.
    for sub in bc.iter_bytecodes():
        for inst in sub.instructions:
            masker.get_model_view(inst)


def test_preprocessed_static_container_inside_dynamic_hole_is_interned():
    # Regression: a pure-constant container folded in Pass 1 inside a call expression
    # that is then folded into a DynamicExpr in Pass 2 must still be interned atomically.
    source = (
        "def f(fn, a, b, c, d):\n"
        "    return [a, b, c, d, fn([[0, 0], [1, 0]])]\n"
    )
    bc = _compile_bc(source)
    Preprocessor(fold_dynamic=True).preprocess(bc)
    masker = create_global_masker(bc)
    templates = collect_pyc_templates(bc)
    assert len(templates) == 1

    fn_mask = masker.mask("fn")
    nested_mask = masker.mask([[0, 0], [1, 0]])
    translator = _FakeTranslator({fn_mask: f"return {fn_mask}({nested_mask})"})
    resolve_container_templates(bc, masker, translator, PythonVersion(sys.version_info[:2]))

    rendered = restore_masked_source_text([f"return {masker.mask(templates[0])}"], masker)[0]
    assert ast.dump(ast.parse(rendered)) == ast.dump(ast.parse("return [a, b, c, d, fn([[0, 0], [1, 0]])]"))


def test_build_const_key_map_key_tuple_is_not_tagged_atomic():
    # Regression: a dict with >=6 constant keys that cannot fold (e.g. contains short-circuit jumps)
    # must keep its BUILD_CONST_KEY_MAP key tuple unrolled for the model.
    source = (
        "def f(a, b, c, d, e, g, h):\n"
        "    return {'k1': a, 'k2': b, 'k3': c, 'k4': d, 'k5': e and g or 'x', 'k6': h, 'k7': 1, 'k8': 2}\n"
    )
    bc = _compile_bc(source)
    Preprocessor(fold_dynamic=True).preprocess(bc)
    fn_bc = bc.bytecode_lookup["f"]
    for idx, inst in enumerate(fn_bc.instructions):
        if inst.opname == "BUILD_CONST_KEY_MAP" and idx > 0:
            key_tuple = fn_bc.instructions[idx - 1]
            assert getattr(key_tuple, "preprocessed_container", False) is False
