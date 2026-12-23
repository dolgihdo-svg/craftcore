# Build workflows and evidence

| Format | Mechanism | Current installation status |
|---|---|---|
| APK | Registered apk action; isolated Android container | Unavailable: recipe/install/evidence pending |
| MSI | Registered msi action; isolated Wine/.NET/WiX container | Unavailable: recipe/install/evidence pending |
| EXE | Existing provider-driven Go cross-compilation | Unavailable: Go visibility/evidence pending |

APK and MSI are optional toolchains. The backend reads their exact repository
reference and digest from protected installation state once per attempt. With
an explicit state location, missing/unsafe state never falls back to legacy
images. Missing components fail before admission, snapshot or Docker execution.
The runtime does not pull images or install toolchains on demand.

The container actions snapshot a bounded Workspace tree, disable network,
apply resource/time limits and validate the requested output. APK result bytes
are capped at 100 MiB and its writable tree at 2 GiB; MSI result bytes at 64 MiB
and tree at 512 MiB. Output paths reject traversal and excessive components.
APK validation checks ZIP structure and signature/package/alignment evidence;
MSI validation checks its container signature. These checks are not certification
that an application installs or behaves correctly on a device.

APK needs preprepared offline Gradle dependency material; its reproducible
contents and source approvals remain open. MSI needs an installed image with
verified provenance. EXE is not a separate generic Tool: an agent uses the
available Go toolchain through its governed execution path. No operator build
orchestration is supplied by these workflows.

There are no independently reproduced clean-install build examples in this
candidate. No example binary, signing credential, account or private project
is bundled. Future evidence must identify preparation, minimal build and
artifact validation for each claimed format, distinguish executor-level from
Run-level tests, and record device-side checks only when actually performed.
Until then no format is claimed Supported (verified), and no installation
command or availability promise should be inferred from these executors.

## Frontend third-party attribution

The official `build:web:public` profile publishes `third-party/index.html`,
`third-party/NPM-NOTICES.txt` and `third-party/CC-BY-4.0.txt` alongside the
browser assets. The generated entry page links to the notice index. nginx
serves these static files from the same public output root. The private build
profile is unchanged. Missing documents, a changed public npm lock, or changed
notice bytes fail the public build until the reviewed FRONTEND-NOTICES.json
snapshot is updated. Dependency updates require notice review, not just a new
hash. This delivery mechanism does not itself establish legal clearance;
see [third-party requirements](../THIRD_PARTY_NOTICES.md).
