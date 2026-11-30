"""
OPC UA IJT Tightening Test Framework — Namespace constants and type identifiers.
Provides:
  - Namespace URI string constants (all resolved at runtime via get_namespace_index).
  - RefTypes: OPC UA reference type numeric IDs (all ns=0).
  - BN: BrowseName string constants grouped by defining specification.
  - IJTTypes: Type local IDs from the IJT Base NodeSet.
  - MachineryTypes: Type local IDs from the Machinery NodeSet.
  - MachineryResultTypes: Type local IDs from the Machinery/Result NodeSet.
  - ResultType: SimulateSingleResult result type enum values.
  - ResultClassification / ResultEvaluation: valid enum ranges.
Design rule: namespace indices are NEVER hardcoded — every ns index must be
discovered at runtime using client.get_namespace_index(URI) and cached in
the session-scoped ns_indices fixture.
Import pattern (all test modules):
    from helpers.namespaces import (
        NS_DI, NS_MACHINERY, NS_IJT_BASE, NS_MACH_RESULT, NS_APP,
        BN, RefTypes, IJTTypes, MachineryTypes, MachineryResultTypes,
        ResultType, ResultClassification, ResultEvaluation,
        ALL_NAMESPACE_URIS,
    )
"""

from __future__ import annotations

from enum import Enum
from types import MappingProxyType

ENTITY_TYPE_VALUES = MappingProxyType(
    {
        name: value
        for value, name in enumerate(
            (
                "UNDEFINED",
                "OTHER",
                "ASSET",
                "CONTROLLER",
                "TOOL",
                "SERVO",
                "MEMORY_DEVICE",
                "SENSOR",
                "CABLE",
                "BATTERY",
                "POWER_SUPPLY",
                "FEEDER",
                "ACCESSORY",
                "SUB_COMPONENT",
                "SOFTWARE",
                "RESULT",
                "EVENT",
                "ERROR",
                "SYSTEM",
                "LOG",
                "VEHICLE",
                "PRODUCT",
                "PART",
                "JOINT",
                "MODEL",
                "ORDER",
                "JOINING_PROCESS",
                "PROGRAM",
                "JOB",
                "BATCH",
                "RECIPE",
                "TASK",
                "PROCESS",
                "CONFIGURATION",
                "SOCKET",
                "CHANNEL",
                "STATION",
                "PRODUCTION_LINE",
                "LOCATION",
                "USER",
                "PARENT",
                "VIRTUAL_STATION",
                "JOINT_COMPONENT",
            )
        )
    }
)

# ---------------------------------------------------------------------------
# Namespace URIs (order irrelevant — indices are resolved at runtime)
# ---------------------------------------------------------------------------
NS_OPC_UA = "http://opcfoundation.org/UA/"
NS_DI = "http://opcfoundation.org/UA/DI/"
NS_AMB = "http://opcfoundation.org/UA/AMB/"
NS_IA = "http://opcfoundation.org/UA/IA/"
NS_MACHINERY = "http://opcfoundation.org/UA/Machinery/"
NS_MACH_RESULT = "http://opcfoundation.org/UA/Machinery/Result/"
NS_IJT_BASE = "http://opcfoundation.org/UA/IJT/Base/"
NS_IJT_TIGHTENING = "http://opcfoundation.org/UA/IJT/Tightening/"
NS_APP = "urn:AtlasCopco:IJT:Tightening:Server/"
# Legacy aliases kept for backwards-compatibility with existing helper code
NS_OPC_UA_URI = NS_OPC_UA
NS_DI_URI = NS_DI
NS_AMB_URI = NS_AMB
NS_IA_URI = NS_IA
NS_MACHINERY_URI = NS_MACHINERY
NS_MACH_RESULT_URI = NS_MACH_RESULT
NS_IJT_BASE_URI = NS_IJT_BASE
NS_IJT_TIGHTENING_URI = NS_IJT_TIGHTENING
NS_APP_URI = NS_APP
ALL_NAMESPACE_URIS: list[str] = [
    NS_OPC_UA,
    NS_DI,
    NS_AMB,
    NS_IA,
    NS_MACHINERY,
    NS_MACH_RESULT,
    NS_IJT_BASE,
    NS_IJT_TIGHTENING,
    NS_APP,
]


# ---------------------------------------------------------------------------
# Reference Type NodeIds (OPC UA base namespace — resolved via NS_OPC_UA at runtime)
# ---------------------------------------------------------------------------
class RefTypes:
    """
    OPC UA reference type numeric IDs. The namespace is always the OPC UA base
    namespace, resolved at runtime via get_namespace_index(NS_OPC_UA).
    """

    HAS_INTERFACE = 17603
    HAS_ADD_IN = 17604
    ASSOCIATED_WITH = 24137
    HAS_TYPE_DEFINITION = 40
    HAS_COMPONENT = 47
    HAS_PROPERTY = 46
    ORGANIZES = 35
    GENERATES_EVENT = 41
    HAS_SUBTYPE = 45


# Legacy flat aliases kept for backwards-compat with existing helper code
REF_HAS_COMPONENT = 47
REF_HAS_PROPERTY = 46
REF_HAS_SUBTYPE = 45
REF_HAS_TYPE_DEFINITION = 40
REF_HAS_INTERFACE = 17603
REF_HAS_ADDIN = 17604
REF_ASSOCIATED_WITH = 24137


