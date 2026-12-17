# OPC UA IJT Server Simulator Change Log

## 2026-12-17

1. Refreshed the Windows and Linux simulator packages to version 1.20 on the updated OPC UA server stack.
2. Updated derived event data type attribute lookups and user identity permission handler signatures for stack compatibility.
3. Verified certificate `AuthorityKeyIdentifier` generation, Windows and Linux native and Docker smoke checks, all four OPC UA security suites, and the full repository test suite (34/34 suites passed, with two known simulator core-model checks marked `xfail`).

## 2026-12-05

1. Refreshed the Windows and Linux simulator packages.
2. Improved certificate resource cleanup and error handling for X.509 user sign-in.
3. Cleaned up and formatted simulator code and updated related tests.

## 2026-11-28

1. Refreshed the Windows and Linux simulator packages.
2. Updated Tool `MachineryItemState` connection handling. Reconnection restores Good quality for the retained state without inferring a new activity state.
3. Improved validation of string array arguments in identifier and I/O signal methods, rejecting incorrect array types and null elements.
4. Tightened numeric string validation in simulator configuration and model version comparisons to reject malformed or out-of-range values.

## 2026-11-15

1. Updated the Windows and Linux simulator packages to the 1.19.0 version series.
2. Improved asset validation across joining process, joint, and asset methods. Calls with an unknown `ProductInstanceUri` are now rejected before any counter, selection, or joint state changes occur or results and events are published.
3. Preserved optional empty `ProductInstanceUri` support for `GetJoiningProcessList`, `GetJointList`, and `GetJoint` (defaulting to the primary controller), while still rejecting unknown non-empty values.
4. Improved server startup, shutdown, and asset lifecycle reliability during restarts and configuration updates.
5. Multiple bug fixes, stability improvements, and optimizations.

## 2026-11-02

1. Refreshed the Windows and Linux simulator packages using the updated build tools.
2. Updated Windows builds to Visual Studio 2026 and fixed Linux builds with newer compilers and CMake.
3. Linked the required OpenSSL support libraries statically in Linux builds to avoid additional runtime installations.
4. Set Ubuntu 26.04 LTS as the supported Linux baseline; older distributions are no longer supported.
5. Verified both packages through native Windows and Linux Docker smoke tests.

## 2026-10-20

1. Updated the Windows and Linux simulator packages with joint hardening, method notification updates, and stability improvements.
2. Hardened `JointDesign` data type conversion so empty optional vectors (`JointDesignContent`, `JointComponentIdList`) are treated as omitted fields rather than returning an error.
3. Improved `SendJoint`, `DeleteJoint`, and `SelectJoint` methods to validate asset and process handler prerequisites before modifying catalog or selection state, eliminating premature mutation and destructive pseudo-rollback.
4. Refined `DeselectJoint` to clear global fallback selection only when no product selections remain.
5. Hardened `EnableAsset` to reject assets missing an `Enabled` variable with an explicit status, while logging post-update notification failures without failing completed state updates.
6. Refined `SelectJoiningProcess` to commit selection before notification emission and log notification failures without failing the completed method.

## 2026-10-19

1. Updated the Windows and Linux simulator packages with server hardening and stability improvements.
2. Decoupled status-check macro double-evaluations across result simulation, method handlers, and common system data components.
3. Added null-pointer guards and status checks across asset creation, result processing, and event notifications.
4. Enhanced server thread teardown safety and connection lifecycle recovery.
5. Aligned battery `Capacity` physical quantity metadata with the IJT Base specification (`OTHER`, numeric value `0`) while retaining `Ah` engineering units (`4279624`), and verified `NominalVoltage` engineering units in volts (`5655636`).

## 2026-10-15

