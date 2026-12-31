import json, os

base = os.path.dirname(os.path.abspath(__file__))
tpl = open(os.path.join(base, "_design_demo_template.html"), encoding="utf-8").read()
data = open(os.path.join(base, "_demo_data.json"), encoding="utf-8").read()
json.loads(data)  # sanity check: must be valid JSON
out = tpl.replace("__ZT_DATA__", data)
dst = os.path.join(base, "site", "design-demo.html")
open(dst, "w", encoding="utf-8").write(out)
print("written:", dst, len(out), "chars")
