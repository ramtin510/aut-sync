import hmac
import os
import subprocess
from datetime import datetime, timezone
from fastapi import FastAPI, BackgroundTasks, Header, HTTPException

app = FastAPI()

SCRIPTS = {
    "courses": "aut_courses_sync.py",
    "portal": "aut_portal_sync.py",
}
last_runs = {}


def verify_token(x_trigger_token: str | None):
    expected = os.environ.get("TRIGGER_SECRET", "")
    if not expected:
        return
    if not x_trigger_token or not hmac.compare_digest(x_trigger_token, expected):
        raise HTTPException(status_code=401, detail="Invalid trigger token")


def run_script(name: str):
    script = SCRIPTS[name]
    env = os.environ.copy()
    started = datetime.now(timezone.utc).isoformat()
    last_runs[name] = {"status": "running", "started_at": started}

    try:
        res = subprocess.run(
            ["python", script],
            env=env,
            capture_output=True,
            text=True,
            timeout=240,
        )
        last_runs[name] = {
            "status": "ok" if res.returncode == 0 else "error",
            "returncode": res.returncode,
            "started_at": started,
            "finished_at": datetime.now(timezone.utc).isoformat(),
            "stdout": res.stdout[-2000:],
            "stderr": res.stderr[-2000:],
        }
    except Exception as e:
        last_runs[name] = {
            "status": "error",
            "started_at": started,
            "finished_at": datetime.now(timezone.utc).isoformat(),
            "stderr": str(e),
        }


@app.get("/")
def health():
    return {"ok": True}


@app.get("/status")
def status(x_trigger_token: str | None = Header(default=None)):
    verify_token(x_trigger_token)
    return {"ok": True, "last_runs": last_runs}


@app.post("/run/{name}")
@app.get("/run/{name}")
def trigger(
    name: str,
    background_tasks: BackgroundTasks,
    x_trigger_token: str | None = Header(default=None),
):
    verify_token(x_trigger_token)
    if name not in SCRIPTS:
        raise HTTPException(status_code=404, detail="Unknown job")
    if last_runs.get(name, {}).get("status") == "running":
        return {"status": "already_running", "job": name}
    background_tasks.add_task(run_script, name)
    return {"status": "started", "job": name}