1. Updated the Windows and Linux simulator packages to the 1.18.0 version series.
2. Improved `RequestResults` input validation. The method now rejects non-finite floating-point values (such as NaN or infinity) for duration arguments with an explicit `BadInvalidArgument` status, preventing unexpected server behavior.
3. Fixed asset I/O signal handling. Asset monitoring and signal methods now cleanly handle null and empty signal arrays, preventing client deserialization errors on assets without configured digital I/O.
4. Improved server startup and shutdown reliability. Network sockets and background tasks are now released immediately upon shutdown, preventing "port already in use" errors when test scripts rapidly restart the simulator.
5. Improved event and condition catalog stability. Event type definitions and conditions remain consistent across multi-station simulation setups without dropped notifications or missing event fields.
6. Enhanced result data integrity. Step results, counter updates, and trace metadata consistently preserve mandatory identifiers and timestamps during concurrent client queries.
7. Multiple bug fixes, stability improvements, and packaging optimizations.

## 2026-10-10

1. Updated the Windows and Linux simulator packages to the 1.17.0 version series.
2. Improved joining process counter methods. Set, increment, decrement and reset now update the counter of the targeted joining process and keep count and size consistent.
3. Counter changes and resets now create intervention results with counter values that match the joining process state.
4. Improved result publication so the latest result and its history are published consistently, and errors in nested result copies are reported instead of ignored.
5. Improved trace data consistency by using deterministic trace point indexes in simulated joining results.
6. Hardened UserName sign-in. User names and passwords are now compared using every byte, so a hidden null character cannot match a shorter configured value.
7. Improved validation of simulator data and user identity files. Invalid field types, non-finite numbers and malformed unsigned values are now rejected with clear log messages.
8. Multiple bug fixes and optimizations.

## 2026-10-06

1. Updated the Windows and Linux simulator packages to the 1.16.0 version series.
2. Added standard MachineryItemState status for Tool assets under Monitoring/Status, with NotAvailable, OutOfService, NotExecuting, and Executing states. CurrentState.Id identifies the corresponding state in the Machinery namespace.
3. Updated selected joining simulation to publish Executing during a cycle and return to NotExecuting on completion. Successful result creation increments the target Tool's OperationCycleCounter once.
4. Improved Tool disconnect handling so retained MachineryItemState values have BadNoCommunication quality. Reconnection requires a fresh state update before quality returns to Good.

## 2026-09-11

1. Refactored the Linux simulator Docker build to a production-grade multi-stage architecture using an ephemeral BusyBox stage to extract the server archive, eliminating all `apt-get` external package downloads during container build.
2. Fixed cold Docker build timeouts caused by corporate firewalls or proxy rules blocking outbound HTTP (port 80) traffic to Ubuntu archive package mirrors.
3. Hardened Docker container security compliant with CIS Docker Benchmarks by executing as dedicated non-root user `opcua` (UID/GID 10001) and eliminating duplicate layer storage bloat via `COPY --chown=10001:10001`.
4. Synchronized `docker-compose.yml` healthcheck with Dockerfile using native Bash `/dev/tcp` with a 3-second timeout, resolving `nc: not found` container health check failures.
5. Improved entrypoint IP resolution by removing the `host.docker.internal` gateway address trap and ensuring clean discovery fallback across isolated and bridge networks.

## 2026-06-03

1. Updated the simulator version to 1.15.0.
2. Updated joint simulation logic to load GetJointList dynamically based on the list of Joining Programs returned from GetJoiningProcessList.
3. Updated SendJoint logic to overwrite only new fields set and retain existing fields if Client does not send all fields.

## 2026-05-19

1. Updated the simulator version to 1.14.0.
2. Added user identity validation. The simulator now accepts UserName and password sign-in and X.509 certificate sign-in, in addition to Anonymous access.
3. Added a configurable user file `user_identity_configuration.json` next to the server binary, where users, passwords or X.509 SHA-1 thumbprints, and assigned roles can be configured for the simulator.
4. Removed the deprecated `Basic128Rsa15` and `Basic256` security policies from the simulator endpoints.
5. UserName and X.509 user credentials are now always encrypted on the wire, including on no-security endpoints.
6. Improved shutdown behavior. The simulator now stops cleanly on Ctrl+C on Windows and on SIGINT/SIGTERM on Linux.
7. Updated the OpenSSL crypto wrapper to support current OpenSSL 1.1.1, 3.0, 3.1, and 3.5 releases.
8. Multiple bug fixes and optimizations.

