"""Optional stats adapters for the watch page. The config file selects them. Each returns a dict. On failure it returns {}.

    gpu = "nvidia_smi"                         -> util, mem_used, mem_total (MiB), power (W), temp (C)
    [engine] kind = "sglang_docker_logs"       -> tok_s, running, queued (SGLang decode log lines of a docker container),
             container = "<name>"                 model (the folder name behind --model-path, so a model served under an
                                                  alias such as --served-model-name still shows its real name)
To add an adapter, write a function here and register it in GPU_ADAPTERS / ENGINE_ADAPTERS.
"""
import json, os, re, subprocess, time


def _nvidia_smi():
    r = subprocess.run(["nvidia-smi", "--query-gpu=utilization.gpu,memory.used,memory.total,power.draw,temperature.gpu",
                        "--format=csv,noheader,nounits"], capture_output=True, text=True, timeout=5)
    u, mu, mt, pw, tp = [x.strip() for x in r.stdout.strip().splitlines()[0].split(",")]
    return {"util": float(u), "mem_used": float(mu), "mem_total": float(mt), "power": float(pw), "temp": float(tp)}


_MODEL = {}   # container -> (checked_at, model)


def model_from_inspect(info):
    """The model behind the --model-path of a container: its host folder if it is a mount, else the path itself."""
    args = info.get("Args") or []
    path = (args[args.index("--model-path") + 1] if "--model-path" in args[:-1] else
            next((arg.split("=", 1)[1] for arg in args if arg.startswith("--model-path=")), ""))
    if not path:
        return ""
    for m in info.get("Mounts") or []:
        if m.get("Destination") == path.rstrip("/"):
            path = m.get("Source") or path
    return os.path.basename(path.rstrip("/"))


def _docker_model(container):
    t, m = _MODEL.get(container, (0, ""))
    if time.time() - t > 30:   # a model swap restarts the container. 30 s is soon enough to see it
        try:
            r = subprocess.run(["docker", "inspect", container], capture_output=True, text=True, timeout=5)
            m = model_from_inspect(json.loads(r.stdout)[0])
        except Exception:
            m = ""
        _MODEL[container] = (time.time(), m)
    return m


def _running_container(names):
    """First of the named containers that is running (the config may list several candidates)."""
    for n in names:
        r = subprocess.run(["docker", "inspect", "-f", "{{.State.Running}}", n], capture_output=True, text=True, timeout=5)
        if r.returncode == 0 and r.stdout.strip() == "true":
            return n
    return None


def _sglang_docker_logs(e):
    names = e.get("containers") or [e["container"]]
    c = _running_container(names)
    if not c:
        return {}
    model = _docker_model(c)
    r = subprocess.run(["docker", "logs", "--since", "15s", c], capture_output=True, text=True, timeout=5)
    if r.returncode:
        return {}
    dec = [l for l in (r.stdout + r.stderr).splitlines() if "Decode batch" in l]
    if not dec:
        return {"tok_s": 0, "running": 0, "queued": 0, **({"model": model} if model else {})}
    l, d = dec[-1], ({"model": model} if model else {})
    m = re.search(r"gen throughput \(token/s\): ([\d.]+)", l); d["tok_s"] = float(m.group(1)) if m else None
    m = re.search(r"#running-req: (\d+)", l); d["running"] = int(m.group(1)) if m else None
    m = re.search(r"#queue-req: (\d+)", l); d["queued"] = int(m.group(1)) if m else None
    return d


GPU_ADAPTERS = {"nvidia_smi": _nvidia_smi}
ENGINE_ADAPTERS = {"sglang_docker_logs": _sglang_docker_logs}


def gpu_stats(kind):
    fn = GPU_ADAPTERS.get(kind or "")
    try:
        return fn() if fn else {}
    except Exception:
        return {}


def engine_stats(e):
    fn = ENGINE_ADAPTERS.get((e or {}).get("kind", ""))
    if not fn:
        return {}
    try:
        return {**fn(e), "engine": e.get("label") or e["kind"]}
    except Exception:
        return {}