# ---------------------------------------------------------------------------
# BrowseName string constants
# ---------------------------------------------------------------------------
class BN:
    """
    BrowseName Name-portion constants, grouped by the defining specification.
    The namespace INDEX is NOT included here — it must be resolved at runtime
    from the defining spec's URI and combined with these strings when browsing.
    Namespace assignments verified against the live server (port 40451) browse:
        DI (ns=2)      — Identification fields, OperationCounters, AssetId, ComponentName
        Machinery(ns=5)— MachineryBuildingBlocks, Monitoring, LifetimeCounters,
                         Location, YearOfConstruction, MonthOfConstruction, InitialOperationDate
        IJTBase (ns=7) — AssetManagement, Parameters, method names, asset folders
        MachResult(ns=6)— ResultManagement, result method names, ResultMetaData fields
        App (ns=1)     — Simulations container and simulation method names
    Example:
        child = await find_child_by_browse_name(node, BN.IDENTIFICATION, ns_di)
        child = await find_child_by_browse_name(node, BN.ASSET_ID, ns_di)        # NOT AMB
        child = await find_child_by_browse_name(node, BN.LOCATION, ns_machinery) # NOT AMB
    """

    # ── DI namespace BrowseNames (http://opcfoundation.org/UA/DI/) ──
    IDENTIFICATION = "Identification"
    METHOD_SET = "MethodSet"
    MAINTENANCE = "Maintenance"
    OPERATION_COUNTERS = "OperationCounters"
    MANUFACTURER = "Manufacturer"
    MANUFACTURER_URI = "ManufacturerUri"
    SERIAL_NUMBER = "SerialNumber"
    PRODUCT_CODE = "ProductCode"
    PRODUCT_INSTANCE_URI = "ProductInstanceUri"
    MODEL = "Model"
    HARDWARE_REVISION = "HardwareRevision"
    SOFTWARE_REVISION = "SoftwareRevision"
    DEVICE_CLASS = "DeviceClass"
    # DI also owns AssetId and ComponentName (DI R1.1+ via IVendorNameplateType2)
    ASSET_ID = "AssetId"
    COMPONENT_NAME = "ComponentName"
    # OperationCounters children (IOperationCounterType in DI)
    OPERATION_CYCLE_COUNTER = "OperationCycleCounter"
    OPERATION_DURATION = "OperationDuration"
    POWER_ON_DURATION = "PowerOnDuration"
    # ── Machinery namespace BrowseNames (http://opcfoundation.org/UA/Machinery/) ──
    LIFETIME_COUNTERS = "LifetimeCounters"
    MACHINERY_BUILDING_BLOCKS = "MachineryBuildingBlocks"
    MONITORING = "Monitoring"
    NOTIFICATIONS = "Notifications"
    MACHINERY_ITEM_STATE = "MachineryItemState"
    # Machinery identification extensions (verified from server browse)
    LOCATION = "Location"
    YEAR_OF_CONSTRUCTION = "YearOfConstruction"
    MONTH_OF_CONSTRUCTION = "MonthOfConstruction"
    INITIAL_OPERATION_DATE = "InitialOperationDate"
    # Monitoring sub-folders (Machinery ns)
    CONSUMPTION = "Consumption"
    PROCESS = "Process"
    STATUS = "Status"
    # ── IJT Base namespace BrowseNames (http://opcfoundation.org/UA/IJT/Base/) ──
    HEALTH = "Health"
    PARAMETERS = "Parameters"
    ASSET_MANAGEMENT = "AssetManagement"
    ASSETS = "Assets"
    JOINING_PROCESS_MANAGEMENT = "JoiningProcessManagement"
    JOINT_MANAGEMENT = "JointManagement"
    CALIBRATION = "Calibration"
    CALIBRATION_VALUE = "CalibrationValue"
    SERVICE = "Service"
    DEVICE_HEALTH = "DeviceHealth"
    DEVICE_HEALTH_ALARMS = "DeviceHealthAlarms"
    # IJT identification extensions (all assets + JoiningSystem)
    JOINING_TECHNOLOGY = "JoiningTechnology"
    DESCRIPTION = "Description"
    SUPPLIER_CODE = "SupplierCode"
    # JoiningSystem-level identification only
    NAME = "Name"
    INTEGRATOR_NAME = "IntegratorName"
    SYSTEM_ID = "SystemId"
    # Parameters — common to every asset type
    CONNECTED = "Connected"
    ENABLED = "Enabled"
    IO_SIGNALS = "IOSignals"
    # Parameters — Controller specific
    CONTROLLER_TYPE = "Type"  # enum UInt32
    # Parameters — Tool specific
    TOOL_TYPE = "Type"
    DESIGN_TYPE = "DesignType"
    DRIVE_METHOD = "DriveMethod"
    DRIVE_TYPE = "DriveType"
    SHUT_OFF_METHOD = "ShutOffMethod"
    MIN_TORQUE = "MinTorque"
    MAX_TORQUE = "MaxTorque"
    MAX_SPEED = "MaxSpeed"
    MOTOR_TYPE = "MotorType"
    # Parameters — Servo specific
    NODE_NUMBER = "NodeNumber"
    # Parameters — MemoryDevice specific
    STORAGE_CAPACITY = "StorageCapacity"
    USED_SPACE = "UsedSpace"
    # Parameters — Sensor specific
    OVERLOAD_COUNT = "OverloadCount"
    MEASURED_VALUE = "MeasuredValue"
    # JoiningDataVariable sub-nodes (IJT Base ns — PhysicalQuantity and its EnumStrings)
    PHYSICAL_QUANTITY = "PhysicalQuantity"
    ENUM_STRINGS = "EnumStrings"
    # Parameters — Cable specific
    CABLE_LENGTH = "CableLength"
    # Parameters — Battery specific
    NOMINAL_VOLTAGE = "NominalVoltage"
    CAPACITY = "Capacity"
    CHARGE_CYCLE_COUNT = "ChargeCycleCount"
    STATE_OF_CHARGE = "StateOfCharge"
    STATE_OF_HEALTH = "StateOfHealth"
    # Parameters — PowerSupply specific
    INPUT_SPECIFICATION = "InputSpecification"
    NOMINAL_POWER = "NominalPower"
    ACTUAL_POWER = "ActualPower"
    # Parameters — Feeder specific
    MATERIAL = "Material"
    FILL_LEVEL = "FillLevel"
    FEEDING_SPEED = "FeedingSpeed"
    # Asset folder BrowseNames (IJT Base ns)
    CONTROLLERS = "Controllers"
    TOOLS = "Tools"
    BATTERIES = "Batteries"
    SERVOS = "Servos"
    CABLES = "Cables"
    FEEDERS = "Feeders"
    POWER_SUPPLIES = "PowerSupplies"
    SENSORS = "Sensors"
    MEMORY_DEVICES = "MemoryDevices"
    ACCESSORIES = "Accessories"
    SUB_COMPONENTS = "SubComponents"
    SOFTWARE_COMPONENTS = "SoftwareComponents"
    VIRTUAL_STATIONS = "VirtualStations"
    ALL_ASSET_FOLDERS: list[str] = [
        "Controllers",
        "Tools",
        "Batteries",
        "Servos",
        "Cables",
        "Feeders",
        "PowerSupplies",
        "Sensors",
        "MemoryDevices",
        "Accessories",
        "SubComponents",
        "SoftwareComponents",
        "VirtualStations",
    ]
    # AssetManagement MethodSet methods (IJT Base ns, under AssetManagement/MethodSet)
    ENABLE_ASSET = "EnableAsset"
    DISABLE_ASSET = "DisableAsset"
    DISCONNECT_ASSET = "DisconnectAsset"
    SET_CALIBRATION = "SetCalibration"
    REBOOT_ASSET = "RebootAsset"
    GET_ERROR_INFORMATION = "GetErrorInformation"
    EXECUTE_OPERATION = "ExecuteOperation"
    RESET_IDENTIFIERS = "ResetIdentifiers"
    SEND_IDENTIFIERS = "SendIdentifiers"
    SEND_TEXT_IDENTIFIERS = "SendTextIdentifiers"
    GET_IDENTIFIERS = "GetIdentifiers"
    GET_FEEDBACK_FILE_LIST = "GetFeedbackFileList"
    SEND_FEEDBACK = "SendFeedback"
    SET_TIME = "SetTime"
    SET_OFFLINE_TIMER = "SetOfflineTimer"
    GET_IO_SIGNALS = "GetIOSignals"
    SET_IO_SIGNALS = "SetIOSignals"
    ALL_ASSET_MANAGEMENT_METHODS: list[str] = [
        "EnableAsset",
        "DisconnectAsset",
        "SetCalibration",
        "RebootAsset",
        "GetErrorInformation",
        "ExecuteOperation",
        "ResetIdentifiers",
        "SendIdentifiers",
        "SendTextIdentifiers",
        "GetIdentifiers",
        "GetFeedbackFileList",
        "SendFeedback",
        "SetTime",
        "SetOfflineTimer",
        "GetIOSignals",
        "SetIOSignals",
    ]
    # Maintenance sub-node properties (IJT Base ns)
    LAST_SERVICE = "LastService"
    SERVICE_PLACE = "ServicePlace"
    LAST_CALIBRATION = "LastCalibration"
    # ── Machinery/Result namespace BrowseNames (http://opcfoundation.org/UA/Machinery/Result/) ──
    RESULT_MANAGEMENT = "ResultManagement"
    RESULTS = "Results"
    GET_LATEST_RESULT = "GetLatestResult"
    GET_RESULT_BY_ID = "GetResultById"
    GET_RESULT_ID_LIST_FILTERED = "GetResultIdListFiltered"
    RELEASE_RESULT_HANDLE = "ReleaseResultHandle"
    ACKNOWLEDGE_RESULTS = "AcknowledgeResults"
    RESULT_TRANSFER = "ResultTransfer"
    # ResultVariable sub-nodes (MachineryResult ns)
    RESULT_META_DATA = "ResultMetaData"
    RESULT_CONTENT = "ResultContent"
    # ResultMetaData fields (MachineryResult ns)
    RESULT_ID = "ResultId"
    IS_PARTIAL = "IsPartial"
    IS_SIMULATED = "IsSimulated"
    RESULT_STATE = "ResultState"
    CREATION_TIME = "CreationTime"
    PROCESSING_TIMES = "ProcessingTimes"
    RESULT_EVALUATION = "ResultEvaluation"
    RESULT_EVALUATION_CODE = "ResultEvaluationCode"
    RESULT_EVALUATION_DETAILS = "ResultEvaluationDetails"
    IS_GENERATED_OFFLINE = "IsGeneratedOffline"
    # ── IJT Base ResultMetaData extensions (IJT Base ns) ──
    SEQUENCE_NUMBER = "SequenceNumber"
    CLASSIFICATION = "Classification"
    OPERATION_MODE = "OperationMode"
    ASSEMBLY_TYPE = "AssemblyType"
    ASSOCIATED_ENTITIES = "AssociatedEntities"
    RESULT_COUNTERS = "ResultCounters"
    INTERVENTION_TYPE = "InterventionType"
    EXTENDED_META_DATA = "ExtendedMetaData"
    # ── IJT Base ResultManagement additions ──
    RESULT = "Result"  # ResultVariable node BrowseName text; namespace may be spec or application-specific
    REQUEST_RESULTS = "RequestResults"
    REQUEST_UNACKNOWLEDGED_RESULTS = "RequestUnacknowledgedResults"
    REQUESTED_RESULT = "RequestedResult"
    # ── App namespace simulation paths (NS_APP — server simulation extension namespace) ──
    # Container nodes under TighteningSystem
    SIMULATIONS = "Simulations"
    SIMULATE_RESULTS = "SimulateResults"
    SIMULATE_RESULTS_FOLDER = "SimulateResults"
    SIMULATE_EVENTS_AND_CONDITIONS = "SimulateEventsAndConditions"
    # Simulation methods (App ns, verified names from server browse)
    SIMULATE_SINGLE_RESULT = "SimulateSingleResult"
    SIMULATE_BATCH_OR_SYNC_RESULT = "SimulateBatch_Or_Sync_Result"  # underscores as in server
    SIMULATE_JOB_RESULT = "SimulateJobResult"
    SIMULATE_BULK_RESULTS = "SimulateBulkResults"
    SEND_SIMULATED_BULK_RESULTS = "SendSimulatedBulkResults"
    SIMULATE_EVENTS = "SimulateEvents"
    SIMULATE_BULK_EVENTS = "SimulateBulkEvents"
    SIMULATE_CONDITIONS = "SimulateConditions"
    ALL_SIMULATE_METHODS: list[str] = [
        "SimulateSingleResult",
        "SimulateBatch_Or_Sync_Result",
        "SimulateJobResult",
        "SimulateBulkResults",
    ]
    # ── JoiningProcessManagement method BrowseNames (IJT Base ns) ──
    GET_JOINING_PROCESS_LIST = "GetJoiningProcessList"
    GET_SELECTED_JOINING_PROGRAM = "GetSelectedJoiningProgram"
    SELECT_JOINING_PROCESS = "SelectJoiningProcess"
    START_SELECTED_JOINING = "StartSelectedJoining"
    DESELECT_JOINING_PROCESS = "DeselectJoiningProcess"
    START_JOINING_PROCESS = "StartJoiningProcess"
    DELETE_JOINING_PROCESS = "DeleteJoiningProcess"
    SEND_JOINING_PROCESS = "SendJoiningProcess"
    GET_JOINING_PROCESS = "GetJoiningProcess"
    ABORT_JOINING_PROCESS = "AbortJoiningProcess"
    RESET_JOINING_PROCESS = "ResetJoiningProcess"
    SET_JOINING_PROCESS_SIZE = "SetJoiningProcessSize"
    INCREMENT_JOINING_PROCESS_COUNTER = "IncrementJoiningProcessCounter"
    DECREMENT_JOINING_PROCESS_COUNTER = "DecrementJoiningProcessCounter"
    SET_JOINING_PROCESS_COUNTER = "SetJoiningProcessCounter"
    SET_JOINING_PROCESS_MAPPING = "SetJoiningProcessMapping"
    GET_JOINING_PROCESS_REVISION_LIST = "GetJoiningProcessRevisionList"
    ALL_JOINING_PROCESS_METHODS: list[str] = [
        "GetJoiningProcessList",
        "GetSelectedJoiningProgram",
        "SelectJoiningProcess",
        "StartSelectedJoining",
        "DeselectJoiningProcess",
        "StartJoiningProcess",
        "DeleteJoiningProcess",
        "SendJoiningProcess",
        "GetJoiningProcess",
        "AbortJoiningProcess",
        "ResetJoiningProcess",
        "SetJoiningProcessSize",
        "IncrementJoiningProcessCounter",
        "DecrementJoiningProcessCounter",
        "SetJoiningProcessCounter",
        "SetJoiningProcessMapping",
        "GetJoiningProcessRevisionList",
    ]
    # ── JointManagement method BrowseNames (IJT Base ns) ──
    GET_JOINT = "GetJoint"
    GET_JOINT_LIST = "GetJointList"
    SELECT_JOINT = "SelectJoint"
    SEND_JOINT = "SendJoint"
    DELETE_JOINT = "DeleteJoint"
    SEND_JOINT_DESIGN = "SendJointDesign"
    GET_JOINT_DESIGN_LIST = "GetJointDesignList"
    GET_JOINT_DESIGN = "GetJointDesign"
    DELETE_JOINT_DESIGN = "DeleteJointDesign"
    SEND_JOINT_COMPONENT = "SendJointComponent"
    GET_JOINT_COMPONENT_LIST = "GetJointComponentList"
    GET_JOINT_COMPONENT = "GetJointComponent"
    DELETE_JOINT_COMPONENT = "DeleteJointComponent"
    GET_JOINT_REVISION_LIST = "GetJointRevisionList"
    ALL_JOINT_METHODS: list[str] = [
        "GetJoint",
        "GetJointList",
        "SelectJoint",
        "SendJoint",
        "DeleteJoint",
        "SendJointDesign",
        "GetJointDesignList",
        "GetJointDesign",
        "DeleteJointDesign",
        "SendJointComponent",
        "GetJointComponentList",
        "GetJointComponent",
        "DeleteJointComponent",
        "GetJointRevisionList",
    ]