## 2026-05-06

1. Updated the simulator version to 1.13.0.
2. Added retained `JoiningSystemConditionType` simulation through the new `SimulateConditions(EventType)` method under `SimulateEventsAndConditions`.
3. Added support for standard OPC UA condition method flows on simulated conditions, including Acknowledge, Confirm, AddComment, Enable, Disable, and ConditionRefresh.
4. Improved event and condition simulation coverage so the simulator event type catalogue can be raised as simple `JoiningSystemEventType` events or retained `JoiningSystemConditionType` conditions.
5. Improved condition class and subclass metadata handling for condition notifications.
6. Added local root-runner Docker smoke coverage for the Linux package ZIP.
7. Multiple bug fixes and optimizations.

## 2026-05-04

1. Improved joining process simulation so select, start, abort, reset, and counter operations use the configured simulated joining process data more consistently.
2. Added intervention result simulation for joining process counter changes, reset, and abort operations, including related batch and job result updates where applicable.
3. Improved joining process event simulation for selected and stopped joining process scenarios.
4. Improved validation for product instance URIs in simulator method calls. Methods now return clearer method status information when a required product instance URI is empty or invalid.
5. Improved result trace data consistency by avoiding trace point indexes when trace data is not present.
6. Multiple bug fixes and optimizations.

## 2026-05-02

1. Corrected the `SetJoiningProcessSize` input argument name from `CounterSize` to `MaxCounterSize` to match the released IJT NodeSet.
2. Improved validation and status reporting for asset methods such as `SetIOSignals`, `GetIOSignals`, identifier methods, and `SetTime`. Invalid product instance URIs, unknown signal IDs, and invalid argument values now return clearer method status information instead of generic unexpected errors.
3. Corrected the AssetManagement `MethodSet` TypeDefinition to use the IJT asset method set type.
4. Improved `RequestResults` behavior when a requested-results simulation is already active.
5. Improved NOK result simulation with deterministic error information for failing-step scenarios.
6. Multiple bug fixes and optimizations.

## 2026-04-23

1. Fixed delays in result variable updates. When results arrive in quick succession, the server now waits only the minimum necessary time between updates instead of always waiting the full interval. Connected clients will see result data appear more promptly.
2. Fixed server startup and shutdown responsiveness. The server now becomes ready faster after launch and stops more cleanly on shutdown, reducing the time clients need to wait.
3. Fixed a rare issue where a simulation start or stop command could appear unresponsive due to a timing gap in state change handling.
4. Multiple implementation bug fixes and improvements.

## 2026-04-21

1. Added a result cache so that recent results remain accessible for retrieval even after the result variables have been overwritten by newer results.
2. Updated simulation methods to run asynchronously. Method calls return immediately and simulation runs in the background so that clients are not blocked for the full duration.
3. Added missing `OutputSpecification` node to the PowerSupply asset.
4. Fixed linked assets not being correctly updated in the address space after unlinking.
5. Fixed `JoiningTraceDataType.ResultId` not matching the result's `ResultId`.
6. Fixed `StepResult.StartTimeOffset` missing or incorrect in result trace data.
7. Fixed `TracePointIndex` values in result trace data being reported incorrectly.
8. Fixed incorrect ordering of trace data for NOK results.
9. Fixed `FailingStepResultId` being reported incorrectly in step results.
10. Multiple bug fixes, stability improvements and optimizations.

## 2026-04-20

