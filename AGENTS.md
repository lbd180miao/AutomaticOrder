# Deployment packaging policy

- Never include historical images, camera captures, diagnostic images, point clouds, temporary uploads, or SDK sample captures in any deployment package.
- Never copy the entire `media` directory or `2d_SDK` directory. Use the packaging resource allowlist; retain only necessary standard templates.
- AGV (`AGVControl`) must be delivered as a pure program package without mutable parameter files (`db.sqlite3`, `plc_db_mapping.json`, `camera_network.json`, `agv_gateway.json`, `rvc.json`, `*.mfs`, `Env.json`). AGV reads and saves all parameters directly in `D:\上位机视觉记录\参数` (and runtime state queues/locks/caches in `D:\上位机视觉记录\运行数据`) so software updates never overwrite field parameters. Use `tools/export_agv_params.py` to generate a clean AGV parameter folder; calibration and recipe data in the database must be preserved during export and ExternalControl packaging.
- Deliver uncompressed deployment directories unless the user explicitly requests an archive.
- Both AGV and external computers need the complete application. AGV routes MES requests over HTTP to the external computer; only the external computer accesses company MES. AGV starts PLC listening automatically; external computer retains hardware functions (with its own adjacent-directory configuration and paired gateway token) and does not automatically control AGV hardware.