# Flat BN_ aliases kept for backwards-compatibility with existing helper code
BN_IDENTIFICATION = "Identification"
BN_METHOD_SET = "MethodSet"
BN_MAINTENANCE = "Maintenance"
BN_OPERATION_COUNTERS = "OperationCounters"
BN_OPERATION_CYCLE_COUNTER = "OperationCycleCounter"
BN_OPERATION_DURATION = "OperationDuration"
BN_POWER_ON_DURATION = "PowerOnDuration"
BN_MANUFACTURER = "Manufacturer"
BN_MANUFACTURER_URI = "ManufacturerUri"
BN_MODEL = "Model"
BN_SERIAL_NUMBER = "SerialNumber"
BN_PRODUCT_CODE = "ProductCode"
BN_PRODUCT_INSTANCE_URI = "ProductInstanceUri"
BN_HARDWARE_REVISION = "HardwareRevision"
BN_SOFTWARE_REVISION = "SoftwareRevision"
BN_DEVICE_CLASS = "DeviceClass"
BN_YEAR_OF_CONSTRUCTION = "YearOfConstruction"
BN_MONTH_OF_CONSTRUCTION = "MonthOfConstruction"
BN_ASSET_ID = "AssetId"
BN_COMPONENT_NAME = "ComponentName"
BN_LOCATION = "Location"
BN_LIFETIME_COUNTERS = "LifetimeCounters"
BN_MACHINERY_BUILDING_BLOCKS = "MachineryBuildingBlocks"
BN_MONITORING = "Monitoring"
BN_NOTIFICATIONS = "Notifications"
BN_MACHINERY_ITEM_STATE = "MachineryItemState"
BN_HEALTH = "Health"
BN_PARAMETERS = "Parameters"
BN_ASSET_MANAGEMENT = "AssetManagement"
BN_ASSETS = "Assets"
BN_CONTROLLERS = "Controllers"
BN_TOOLS = "Tools"
BN_BATTERIES = "Batteries"
BN_SERVOS = "Servos"
BN_CABLES = "Cables"
BN_FEEDERS = "Feeders"
BN_POWER_SUPPLIES = "PowerSupplies"
BN_SENSORS = "Sensors"
BN_MEMORY_DEVICES = "MemoryDevices"
BN_ACCESSORIES = "Accessories"
BN_SUB_COMPONENTS = "SubComponents"
BN_SOFTWARE_COMPONENTS = "SoftwareComponents"
BN_VIRTUAL_STATIONS = "VirtualStations"
BN_JOINING_PROCESS_MANAGEMENT = "JoiningProcessManagement"
BN_JOINT_MANAGEMENT = "JointManagement"
BN_CALIBRATION = "Calibration"
BN_RESULT_MANAGEMENT = "ResultManagement"
BN_RESULTS = "Results"
BN_GET_LATEST_RESULT = "GetLatestResult"
BN_GET_RESULT_BY_ID = "GetResultById"
BN_GET_RESULT_ID_LIST_FILTERED = "GetResultIdListFiltered"
BN_RELEASE_RESULT_HANDLE = "ReleaseResultHandle"
BN_ACKNOWLEDGE_RESULTS = "AcknowledgeResults"
BN_REQUEST_RESULTS = "RequestResults"
BN_REQUEST_UNACKNOWLEDGED_RESULTS = "RequestUnacknowledgedResults"
BN_SIMULATE_SINGLE_RESULT = "SimulateSingleResult"
BN_SIMULATE_BATCH_OR_SYNC = "SimulateBatch_Or_Sync_Result"
BN_SIMULATE_JOB_RESULT = "SimulateJobResult"


