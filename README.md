# RunPod Pod Launcher

## Problem to Solve

We want to launch a pod, and these are frequently in low supply or unavailable.

We may have a Runpod network volume which is region-specific.

We may have a GPU constraint.

We want to loop (kindly) until we secure a pod launch.

We want an audit trail. Log to a file each time we run and record stock levels along with any pod id and GPU combination that was launched.

## What this repo does

`launch_pod_when_available.py` checks Runpod GPU availability at a slow, jittered interval and launches one Pod when a matching GPU/datacenter combination appears. It writes every check to a JSONL audit log, including observed stock rows, launch attempts, errors, and the launched Pod ID when successful.

The script uses the Runpod GraphQL API directly:

- `myself { datacenters { gpuAvailability(...) } }` for stock checks.
- `podFindAndDeployOnDemand` for the launch.

## Setup

1. Create a config from the example:

   ```powershell
   Copy-Item config.example.json config.json
   ```

2. Edit `config.json`:

   - `gpu_type_ids`: ordered list of acceptable GPUs.
   - `data_center_ids`: the datacenter(s) compatible with your network volume.
   - `network_volume_id`: your Runpod network volume ID.
   - `template_id` or `image_name`: what the Pod should run.
   - `interval_seconds`: keep this polite. The default is 120 seconds.

   The example config includes `_docs`, `_constants`, and `_..._note` fields. They are there to make the file easier to edit, and the launcher ignores them.

3. Set your API key:

   ```powershell
   $env:RUNPOD_API_KEY = "your-runpod-api-key"
   ```

   Or create `.local.env`, which is ignored by git:

   ```text
   RUNPOD_API_KEY=your-runpod-api-key
   ```

4. Test selection once without launching:

   ```powershell
   python .\launch_pod_when_available.py --dry-run
   ```

5. Run the watcher:

   ```powershell
   python .\launch_pod_when_available.py
   ```

The default audit log is `logs/runpod-launch-attempts.jsonl`.

## Notes

- The script exits immediately after a successful launch.
- API keys, tokens, secrets, and passwords are redacted from log entries.
- Use `max_attempts` in `config.json` if you want the script to give up after a fixed number of checks.
- If you want to use a Docker image instead of a template, remove `template_id` and set `image_name`.