1. Added dynamic simulation to `OperationCycleCounter` for Tool assets based on new single result simulation.
2. Fixed reference type from `HasProperty` to `HasComponent` for the `PhysicalQuantity` of `JoiningDataVariableType` in multiple asset properties.
3. Fixed Sensor `MeasuredValue` node path that was incorrect and unreachable via address space browsing.
4. Fixed Battery `Capacity` engineering units that were incorrectly using current unit instead of Capacity Unit.
5. Multiple bug fixes and optimizations.

## 2026-04-17

1. Updated joining process and joint selection to be scoped per product so different clients no longer overwrite each other's active selection.
2. Updated asset simulation with consistent identifiers across server restarts and included them in result output.
3. Fixed multiple result simulation bugs around concurrency, missing callbacks, and incorrect associated entity data.
4. Multiple bug fixes and optimizations.

## 2026-04-02

1. Moved `Dockerfile` and added `docker-compose.yml` to the `Release2` directory. Previously this was inside the binary subfolder.
2. Embedded the Docker entrypoint script inline in the Dockerfile. This keeps Docker configuration in one file with no extra scripts to manage.
3. Added `tests/smoke_test.py`, a 10-check OPC UA sanity test covering TCP, session, namespaces, TighteningSystem, Simulations, ResultManagement, AssetManagement, JoiningProcessManagement, and JointManagement.
4. Added `.dockerignore` to keep the Docker image lean by excluding zip archives, PDFs, and docs.
5. Added missing interface for `Asset.Identification` `IJoiningAdditionalInformationType`.
6. Added native Linux binary package `OPC_UA_IJT_Server_Simulator_Linux.zip`. It runs on glibc 2.17+ Linux distributions without Wine or additional runtime dependencies.
7. Simplified Docker image from Wine-based startup to native Linux binary startup.
8. Multiple bugs, refactoring and optimizations.

## 2026-02-06

1. Added appropriate logs when the binary path is too long on Windows.

## 2025-12-05

1. Updated event simulation to support multiple events with different combinations.
2. Multiple refactoring and optimizations.

## 2025-10-28

1. Added support for Joint Management MVP.
   - Added `SendJoint`, `GetJoint`, `GetJointList`, `SelectJoint`, and `DeleteJoint`.
2. Fixed a few issues in the simulation of Job Results.
3. Multiple refactoring and optimizations.

## 2025-10-25

1. Updated Result Simulation to include final values in `JoiningResult.OverallResultValues`.
2. Added additional entities in `ResultMetaData.AssociatedEntities`.
3. Updated Asset Simulation to set the `ProductInstanceUri` as `ManufacturerUri/GUID`.
4. Multiple refactoring and optimizations.

## 2025-10-15

1. Updated `SimulateSingleResult` with input `0 - SIMPLE RESULT` to send empty `ResultContent` instead of `NULL`.

## 2025-10-10

1. Added `SendSimulatedBulkResults` to send bulk results without recreating.
2. Added `SimulateBulkEvents` for additional scenarios related to bulk events reported.
3. Added `UpdateResultVariables` flag in `SimulateBulkResults` to allow users to only generate Result Events in bulk simulation.
4. Added additional logging and enabled two-way references for combined results sent as references.
5. Updated `Usage_IJT_OPC_UA_Server_Simulator.pdf` based on the latest changes.
6. Multiple refactoring and optimizations.

## 2025-10-06

1. The new versions of OPC 40450-1 CS, Joining 1.01.0, and OPC 40451-1 CS, Tightening 2.00.1, were published.
2. Updated the IJT Server Simulator with the released NodeSet files.
3. Removed the pre-release `OPC_UA_IJT_Server_Simulator_New_RC_1.01.0.zip` because the primary simulator was updated with the released version.
4. The released simulator includes multiple features and enhancements:
   - Added 50+ event simulations in the existing `SimulateEvents` method.
   - Added simulation logic for `GetResultById`, `GetLatestResult`, and `RequestResults` methods.
   - `RequestResults` is useful for getting historical results using subscription instead of polling each result.
   - Added Engineering Units for relevant data with valid values.
   - Updated simulation of SYNC Result to be reported as parallel operation when sent as references compared to BATCH Result where partial results are sent sequentially.
   - Multiple bugs and optimizations.
