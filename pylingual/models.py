from __future__ import annotations

import functools
import gc
import logging
import re
import threading
from collections import OrderedDict
from pathlib import Path
from typing import TYPE_CHECKING

import redis
import yaml

from pylingual.control_flow_reconstruction.block_grammar import consistent
from pylingual.control_flow_reconstruction.model_view import is_straight_line
from pylingual.control_flow_reconstruction.skeleton import ref
from pylingual.masking.model_disasm import (
    encode_opcodes,
    fix_jump_targets,
    has_oob_masks,
    normalize_masks,
    restore_masks,
)
from pylingual.translation_constraints import StatementLogitsProcessor, TokenizerConstraintIndex
from pylingual.utils.lazy import lazy_import
from pylingual.utils.tracked_list import CFLOW_MODEL_STEP, TRANSLATION_STEP, TrackedDataset, TrackedList
from pylingual.utils.version import PythonVersion

if TYPE_CHECKING:
    import torch

    from pylingual.control_flow_reconstruction.model_view import CflowRequest
    import transformers
else:
    lazy_import("torch")
    lazy_import("transformers")

logger = logging.getLogger(__name__)

_MASK_INDEX_RE = re.compile(r"<mask_(0|[1-9][0-9]*)>", re.ASCII)
_TRANSLATION_FALLBACK = "'''Decompiler error: line too long for translation. Please decompile this statement manually.'''"


def _mask_count(text: str) -> int:
    nums = [int(m) for m in _MASK_INDEX_RE.findall(text)]
    return (max(nums) + 1) if nums else 0


def _has_oob_mask_index(text: str, mask_count: int) -> bool:
    return any(int(m) >= mask_count for m in _MASK_INDEX_RE.findall(text))


def _is_resource_error(exc: BaseException) -> bool:
    if isinstance(exc, (MemoryError, torch.OutOfMemoryError)):
        return True
    if isinstance(exc, RuntimeError):
        msg = str(exc).lower()
        return "out of memory" in msg or "cuda error" in msg or "cublas" in msg or "cudnn" in msg
    return False