# ---------------------------------------------------------------------------
# IJT Base type NodeIds
# ---------------------------------------------------------------------------
class IJTTypes:
    """
    Type local IDs within the IJT Base namespace.
    Full NodeId: ua.NodeId(IJTTypes.X, ns_indices[NS_IJT_BASE])
    Source: Opc.Ua.Ijt.Base.NodeSet2.xml (authoritative),
            cross-checked with namespace_helper_t.h.
    """

    # ── JoiningSystem ──
    JOINING_SYSTEM_TYPE = 1005
    JOINING_SYSTEM_IDENTIFICATION_TYPE = 1029
    JOINING_SYSTEM_ASSET_METHOD_SET_TYPE = 1026
    # ── Asset interface types (all Abstract, subtypes of IJoiningSystemAssetType) ──
    IJOINING_SYSTEM_ASSET_TYPE = 1002  # base for all assets
    ICONTROLLER_TYPE = 1003
    ITOOL_TYPE = 1004
    ISERVO_TYPE = 1008
    IPOWER_SUPPLY_TYPE = 1009
    IBATTERY_TYPE = 1010
    ISENSOR_TYPE = 1011
    IFEEDER_TYPE = 1012
    IMEMORY_DEVICE_TYPE = 1013
    ICABLE_TYPE = 1014
    IACCESSORY_TYPE = 1015
    ISUB_COMPONENT_TYPE = 1016
    IJOINING_ADDITIONAL_INFORMATION_TYPE = 1017
    ISOFTWARE_TYPE = 1019
    IVIRTUAL_STATION_TYPE = 1031
    # ── Management types ──
    JOINING_SYSTEM_RESULT_MANAGEMENT_TYPE = 1022
    JOINING_PROCESS_MANAGEMENT_TYPE = 1025
    JOINT_MANAGEMENT_TYPE = 1023
    # ── Event / condition types ──
    JOINING_SYSTEM_EVENT_TYPE = 1006
    JOINING_SYSTEM_RESULT_READY_EVENT_TYPE = 1007
    JOINING_SYSTEM_CONDITION_TYPE = 1020
    REQUESTED_RESULT_EVENT_TYPE = 1035
    ERROR_INFORMATION_DATA_TYPE = 3006