5. Updated `Usage_IJT_OPC_UA_Server_Simulator.pdf` based on the latest changes.

## 2025-09-09

1. Added pre-release simulation logic for `GetResultById`, `GetLatestResult`, and `RequestResults` methods. Historical note: this was before the 1.01 NodeSet was released; the released simulator now uses the published NodeSet files.
2. Multiple bugs and optimizations.

## 2025-08-05

1. Uploaded `OPC_UA_IJT_Server_Simulator_New_RC_1.01.0.zip` based on OPC 40450-1 v1.01.0 pre-release. It was planned to be merged with `OPC_UA_IJT_Server_Simulator.zip` once the specification was published.

## 2025-07-04

1. Created a default Single Result on start-up for easier testing.
2. Updated Docker logic to log the correct `EndpointUrl` while running in Docker.
3. Minor optimizations.

## 2025-06-09

1. Added option to run the IJT Simulator as a Docker image.
2. Updated the steps in Sections 3 and 4 of `Usage_IJT_OPC_UA_Server_Simulator.pdf`.

## 2025-05-28

1. Renamed `SimulatedData.json` to `simulated_data.json`.
2. Updated the logic of simulation to include `JoiningSystem.Identification` properties from `simulated_data.json`.
3. Added `server_configuration.json` to change default values for Server Configuration data.
4. Updated the version of the Simulator to 1.5.0 and relevant RC file.
5. Minor bugs and optimizations.

## 2025-05-21

1. Added option to simulate Asset Identification Data from `SimulatedData.json`. This change is useful for changing the values for demonstrations.
2. Minor bugs and optimizations.

## 2025-04-09

1. Minor update to the BrowseName of the Tightening System object.
2. Minor bugs and optimizations.

## 2025-03-16

1. Corrected the `TighteningSystem.Identification.Description` value data type.
2. Corrected the Access Level of `TighteningSystem.Identification.Location` and `Asset.Identification.Location` from RO to RW.
3. Minor bugs and optimizations.

## 2025-02-24

1. Fixed a crash issue which occurs in rare scenarios due to Result variable updates.
2. Historical note: removed an earlier temporary `GetLatestResult` implementation. This was superseded by the released 1.01 simulator, which includes the current Machinery/Result `GetLatestResult` method.
3. Added some minor log lines and minor bugs and optimizations.

## 2025-02-13

1. Corrected the NamespaceIndex of the BrowseName for Results Folder.
2. Corrected the TypeDefinition of `MachineryBuildingBlocks` Folder Node from `FunctionalGroupType` to `FolderType`. Similar corrections were made for some other Folder nodes.
3. Minor bugs and optimizations.

## 2024-11-28

1. When combined results are sent, the data change elapsed time was faster than the minimum sampling interval. Due to this, the Result Variable in the address space was not receiving all the changes. This was fixed by checking that the elapsed time is greater than the minimum sampling interval supported by the server. This does not impact Result Events.
2. Minor bugs and optimizations.

## 2024-11-14

1. Corrected `CounterType` in JobResult from `TOTAL_JOINING_PROCESS_SIZE` to `OTHER`.
2. Added early test logic for `GetLatestResult`.
3. Added logging for input arguments received from `SendIdentifiers` method.

## 2024-10-31

1. Added simulated data for `GetJoiningProcessList` method.
2. Minor update while loading the NodeSet file so it takes the path relative to `application.exe` instead of `./`.
3. Minor bugs and optimizations.

## 2024-10-25

1. The `SequenceNumber` increments only for a SINGLE Result for easier demonstration. Batch, Job, and Sync results use the sequence number of the last tightening result.
2. Added an additional parameter in `SimulateBulkResults` to provide the time interval between each result.
3. Result Event Message contains `Classification:AssemblyType:Result:SequenceNumber` information for quick readability and testing.
4. Added simulator versioning for traceability and updated the simulator version to 1.2.0.
5. Minor bugs and optimizations.