# translator with caching
class CacheTranslator:
    """
    Adds cache support and inference-time lexical/mask constraints for statement translation.

    :param model : The loaded translation model
    :param tokenizer : The loaded statement tokenizer
    :param cache_namespace : Base namespace pinning model & tokenizer revisions
    :param maxsize : The maximum amount of cached items
    """

    def __init__(
        self,
        model: transformers.T5ForConditionalGeneration,
        tokenizer: transformers.PreTrainedTokenizerFast,
        *,
        cache_namespace: str,
        redis_cache_server_ip: str = None,
        redis_port: int = 1679,
        device="cpu",
        maxsize=50000,
        use_constraints: bool = True,
        use_version_prefix: bool | None = None,
        max_length: int = 512,
        retry_max_length: int = 1024,
    ):
        self.model = model
        self.tokenizer = tokenizer
        self.device = device
        self.cache = OrderedDict()
        self.maxsize = maxsize
        self.use_constraints = use_constraints
        if use_version_prefix is None:
            use_version_prefix = bool(getattr(getattr(model, "config", None), "pylingual_version_prefix", False))
        self.use_version_prefix = use_version_prefix
        self.max_length = max_length
        self.retry_max_length = max(max_length, retry_max_length)

        roles = ("bos", "eos", "pad", "unk", "mask", "cls", "sep")
        self.decode_excluded_ids = {identifier for role in roles if (identifier := getattr(tokenizer, f"{role}_token_id", None)) is not None}
        bad_words_ids = getattr(getattr(model, "generation_config", None), "bad_words_ids", None) or []
        self.decode_excluded_ids.update(identifier for group in bad_words_ids for identifier in group)
        if not self.decode_excluded_ids:
            self.decode_excluded_ids = {0, 1, 2, 3, 4}
        self.constraint_index = TokenizerConstraintIndex(tokenizer, bad_words_ids=bad_words_ids) if use_constraints else None
        self.model.to(self.device)
        self.model.eval()

        policy_tag = f":c{int(self.use_constraints)}-ml{self.max_length}-{self.retry_max_length}-vp{int(self.use_version_prefix)}"

        # Redis Caching
        self.redis_enabled = redis_cache_server_ip is not None
        if self.redis_enabled:
            self.redis_db = redis.StrictRedis(host=redis_cache_server_ip, port=redis_port, db=0, encoding="utf-8", decode_responses=True)
            self.redis_namespace_prefix = f"{cache_namespace}{policy_tag}:"

    def __getitem__(self, item):
        self.cache.move_to_end(item)
        return self.cache[item]

    def _is_pre312(self, version: PythonVersion | tuple[int, int] | str | None) -> bool:
        if version is None:
            return False
        if isinstance(version, str):
            return tuple(map(int, version.split(".")[:2])) < (3, 12)
        if isinstance(version, tuple):
            return version[:2] < (3, 12)
        return version < (3, 12)

    def _version_str(self, version: PythonVersion | tuple[int, int] | str | None) -> str | None:
        if version is None:
            return None
        if isinstance(version, tuple):
            return f"{version[0]}.{version[1]}"
        parts = str(version).split(".")
        return f"{parts[0]}.{parts[1]}" if len(parts) >= 2 else str(version)

    def _format_encoder_input(self, normalized_bytecode: str, version: PythonVersion | tuple[int, int] | str | None = None) -> str:
        encoded = encode_opcodes(normalized_bytecode)
        if self.use_version_prefix:
            if version is None:
                raise ValueError("version is required when use_version_prefix=True")
            return f"v{self._version_str(version)} <SEP> {encoded}"
        return encoded

    def _cache_key(self, normalized_bytecode: str, version: PythonVersion | tuple[int, int] | str | None = None) -> str:
        if self.use_version_prefix:
            if version is None:
                raise ValueError("version is required when use_version_prefix=True")
            return f"v{self._version_str(version)} <SEP> {normalized_bytecode}"
        if self.use_constraints and self._is_pre312(version):
            return f"py<312:{normalized_bytecode}"
        return normalized_bytecode

    def _decode_sequence(self, token_ids: list[int]) -> str:
        filtered_tokens = [tok for tok in token_ids if tok not in self.decode_excluded_ids]
        return self.tokenizer.decode(filtered_tokens, skip_special_tokens=False, clean_up_tokenization_spaces=False)

    def _generate_batch(
        self,
        batch: list[str],
        *,
        version: PythonVersion | tuple[int, int] | str | None = None,
        max_length: int | None = None,
        num_beams: int = 1,
    ) -> torch.Tensor:
        eff_max_len = max_length if max_length is not None else self.max_length
        encoder_texts = [self._format_encoder_input(text, version) for text in batch]
        encoded = self.tokenizer(encoder_texts, return_tensors="pt", padding=True).to(self.device)

        gen_kwargs: dict = {"max_length": eff_max_len}
        if num_beams > 1:
            gen_kwargs["num_beams"] = num_beams
            gen_kwargs["num_return_sequences"] = num_beams
            gen_kwargs["early_stopping"] = True
        if self.use_constraints and self.constraint_index is not None:
            mask_counts = [_mask_count(text) for text in batch]
            gen_kwargs["logits_processor"] = [
                StatementLogitsProcessor(
                    self.constraint_index,
                    mask_counts,
                    py_lt_312=self._is_pre312(version),
                )
            ]

        with torch.no_grad():
            return self.model.generate(**encoded, **gen_kwargs)

    def translate_beam(
        self,
        args: list[str],
        *,
        num_beams: int = 4,
        max_length: int | None = None,
        version: PythonVersion | tuple[int, int] | str | None = None,
        check_timeout: callable = None,
    ) -> list[list[str]]:
        """Return up to ``num_beams`` deduplicated completed candidate translations per request without mutating caches."""
        if not args:
            return []
        if check_timeout is not None:
            check_timeout()
        normalized_args = [normalize_masks(fix_jump_targets(x)) for x in args]
        norm_texts = [norm for norm, _ in normalized_args]
        eff_max_len = max_length if max_length is not None else self.retry_max_length
        try:
            output = self._generate_batch(norm_texts, version=version, max_length=eff_max_len, num_beams=num_beams)
        except Exception as e:
            if not _is_resource_error(e):
                raise
            if torch.cuda.is_available():
                torch.cuda.empty_cache()
            logger.info(f"Beam translation OOM ({e!r}); skipping beam retry")
            return [[] for _ in args]

        candidates_per_req: list[list[str]] = []
        output_rows = output.tolist()
        rows_per_req = max(1, len(output_rows) // len(args))
        mask_counts = [_mask_count(norm) for norm in norm_texts]
        for idx, (_, order) in enumerate(normalized_args):
            seen: set[str] = set()
            cands: list[str] = []
            for b in range(rows_per_req):
                row_toks = output_rows[idx * rows_per_req + b]
                if not self._is_valid_completed(row_toks, mask_count=mask_counts[idx], version=version):
                    continue
                decoded = self._decode_sequence(row_toks)
                if _has_oob_mask_index(decoded, len(order)):
                    continue
                restored = restore_masks(decoded, order)
                if has_oob_masks(restored):
                    continue
                if restored not in seen:
                    seen.add(restored)
                    cands.append(restored)
            candidates_per_req.append(cands)
        return candidates_per_req

    def _has_natural_eos(self, token_ids: list[int]) -> bool:
        eos_id = self.tokenizer.eos_token_id
        return eos_id is None or eos_id in token_ids[1:]

    def _is_valid_completed(
        self,
        token_ids: list[int],
        *,
        mask_count: int,
        version: PythonVersion | tuple[int, int] | str | None,
    ) -> bool:
        if not self._has_natural_eos(token_ids):
            return False
        if self.use_constraints and self.constraint_index is not None:
            return self.constraint_index.check_token_sequence(
                token_ids[1:],
                py_lt_312=self._is_pre312(version),
                mask_count=mask_count,
            )
        return True

    def _translate_and_decode_with_status(
        self,
        batch: list[str],
        *,
        version: PythonVersion | tuple[int, int] | str | None = None,
        max_length: int | None = None,
    ) -> list[tuple[str, bool]]:
        """Translate a single batch, retrying cap-exhausted rows once at retry_max_length.

        Returns ``(decoded_text, cacheable)`` pairs; outputs that lack natural EOS or fail
        token-level constraint validation (e.g. via liveness fallback) are marked non-cacheable.
        """
        eff_max_len = max_length if max_length is not None else self.max_length
        mask_counts = [_mask_count(text) for text in batch]
        output = self._generate_batch(batch, version=version, max_length=eff_max_len, num_beams=1)
        token_rows = output.tolist()
        decoded_results = [self._decode_sequence(toks) for toks in token_rows]
        cacheable = [
            self._is_valid_completed(toks, mask_count=mc, version=version) and not _has_oob_mask_index(decoded, mc)
            for toks, decoded, mc in zip(token_rows, decoded_results, mask_counts)
        ]

        # Retry only rows that exhausted max_length without natural EOS (never force-closing mid-expression)
        eos_id = self.tokenizer.eos_token_id
        if eos_id is not None and eff_max_len < self.retry_max_length:
            exhausted = [idx for idx, toks in enumerate(token_rows) if len(toks) >= eff_max_len and eos_id not in toks[1:]]
            if exhausted:
                retry_batch = [batch[idx] for idx in exhausted]
                retry_output = self._generate_batch(retry_batch, version=version, max_length=self.retry_max_length, num_beams=1)
                for idx, retry_toks in zip(exhausted, retry_output.tolist()):
                    decoded = self._decode_sequence(retry_toks)
                    decoded_results[idx] = decoded
                    mc = mask_counts[idx]
                    cacheable[idx] = self._is_valid_completed(
                        retry_toks, mask_count=mc, version=version
                    ) and not _has_oob_mask_index(decoded, mc)

        return list(zip(decoded_results, cacheable))

    def _translate_and_decode(
        self,
        batch: list[str],
        *,
        version: PythonVersion | tuple[int, int] | str | None = None,
        max_length: int | None = None,
    ) -> list[str]:
        """Translate a single batch and return decoded strings."""
        return [text for text, _ in self._translate_and_decode_with_status(batch, version=version, max_length=max_length)]

    def _translate_with_backoff(
        self,
        translation_requests: TrackedDataset | list[str],
        batch_size: int = 32,
        *,
        version: PythonVersion | tuple[int, int] | str | None = None,
    ) -> list[tuple[str, bool]]:
        """Translate in batches, backing off only on resource/OOM errors. Returns ``(text, cacheable)`` pairs."""
        translation_results: list[tuple[str, bool]] = []
        for i in range(0, len(translation_requests), batch_size):
            batch = translation_requests[i : i + batch_size]
            try:
                translation_results.extend(self._translate_and_decode_with_status(batch, version=version))
                continue
            except Exception as e:
                if not _is_resource_error(e):
                    raise
                error = repr(e)
            # handled outside the except block so tensors can be freed
            if torch.cuda.is_available():
                torch.cuda.empty_cache()
            if batch_size == 1:
                logger.info(f"Could not translate statement ({error})")
                translation_results.append((_TRANSLATION_FALLBACK, False))
            else:
                logger.info(f"Lowering translation batch size to {batch_size // 2} ({error})")
                translation_results.extend(self._translate_with_backoff(batch, batch_size=batch_size // 2, version=version))
        return translation_results

    def __call__(self, args: list, check_timeout: callable = None, *, version: PythonVersion | tuple[int, int] | str | None = None, **_):
        normalized_args = [normalize_masks(fix_jump_targets(x)) for x in args]
        keyed_args = [(self._cache_key(norm, version), norm, order) for norm, order in normalized_args]

        if self.redis_enabled:
            to_fetch_from_redis = list({key for key, _, _ in keyed_args if key not in self.cache})
            redis_results = {key: self.redis_db.get(f"{self.redis_namespace_prefix}{key}") for key in to_fetch_from_redis}
            for translation_key, translation_result in redis_results.items():
                if translation_result:
                    self.cache[translation_key] = translation_result

        # Deduplicate missing entries by cache key, preserving normalized bytecode for model input
        missing_by_key: dict[str, str] = {}
        for key, norm, _ in keyed_args:
            if key not in self.cache and key not in missing_by_key:
                missing_by_key[key] = norm

        ordered_missing = sorted(missing_by_key.items(), key=lambda kv: len(kv[1]))
        new_keys = [k for k, _ in ordered_missing]
        new = TrackedDataset(
            TRANSLATION_STEP,
            [norm for _, norm in ordered_missing],
            check_timeout=check_timeout,
        )

        uncached_fallbacks: dict[str, str] = {}
        for key, (result, cacheable) in zip(new_keys, self._translate_with_backoff(new, version=version)):
            if cacheable:
                self.cache[key] = result
                if self.redis_enabled:
                    self.redis_db.set(f"{self.redis_namespace_prefix}{key}", result)
            else:
                uncached_fallbacks[key] = result

        results = [
            restore_masks(self[key] if key in self.cache else uncached_fallbacks[key], order)
            for key, _, order in keyed_args
        ]
        while len(self.cache) > self.maxsize:
            self.cache.popitem(last=False)
        return results


class OpcodeSegmenter:
    """Keep the trained instruction confidences used by segmentation correction."""

    def __init__(self, model, tokenizer, device):
        self.model = model.to(device).eval()
        self.tokenizer = tokenizer
        self.device = device

    def __call__(self, requests, batch_size=8, **_):
        if isinstance(requests, str):
            return self([requests], batch_size=batch_size)[0]
        if type(batch_size) is not int or batch_size < 1:
            raise ValueError("Positive segmentation batch size required")
        results = []
        with torch.no_grad():
            for start in range(0, len(requests), batch_size):
                texts = [requests[i] for i in range(start, min(start + batch_size, len(requests)))]
                encoded = self.tokenizer(texts, padding=True, return_tensors="pt", return_offsets_mapping=True)
                offsets = encoded.pop("offset_mapping").tolist()
                # The correction search ranks these confidences. NumPy softmax in
                # the generic pipeline changes rounding and can change its candidates.
                scores = self.model(**encoded.to(self.device)).logits.softmax(-1)
                confidences, labels = scores.max(-1)
                for spans, row_scores, row_labels in zip(offsets, confidences.tolist(), labels.tolist()):
                    results.append([
                        {"start": left, "end": right, "entity": self.model.config.id2label[label], "score": confidence}
                        for (left, right), confidence, label in zip(spans, row_scores, row_labels)
                        if left != right
                    ])
        return results


# control flow models
class ControlFlowPredictor:
    """
    Predicts control flow skeletons for control flow model requests (see control_flow_reconstruction/model_view.py).
    Every skeleton it returns fits its request's block grammar (control_flow_reconstruction/block_grammar.py), so it
    renders to source that compiles. A model implements `_generate`.

    By default (`fallback=True`), every request gets a skeleton: one the model cannot predict (too large, failed, no
    candidate in the grammar) gets its statements in order (CflowRequest.in_order). With `fallback=False`, unpredicted
    requests remain None.

    :param max_stmts: Requests with more statements are not predicted by the model
    :param max_input_tokens: Requests with longer inputs are not predicted by the model
    """

    BATCH_SIZE = 16

    def __init__(self, max_stmts: int, max_input_tokens: int):
        self.max_stmts = max_stmts
        self.max_input_tokens = max_input_tokens

    def _generate(self, batch: list[CflowRequest], num_beams: int) -> list[list[list[str]]]:
        """Up to `num_beams` skeleton candidates (source order, best first) for each request of a batch"""
        raise NotImplementedError

    def __call__(self, requests: list[CflowRequest | None], num_beams: int = 1, check_timeout: callable = None, *, fallback: bool = True) -> list[list[list[str]] | None]:
        """
        Candidate skeletons (source order, best first) for each request, all accepted by its block grammar.
        When `fallback` is True (the default), inputs over the model's limits or where the model fails or gives no valid
        skeleton get their statements in order (and without blocks when shapes are inconsistent), so None appears only
        for a None request. When `fallback` is False, unpredicted requests stay None.
        """
        results = [None] * len(requests)
        todo = []
        for i, request in enumerate(requests):
            if request is None or not consistent(request.shapes):
                continue
            # straight-line code needs no model, however long it is
            in_order = [ref(k) for k in range(request.n)]
            if is_straight_line(request.tokens) and request.grammar().accepts(in_order):
                results[i] = [in_order]
            elif request.n <= self.max_stmts and len(request.tokens) < self.max_input_tokens:
                todo.append(i)
        # sorted by length so batches need less padding
        todo = TrackedList(CFLOW_MODEL_STEP, sorted(todo, key=lambda i: len(requests[i].tokens)), check_timeout=check_timeout)
        for start in range(0, len(todo), self.BATCH_SIZE):
            batch = todo[start : start + self.BATCH_SIZE]
            try:
                for i, skeletons in zip(batch, self._generate([requests[i] for i in batch], num_beams)):
                    grammar = requests[i].grammar()
                    results[i] = [s for s in skeletons if grammar.accepts(s)] or None
                continue
            except TimeoutError:
                raise
            except Exception as e:
                error = repr(e)
            # handled outside the except block so tensors can be freed; when fallback is True, these get statement order
            if torch.cuda.is_available():
                torch.cuda.empty_cache()
            action = "using statement order" if fallback else "skipping batch"
            logger.info(f"Control flow model failed on {len(batch)} code objects, {action} ({error})")
        if fallback:
            for i, request in enumerate(requests):
                if results[i] is None and request is not None:
                    results[i] = [request.in_order()]
        return results


class TransitionPredictor(ControlFlowPredictor):
    """
    Statement encoder and grammar action decoder (see control_flow_reconstruction/transition.py)

    The model runs on inputs up to LIMIT_SCALE times the limits it was trained with.

    :param model: The loaded TransitionModel, its config holds the limits it was trained with
    """

    LIMIT_SCALE = 4

    def __init__(self, model, device="cpu"):
        super().__init__(self.LIMIT_SCALE * model.config.max_stmts, self.LIMIT_SCALE * model.config.max_input_tokens)
        self.model = model.to(device).eval()

    @classmethod
    def from_pretrained(cls, repo: str, revision: str | None = None, token=False, device="cpu") -> TransitionPredictor:
        from pylingual.control_flow_reconstruction.transition import TransitionModel

        return cls(_cached_first(TransitionModel.from_pretrained, repo, revision=revision, token=token), device=device)

    def _generate(self, batch: list[CflowRequest], num_beams: int) -> list[list[list[str]]]:
        try:
            return self.model.generate(batch, num_beams)
        except torch.OutOfMemoryError:
            if len(batch) == 1:
                return [[]]  # in order, see __call__
        torch.cuda.empty_cache()  # outside the except block, so the failed batch's tensors can be freed
        half = len(batch) // 2
        return self._generate(batch[:half], num_beams) + self._generate(batch[half:], num_beams)


def control_flow_config(config: dict, version: PythonVersion | None = None) -> dict | None:
    """The CONTROL_FLOW_MODEL entry: version-specific if present, else the top-level one shared by every version, else None."""
    if version is not None and f"v{version}" in config:
        return config[f"v{version}"].get("CONTROL_FLOW_MODEL", config.get("CONTROL_FLOW_MODEL"))
    return config.get("CONTROL_FLOW_MODEL")
# offline support if models are downloaded
def _cached_first(fn, *args, **kwargs):
    """Try the local HF cache first; fall back to downloading if it's missing."""
    try:
        result = fn(*args, local_files_only=True, **kwargs)
        # tokenizers don't raise when their files are missing, they come back with only the special tokens
        if isinstance(result, transformers.PreTrainedTokenizerBase) and len(result) <= len(result.all_special_tokens):
            raise OSError("tokenizer has no vocabulary")
        return result
    except (OSError, ValueError):
        logger.info(f"{getattr(fn, '__qualname__', fn)} not found in local cache for {args[:1]}, downloading...")
        return fn(*args, local_files_only=False, **kwargs)


def _load_tokenizer(config, task, token):
    return _cached_first(transformers.PreTrainedTokenizerFast.from_pretrained, config["REPO"], revision=config["REVISION"], subfolder=task, token=token)


def _free_device_memory():
    gc.collect()
    if torch.cuda.is_available():
        torch.cuda.empty_cache()


def _single_slot_cache(fn):
    """Keep only the latest models loaded, freeing the old ones first; falls back to CPU on GPU OOM."""
    lock = threading.Lock()
    loaded_key = loaded_models = None

    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        nonlocal loaded_key, loaded_models
        key = (args, tuple(sorted(kwargs.items())))
        with lock:
            if loaded_key == key:
                return loaded_models
            loaded_key = loaded_models = None
            _free_device_memory()
            try:
                loaded_models = fn(*args, **kwargs)
            except torch.OutOfMemoryError:
                logger.warning("Not enough GPU memory to load models, falling back to CPU")
                _free_device_memory()
                loaded_models = fn(*args, **{**kwargs, "device": torch.device("cpu")})
            loaded_key = key
            return loaded_models

    return wrapper


@_single_slot_cache
def load_models(
    config_file: Path = Path("pylingual/decompiler_config.yaml"),
    redis_cache_server_ip: str = None,
    redis_port: int = 1679,
    token=False,
    device: torch.device | None = None,
) -> tuple[OpcodeSegmenter, CacheTranslator, ControlFlowPredictor]:
    logger.info("Loading universal models...")
    with config_file.open() as f:
        config = yaml.safe_load(f)
    seg_config = config["SEGMENTATION_MODEL"]
    stmt_config = config["STATEMENT_MODEL"]
    tokenizer_config = config["TOKENIZER"]
    cflow_config = control_flow_config(config)
    if cflow_config is None:
        raise ValueError(f"{config_file} gives no CONTROL_FLOW_MODEL: control flow reconstruction needs a control flow model")

    #################################
    # Segmentation model components #
    #################################
    segmentation_model = _cached_first(
        transformers.AutoModelForTokenClassification.from_pretrained,
        pretrained_model_name_or_path=seg_config["REPO"],
        revision=seg_config["REVISION"],
        token=token,
    )

    segmentation_tokenizer = _load_tokenizer(tokenizer_config, "segmentation", token)
    if segmentation_model.get_input_embeddings().num_embeddings != len(segmentation_tokenizer):
        raise ValueError("Segmentation model vocabulary differs from its frozen tokenizer")
    if device is not None:
        logger.info(f"Using {device} for models")
    elif torch.cuda.is_available():
        logger.info("Using CUDA GPU for models")
        device = torch.device("cuda:0")
    else:
        # MPS recompiles its Metal graph on every T5 decode step, which makes it far slower than
        # CPU for this workload, so it is not used even when available.
        logger.info("Using CPU for models")
        device = torch.device("cpu")
    segmenter = OpcodeSegmenter(segmentation_model, segmentation_tokenizer, device)

    #########################################
    # Sequence translation model components #
    #########################################
    translation_model = _cached_first(
        transformers.T5ForConditionalGeneration.from_pretrained,
        stmt_config["REPO"],
        revision=stmt_config["REVISION"],
        token=token,
    )

    translation_tokenizer = _load_tokenizer(tokenizer_config, "statement", token)
    if translation_model.get_input_embeddings().num_embeddings != len(translation_tokenizer):
        raise ValueError("Translation model vocabulary differs from its frozen tokenizer")
    namespace = f"{stmt_config['REPO']}@{stmt_config['REVISION']}:{tokenizer_config['REPO']}@{tokenizer_config['REVISION']}"
    translator = CacheTranslator(
        translation_model,
        translation_tokenizer,
        cache_namespace=namespace,
        redis_cache_server_ip=redis_cache_server_ip,
        redis_port=redis_port,
        device=device,
        use_version_prefix=stmt_config.get("VERSION_PREFIX"),
    )
    ############################
    # Control flow model       #
    ############################
    cflow_model = TransitionPredictor.from_pretrained(cflow_config["REPO"], revision=cflow_config.get("REVISION"), token=token, device=device)

    return segmenter, translator, cflow_model