# ---------------------------------------------------------------------------
# IJT Tightening type NodeIds
# ---------------------------------------------------------------------------
class IJTTighteningTypes:
    """
    Type local IDs within the IJT Tightening namespace.
    Full NodeId: ua.NodeId(IJTTighteningTypes.X, ns_indices[NS_IJT_TIGHTENING])
    Source: Opc.Ua.Ijt.Tightening.NodeSet2.xml in NodesetFiles/,
            cross-checked with namespace_helper_t.h
            (defined there as OpcUaId_iTighteningToolParametersType — note lowercase 'i' is a typo).
    """

    # Parameters interface for tightening tool assets
    ITIGHTENING_TOOL_PARAMETERS_TYPE = 1003


# ---------------------------------------------------------------------------
# DI (Device Integration) type NodeIds
# ---------------------------------------------------------------------------
class DITypes:
    """
    Type local IDs within the DI namespace.
    Full NodeId: ua.NodeId(DITypes.X, ns_indices[NS_DI])
    Source: Opc.Ua.Di.NodeSet2.xml in NodesetFiles/.
    """

    DEVICE_TYPE = 1002
    FUNCTIONAL_GROUP_TYPE = 1005
    IOPERATION_COUNTER_TYPE = 480
    IDEVICE_HEALTH_TYPE = 15051


# ---------------------------------------------------------------------------
# Machinery type NodeIds
# ---------------------------------------------------------------------------
class MachineryTypes:
    """
    Type local IDs within the Machinery namespace.
    Full NodeId: ua.NodeId(MachineryTypes.X, ns_indices[NS_MACHINERY])
    Source: Opc.Ua.Machinery.NodeSet2.xml in NodesetFiles/.
    """

    MACHINERY_OPERATION_COUNTER_TYPE = 1009
    MACHINERY_LIFETIME_COUNTER_TYPE = 1015
    MACHINE_IDENTIFICATION_TYPE = 1012
    MACHINERY_COMPONENT_IDENTIFICATION_TYPE = 1005
    MONITORING_TYPE = 1014
    MACHINERY_ITEM_STATE_TYPE = 1002
    NOTIFICATIONS_TYPE = 1017


class MachineryStates:
    """Standard state object IDs from the Machinery NodeSet, not enum values."""

    NOT_AVAILABLE = 5005
    OUT_OF_SERVICE = 5004
    NOT_EXECUTING = 5007
    EXECUTING = 5006


# ---------------------------------------------------------------------------
# Machinery/Result type NodeIds
# ---------------------------------------------------------------------------
class MachineryResultTypes:
    """
    Type local IDs within the Machinery/Result namespace.
    Full NodeId: ua.NodeId(MachineryResultTypes.X, ns_indices[NS_MACH_RESULT])
    """

    RESULT_MANAGEMENT_TYPE = 1004
    RESULT_READY_EVENT_TYPE = 1002


# ---------------------------------------------------------------------------
# ResultType enum (SimulateSingleResult argument)
# ---------------------------------------------------------------------------
class ResultType:
    """
    Result type values for the SimulateSingleResult method's resultType argument.
    Source: server C++ ResultType enum.
    """

    SIMPLE_OK_RESULT = 0
    ONE_STEP_OK_RESULT = 1
    MULTI_STEP_OK_RESULT = 2
    MULTI_STEP_NOK_FAILING_STEP = 3
    MULTI_STEP_NOK_TOOL_TRIGGER_LOST = 4
    SINGLE_QUALITY_RESULT = 5
    SINGLE_VISION_RESULT = 6
    EMPTY_SINGLE_RESULT = 7
    ALL_BASIC: list[int] = [0, 1, 2, 3, 4]
    MULTI_STEP: list[int] = [2, 3, 4]


# ---------------------------------------------------------------------------
# JoiningProcess and Result classification domains
# ---------------------------------------------------------------------------
class JoiningProcessClassification(Enum):
    """JoiningProcessMetaData.Classification values defined by OPC 40450-1."""

    OTHER = 1
    PROGRAM = 2
    SYNC = 3
    BATCH = 4
    JOB = 5


JOINING_PROCESS_CLASSIFICATION_NAMES: dict[JoiningProcessClassification, str] = {
    JoiningProcessClassification.PROGRAM: "single",
    JoiningProcessClassification.SYNC: "sync",
    JoiningProcessClassification.BATCH: "batch",
    JoiningProcessClassification.JOB: "job",
}
JOINING_PROCESS_CLASSIFICATION_VALUES: dict[str, JoiningProcessClassification] = {
    name: value for value, name in JOINING_PROCESS_CLASSIFICATION_NAMES.items()
}