## 2024-10-18

1. Added version information for the simulator.
2. Corrected the content of Quality and Vision Results, which are now sent as `ResultReadyEvent` instead of `JoiningSystemResultReadyEvent`.
3. Minor bugs and optimizations.

## 2024-10-05

1. Fixed an issue in the order of Job Result when child results are sent as references.

## 2024-10-04

1. Added an option to simulate results as references in both `SimulateBatch_or_Sync_Result` and `SimulateJobResult`. This option sends each child result separately.
2. Refactored Result Simulation Code.
3. Minor issues and optimizations.

## 2024-09-09

1. Added `SimulateBulkResults` method to simulate multiple single results.
2. Fixed multiple warnings and errors.
3. Minor bugs and optimizations.

## 2024-05-21

1. Corrected the TypeDefinition of a few Asset Variables from `BaseDataVariableType` to `JoiningDataVariableType`.
2. Added `PhysicalQuantity` and `EngineeringUnits` property to `CalibrationValue` and `SensorScale`.

## 2024-05-20

1. Minor issue fix related to duplicate asset references.

## 2024-04-29

1. Set the value to `NULL` for the following `ResultMetaData` properties:
   - `StepId`
   - `PartId`
   - `ExternalRecipeId`
   - `InternalRecipeId`
   - `ProductId`
   - `ExternalConfigurationId`
   - `InternalConfigurationId`
   - `JobId`
2. The above properties are recommended to be used from `ResultMetaData.AssociatedEntities`, which is the standardized encapsulation for all identifiers.
3. `HasTransferableDataOnFile`, `ResultUri`, and `FileFormat` are not applicable for a Result generated from a joining system because results are not reported as files.

## 2024-04-19

1. Formally released version of OPC UA SDK with new fixes.
2. Added logic for 12 commands that log input arguments on invocation as a test simulation.
3. Minor bugs and optimizations.

## 2024-03-10

1. Updated the formally released NodeSets.
2. Corrected the NamespaceIndex of `JoiningSystem->Identification`.
3. Minor bugs and optimizations.

## 2024-02-27

1. Updated the latest NodeSet based on all fixes for Release Candidate comments.
2. Added newer version of the OPC UA SDK.
3. Fixed issue related to method calls where `TrimmedString` was not converted internally when passed as an input argument.

## 2024-02-16

1. Updated the latest NodeSet based on all fixes for Release Candidate comments.
2. Added latest version of the OPC UA SDK UA 1.05 Concrete SubTypes.
3. Few minor bugs and optimizations.

## 2024-02-07

1. Integrated `MachineryLifetimeCounterType` as part of `IJoiningSystemAssetType`.
2. Added `ExtendedMetaData` in `JoiningResultMetaDataType`.
3. Added `AssociatedEntities` in `JoiningProcessMetaDataType`.
4. Updated `ResultCounter` and `SequenceNumber` from Integer to Unsigned Integers.
5. Enabled `RetransmissionQueue` for auto-recovery.
6. Few other bug fixes and optimizations.

## 2024-01-10

1. Added Over Temperature Event Simulation.
2. Few minor fixes and optimizations.

## 2023-12-19

1. Added some missing OPC UA References to `Asset->Health` object.
2. Corrected NodeIds for Simulation methods.

## 2023-12-08

1. Removed workarounds done to IJT NodeSets and code after issue resolutions in the OPC UA SDK.
2. Updated the latest NodeSet files with fixes for a few Release Candidate comments.

## 2023-12-05

1. Initial version.
2. The OPC UA Reference Server supports a few use cases of Results, Assets, Events, and the `EnableAsset` method.
3. Historical note: this initial version was based on OPC 40450-1 and OPC 40451-1 Release Candidate versions.
4. Few local changes were made to the NodeSet files to enable custom structures, which were planned to be upgraded later.
