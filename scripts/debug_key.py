import os, httpx
from dotenv import load_dotenv

load_dotenv(override=True)
key = os.getenv("KIPPS_API_KEY", "")
print("key length:", len(key), "| has space:", " " in key, "| has quote:", '"' in key or "'" in key)
print("starts with:", key[:4], "| ends with:", key[-3:])

for header in ["Authorization", "X-API-Key"]:
    for prefix in ["", "Bearer ", "Api-Key ", "Token "]:
        r = httpx.get("https://backend.kipps.ai/api/v1/contacts/contacts/",
                      headers={header: f"{prefix}{key.strip()}"}, timeout=20)
        print(header, repr(prefix), "->", r.status_code)