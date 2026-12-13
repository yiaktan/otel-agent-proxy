
import http.client, json, os
c = http.client.HTTPConnection("127.0.0.1", 8110, timeout=30)
body = json.dumps({"model":"deepseek-v4.1-flash","messages":[{"role":"user","content":"ping"}],"max_tokens":1})
c.request("POST", "/chat/completions", body=body, headers={"Authorization":"Bearer deliberately-invalid","Content-Type":"application/json"})
r = c.getresponse()
print("status", r.status)
print("body", r.read()[:180])