def parse_joining_process_classification(value: object) -> JoiningProcessClassification | None:
    """Convert an OPC UA wire value to the joining-process classification domain."""
    if value is None or isinstance(value, bool):
        return None
    raw = getattr(value, "Value", value)
    raw = getattr(raw, "value", raw)
    if isinstance(raw, bool):
        return None
    try:
        return JoiningProcessClassification(int(raw))
    except (TypeError, ValueError):
        return None


def joining_process_classification_name(value: object) -> str:
    """Return the result-workflow key associated with a process classification."""
    classification = parse_joining_process_classification(value)
    if classification is None:
        return ""
    return JOINING_PROCESS_CLASSIFICATION_NAMES.get(classification, "")


def joining_process_classification_value(name: str | None) -> JoiningProcessClassification | None:
    """Return the process classification associated with a result-workflow key."""
    if not name:
        return None
    return JOINING_PROCESS_CLASSIFICATION_VALUES.get(str(name).strip().lower())


class ResultClassification:
    """
    Valid ResultClassification enum values per OPC 40450-1 §9 (ResultMetaDataType).
    Defines the *type* of result, not its quality.
    Source: Opc.Ua.Ijt.Base.NodeSet2.xml, enum ResultClassificationEnumeration.
    NOTE: these are intentionally different from ResultEvaluation.
    """

    UNDEFINED = 0
    SINGLE_RESULT = 1
    SYNC_RESULT = 2
    BATCH_RESULT = 3
    JOB_RESULT = 4
    STITCHING_RESULT = 5
    INTERVENTION_RESULT = 6
    TEXT_RESULT = 7
    VALID_VALUES: set[int] = {0, 1, 2, 3, 4, 5, 6, 7}


# Canonical, single-source mapping between ResultClassification enum values and
# the lower-case profile/config keys used by target server profiles, discovery
# output and the trigger adapters.  Every consumer must use these helpers so a
# classification can never be mapped to two different names.
RESULT_CLASSIFICATION_NAMES: dict[int, str] = {
    ResultClassification.SINGLE_RESULT: "single",
    ResultClassification.SYNC_RESULT: "sync",
    ResultClassification.BATCH_RESULT: "batch",
    ResultClassification.JOB_RESULT: "job",
    ResultClassification.STITCHING_RESULT: "stitching",
    ResultClassification.INTERVENTION_RESULT: "intervention",
    ResultClassification.TEXT_RESULT: "text",
}

RESULT_CLASSIFICATION_VALUES: dict[str, int] = {name: value for value, name in RESULT_CLASSIFICATION_NAMES.items()}


def result_classification_name(value: int | None) -> str:
    """Return the canonical profile key for a ResultClassification value.

    Returns an empty string for ``None``, ``Undefined`` and unknown values so
    callers can fall back deterministically instead of guessing.
    """
    if value is None or isinstance(value, bool):
        return ""
    return RESULT_CLASSIFICATION_NAMES.get(int(value), "")


def result_classification_value(name: str | None) -> int | None:
    """Return the ResultClassification enum value for a canonical profile key."""
    if not name:
        return None
    return RESULT_CLASSIFICATION_VALUES.get(str(name).strip().lower())


# ---------------------------------------------------------------------------
# ResultEvaluation enum
# ---------------------------------------------------------------------------
class ResultEvaluation:
    """Valid ResultEvaluation enum values per IJT Base spec."""

    UNDEFINED = 0
    OK = 1
    NOK = 2
    NOT_DECIDABLE = 3
    VALID_VALUES: set[int] = {0, 1, 2, 3}


# ---------------------------------------------------------------------------
# ResultState enum
# ---------------------------------------------------------------------------
class ResultState:
    """Valid ResultState enum values per OPC 40001-101 Machinery Result (ResultMetaDataType)."""

    UNDEFINED = 0
    COMPLETED = 1
    PROCESSING = 2
    ABORTED = 3
    FAILED = 4
    VALID_VALUES: set[int] = {0, 1, 2, 3, 4}
    VALID_TERMINAL_STATES: set[int] = {1, 3, 4}


