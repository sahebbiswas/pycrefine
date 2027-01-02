"""Analysis passes over a code object's instructions, as pure functions (#120).

A pass here reads a list of :class:`~pycrefine.instructions.BytecodeInstruction` (and, where it
needs one, the exception-table entries) and returns a new list or a frozen dataclass. It reads no
decompiler, writes no emission state and reports no diagnostics, so it can be tested from
``dis`` output on a few lines of source (``tests/test_analysis.py``) and run in any order its
inputs allow.

Passes, in the order the decompiler runs them, with what each takes and returns:

=============================  ===========================  ============================================
pass                           input                        result
=============================  ===========================  ============================================
``split_superinstructions``    instructions                 instructions (3.13+ pairs split in two)
``normalise_common_constants`` instructions                 instructions (3.15 literal common constants as LOAD_CONST)
``normalise_virtual_iterators`` instructions                instructions (3.15 two-item iteration stack as one item)
``normalise_delegated_virtual_iterators`` instructions      instructions (3.15 delegated SEND stack as one item)
``normalise_delete_via_store`` instructions, version  instructions (3.16 PUSH_NULL; STORE_* deletions as DELETE_*)
``parse_exception_table``      ``co_exceptiontable``        list of :class:`ExceptionTableEntry` (3.11+)
``classify_handlers``          instructions, entries        :class:`HandlerClassification`
``extract_evidence``           instructions, entries        :class:`CodeEvidence` (shadow; #84/#120)
``build_cfg``                  instructions, entries        :class:`ControlFlowGraph` over the evidence (shadow; #81)
``recover_loop_regions``       :class:`ControlFlowGraph`    :class:`RegionTree` of loops (shadow; #459/#460)
=============================  ===========================  ============================================

The decompiler methods that used to hold this logic (``_split_superinstructions``,
``_classify_exception_entries``, ``_classify_push_exc_info``) call these and store the results in
``PrescanState``. Passes that still depend on the decompiler's own state are listed in the
roadmap (#117) and move here as that dependency is removed.
"""
from .cfg import BasicBlock, BlockEdge, ControlFlowGraph, build_cfg, cfg_from_evidence
from .common_constants import COMMON_CONSTANT_NAMES, COMMON_CONSTANT_VALUES, normalise_common_constants
from .delete_via_store import normalise_delete_via_store
from .evidence import (CodeEvidence, EdgeKind, EvidenceEdge, ExitKind, IntervalSource,
                       ProtectedInterval, extract_evidence)
from .exception_table import ExceptionTableEntry, parse_exception_table
from .handlers import HandlerClassification, classify_handlers
from .regions import (LoopExit, LoopRegion, RegionTree, recover_loop_regions,
                      semantic_signature, validate_loop_regions)
from .superinstructions import split_superinstructions
from .virtual_iterators import normalise_delegated_virtual_iterators, normalise_virtual_iterators

__all__ = ["BasicBlock", "BlockEdge", "COMMON_CONSTANT_NAMES", "COMMON_CONSTANT_VALUES",
           "CodeEvidence", "ControlFlowGraph", "EdgeKind",
           "EvidenceEdge", "ExceptionTableEntry", "ExitKind", "HandlerClassification",
           "IntervalSource", "LoopExit", "LoopRegion", "ProtectedInterval", "RegionTree",
           "build_cfg", "cfg_from_evidence",
           "classify_handlers", "extract_evidence",
           "normalise_common_constants", "normalise_delete_via_store",
           "normalise_delegated_virtual_iterators", "normalise_virtual_iterators", "parse_exception_table",
           "recover_loop_regions", "semantic_signature", "split_superinstructions",
           "validate_loop_regions"]
