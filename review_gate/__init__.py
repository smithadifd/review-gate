"""review-gate: a head-pinned merge command that reads review records and live GitHub state.

The library merge entry runs ``review_gate.gate.STAGE_ORDER`` and refuses by
name at the first failed stage. Policy-bound callers supply the records,
transport and store boundaries. Bare CLI merge is retired globally; check,
recovery, receipt import/recording and item resolution keep their semantics.
"""

__version__ = "0.10.0"
