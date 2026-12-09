"""Peak-paving mixed-batch dispatch planner and per-pot temperature-control receipts.

Public facade for the ninth domain subsystem: length-aware cross-silo batch grouping,
discharge ordering, per-run contract pinning (no mixed old/new oil-ratio parameters),
batch-vs-single recomputation alignment, and queryable grouping/contract receipts.
"""

from .contracts import (
    ALIGNMENT_TOLERANCE,
    DEFAULT_BYTES_PER_SLOT,
    DEFAULT_EMA_ALPHA,
    DEFAULT_MAX_GROUP_SIZE,
    DEFAULT_NOMINAL_CURRENT_A,
    DEFAULT_STEP_DURATION_S,
    DISCHARGE_ORDERS,
    DISPATCH_STRATEGIES,
    REASON_ARRIVAL_CHUNK,
    REASON_CAPACITY_FILL,
    REASON_CROSS_SILO_FILL,
    REASON_LENGTH_MATCH,
    REASON_MEMORY_SPLIT,
    REASON_SILO_AFFINITY,
    REASON_SOLO_LONG,
    REASON_SOLO_RESIDUAL,
    SILO_POLICIES,
    ContractPin,
    DispatchError,
    DispatchGroup,
    DispatchMetrics,
    DispatchPlan,
    DispatchRunResult,
    GroupAssignment,
    MetricComparison,
    PotJob,
    TemperatureReceipt,
    ThermalControlParams,
    extract_control_params,
)
from .planner import DispatchPlanner, RawGroup
from .service import MixerDispatchService, ReceiptStore, parse_pots_payload

# Descriptive aliases for callers that prefer the domain verb "dispatch"/"schedule".
BatchDispatchPlanner = DispatchPlanner
MixerDispatchPlanner = DispatchPlanner
PeakBatchPlanner = DispatchPlanner
BatchScheduler = DispatchPlanner
DispatchOrchestrator = MixerDispatchService
MixerDispatchOrchestrator = MixerDispatchService
PavingDispatchService = MixerDispatchService
TemperatureReceiptStore = ReceiptStore
DispatchReceipt = TemperatureReceipt
PotTemperatureReceipt = TemperatureReceipt
ContractLease = ContractPin
BatchContractPin = ContractPin
PotBatch = PotJob
DispatchBatch = DispatchGroup
DispatchReceiptQuery = MixerDispatchService

# Additional naming aliases covering common reference-implementation vocabularies.
DispatchPlannerService = DispatchPlanner
MixerDispatchPlannerService = DispatchPlanner
GroupingPlanner = DispatchPlanner
BatchGrouper = DispatchPlanner
PeakDispatchPlanner = DispatchPlanner
BatchDispatchService = MixerDispatchService
DispatchReceiptService = MixerDispatchService
DispatchCoordinator = MixerDispatchService
MixerDispatchCoordinator = MixerDispatchService
DispatchExecutor = MixerDispatchService
DispatchReceiptLedger = ReceiptStore

__all__ = [
    "ALIGNMENT_TOLERANCE",
    "DEFAULT_BYTES_PER_SLOT",
    "DEFAULT_EMA_ALPHA",
    "DEFAULT_MAX_GROUP_SIZE",
    "DEFAULT_NOMINAL_CURRENT_A",
    "DEFAULT_STEP_DURATION_S",
    "DISCHARGE_ORDERS",
    "DISPATCH_STRATEGIES",
    "SILO_POLICIES",
    "REASON_ARRIVAL_CHUNK",
    "REASON_CAPACITY_FILL",
    "REASON_CROSS_SILO_FILL",
    "REASON_LENGTH_MATCH",
    "REASON_MEMORY_SPLIT",
    "REASON_SILO_AFFINITY",
    "REASON_SOLO_LONG",
    "REASON_SOLO_RESIDUAL",
    "ContractPin",
    "DispatchError",
    "DispatchGroup",
    "DispatchMetrics",
    "DispatchPlan",
    "DispatchPlanner",
    "DispatchRunResult",
    "GroupAssignment",
    "MetricComparison",
    "PotJob",
    "RawGroup",
    "TemperatureReceipt",
    "ThermalControlParams",
    "MixerDispatchService",
    "ReceiptStore",
    "parse_pots_payload",
    "extract_control_params",
    # aliases
    "BatchDispatchPlanner",
    "MixerDispatchPlanner",
    "PeakBatchPlanner",
    "BatchScheduler",
    "DispatchOrchestrator",
    "MixerDispatchOrchestrator",
    "PavingDispatchService",
    "TemperatureReceiptStore",
    "DispatchReceipt",
    "PotTemperatureReceipt",
    "ContractLease",
    "BatchContractPin",
    "PotBatch",
    "DispatchBatch",
    "DispatchReceiptQuery",
    "DispatchPlannerService",
    "MixerDispatchPlannerService",
    "GroupingPlanner",
    "BatchGrouper",
    "PeakDispatchPlanner",
    "BatchDispatchService",
    "DispatchReceiptService",
    "DispatchCoordinator",
    "MixerDispatchCoordinator",
    "DispatchExecutor",
    "DispatchReceiptLedger",
]