# ---------------------------------------------------------------------------
# SimulateEventType — event type identifiers for SimulateEvents methods
# ---------------------------------------------------------------------------
class SimulateEventType:
    """
    Event type identifiers for the SimulateEvents and SimulateBulkEvents methods.
    These are server-internal enum values (not OPC UA NodeIds).
    Source: SDK_Application/events/event_simulation_t.h.
    """

    GENERIC_EVENT = 0

    # Asset/tool state
    ASSET_CONNECTED = 1
    ASSET_DISCONNECTED = 2
    ASSET_ENABLED = 3
    ASSET_DISABLED = 4
    ASSET_OVERHEATED = 5
    ASSET_STARTED = 6
    ASSET_STOPPED = 7
    ASSET_LOCATION_IN_ZONE = 8
    ASSET_LOCATION_OUT_OF_ZONE = 9

    # Asset/tool errors
    ASSET_MISSING_ERROR = 10
    ASSET_INVALID_ERROR = 11
    ASSET_INCOMPATIBLE_ERROR = 12
    ASSET_NOT_AVAILABLE_ERROR = 13

    # Software
    SOFTWARE_MISSING_ERROR = 14
    SOFTWARE_INVALID_ERROR = 15
    SOFTWARE_INCOMPATIBLE_ERROR = 16
    SOFTWARE_NOT_AVAILABLE_ERROR = 17

    # Certificate
    CERTIFICATE_EXPIRY_WARNING = 18
    CERTIFICATE_EXPIRED_ERROR = 19
    CERTIFICATE_INVALID_ERROR = 20
    CERTIFICATE_NOT_AVAILABLE_ERROR = 21
    CERTIFICATE_ERROR = 22

    # License
    LICENSE_EXPIRY_WARNING = 23
    LICENSE_EXPIRED_ERROR = 24
    LICENSE_INVALID_ERROR = 25
    LICENSE_INCOMPATIBLE_ERROR = 26
    LICENSE_NOT_AVAILABLE_ERROR = 27
    LICENSE_ASSET_DISABLED_ERROR = 28

    # Process/entity lifecycle
    SELECTED_PROCESS = 29
    SELECTED_ENTITY = 30
    STARTED_ENTITY = 31
    STOPPED_ENTITY = 32
    NOT_AVAILABLE_ENTITY_ERROR = 33
    NOT_SUPPORTED_ENTITY_ERROR = 34
    ADDED_ENTITY = 35
    REMOVED_ENTITY = 36
    UPDATED_ENTITY = 37

    # Identifier/entity validation
    RECEIVED_ENTITY = 38
    ACCEPTED_ENTITY = 39
    REJECTED_ENTITY = 40
    MISSING_ENTITY_ERROR = 41
    INVALID_ENTITY_ERROR = 42
    INCOMPATIBLE_ENTITY_ERROR = 43
    RECEIVED_AND_ACCEPTED = 44
    RECEIVED_AND_REJECTED = 45
    RECEIVED_INVALID_AND_REJECTED = 46

    # Configuration/system/user/maintenance
    CONFIGURATION_CHANGED = 47
    UNACKNOWLEDGED_RESULTS = 48
    DATA_VALIDATION_FAILURE_ERROR = 49
    INPUT_VALIDATION_FAILURE_ERROR = 50
    THRESHOLD_VIOLATION_RESOLVED = 51
    USER_LOGGED_IN = 52
    USER_LOGGED_OUT = 53
    CALIBRATION_DUE = 54
    SERVICE_DUE = 55
    CONNECTION_FAILURE = 56
    BAD_CONFIGURATION = 57
    OUT_OF_RESOURCES = 58
    MAINTENANCE_INFO = 59
    TESTING_MODE = 60

    # Compatibility aliases used by existing tests and reports.
    TOOL_CONNECTED = ASSET_CONNECTED
    TOOL_DISCONNECTED = ASSET_DISCONNECTED
    TOOL_ENABLED = ASSET_ENABLED
    TOOL_OVERHEATED = ASSET_OVERHEATED
    TOOL_STARTED = ASSET_STARTED
    TOOL_STOPPED = ASSET_STOPPED
    TOOL_LOCATION_IN_ZONE = ASSET_LOCATION_IN_ZONE
    TOOL_LOCATION_OUT_OF_ZONE = ASSET_LOCATION_OUT_OF_ZONE
    TOOL_MISSING_ERROR = ASSET_MISSING_ERROR
    TOOL_INVALID_ERROR = ASSET_INVALID_ERROR
    TOOL_INCOMPATIBLE_ERROR = ASSET_INCOMPATIBLE_ERROR
    TOOL_NOT_AVAILABLE_ERROR = ASSET_NOT_AVAILABLE_ERROR
    TOOL_SOFTWARE_MISSING = SOFTWARE_MISSING_ERROR
    TOOL_SOFTWARE_INVALID = SOFTWARE_INVALID_ERROR
    TOOL_SOFTWARE_INCOMPATIBLE = SOFTWARE_INCOMPATIBLE_ERROR
    TOOL_SOFTWARE_NOT_AVAILABLE = SOFTWARE_NOT_AVAILABLE_ERROR
    CERTIFICATE_EXPIRED = CERTIFICATE_EXPIRED_ERROR
    CERTIFICATE_NOT_AVAILABLE = CERTIFICATE_NOT_AVAILABLE_ERROR
    TOOL_LICENSE_DISABLED_ERROR = LICENSE_ASSET_DISABLED_ERROR
    PROGRAM_SELECTED = SELECTED_PROCESS
    JOINT_SELECTED = SELECTED_ENTITY
    EXECUTION_STARTED = STARTED_ENTITY
    EXECUTION_STOPPED = STOPPED_ENTITY
    JOINT_NOT_AVAILABLE = NOT_AVAILABLE_ENTITY_ERROR
    JOINT_NOT_SUPPORTED = NOT_SUPPORTED_ENTITY_ERROR
    ADDED_JOINT = ADDED_ENTITY
    REMOVED_JOINT = REMOVED_ENTITY
    UPDATED_JOINT = UPDATED_ENTITY
    RECEIVED_IDENTIFIER = RECEIVED_ENTITY
    ACCEPTED_IDENTIFIER = ACCEPTED_ENTITY
    REJECTED_IDENTIFIER = REJECTED_ENTITY
    MISSING_PROGRAM = MISSING_ENTITY_ERROR
    INVALID_PROGRAM = INVALID_ENTITY_ERROR
    INCOMPATIBLE_PROGRAM = INCOMPATIBLE_ENTITY_ERROR
    CALIBRATION_ERROR = MAINTENANCE_INFO
    CAPABILITY_TEST_ACTIVATED = TESTING_MODE

    ALL_KNOWN: list[tuple[int, str]] = [
        (ASSET_CONNECTED, "ASSET_CONNECTED"),
        (ASSET_DISCONNECTED, "ASSET_DISCONNECTED"),
        (ASSET_ENABLED, "ASSET_ENABLED"),
        (ASSET_DISABLED, "ASSET_DISABLED"),
        (ASSET_OVERHEATED, "ASSET_OVERHEATED"),
        (ASSET_STARTED, "ASSET_STARTED"),
        (ASSET_STOPPED, "ASSET_STOPPED"),
        (ASSET_LOCATION_IN_ZONE, "ASSET_LOCATION_IN_ZONE"),
        (ASSET_LOCATION_OUT_OF_ZONE, "ASSET_LOCATION_OUT_OF_ZONE"),
        (ASSET_MISSING_ERROR, "ASSET_MISSING_ERROR"),
        (ASSET_INVALID_ERROR, "ASSET_INVALID_ERROR"),
        (ASSET_INCOMPATIBLE_ERROR, "ASSET_INCOMPATIBLE_ERROR"),
        (ASSET_NOT_AVAILABLE_ERROR, "ASSET_NOT_AVAILABLE_ERROR"),
        (SOFTWARE_MISSING_ERROR, "SOFTWARE_MISSING_ERROR"),
        (SOFTWARE_INVALID_ERROR, "SOFTWARE_INVALID_ERROR"),
        (SOFTWARE_INCOMPATIBLE_ERROR, "SOFTWARE_INCOMPATIBLE_ERROR"),
        (SOFTWARE_NOT_AVAILABLE_ERROR, "SOFTWARE_NOT_AVAILABLE_ERROR"),
        (CERTIFICATE_EXPIRY_WARNING, "CERTIFICATE_EXPIRY_WARNING"),
        (CERTIFICATE_EXPIRED_ERROR, "CERTIFICATE_EXPIRED_ERROR"),
        (CERTIFICATE_INVALID_ERROR, "CERTIFICATE_INVALID_ERROR"),
        (CERTIFICATE_NOT_AVAILABLE_ERROR, "CERTIFICATE_NOT_AVAILABLE_ERROR"),
        (CERTIFICATE_ERROR, "CERTIFICATE_ERROR"),
        (LICENSE_EXPIRY_WARNING, "LICENSE_EXPIRY_WARNING"),
        (LICENSE_EXPIRED_ERROR, "LICENSE_EXPIRED_ERROR"),
        (LICENSE_INVALID_ERROR, "LICENSE_INVALID_ERROR"),
        (LICENSE_INCOMPATIBLE_ERROR, "LICENSE_INCOMPATIBLE_ERROR"),
        (LICENSE_NOT_AVAILABLE_ERROR, "LICENSE_NOT_AVAILABLE_ERROR"),
        (LICENSE_ASSET_DISABLED_ERROR, "LICENSE_ASSET_DISABLED_ERROR"),
        (SELECTED_PROCESS, "SELECTED_PROCESS"),
        (SELECTED_ENTITY, "SELECTED_ENTITY"),
        (STARTED_ENTITY, "STARTED_ENTITY"),
        (STOPPED_ENTITY, "STOPPED_ENTITY"),
        (NOT_AVAILABLE_ENTITY_ERROR, "NOT_AVAILABLE_ENTITY_ERROR"),
        (NOT_SUPPORTED_ENTITY_ERROR, "NOT_SUPPORTED_ENTITY_ERROR"),
        (ADDED_ENTITY, "ADDED_ENTITY"),
        (REMOVED_ENTITY, "REMOVED_ENTITY"),
        (UPDATED_ENTITY, "UPDATED_ENTITY"),
        (RECEIVED_ENTITY, "RECEIVED_ENTITY"),
        (ACCEPTED_ENTITY, "ACCEPTED_ENTITY"),
        (REJECTED_ENTITY, "REJECTED_ENTITY"),
        (MISSING_ENTITY_ERROR, "MISSING_ENTITY_ERROR"),
        (INVALID_ENTITY_ERROR, "INVALID_ENTITY_ERROR"),
        (INCOMPATIBLE_ENTITY_ERROR, "INCOMPATIBLE_ENTITY_ERROR"),
        (RECEIVED_AND_ACCEPTED, "RECEIVED_AND_ACCEPTED"),
        (RECEIVED_AND_REJECTED, "RECEIVED_AND_REJECTED"),
        (RECEIVED_INVALID_AND_REJECTED, "RECEIVED_INVALID_AND_REJECTED"),
        (CONFIGURATION_CHANGED, "CONFIGURATION_CHANGED"),
        (UNACKNOWLEDGED_RESULTS, "UNACKNOWLEDGED_RESULTS"),
        (DATA_VALIDATION_FAILURE_ERROR, "DATA_VALIDATION_FAILURE_ERROR"),
        (INPUT_VALIDATION_FAILURE_ERROR, "INPUT_VALIDATION_FAILURE_ERROR"),
        (THRESHOLD_VIOLATION_RESOLVED, "THRESHOLD_VIOLATION_RESOLVED"),
        (USER_LOGGED_IN, "USER_LOGGED_IN"),
        (USER_LOGGED_OUT, "USER_LOGGED_OUT"),
        (CALIBRATION_DUE, "CALIBRATION_DUE"),
        (SERVICE_DUE, "SERVICE_DUE"),
        (CONNECTION_FAILURE, "CONNECTION_FAILURE"),
        (BAD_CONFIGURATION, "BAD_CONFIGURATION"),
        (OUT_OF_RESOURCES, "OUT_OF_RESOURCES"),
        (MAINTENANCE_INFO, "MAINTENANCE_INFO"),
        (TESTING_MODE, "TESTING_MODE"),
    ]

    USE_CASES: dict[str, list[tuple[int, str]]] = {
        "asset_state": ALL_KNOWN[0:9],
        "asset_error": ALL_KNOWN[9:13],
        "software": ALL_KNOWN[13:17],
        "certificate": ALL_KNOWN[17:22],
        "license": ALL_KNOWN[22:28],
        "process_entity_lifecycle": ALL_KNOWN[28:37],
        "identifier_entity_validation": ALL_KNOWN[37:46],
        "configuration_system_user_maintenance": ALL_KNOWN[46:60],
    }

    REPORTED_VALUE_TYPES: set[int] = {
        ASSET_OVERHEATED,
        THRESHOLD_VIOLATION_RESOLVED,
    }

    # Representative cross-section for parametrised tests (one per category)
    REPRESENTATIVE: list[tuple] = [
        (1, "TOOL_CONNECTED"),
        (6, "TOOL_STARTED"),
        (13, "TOOL_NOT_AVAILABLE_ERROR"),
        (18, "CERTIFICATE_EXPIRY_WARNING"),
        (23, "LICENSE_EXPIRY_WARNING"),
        (29, "PROGRAM_SELECTED"),
        (31, "EXECUTION_STARTED"),
        (38, "RECEIVED_IDENTIFIER"),
        (47, "CONFIGURATION_CHANGED"),
    ]


