#!/usr/bin/env python3
import re
import sys

TOKENS = 'src/api/frontend/app/src/styles/global/tokens.css'
ADMIN = 'src/api/frontend/shell/admin.html'


def extract_vars(filepath):
    with open(filepath, encoding='utf-8') as f:
        content = f.read()
    defined = set(re.findall(r'(--[\w-]+)\s*:', content))
    referenced = set(re.findall(r'var\((--[\w-]+)', content))
    return defined, referenced


tok_defined, _ = extract_vars(TOKENS)

with open(ADMIN, encoding='utf-8') as f:
    html = f.read()
m = re.search(r'<style>(.*?)</style>', html, re.DOTALL)
admin_css = m.group(1) if m else ''
admin_defined = set(re.findall(r'(--[\w-]+)\s*:', admin_css))
admin_referenced = set(re.findall(r'var\((--[\w-]+)', admin_css))

available = tok_defined | admin_defined
undefined = admin_referenced - available

bare = set()
for var in re.findall(r'var\((--[\w-]+)([^)]*)\)', admin_css):
    name, rest = var
    if name in undefined and 'fallback' not in rest and not rest.lstrip().startswith(','):
        bare.add(name)

if bare:
    print(f'FAIL: admin.html 引用未定义且无 fallback 的 CSS 变量: {sorted(bare)}')
    sys.exit(1)
if undefined:
    print(f'WARN: admin references undefined CSS vars (with fallback): {sorted(undefined)}')
    sys.exit(0)

print(f'OK: all {len(admin_referenced)} admin CSS var references defined in tokens.css or admin :root')
sys.exit(0)
