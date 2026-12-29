import os
import requests

url = os.environ.get("N8N_WEBHOOK_URL", "").strip()
r = requests.post(url, json={"mode": "test_ping", "source": "github_actions"}, timeout=30)
print("STATUS:", r.status_code)
print("BODY:", r.text[:300])
