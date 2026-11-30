# Integration sources checked November 4, 2026

Primary sources:

- https://dev.bostondynamics.com/python/bosdyn-client/src/bosdyn/client/data_acquisition_store.html — QueryStoredCaptures, StoreImage, StoreMetadata; returns and argument types.
- https://dev.bostondynamics.com/protos/bosdyn/api/proto_reference.html — CaptureActionId, DataIdentifier, AssociatedMetadata and query semantics.
- https://dev.bostondynamics.com/docs/concepts/writing_services_for_data_acquisition.html — robot data-acquisition integration and acquisition/store separation.
- https://dev.bostondynamics.com/docs/release_notes.html — query APIs introduced in Spot 4.0; include_large added in 4.1.
- https://dev.bostondynamics.com/docs/concepts/orbit/orbit_api.html — bearer authentication, instance OpenAPI reference, v0/v1 versions and stability. Captures remain v0.
- https://dev.bostondynamics.com/_modules/bosdyn/orbit/client.html — run-capture/event and image-read client paths.
- https://dev.bostondynamics.com/docs/concepts/orbit/about_orbit.html — Custom WebViews require HTTPS and run in the operator browser.
- https://raw.githubusercontent.com/boston-dynamics/spot-sdk/v5.1.1/docs/html/docs/orbit/docs.html — historical official embedded Swagger timestamp-window parameters and capture envelope; not substituted for the installed instance schema.

Real SDK 5.1.1 protobufs were loaded during local tests. No authenticated robot or Orbit instance was accessed. The documentation supports additive robot-store association, not a guarantee that an existing Orbit card is refreshed after late publication. This release does not make undocumented REST writes.

User-supplied source: Spot_Inspection_Code_and_Context_2026-11-03(1).zip and accompanying project record. Existing TestKit 0.1.0 provides the base queue and serial process adapter; new modules/changes extend it. Historical results remain historical and are not relabeled as validation of this release.