# ---------------------------------------------------------------------------
# Legacy NsIndices class kept for backwards-compatibility
# ---------------------------------------------------------------------------
class NsIndices:
    """
    Container for resolved namespace indices (legacy approach).
    Prefer the ns_indices dict fixture from conftest.py in new tests.
    """

    __slots__ = (
        "opc_ua",
        "di",
        "amb",
        "ia",
        "machinery",
        "mach_result",
        "ijt_base",
        "ijt_tightening",
        "app",
    )

    def __init__(self) -> None:
        self.opc_ua = -1  # resolved dynamically
        self.di = 0
        self.amb = 0
        self.ia = 0
        self.machinery = 0
        self.mach_result = 0
        self.ijt_base = 0
        self.ijt_tightening = 0
        self.app = 0

    async def resolve_all(self, client) -> None:
        """Resolve every namespace index from the server's NamespaceArray."""
        self.opc_ua = await client.get_namespace_index(NS_OPC_UA)
        self.di = await client.get_namespace_index(NS_DI)
        self.amb = await client.get_namespace_index(NS_AMB)
        self.ia = await client.get_namespace_index(NS_IA)
        self.machinery = await client.get_namespace_index(NS_MACHINERY)
        self.mach_result = await client.get_namespace_index(NS_MACH_RESULT)
        self.ijt_base = await client.get_namespace_index(NS_IJT_BASE)
        self.ijt_tightening = await client.get_namespace_index(NS_IJT_TIGHTENING)
        self.app = await client.get_namespace_index(NS_APP)
