# IJT C# Type Libraries

The `Types/` directory contains C# bindings for IJT and prerequisite companion-specification OPC UA data types:
- `UAModel.AMB`: Asset Management Base
- `UAModel.DI`: Device Integration
- `UAModel.IA`: Industrial Automation
- `UAModel.IJTBase`: Industrial Joining Technologies — Base (OPC 40450-1)
- `UAModel.IJTTightening`: Industrial Joining Technologies — Tightening (OPC 40451-1)
- `UAModel.Machinery`: Machinery Base (OPC 40001-1)
- `UAModel.MachineryResult`: Machinery Result Management (OPC 40001-3)

## Dual-Mode Build Architecture

The type libraries support two compilation models to ensure both modern development efficiency and backwards compatibility:

### 1. Modern Mode (default)
- **SDK version:** Defined in [Directory.Packages.props](../Directory.Packages.props).
- **Compile-Time Roslyn Source Generation:** The build supplies the included companion-spec `*.NodeSet2.xml` files as `AdditionalFiles` to the `OPCFoundation.NetStandard.Opc.Ua.SourceGeneration` package.
- **Target Frameworks:** `net10.0`.
- **Advantages:** Generates types from the included NodeSet2 files rather than maintaining a separate generated class set. The included NodeSets and generated output still require appropriate version and compatibility validation.

### 2. Legacy Vendor Profile (OPC Foundation SDK 1.5.x — `-p:OpcUaClientOnly=true`)
- **Compatibility types:** Builds the committed client-compatible types against the SDK version defined in [Types/Directory.Build.props](../Types/Directory.Build.props). This profile excludes `*.Classes.cs`.
- **Target Frameworks:** `net48`, `netstandard2.1`, `net6.0`, `net8.0`, `net9.0`.
- **Usage:** For consumers integrating with older vendor SDKs (e.g., Softing SDK 3.90).
- **Build command:**
  ```bash
  dotnet build Types/UAModel.IJTBase/UAModel.IJTBase.csproj -p:OpcUaClientOnly=true
  ```
