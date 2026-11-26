---
id: rb-camera-rtsp-offline
title: Camera offline (RTSP stream down)
service_kinds: [camera_gateway]
incident_types: [camera_offline]
root_causes: [camera_stream_crash]
allowed_actions: [restart_service]
escalation_team: video-ops
---
## Symptoms

A camera reports `offline`; the NVR shows no frames. The camera gateway logs "RTSP session closed", "stream worker
crashed", "decoder pipeline exited" for that camera id.

## Diagnosis

1. Query camera health: status, RTSP state, packet loss, last frame time.
2. Search the camera gateway logs for the camera id.
3. If packet loss is high and many cameras on the same site are affected, it is a network problem — escalate to
   video-ops; a restart will not help.

## Remediation: restart stream worker

Restart only the stream worker of the affected camera: `restart_service(service=cam-gateway, instance=<camera_id>)`.
Requires approval. Other cameras are not affected by an instance restart.

## Verification

The camera must report `online` with fps above 10 within 2 minutes.

## Escalation

Escalate to video-ops for network-wide packet loss, hardware faults or a restart that does not recover the stream.
